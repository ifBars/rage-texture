"""Batched GPU scan for the world-text index.

The per-texture engines spend most of their time outside the OCR models: a PNG round
trip for every texture, detection on inputs upscaled to 736 px, and one small model call
at a time. This scan keeps the same PP-OCR models and thresholds and changes the plumbing:

* reader threads pull raw mip bytes (BC blocks) from the store;
* BC1, BC3 and RGBA8 are decoded on the GPU, a whole batch per call;
* detection runs in FP16 on a mip no larger than `det_side`. Textures are tiled into
  fixed-size canvases, so every model call has the same shape and is full. cuDNN spends
  seconds preparing each new input shape, which a per-texture batch would pay constantly;
* only textures whose probability map can hold a box leave the GPU, and specks too small
  to become a box are dropped in one pass before any per-contour work;
* text lines are cut from the full-resolution pixels on the GPU with a sampling grid and
  go straight into recognition batches of a few fixed shapes. Pixels never return to the
  CPU; only 8-bit probability maps do.

Detection on a smaller mip trades recall on very small lettering for speed. The setting is
part of the index identity, so indexes built with different settings never mix.
"""
from concurrent.futures import ThreadPoolExecutor
import io
import json
import math
import struct
import threading

BC1, BC2, BC3, BC7, RGBA8 = (71, 72), (74, 75), (77, 78), (98, 99), (28, 29)
GPU_FORMATS = frozenset(BC1 + BC3 + RGBA8)
MERGED_BLOCKS = frozenset({"DilatedReparamBlock", "RepDWConv"})
CHUNK = 2048
TIERS = ((512, 32), (1024, 8), (2048, 2))   # detection canvas side and canvases per call
CELL_MIN = 64
DECODE_PIXELS = 8_000_000       # pixels per GPU decode call on the detection mip
FULL_PIXELS = 12_000_000        # pixels per full-resolution decode call
REC_HEIGHT = 48
REC_SHAPES = ((320, 128), (480, 80), (640, 64), (960, 40), (1280, 32), (2048, 20))  # width, batch
TEXT_SCORE = 0.5
SETTLE = 96                     # probability maps to collect before tracing boxes
MIN_CONFIDENCE = 50.0
MAX_TEXT = 4000


def settings(det_side, det_floor):
    from importlib.metadata import version
    return (f"rapidocr {version('rapidocr')} torch {version('torch')} cuda fp16 batched PP-OCR en lines:"
            f" det<={min(det_side, TIERS[-1][0])} floor {det_floor} tiled, rec on read mip, score>=0.5"
            " white-composite alpha-fallback gpu-bc-decode gpu-crop speck-filter analytic-unclip")


def pick_mip(width, height, mips, max_side):
    mip = 0
    while mip + 1 < mips and max(width, height) >> mip > max_side:
        mip += 1
    return mip


def mip_size(texture, mip):
    return max(1, texture.height >> mip), max(1, texture.width >> mip)


def dds(dxgi, width, height, data):
    """Wrap one linear mip in a DX10 DDS header so Pillow can decode formats the GPU path skips."""
    header = struct.pack("<4s7I44x", b"DDS ", 124, 0x81007, height, width, len(data), 0, 1)
    header += struct.pack("<2I4s5I", 32, 4, b"DX10", 0, 0, 0, 0, 0) + struct.pack("<5I", 0x1000, 0, 0, 0, 0)
    return header + struct.pack("<5I", dxgi, 3, 0, 1, 0) + data


class Reader:
    """Per-thread store handles. A store serves one call at a time, so each thread owns a pair."""

    def __init__(self, path):
        self.path = path
        self.local = threading.local()

    def handles(self):
        if not hasattr(self.local, "handles"):
            from rage_texture import Store
            strict = Store(self.path, cache_bytes=0)
            # BCPack records only decode as a fitted reconstruction. That is good enough to
            # read lettering, and rows decoded that way are labelled "-fitted".
            fitted = Store(self.path, cache_bytes=0, allow_fitted=True)
            self.local.handles = (strict, fitted, {t.index: t for t in strict.textures()},
                                  {t.index: t for t in fitted.textures()})
        return self.local.handles

    def read(self, index, mip):
        """Return (format, bytes, fitted): BC blocks for GPU formats, RGBA8 texels otherwise."""
        from rage_texture import Error
        strict, fitted, catalog, fitted_catalog = self.handles()
        texture = catalog[index]
        is_fitted = False
        try:
            data = strict.texture_mip(texture, mip).data
        except Error as error:
            if "BCPack" not in str(error):
                raise
            data = fitted.texture_mip(fitted_catalog[index], mip).data
            is_fitted = True
        if texture.dxgi in GPU_FORMATS:
            return texture.dxgi, data, is_fitted
        from PIL import Image
        height, width = mip_size(texture, mip)
        with Image.open(io.BytesIO(dds(texture.dxgi, width, height, data)), formats=["DDS"]) as image:
            return RGBA8[0], image.convert("RGBA").tobytes(), is_fitted

    def guarded(self, index, mip):
        """Read one mip. Decode failures are reported per texture so the scan goes on."""
        from rage_texture import Error
        try:
            return index, self.read(index, mip), None
        except (Error, ValueError, OSError) as error:
            return index, None, str(error)[:200]


def rgb565(torch, c):
    r, g, b = (c >> 11) & 31, (c >> 5) & 63, c & 31
    return torch.stack(((r << 3) | (r >> 2), (g << 2) | (g >> 4), (b << 3) | (b >> 2)), -1)


def bc1_blocks(torch, blocks, punch_through):
    """Decode (N, 8) BC1 colour blocks to (N, 16, 4) RGBA."""
    b = blocks.to(torch.int32)
    c0, c1 = b[:, 0] | (b[:, 1] << 8), b[:, 2] | (b[:, 3] << 8)
    p0, p1 = rgb565(torch, c0), rgb565(torch, c1)
    four = (c0 > c1)[:, None] if punch_through else torch.ones_like(c0, dtype=torch.bool)[:, None]
    p2 = torch.where(four, (2 * p0 + p1) // 3, (p0 + p1) // 2)
    p3 = torch.where(four, (p0 + 2 * p1) // 3, torch.zeros_like(p0))
    palette = torch.stack((p0, p1, p2, p3), 1)
    bits = b[:, 4].to(torch.int64) | (b[:, 5].to(torch.int64) << 8) | (b[:, 6].to(torch.int64) << 16) \
        | (b[:, 7].to(torch.int64) << 24)
    index = (bits[:, None] >> (2 * torch.arange(16, device=b.device))) & 3
    rgb = torch.gather(palette, 1, index[:, :, None].expand(-1, -1, 3))
    alpha = torch.where(~four & (index == 3), 0, 255)
    return torch.cat((rgb, alpha[:, :, None].to(rgb.dtype)), 2).to(torch.uint8)


def bc3_alpha(torch, blocks):
    """Decode (N, 8) BC3 alpha blocks to (N, 16) alpha."""
    b = blocks.to(torch.int64)
    a0, a1 = b[:, 0:1], b[:, 1:2]
    k = torch.arange(1, 7, device=b.device)[None, :]
    eight = ((7 - k) * a0 + k * a1) // 7
    six = torch.cat((((5 - k[:, :4]) * a0 + k[:, :4] * a1) // 5, torch.zeros_like(a0), torch.full_like(a0, 255)), 1)
    palette = torch.cat((a0, a1, torch.where(a0 > a1, eight, six)), 1)
    bits = sum(b[:, 2 + i] << (8 * i) for i in range(6))
    index = (bits[:, None] >> (3 * torch.arange(16, device=b.device))) & 7
    return torch.gather(palette, 1, index).to(torch.uint8)


def decode(torch, dxgi, data, count, height, width, device):
    """Decode `count` equal-sized mips given as one byte string to (count, H, W, 4) RGBA uint8."""
    raw = torch.frombuffer(data, dtype=torch.uint8).to(device)
    if dxgi in RGBA8:
        return raw.view(count, height, width, 4)
    by, bx = (height + 3) // 4, (width + 3) // 4
    if dxgi in BC1:
        texels = bc1_blocks(torch, raw.view(-1, 8), True)
    else:
        blocks = raw.view(-1, 16)
        texels = bc1_blocks(torch, blocks[:, 8:], False)
        texels[:, :, 3] = bc3_alpha(torch, blocks[:, :8])
    image = texels.view(count, by, bx, 4, 4, 4).permute(0, 1, 3, 2, 4, 5).reshape(count, by * 4, bx * 4, 4)
    return image[:, :height, :width]


def composite(torch, rgba, alpha_mode=None):
    """Flatten RGBA on white, or take the inverted alpha where the colour is flat and the
    alpha varies (lettering defined only by transparency). Returns float RGB and the mode flags."""
    rgb = rgba[..., :3].float()
    alpha = rgba[..., 3:].float()
    if alpha_mode is None:
        flat = rgb.flatten(1, 2).std(1, correction=0).amax(1) < 6
        alpha_mode = flat & (alpha.flatten(1).std(1, correction=0) > 20)
    a = alpha / 255
    image = torch.where(alpha_mode[:, None, None, None], (255 - alpha).expand(-1, -1, -1, 3), rgb * a + 255 * (1 - a))
    return image, alpha_mode


def vertical_padding(height, width):
    """RapidOCR pads very wide strips before detection; keep that rule."""
    if height > 30 and width / height <= 8:
        return 0
    return abs(max(int(width / 8), 30) * 2 - height) // 2


def layout(height, width, det_side, det_floor):
    """Place one detection image in a power-of-two cell.

    Returns (image height, image width, top, cell height, cell width). The image is the mip
    itself, reduced to `det_side` on the long side when larger and enlarged to `det_floor`
    when smaller. `top` is the black band RapidOCR adds above and below very wide strips."""
    side = max(height, width)
    limit = min(det_side, TIERS[-1][0])
    ratio = limit / side if side > limit else det_floor / side if det_floor and side < det_floor else 1.0
    h, w = max(1, round(height * ratio)), max(1, round(width * ratio))
    top = min(vertical_padding(h, w), (limit - h) // 2)
    cell_h = max(CELL_MIN, 1 << (h + 2 * top - 1).bit_length())
    cell_w = max(CELL_MIN, 1 << (w - 1).bit_length())
    return h, w, top, cell_h, cell_w


class Models:
    def __init__(self):
        import torch
        from rapidocr import EngineType, LangRec, RapidOCR
        if not torch.cuda.is_available():
            raise RuntimeError("The batched-gpu engine needs a CUDA build of torch and a visible GPU.")
        engine = RapidOCR(params={
            "Det.engine_type": EngineType.TORCH, "Cls.engine_type": EngineType.TORCH,
            "Rec.engine_type": EngineType.TORCH, "Rec.lang_type": LangRec.EN, "Global.use_cls": False,
            "Global.log_level": "error", "EngineConfig.torch.use_cuda": True,
            "EngineConfig.torch.cuda_ep_cfg.device_id": 0})
        engine._load_det_model()
        engine._load_rec_model()
        self.torch = torch
        self.device = torch.device("cuda:0")
        self.det = self.deploy(engine.text_det.session.predictor)
        self.rec = self.deploy(engine.text_rec.session.predictor)
        self.post = engine.text_det.postprocess_op
        self.sort_boxes = engine.text_det.sorted_boxes
        self.ctc = engine.text_rec.postprocess_op
        self.warm = False

    def detect(self, x):
        """Probability maps (N, H, W) for a batch of canvases. Channels-last input is the
        faster layout for this network, and one layout means one cuDNN set-up per shape."""
        return self.det(x.contiguous(memory_format=self.torch.channels_last))[:, 0]

    def warm_up(self):
        """Run every fixed batch shape once. cuDNN takes seconds to set up each new shape;
        doing it here keeps that out of the scan and its timings."""
        if self.warm:
            return
        with self.torch.inference_mode():
            for canvas, per_call in TIERS:
                self.detect(self.torch.zeros((per_call, 3, canvas, canvas), dtype=self.torch.float16, device=self.device))
            for width, size in REC_SHAPES:
                self.rec(self.torch.zeros((size, 3, REC_HEIGHT, width), dtype=self.torch.float16, device=self.device))
            self.torch.cuda.synchronize()
        self.warm = True

    def deploy(self, model):
        """Fold the training-time branches of the re-parameterised blocks into single
        convolutions, then switch to FP16. The fold is exact up to rounding."""
        model = model.float().eval().cpu()
        for module in list(model.modules()):
            if type(module).__name__ in MERGED_BLOCKS and not module.is_repped:
                module.rep()
        return model.to(self.device).half()


class Mosaic:
    """Tile detection images into fixed canvases and run the detector on full batches."""

    def __init__(self, models, count):
        self.models = models
        self.count = count
        self.pending = {}                                   # (canvas, cell_h, cell_w) -> [members, regions, tensors]
        self.queue = {canvas: [] for canvas, _ in TIERS}    # canvas -> [(canvases, key, members, regions)]
        self.found = []                                     # (member, 8-bit probability map of its image)
        self.peaks = None                                   # set to a dict to record every texture's peak

    def add(self, members, images, det_side, det_floor):
        """Queue equal-sized images, (N, 3, H, W) FP16 in [-1, 1]."""
        torch = self.models.torch
        h, w, top, cell_h, cell_w = layout(images.shape[2], images.shape[3], det_side, det_floor)
        if (h, w) != tuple(images.shape[2:]):
            images = torch.nn.functional.interpolate(images.float(), size=(h, w), mode="bilinear",
                                                     align_corners=False, antialias=h < images.shape[2]).half()
        if (h, w, top) == (cell_h, cell_w, 0):
            cells = images
        else:
            cells = torch.full((len(members), 3, cell_h, cell_w), -1.0, dtype=torch.float16, device=images.device)
            cells[:, :, top:top + h, :w] = images
        canvas, per_call = next(tier for tier in TIERS if tier[0] >= max(cell_h, cell_w))
        key = canvas, cell_h, cell_w
        entry = self.pending.setdefault(key, [[], [], []])
        entry[0].extend(members)
        entry[1].extend([(top, h, w)] * len(members))
        entry[2].append(cells)
        self.pack(key, partial=False)
        self.detect(canvas, per_call, partial=False)

    def flush(self):
        for key in list(self.pending):
            self.pack(key, partial=True)
        for canvas, per_call in TIERS:
            self.detect(canvas, per_call, partial=True)

    def pack(self, key, partial):
        """Move the queued cells of one size into canvases; a partly filled canvas only when flushing."""
        torch = self.models.torch
        canvas, cell_h, cell_w = key
        members, regions, tensors = self.pending[key]
        rows, cols = canvas // cell_h, canvas // cell_w
        take = len(members) if partial else len(members) // (rows * cols) * rows * cols
        if not take:
            return
        cells = torch.cat(tensors) if len(tensors) > 1 else tensors[0]
        used, rest = cells[:take], cells[take:]
        self.pending[key] = [members[take:], regions[take:], [rest] if len(rest) else []]
        blank = -take % (rows * cols)
        if blank:
            used = torch.cat((used, used.new_full((blank, 3, cell_h, cell_w), -1.0)))
        packed = used.view(-1, rows, cols, 3, cell_h, cell_w).permute(0, 3, 1, 4, 2, 5).reshape(-1, 3, canvas, canvas)
        self.queue[canvas].append((packed, key, members[:take], regions[:take]))

    def detect(self, canvas, per_call, partial):
        """Run whole detector calls on the queued canvases of one size; all of them when flushing."""
        torch = self.models.torch
        queue = self.queue[canvas]
        total = sum(entry[0].shape[0] for entry in queue)
        take = total if partial else total // per_call * per_call
        if not take:
            return
        entries, taken = [], 0
        while taken < take:
            packed, key, members, regions = queue.pop(0)
            room = take - taken
            if packed.shape[0] > room:      # split one entry across this call and the next
                cells = (canvas // key[1]) * (canvas // key[2]) * room
                queue.insert(0, (packed[room:], key, members[cells:], regions[cells:]))
                packed, members, regions = packed[:room], members[:cells], regions[:cells]
            entries.append((packed, key, members, regions))
            taken += packed.shape[0]
        x = torch.cat([entry[0] for entry in entries]) if len(entries) > 1 else entries[0][0]
        blank = -take % per_call
        if blank:
            x = torch.cat((x, x.new_full((blank, 3, canvas, canvas), -1.0)))
        prob = torch.cat([self.models.detect(x[start:start + per_call]) for start in range(0, x.shape[0], per_call)])
        self.count("detCalls", x.shape[0] // per_call)
        self.count("detPixels", x.shape[0] * canvas * canvas)
        post = self.models.post
        first = 0
        for packed, (_, cell_h, cell_w), members, regions in entries:
            used = packed.shape[0]
            rows, cols = canvas // cell_h, canvas // cell_w
            cells = prob[first:first + used].view(used, rows, cell_h, cols, cell_w).permute(0, 1, 3, 2, 4) \
                .reshape(-1, cell_h, cell_w)[:len(members)]
            first += used
            # Specks: pixels over the threshold with no solid 2 x 2 block within two pixels.
            # They cannot grow into a 3 px box, and there are hundreds per noisy texture.
            on = cells > post.thresh
            solid = on[:, :-1, :-1] & on[:, 1:, :-1] & on[:, :-1, 1:] & on[:, 1:, 1:]
            near = torch.nn.functional.max_pool2d(
                torch.nn.functional.pad(solid, (0, 1, 0, 1)).to(cells.dtype)[:, None], 5, stride=1, padding=2)[:, 0] > 0
            cells = torch.where(on & ~near, torch.zeros_like(cells), cells)
            peaks = cells.flatten(1).amax(1)
            if self.peaks is not None:
                self.peaks.update((member["index"], peak) for member, peak in zip(members, peaks.tolist()))
            keep = (solid.flatten(1).any(1) & (peaks >= post.box_thresh)).nonzero().flatten().tolist()
            if not keep:
                continue
            maps = cells[keep].float().mul_(255).round_().to(torch.uint8).cpu().numpy()
            for row, position in enumerate(keep):
                top, h, w = regions[position]
                self.found.append((members[position], maps[row, top:top + h, :w]))


def db_boxes(models, prob, dest):
    """Text boxes from one probability map, in `dest` (height, width) coordinates.

    `prob` is the map scaled to 0..255 as uint8, which is a quarter of the bytes to bring
    back from the GPU. The steps and thresholds are RapidOCR's DBPostProcess. Three things
    differ. Scores come from the 8-bit map, so they are within 0.002 of the float ones.
    Contours of one or two points are skipped before any geometry and do not count toward
    the candidate limit; they can never reach the 3 px minimum. The box is grown
    analytically by the unclip distance, where RapidOCR offsets an integer polygon and
    refits it; the two land within a pixel of each other."""
    import cv2
    import numpy as np
    post = models.post
    height, width = prob.shape
    mask = (prob > round(post.thresh * 255)).view(np.uint8)
    if post.dilation_kernel is not None:
        mask = cv2.dilate(mask, np.ones((2, 2), np.uint8))
    boxes = []
    for contour in cv2.findContours(mask, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)[0]:
        if len(contour) < 3:
            continue
        rect = cv2.minAreaRect(contour)
        (w, h) = rect[1]
        if min(w, h) < post.min_size:
            continue
        points = cv2.boxPoints(rect)
        xmin = min(max(math.floor(points[:, 0].min()), 0), width - 1)
        xmax = min(max(math.ceil(points[:, 0].max()), 0), width - 1)
        ymin = min(max(math.floor(points[:, 1].min()), 0), height - 1)
        ymax = min(max(math.ceil(points[:, 1].max()), 0), height - 1)
        inside = np.zeros((ymax - ymin + 1, xmax - xmin + 1), np.uint8)
        cv2.fillPoly(inside, [(points - (xmin, ymin)).astype(np.int32)], 1)
        if cv2.mean(prob[ymin:ymax + 1, xmin:xmax + 1], inside)[0] < post.box_thresh * 255:
            continue
        grow = w * h * post.unclip_ratio / (w + h)      # twice the unclip distance
        if min(w, h) + grow < post.min_size + 2:
            continue
        box = cv2.boxPoints((rect[0], (w + grow, h + grow), rect[2]))
        box[:, 0] = np.clip(np.round(box[:, 0] / width * dest[1]), 0, dest[1])
        box[:, 1] = np.clip(np.round(box[:, 1] / height * dest[0]), 0, dest[0])
        boxes.append(box.astype(np.int32))
        if len(boxes) == post.max_candidates:
            break
    if not boxes:
        return ()
    boxes, _ = post.filter_det_res(np.array(boxes), [0.0] * len(boxes), dest[0], dest[1])
    return models.sort_boxes(boxes) if len(boxes) else ()


def line_geometry(boxes):
    """Per box: the source quad in reading order, and the width its line gets at the
    recogniser's height. Follows RapidOCR's crop: the longer opposite edges give the size,
    and a crop at least 1.5 times taller than wide is turned a quarter turn."""
    import numpy as np
    quads = np.asarray(boxes, np.float32)
    edge = lambda a, b: np.linalg.norm(quads[:, a] - quads[:, b], axis=1)
    width = np.maximum(edge(0, 1), edge(2, 3)).astype(np.int64)
    height = np.maximum(edge(0, 3), edge(1, 2)).astype(np.int64)
    keep = (width >= 1) & (height >= 1)
    turned = keep & (height >= 1.5 * np.maximum(width, 1))
    quads[turned] = quads[turned][:, [1, 2, 3, 0]]
    width, height = np.where(turned, height, width), np.where(turned, width, height)
    ratio = width / np.maximum(height, 1)
    target = np.clip(np.ceil(REC_HEIGHT * ratio), 1, REC_SHAPES[-1][0]).astype(np.int64)
    return quads, width, height, ratio, target, keep


class Lines:
    """Cut text lines on the GPU and recognise them in fixed-shape batches."""

    def __init__(self, models, count):
        self.models = models
        self.count = count
        self.queues = {width: [[], []] for width, _ in REC_SHAPES}      # width -> [keys with ratios, tensors]
        self.read = {}                                                  # key -> (text, score)

    def cut(self, key, pixels, boxes):
        """Queue every box of one image, (3, H, W) uint8 BGR. Returns the line numbers queued."""
        import numpy as np
        torch = self.models.torch
        quads, width, height, ratio, target, keep = line_geometry(boxes)
        numbers = np.flatnonzero(keep)
        if not len(numbers):
            return []
        device = pixels.device
        image = pixels[None].float()
        size = torch.tensor([pixels.shape[2], pixels.shape[1]], device=device, dtype=torch.float32)
        classes = np.searchsorted([shape[0] for shape in REC_SHAPES], target[numbers])
        for index in np.unique(classes):
            chosen = numbers[classes == index]
            canvas = REC_SHAPES[index][0]
            q = torch.from_numpy(quads[chosen]).to(device)                                      # (L, 4, 2)
            w = torch.from_numpy(width[chosen]).to(device, torch.float32)[:, None, None]
            h = torch.from_numpy(height[chosen]).to(device, torch.float32)[:, None, None]
            t = torch.from_numpy(target[chosen]).to(device, torch.float32)[:, None, None]
            # Output pixel centres mapped back into the crop, then onto the quad. This is
            # RapidOCR's warp to (w, h) followed by its resize to (target, 48) in one step.
            u = ((torch.arange(canvas, device=device)[None, None, :] + 0.5) * w / t - 0.5) / w   # (L, 1, canvas)
            v = ((torch.arange(REC_HEIGHT, device=device)[None, :, None] + 0.5) * h / REC_HEIGHT - 0.5) / h
            u, v = u[..., None], v[..., None]
            p0, p1, p2, p3 = (q[:, i][:, None, None, :] for i in range(4))
            source = (1 - u) * (1 - v) * p0 + u * (1 - v) * p1 + u * v * p2 + (1 - u) * v * p3    # (L, 48, canvas, 2)
            grid = ((2 * source + 1) / size - 1).reshape(1, -1, canvas, 2)
            lines = torch.nn.functional.grid_sample(image, grid, mode="bilinear", padding_mode="border", align_corners=False)
            lines = lines.view(3, len(chosen), REC_HEIGHT, canvas).permute(1, 0, 2, 3).div_(127.5).sub_(1)
            lines *= (torch.arange(canvas, device=device)[None, None, None, :] < t[:, :, :, None])
            queue = self.queues[canvas]
            queue[0].extend(((key, int(number)), float(ratio[number])) for number in chosen)
            queue[1].append(lines.half())
            self.run(index, partial=False)
        self.count("lines", len(numbers))
        return numbers.tolist()

    def flush(self):
        for index in range(len(REC_SHAPES)):
            self.run(index, partial=True)

    def run(self, index, partial):
        torch = self.models.torch
        width, size = REC_SHAPES[index]
        queue = self.queues[width]
        while len(queue[0]) >= size or (partial and queue[0]):
            lines = torch.cat(queue[1]) if len(queue[1]) > 1 else queue[1][0]
            batch, rest = lines[:size], lines[size:]
            keys = queue[0][:size]
            queue[0], queue[1] = queue[0][size:], [rest] if len(rest) else []
            if len(batch) < size:       # every call for one width has the same shape
                batch = torch.cat((batch, batch.new_zeros((size - len(batch), 3, REC_HEIGHT, width))))
            prob, token = self.models.rec(batch)[:len(keys)].max(2)
            self.count("recCalls")
            decoded, _ = self.models.ctc.decode(token.cpu().numpy(), prob.float().cpu().numpy(), False,
                                                [ratio for _, ratio in keys], width / REC_HEIGHT, remove_duplicate=True)
            for (key, _), (text, score) in zip(keys, decoded):
                self.read[key] = text, score


def groups(items, key, pixels):
    """Yield lists of items that share a decode shape, each within a pixel budget."""
    by_shape = {}
    for item in items:
        by_shape.setdefault(key(item), []).append(item)
    for shape, members in by_shape.items():
        size = max(1, min(1024, pixels // (shape[1] * shape[2])))
        for start in range(0, len(members), size):
            yield shape, members[start:start + size]


def scan(path, textures, max_side, workers, det_side=2048, det_floor=0, stats=None):
    """Yield (index, mip, mode, text, words_json, confidence) for every texture, in order."""
    import time
    models = scan.models if getattr(scan, "models", None) else Models()
    scan.models = models
    models.warm_up()
    torch = models.torch
    reader = Reader(path)
    stats = stats if stats is not None else {}
    exact = stats.pop("exactTimings", False)

    def count(name, value=1):
        stats[name] = stats.get(name, 0) + value

    def lap(name, since):
        if exact:
            torch.cuda.synchronize()
        now = time.perf_counter()
        count(name, now - since)
        return now

    # The detection mip is the first at or below the largest canvas; lines are cut from the read mip.
    plan = {t.index: (t, pick_mip(t.width, t.height, t.mips, min(det_side, TIERS[-1][0], max_side)),
                      pick_mip(t.width, t.height, t.mips, max_side)) for t in textures}
    order = [t.index for t in textures]
    chunks = [order[i:i + CHUNK] for i in range(0, len(order), CHUNK)]

    def pixels_of(image):
        """Float RGB (N, H, W, 3) to uint8 BGR (N, 3, H, W), the layout the models were trained on."""
        return image.flip(3).permute(0, 3, 1, 2).round_().clamp_(0, 255).to(torch.uint8)

    with ThreadPoolExecutor(max_workers=workers) as pool, torch.inference_mode():
        def submit(chunk):
            return [pool.submit(reader.guarded, i, plan[i][1]) for i in chunk]

        pending = submit(chunks[0]) if chunks else []
        for number, chunk in enumerate(chunks):
            clock = time.perf_counter()
            reads = [f.result() for f in pending]
            pending = submit(chunks[number + 1]) if number + 1 < len(chunks) else []
            clock = lap("secondsWaitRead", clock)
            rows, items = {}, []
            for index, data, error in reads:
                texture, det_mip, read_mip = plan[index]
                if error is not None:
                    rows[index] = (index, read_mip, "error", "", json.dumps({"error": error}), None)
                    continue
                height, width = mip_size(texture, det_mip)
                items.append({"index": index, "kind": data[0], "data": data[1], "fitted": data[2], "h": height, "w": width,
                              "same": read_mip == det_mip, "read_mip": read_mip, "size": mip_size(texture, read_mip)})
            mosaic = Mosaic(models, count)
            mosaic.peaks = stats.get("peaks")
            lines = Lines(models, count)

            def settle(clock):
                """Boxes for the maps the detector returned, then their lines onto the GPU queues."""
                found, mosaic.found = mosaic.found, []
                count("candidates", len(found))
                boxed = []
                for member, prob in found:
                    boxes = db_boxes(models, prob, member["size"])
                    if len(boxes):
                        member["boxes"] = boxes
                        boxed.append(member)
                    else:
                        member["pixels"] = None
                count("boxed", len(boxed))
                clock = lap("secondsBoxes", clock)
                # Textures detected on a smaller mip than the one lines are cut from.
                other = [m for m in boxed if not m["same"]]
                if other:
                    fulls = dict((index, (data, error)) for index, data, error in
                                 pool.map(lambda m: reader.guarded(m["index"], m["read_mip"]), other))
                    for member in other:
                        data, error = fulls[member["index"]]
                        if error is not None:
                            rows[member["index"]] = (member["index"], member["read_mip"], "error", "", json.dumps({"error": error}), None)
                            member["boxes"] = ()
                            continue
                        member["full"] = data
                        member["fitted"] = member["fitted"] or data[2]
                    ready = [m for m in other if "full" in m]
                    for (kind, height, width), members in groups(
                            ready, lambda m: (m["full"][0], m["size"][0], m["size"][1]), FULL_PIXELS):
                        rgba = decode(torch, kind, bytearray().join(m.pop("full")[1] for m in members), len(members), height, width, models.device)
                        image, _ = composite(torch, rgba, torch.tensor([m["alpha"] for m in members], device=models.device))
                        pixels = pixels_of(image)
                        for row, member in enumerate(members):
                            member["pixels"] = pixels[row]
                    clock = lap("secondsFullRead", clock)
                for member in boxed:
                    if len(member["boxes"]):
                        member["lines"] = lines.cut(member["index"], member["pixels"], member["boxes"])
                    member["pixels"] = None
                return lap("secondsLines", clock)

            # Decode each (format, size) group on the GPU, tile it into canvases, and settle
            # whatever the detector has finished so the group's pixels can be released.
            for (kind, height, width), members in groups(items, lambda m: (m["kind"], m["h"], m["w"]), DECODE_PIXELS):
                rgba = decode(torch, kind, bytearray().join(m["data"] for m in members), len(members), height, width, models.device)
                image, alpha_mode = composite(torch, rgba)
                pixels = pixels_of(image)
                for row, (member, mode) in enumerate(zip(members, alpha_mode.tolist())):
                    member["alpha"] = mode
                    member["data"] = None
                    member["pixels"] = pixels[row] if member["same"] else None
                clock = lap("secondsDecode", clock)
                mosaic.add(members, pixels.half().div_(127.5).sub_(1), det_side, det_floor)
                clock = lap("secondsDetect", clock)
                if len(mosaic.found) >= SETTLE:
                    clock = settle(clock)
            mosaic.flush()
            clock = lap("secondsDetect", clock)
            clock = settle(clock)
            lines.flush()
            count("textures", len(items))
            clock = lap("secondsLines", clock)

            for member in items:
                index = member["index"]
                if index in rows:
                    continue
                words = []
                for line in member.get("lines", ()):
                    text, score = lines.read[index, line]
                    confidence = round(float(score) * 100, 1)
                    if score < TEXT_SCORE or confidence < MIN_CONFIDENCE or not any(c.isalnum() for c in text):
                        continue
                    quad = member["boxes"][line]
                    words.append({"text": text, "confidence": confidence,
                                  "box": [int(quad[:, 0].min()), int(quad[:, 1].min()), int(quad[:, 0].max()), int(quad[:, 1].max())]})
                mode = ("alpha" if member["alpha"] else "colour") + ("-fitted" if member["fitted"] else "")
                rows[index] = (index, member["read_mip"], mode, " ".join(w["text"] for w in words)[:MAX_TEXT],
                               json.dumps(words, separators=(",", ":")),
                               sum(w["confidence"] for w in words) / len(words) if words else None)
            for index in chunk:
                yield rows[index]
            lap("secondsRows", clock)
            stats["peakGpuMiB"] = torch.cuda.max_memory_reserved() >> 20
            if torch.cuda.memory_reserved() > 3 * 1024 ** 3:
                torch.cuda.empty_cache()
