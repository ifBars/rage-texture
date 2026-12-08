"""Build and search an OCR index of text painted into TTPF textures ("world text").

Text tables only hold strings the game prints. Plaques, posters, noticeboards and
decals carry their text in texture art, so a text search cannot see them. This
module decodes colour textures from TTPF stores, runs Tesseract over each one and
keeps the recognised words in SQLite. Every row is tied to the store file stamp it
was read from, the decoder version and the OCR settings, and a search refuses rows
whose store has changed since.
"""
import argparse
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import time

SCHEMA = 1
# Colour formats worth reading: RGBA8, BC1, BC2, BC3 and BC7, UNORM and SRGB.
# BC4/BC5 (masks, normal maps) and BC6H (HDR) rarely carry legible text.
COLOR_FORMATS = frozenset({28, 29, 71, 72, 74, 75, 77, 78, 98, 99})
OCR_SETTINGS = "tesseract eng psm11 tsv conf>=50 white-composite alpha-fallback"
MIN_CONFIDENCE = 50.0
MAX_TEXT = 4000


def stamp(path):
    s = path.stat()
    return [s.st_size, s.st_mtime_ns]


def connect(path, readonly=False):
    if readonly:
        return sqlite3.connect(Path(path).resolve(strict=True).as_uri() + "?mode=ro", uri=True)
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS metadata (schema INTEGER, decoder TEXT, ocr TEXT);
        CREATE TABLE IF NOT EXISTS stores (id INTEGER PRIMARY KEY, path TEXT UNIQUE, stamp TEXT,
            textures INTEGER, scanned INTEGER DEFAULT 0, complete INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS textures (id INTEGER PRIMARY KEY, store INTEGER REFERENCES stores,
            catalog_index INTEGER, key TEXT, width INTEGER, height INTEGER, mip INTEGER, mode TEXT,
            text TEXT, words TEXT, confidence REAL, UNIQUE(store, catalog_index));
        CREATE INDEX IF NOT EXISTS texture_key ON textures(key);
    """)
    return db


def check_metadata(db, decoder, ocr=OCR_SETTINGS):
    row = db.execute("SELECT schema, decoder, ocr FROM metadata").fetchone()
    if row is None:
        db.execute("INSERT INTO metadata VALUES(?,?,?)", (SCHEMA, decoder, ocr))
    elif tuple(row) != (SCHEMA, decoder, ocr):
        raise ValueError("Index was built with another decoder or OCR setting. Use a new output file.")


def gpu_settings():
    from importlib.metadata import version
    return (f"rapidocr {version('rapidocr')} torch {version('torch')} cuda PP-OCR det+rec en lines"
            " score>=0.5 white-composite alpha-fallback")


_engine = None
GPU_CACHE_BYTES = 768 * 1024 * 1024


def recognize_gpu(image, left, top):
    """Detect and read text lines with RapidOCR (PP-OCR) on CUDA. Boxes are line boxes."""
    global _engine
    import numpy as np
    if _engine is None:
        import torch
        from rapidocr import EngineType, LangRec, RapidOCR
        # Keep each worker's CPU share small: the GPU does the heavy lifting.
        torch.set_num_threads(2)
        if not torch.cuda.is_available():
            raise RuntimeError("The rapidocr-gpu engine needs a CUDA build of torch and a visible GPU.")
        _engine = RapidOCR(params={
            "Det.engine_type": EngineType.TORCH, "Cls.engine_type": EngineType.TORCH,
            "Rec.engine_type": EngineType.TORCH, "Rec.lang_type": LangRec.EN, "Global.use_cls": False,
            "Global.log_level": "error", "EngineConfig.torch.use_cuda": True,
            "EngineConfig.torch.cuda_ep_cfg.device_id": 0})
    import torch
    result = _engine(np.asarray(image.convert("RGB")))
    # Texture sizes vary, so the caching allocator keeps a block for each shape. Release them
    # before several workers fill VRAM and Windows starts paging GPU memory to system RAM.
    if torch.cuda.memory_reserved() > GPU_CACHE_BYTES:
        torch.cuda.empty_cache()
    words = []
    for quad, text, score in zip(result.boxes if result.boxes is not None else (), result.txts or (), result.scores or ()):
        xs, ys = [p[0] for p in quad], [p[1] for p in quad]
        words.append({"text": text, "confidence": round(float(score) * 100, 1),
                      "box": [left + round(min(xs)), top + round(min(ys)), left + round(max(xs)), top + round(max(ys))]})
    return {"words": words, "truncated": False}


def pick_mip(width, height, mips, max_side):
    mip = 0
    while mip + 1 < mips and max(width, height) >> mip > max_side:
        mip += 1
    return mip


def ocr_image(image, engine="tesseract"):
    """Recognise words on white, or in the alpha mask when the colour is flat."""
    from PIL import Image, ImageOps, ImageStat
    if engine == "rapidocr-gpu":
        recognize = recognize_gpu
    else:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from texture_image import recognize
    rgba = image.convert("RGBA")
    alpha = rgba.getchannel("A")
    rgb = Image.new("RGB", rgba.size, "white")
    rgb.paste(rgba, mask=alpha)
    flat_colour = max(ImageStat.Stat(rgba.convert("RGB")).stddev) < 6
    varied_alpha = ImageStat.Stat(alpha).stddev[0] > 20
    if flat_colour and varied_alpha:
        # Lettering defined only by transparency (a common decal layout).
        return "alpha", recognize(ImageOps.invert(alpha).convert("RGB"), 0, 0)
    return "colour", recognize(rgb, 0, 0)


_stores = {}


def decoded_image(store, texture, mip):
    """RGBA image of one mip. `texture_rgba` hands over the decoded pixels directly; older
    wheels only have `texture_png`, which yields the same pixels through a PNG round trip."""
    from PIL import Image
    if hasattr(store, "texture_rgba"):
        size = (max(1, texture.width >> mip), max(1, texture.height >> mip))
        return Image.frombuffer("RGBA", size, store.texture_rgba(texture, mip=mip).data, "raw", "RGBA", 0, 1)
    return Image.open(io.BytesIO(store.texture_png(texture, mip=mip).data), formats=["PNG"])


def _work(task):
    path, index, max_side, engine = task
    from rage_texture import Error, Store
    if path not in _stores:
        store = Store(path, cache_bytes=0)
        # BCPack records only decode as a fitted reconstruction. That is good enough to
        # read lettering, and rows decoded that way are labelled "-fitted".
        fitted = Store(path, cache_bytes=0, allow_fitted=True)
        _stores[path] = store, fitted, {t.index: t for t in store.textures()}, {t.index: t for t in fitted.textures()}
    store, fitted, catalog, fitted_catalog = _stores[path]
    texture = catalog[index]
    mip = pick_mip(texture.width, texture.height, texture.mips, max_side)
    suffix = ""
    try:
        try:
            image = decoded_image(store, texture, mip)
        except Error as error:
            if "BCPack" not in str(error):
                raise
            image = decoded_image(fitted, fitted_catalog[index], mip)
            suffix = "-fitted"
        with image:
            mode, result = ocr_image(image, engine)
        mode += suffix
    except (Error, ValueError) as error:
        return index, mip, "error", "", json.dumps({"error": str(error)[:200]}), None
    words = [w for w in result["words"] if w["confidence"] >= MIN_CONFIDENCE and any(c.isalnum() for c in w["text"])]
    text = " ".join(w["text"] for w in words)[:MAX_TEXT]
    confidence = sum(w["confidence"] for w in words) / len(words) if words else None
    return index, mip, mode, text, json.dumps(words, separators=(",", ":")), confidence


def scan_store(file, todo, meta, workers, max_side, engine, det_side, det_floor):
    """Yield one result row per texture index in `todo`."""
    if engine == "batched-gpu":
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import world_text_gpu
        yield from world_text_gpu.scan(str(file), [meta[i] for i in todo], max_side, workers, det_side, det_floor)
        return
    with ProcessPoolExecutor(max_workers=workers) as pool:
        yield from pool.map(_work, ((str(file), i, max_side, engine) for i in todo), chunksize=8)


def ocr_settings(engine, det_side, det_floor):
    if engine == "batched-gpu":
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import world_text_gpu
        return world_text_gpu.settings(det_side, det_floor)
    return gpu_settings() if engine == "rapidocr-gpu" else OCR_SETTINGS


def build(root, stores, out, workers, max_side, min_side, limit=None, engine="tesseract", det_side=2048, det_floor=0):
    from rage_texture import Store
    import rage_texture
    root = root.resolve(strict=True)
    decoder = f"rage_texture {getattr(rage_texture, '__version__', 'unknown')}"
    with closing(connect(out)) as db:
        check_metadata(db, decoder, ocr_settings(engine, det_side, det_floor))
        db.commit()
        for store_path in stores:
            file = store_path.resolve(strict=True)
            if not file.is_relative_to(root):
                raise ValueError(f"{file} is outside the source root.")
            relative = file.relative_to(root).as_posix()
            current = json.dumps(stamp(file))
            row = db.execute("SELECT id, stamp, complete FROM stores WHERE path=?", (relative,)).fetchone()
            if row and row[1] != current:
                db.execute("DELETE FROM textures WHERE store=?", (row[0],))
                db.execute("DELETE FROM stores WHERE id=?", (row[0],))
                row = None
            if row and row[2]:
                print(json.dumps({"store": relative, "status": "complete"}), flush=True)
                continue
            with Store(file, cache_bytes=0) as store:
                candidates = [t for t in store.textures()
                              if t.dxgi in COLOR_FORMATS and min(t.width, t.height) >= min_side and t.depth <= 1]
                meta = {t.index: t for t in candidates}
            if row is None:
                store_id = db.execute("INSERT INTO stores(path, stamp, textures) VALUES(?,?,?)",
                                      (relative, current, len(candidates))).lastrowid
            else:
                store_id = row[0]
            done = {i for (i,) in db.execute("SELECT catalog_index FROM textures WHERE store=?", (store_id,))}
            todo = [i for i in meta if i not in done]
            if limit is not None:
                todo = todo[:limit]
            started, count = time.time(), 0
            step = 2000 if engine == "batched-gpu" else 200
            for index, mip, mode, text, words, confidence in scan_store(
                    file, todo, meta, workers, max_side, engine, det_side, det_floor):
                t = meta[index]
                db.execute("INSERT INTO textures(store, catalog_index, key, width, height, mip, mode, text, words, confidence)"
                           " VALUES(?,?,?,?,?,?,?,?,?,?)",
                           (store_id, index, None if t.asset_key is None else f"{t.asset_key:016x}", t.width, t.height, mip, mode, text, words, confidence))
                count += 1
                if count % step == 0:
                    db.execute("UPDATE stores SET scanned=? WHERE id=?", (len(done) + count, store_id))
                    db.commit()
                    print(json.dumps({"store": relative, "scanned": len(done) + count, "of": len(meta),
                                      "seconds": round(time.time() - started)}), flush=True)
            if stamp(file) != json.loads(current):
                raise ValueError(f"{relative} changed during the scan. Rerun to rescan it.")
            complete = int(len(done) + count == len(meta))
            db.execute("UPDATE stores SET scanned=?, complete=? WHERE id=?", (len(done) + count, complete, store_id))
            db.commit()
            print(json.dumps({"store": relative, "status": "complete" if complete else "partial", "scanned": len(done) + count,
                              "seconds": round(time.time() - started)}), flush=True)


def import_rows(root, rows_file, out):
    """Import OCR rows produced elsewhere: one JSON object per line with store (relative path),
    catalogIndex, textureHash, width, height, mip and text (words optional)."""
    root = root.resolve(strict=True)
    with closing(connect(out)) as db, open(rows_file, encoding="utf8") as rows:
        check_metadata(db, "imported")
        count = 0
        for row in map(json.loads, rows):
            file = (root / row["store"]).resolve(strict=True)
            if not file.is_relative_to(root):
                raise ValueError("Imported store is outside the source root.")
            relative = file.relative_to(root).as_posix()
            found = db.execute("SELECT id FROM stores WHERE path=?", (relative,)).fetchone()
            store_id = found[0] if found else db.execute(
                "INSERT INTO stores(path, stamp, textures, complete) VALUES(?,?,0,1)",
                (relative, json.dumps(stamp(file)))).lastrowid
            words = row.get("words", [])
            db.execute("INSERT OR REPLACE INTO textures(store, catalog_index, key, width, height, mip, mode, text, words, confidence)"
                       " VALUES(?,?,?,?,?,?,?,?,?,?)",
                       (store_id, row["catalogIndex"], row["textureHash"].lower().removeprefix("0x"), row["width"],
                        row["height"], row.get("mip", 0), row.get("mode", "imported"), row["text"][:MAX_TEXT],
                        json.dumps(words), row.get("confidence")))
            count += 1
        db.commit()
    return count


def search(root, index, args, confined_file):
    if index is None:
        raise ValueError("No worldTextIndex configured for this source. Build one with src/world_text.py.")
    terms = [t.lower() for t in args["terms"]]
    limit = args.get("limit", 25)
    after = args.get("after", 0)
    clause = " OR ".join("lower(t.text) LIKE ? ESCAPE '\\'" for _ in terms)
    values = ["%" + t.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%" for t in terms]
    with closing(connect(index, readonly=True)) as db:
        meta = db.execute("SELECT schema, decoder, ocr FROM metadata").fetchone()
        if meta is None or meta[0] != SCHEMA:
            raise ValueError("Unsupported world-text index schema.")
        rows = db.execute(
            "SELECT t.id, s.path, s.stamp, t.catalog_index, t.key, t.width, t.height, t.mip, t.mode, t.text, t.words,"
            " t.confidence FROM textures t JOIN stores s ON s.id=t.store WHERE t.id > ? AND (" + clause + ")"
            " ORDER BY t.id LIMIT ?", [after, *values, limit + 1]).fetchall()
        coverage = db.execute("SELECT count(*), sum(complete), sum(scanned), sum(textures) FROM stores").fetchone()
    checked = {}
    results = []
    for row in rows[:limit]:
        _, path, saved, catalog_index, key, width, height, mip, mode, text, words, confidence = row
        if path not in checked:
            checked[path] = stamp(confined_file(root, path)) == json.loads(saved)
        if not checked[path]:
            raise ValueError(f"{path} changed since it was indexed. Rebuild the world-text index.")
        lowered = text.lower()
        first = min((lowered.find(t) for t in terms if t in lowered), default=0)
        matched = [w for w in json.loads(words) if any(t in w["text"].lower() for t in terms)][:12]
        results.append({"path": path, "textureHash": key, "catalogIndex": catalog_index, "width": width,
                        "height": height, "ocrMip": mip, "ocrMode": mode,
                        "snippet": text[max(0, first - 120):first + 240], "matchedWords": matched,
                        "meanConfidence": round(confidence, 1) if confidence is not None else None})
    return {"source": args["source"], "decoder": meta[1], "ocr": meta[2],
            "coverage": {"stores": coverage[0], "storesComplete": coverage[1] or 0,
                         "texturesScanned": coverage[2] or 0, "texturesSelected": coverage[3] or 0},
            "results": results, "nextAfter": rows[limit - 1][0] if len(rows) > limit else None}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build", help="OCR colour textures from TTPF stores (resumable)")
    b.add_argument("--root", type=Path, required=True, help="Game source root (the configured source root)")
    b.add_argument("--out", type=Path, required=True, help="SQLite index to create or resume")
    b.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) - 2))
    b.add_argument("--max-side", type=int, default=2048, help="Decode the first mip at or below this size")
    b.add_argument("--min-side", type=int, default=64, help="Skip textures smaller than this")
    b.add_argument("--limit", type=int, help="Scan at most this many new textures per store (pilot runs)")
    b.add_argument("--engine", choices=("tesseract", "rapidocr-gpu", "batched-gpu"), default="tesseract",
                   help="rapidocr-gpu and batched-gpu need rapidocr and a CUDA build of torch. rapidocr-gpu runs"
                        " one model per worker (about 3 per GPU); batched-gpu runs one model and uses the"
                        " workers as reader threads")
    b.add_argument("--det-side", type=int, default=2048,
                   help="batched-gpu: detect text on the first mip at or below this size (at most 2048)."
                        " Smaller is faster and misses fine print: 512 lost about 12%% of text textures in testing")
    b.add_argument("--det-floor", type=int, default=0,
                   help="batched-gpu: enlarge smaller textures to this long side before detection (0 = never)")
    b.add_argument("stores", type=Path, nargs="+", help="TTPF store files under the root")
    i = sub.add_parser("import", help="Import OCR rows from JSON lines")
    i.add_argument("--root", type=Path, required=True)
    i.add_argument("--out", type=Path, required=True)
    i.add_argument("rows", type=Path)
    opts = parser.parse_args()
    if opts.command == "build":
        build(opts.root, opts.stores, opts.out, opts.workers, opts.max_side, opts.min_side, opts.limit, opts.engine,
              opts.det_side, opts.det_floor)
    else:
        print(json.dumps({"imported": import_rows(opts.root, opts.rows, opts.out)}))
