//! Gfx10 (RDNA2) surface layout and detiling for Xbox texture descriptors.
//!
//! This module is an independent implementation written from two kinds of
//! evidence:
//!
//! * AMD's MIT-licensed address library (addrlib), as vendored in
//!   GPUOpen-Drivers/pal at commit `c5e800072a32f68b6ccc4422936d96167c6e0728`
//!   under `src/core/imported/addrlib/`. The thin swizzle bit orders come from
//!   `gfx10SwizzlePattern.h` (`GFX10_SW_4K_S_PATINFO` and
//!   `GFX10_SW_64K_D_RBPLUS_PATINFO`, single-pipe rows). Block dimensions,
//!   the mip-tail entry test, mip-tail offsets and mip-tail coordinates follow
//!   `Lib::ComputeThinBlockDimension`, `Lib::GetMipTailDim` (`addrlib2.cpp`),
//!   `Gfx10Lib::GetMaxNumMipsInTail`, `Gfx10Lib::IsInMipTail` and
//!   `Gfx10Lib::ComputeSurfaceInfoMacroTiled` (`gfx10addrlib.cpp`/`.h`).
//! * Black-box differential tests against the crate's earlier behavior, for
//!   the allocation rules addrlib does not describe and that are kept for
//!   compatibility: the mip-major order of 2D arrays, the face-major order
//!   and 64 KiB padding of streamed cubemap snapshots, the descriptor modes
//!   accepted per surface family, and the 3D volume micro-tile bit orders.
//!   For 1- and 8-byte texels those volume orders equal addrlib's
//!   `GFX10_SW_4K_S3_PATINFO`. The 2-, 4- and 16-byte orders do not appear
//!   in the Gfx10, Gfx11 or Gfx12 pattern tables; they preserve existing
//!   output and the differential tests pin them.
//!
//! All arithmetic on sizes is checked. Shapes, formats, modes and data
//! extents outside the covered families fail with an explicit error.

use std::io;

const PAGE_BYTES: u64 = 4096;
const BIG_TILE_BYTES: u64 = 65_536;
/// Streaming cubemap snapshots of at least this many 4 KiB pages are padded
/// to a whole number of 64 KiB tiles.
const CUBE_PAD_MIN_PAGES: u64 = 36;
const CUBE_FACES: u32 = 6;
/// The largest `non_tail` value a cubemap descriptor may carry.
const CUBE_MAX_NON_TAIL: u32 = 3;
/// Descriptor mode values for each measured surface family.
const ARRAY_MODE: u32 = 1;
const VOLUME_MODE: u32 = 2;
const CUBE_BASE_MODE: u32 = 18;

/// The texture fields of a 16-byte ETPF descriptor that decide its surface.
///
/// * `width`, `height`: top-level size in texels.
/// * `depth`: array slice count for 2D arrays, 6 for cubemaps, or the Z
///   extent of a 3D volume.
/// * `mips`: the descriptor's total mip count (`packed_mips + non_tail`).
/// * `dimension`: 1 for 2D textures and 2D arrays, 2 for cubemaps, 3 for 3D
///   volumes.
/// * `mode`: the raw 9-bit descriptor mode. Bit 0 is a flag; bits 1 to 4
///   hold the Gfx10 tile mode.
/// * `non_tail`: the cubemap streaming snapshot count field.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct TextureShape {
    pub width: u32,
    pub height: u32,
    pub depth: u32,
    pub mips: u32,
    pub dxgi: u32,
    pub dimension: u32,
    pub mode: u32,
    pub non_tail: u32,
}

/// Storage element of a DXGI format.
///
/// Block-compressed formats store one 4x4 block per element (`block == 4`,
/// `element_bytes` 8 or 16). Every other format stores one texel per element
/// (`block == 1`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct FormatInfo {
    pub element_bytes: u32,
    pub block: u32,
}

/// The surface families with a known allocation rule.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum SurfaceKind {
    /// A single 2D texture: `dimension == 1` and `depth == 1`.
    Texture2D,
    /// A 2D array (`dimension == 1`, `depth > 1`) in 64 KiB display tiles,
    /// stored mip-major. Only descriptor mode 1 is accepted.
    Array2D,
    /// A six-face cubemap (`dimension == 2`) in 4 KiB standard tiles, stored
    /// face-major, possibly preceded by lower-resolution streaming snapshots.
    Cubemap,
    /// A single-mip 3D volume (`dimension == 3`, descriptor mode 2) in 4 KiB
    /// thick tiles.
    Volume3D,
}

/// Placement of one mip level.
///
/// `offset`, `region` and `slice_stride` are in bytes and relative to the
/// start of the final full-resolution surface (see
/// [`SurfaceLayout::data_offset`]). Array slice or cube face `s` of this mip
/// starts at `offset + s * slice_stride`; `region` is the number of bytes
/// read for one slice, or for the whole volume of a 3D texture.
///
/// `blocks_*` is the stored element grid, `padded_*` its tile-aligned
/// extent, and `pixels_*` the visible texel size. Mips in the packed tail
/// share one tile at `offset == 0` with `region` equal to the tile size;
/// `tail_offset` is their byte offset inside that tile and
/// `tile_x`/`tile_y` the element coordinate where they start.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct MipLayout {
    pub index: u32,
    pub offset: u64,
    pub region: u64,
    pub slice_stride: u64,
    pub blocks_w: u32,
    pub blocks_h: u32,
    pub blocks_d: u32,
    pub padded_w: u32,
    pub padded_h: u32,
    pub pixels_w: u32,
    pub pixels_h: u32,
    pub pixels_d: u32,
    pub tile_x: u32,
    pub tile_y: u32,
    pub in_tail: bool,
    pub tail_offset: Option<u32>,
}

/// The computed allocation of one texture.
///
/// * `total_bytes`: the span the descriptor's allocation must match. For a
///   streaming cubemap with known chunk pages it includes every snapshot.
/// * `data_offset`: where the final full-resolution surface starts.
/// * `tile`: tile size in bytes; `block_w/h/d`: tile extent in elements.
/// * `first_tail`: first mip in the packed tail (`mips.len()` when none).
/// * `levels`: length of a complete mip chain for this size.
/// * `slice_size`: one array slice's or cube face's chain in bytes;
///   `face_size`: the cube face stride; `padded_full_bytes`: the six faces
///   after any 64 KiB padding.
/// * `padded_d`, `z_tile_stride`: tile-aligned volume depth and the bytes
///   between successive Z rows of tiles.
/// * `snapshots`: number of cubemap snapshots (`non_tail + 1`).
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct SurfaceLayout {
    pub total_bytes: u64,
    pub kind: SurfaceKind,
    pub tile: u32,
    pub element_bytes: u32,
    pub block: u32,
    pub first_tail: u32,
    pub block_w: u32,
    pub block_h: u32,
    pub block_d: u32,
    pub levels: u32,
    pub depth: u32,
    pub slices: u32,
    pub data_offset: u64,
    pub face_size: u64,
    pub slice_size: u64,
    pub padded_full_bytes: u64,
    pub padded_d: u32,
    pub z_tile_stride: u64,
    pub snapshots: u32,
    pub mips: Vec<MipLayout>,
}

impl SurfaceLayout {
    /// The placement of mip `index`.
    pub fn mip(&self, index: u32) -> io::Result<&MipLayout> {
        self.mips.get(index as usize).ok_or_else(|| {
            invalid_input(format!(
                "mip {index} is outside the {}-level layout",
                self.mips.len()
            ))
        })
    }

    /// How many subresource vectors [`crate::dds::write_dds`] takes for the
    /// full chain: every slice's mips in slice-major order, or one vector per
    /// mip for a 3D volume.
    pub fn subresource_count(&self) -> io::Result<usize> {
        let mips = self.mips.len();
        if self.kind == SurfaceKind::Volume3D {
            return Ok(mips);
        }
        (self.slices as usize)
            .checked_mul(mips)
            .ok_or_else(|| invalid_data("subresource count overflows"))
    }

    /// Visible bytes of one 2D slice, cube face or volume Z slice at `mip`,
    /// packed without padding. Block-compressed rows keep whole 4x4 blocks,
    /// limited to the blocks that cover visible texels.
    pub fn slice_len(&self, mip: u32) -> io::Result<usize> {
        let level = self.mip(mip)?;
        let (cols, rows) = visible_grid(level, self.block)?;
        let bytes = u64::from(cols)
            .checked_mul(u64::from(rows))
            .and_then(|n| n.checked_mul(u64::from(self.element_bytes)))
            .ok_or_else(|| invalid_data("slice size overflows"))?;
        to_usize(bytes)
    }

    /// Bytes of one DDS subresource at `mip`: a single slice, or every Z
    /// slice of a 3D volume.
    pub fn subresource_len(&self, mip: u32) -> io::Result<usize> {
        let slice = self.slice_len(mip)?;
        if self.kind != SurfaceKind::Volume3D {
            return Ok(slice);
        }
        let depth = self.mip(mip)?.pixels_d as usize;
        slice
            .checked_mul(depth)
            .ok_or_else(|| invalid_data("volume subresource size overflows"))
    }

    /// Byte offset of the storage region for `(mip, slice)` inside the
    /// allocation. A 3D volume is read whole, so `slice` only has to be a
    /// valid Z index and the mip's base offset is returned.
    pub fn subresource_offset(&self, mip: u32, slice: u32) -> io::Result<u64> {
        let level = self.mip(mip)?;
        check_slice(self, level, slice)?;
        let within = match self.kind {
            SurfaceKind::Volume3D => level.offset,
            _ => u64::from(slice)
                .checked_mul(level.slice_stride)
                .and_then(|n| n.checked_add(level.offset))
                .ok_or_else(|| invalid_data("subresource offset overflows"))?,
        };
        self.data_offset
            .checked_add(within)
            .ok_or_else(|| invalid_data("subresource offset overflows"))
    }
}

/// Element size and block size for a DXGI format, or `None` when the format
/// is not one this crate can store. Typeless block-compressed IDs are
/// included.
pub fn format_info(dxgi: u32) -> Option<FormatInfo> {
    let (element_bytes, block) = match dxgi {
        2..=4 => (16, 1),
        6..=8 => (12, 1),
        10..=14 | 16..=18 => (8, 1),
        24..=26 | 28..=32 | 34..=38 | 41..=43 => (4, 1),
        49..=52 | 54 | 56..=59 => (2, 1),
        61..=65 => (1, 1),
        70..=72 | 79..=81 => (8, 4),
        73..=78 | 82..=84 | 94..=99 => (16, 4),
        87 | 88 | 91 | 93 => (4, 1),
        _ => return None,
    };
    Some(FormatInfo {
        element_bytes,
        block,
    })
}

/// The 4-bit Gfx10 tile mode stored in bits 1 to 4 of a descriptor mode.
pub fn gfx10_tile_mode(mode: u32) -> u32 {
    (mode >> 1) & 0xF
}

/// Tile size in bytes for a descriptor mode: 64 KiB for Gfx10 tile mode 0,
/// 4 KiB for every other tile mode.
pub fn gfx10_tile_bytes(mode: u32) -> u32 {
    if gfx10_tile_mode(mode) == 0 {
        BIG_TILE_BYTES as u32
    } else {
        PAGE_BYTES as u32
    }
}

/// Compute the allocation of `shape`.
///
/// A streaming cubemap (`non_tail > 0`) also has earlier lower-resolution
/// snapshots in its allocation; pass the descriptor's chunk page counts to
/// [`layout_with_chunk_pages`] to include them. Without the page counts the
/// result describes only the final full-resolution snapshot.
pub fn layout(shape: &TextureShape) -> io::Result<SurfaceLayout> {
    layout_with_chunk_pages(shape, None)
}

/// Compute the allocation of `shape`, checking a cubemap's streaming chunk
/// page counts.
///
/// `chunk_pages` holds the 4 KiB page count of each snapshot chunk, decoded
/// from the descriptor's 43-bit `(extra << 11) | meta` field, oldest first.
/// The last chunk must be the final full-resolution cubemap. Shapes that are
/// not cubemaps ignore the argument.
pub fn layout_with_chunk_pages(
    shape: &TextureShape,
    chunk_pages: Option<&[u32]>,
) -> io::Result<SurfaceLayout> {
    let plan = Plan::new(shape)?;
    match plan.kind {
        SurfaceKind::Texture2D => plan.texture_2d(),
        SurfaceKind::Array2D => plan.array_2d(),
        SurfaceKind::Cubemap => plan.cubemap(chunk_pages),
        SurfaceKind::Volume3D => plan.volume(),
    }
}

/// Read one mip/slice out of its tiled storage, keeping the whole stored
/// element grid.
///
/// `data` starts at [`SurfaceLayout::subresource_offset`] for `(mip, slice)`
/// and must hold at least the mip's `region`. The result has
/// `blocks_w * blocks_h` elements in row-major order; for a 3D volume it is
/// Z slice `slice`.
pub fn detile_storage(
    shape: &TextureShape,
    layout: &SurfaceLayout,
    data: &[u8],
    mip: u32,
    slice: u32,
) -> io::Result<Vec<u8>> {
    let job = Detile::prepare(shape, layout, data, mip, slice)?;
    job.run(job.level.blocks_w, job.level.blocks_h)
}

/// Read one mip/slice into the tightly packed bytes a DDS subresource uses.
///
/// Rows and columns are limited to the elements that cover visible texels;
/// block-compressed formats keep whole 4x4 blocks. `data` follows the same
/// rules as in [`detile_storage`]. For a volume, `slice` is the Z index and
/// the result is that Z slice.
pub fn detile(
    shape: &TextureShape,
    layout: &SurfaceLayout,
    data: &[u8],
    mip: u32,
    slice: u32,
) -> io::Result<Vec<u8>> {
    let job = Detile::prepare(shape, layout, data, mip, slice)?;
    let (cols, rows) = visible_grid(job.level, layout.block)?;
    job.run(cols, rows)
}

// ---------------------------------------------------------------------------
// Swizzle patterns
// ---------------------------------------------------------------------------

/// The coordinate axis that feeds one address bit.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Axis {
    X,
    Y,
    Z,
}

/// One element-address bit inside a tile: bit `index` of the `axis`
/// coordinate. Bits below the element size are always zero in these
/// patterns and are left out, so position `n` in a pattern is bit `n` of
/// the element index inside the tile.
#[derive(Clone, Copy, Debug)]
struct Bit {
    axis: Axis,
    index: u8,
}

const fn x(index: u8) -> Bit {
    Bit {
        axis: Axis::X,
        index,
    }
}
const fn y(index: u8) -> Bit {
    Bit {
        axis: Axis::Y,
        index,
    }
}
const fn z(index: u8) -> Bit {
    Bit {
        axis: Axis::Z,
        index,
    }
}

/// `SW_4KB_S` (4 KiB standard, thin), indexed by log2 element bytes.
/// Source: `GFX10_SW_4K_S_PATINFO` rows 0..5 in addrlib.
#[rustfmt::skip]
const SW_4KB_S: [&[Bit]; 5] = [
    &[x(0), x(1), x(2), x(3), y(0), y(1), y(2), y(3), y(4), x(4), y(5), x(5)],
    &[x(0), x(1), x(2), y(0), y(1), y(2), x(3), y(3), x(4), y(4), x(5)],
    &[x(0), x(1), y(0), y(1), y(2), x(2), y(3), x(3), y(4), x(4)],
    &[x(0), y(0), y(1), x(1), x(2), y(2), x(3), y(3), x(4)],
    &[y(0), y(1), x(0), x(1), y(2), x(2), y(3), x(3)],
];

/// `SW_64KB_D` (64 KiB display, thin) as used by RB+ parts, indexed by log2
/// element bytes. Source: `GFX10_SW_64K_D_RBPLUS_PATINFO` rows 0..5.
#[rustfmt::skip]
const SW_64KB_D: [&[Bit]; 5] = [
    &[x(0), x(1), x(2), y(1), y(0), y(2), x(3), y(3), y(4), x(4), y(5), x(5), y(6), x(6), y(7), x(7)],
    &[x(0), x(1), x(2), y(0), y(1), y(2), x(3), y(3), x(4), y(4), x(5), y(5), x(6), y(6), x(7)],
    &[x(0), x(1), y(0), y(1), x(2), y(2), y(3), x(3), y(4), x(4), y(5), x(5), y(6), x(6)],
    &[x(0), y(0), x(1), x(2), y(1), y(2), x(3), y(3), x(4), y(4), x(5), y(5), x(6)],
    &[x(0), y(0), x(1), y(1), y(2), x(2), y(3), x(3), y(4), x(4), y(5), x(5)],
];

/// 4 KiB thick tiles for single-mip 3D volumes, indexed by log2 element
/// bytes. Rows 0 and 3 equal addrlib's `GFX10_SW_4K_S3_PATINFO`; the other
/// rows are the measured console orders confirmed by the differential tests.
#[rustfmt::skip]
const VOLUME_4KB: [&[Bit]; 5] = [
    &[x(0), x(1), z(0), y(0), z(1), y(1), x(2), z(2), y(2), x(3), z(3), y(3)],
    &[x(0), x(1), z(0), y(0), z(1), x(2), y(1), z(2), x(3), y(2), z(3)],
    &[x(0), x(1), z(0), y(0), z(1), y(1), x(2), z(2), y(2), z(3)],
    &[x(0), z(0), y(0), x(1), z(1), y(1), x(2), z(2), y(2)],
    &[x(0), y(0), z(0), x(1), y(1), z(1), x(2), z(2)],
];

/// Texel extent of a 256-byte micro block for thin tiles, by log2 element
/// bytes. Source: `Lib::Block256_2d` in `addrlib2.cpp`.
const MICRO_BLOCK_2D: [(u32, u32); 5] = [(16, 16), (16, 8), (8, 8), (8, 4), (4, 4)];

/// A tile's swizzle together with the extent it covers.
#[derive(Clone, Copy)]
struct Tiling {
    bytes: u64,
    pattern: &'static [Bit],
    width: u32,
    height: u32,
    depth: u32,
}

impl Tiling {
    fn new(bytes: u64, pattern: &'static [Bit]) -> Self {
        let span = |axis| 1u32 << pattern.iter().filter(|b| b.axis == axis).count();
        Tiling {
            bytes,
            pattern,
            width: span(Axis::X),
            height: span(Axis::Y),
            depth: span(Axis::Z),
        }
    }

    /// Element index contributed by each coordinate value along `axis`, for
    /// coordinates inside one tile. The full in-tile index is the bitwise OR
    /// of the three axes' contributions.
    fn axis_table(&self, axis: Axis) -> Vec<u32> {
        let extent = match axis {
            Axis::X => self.width,
            Axis::Y => self.height,
            Axis::Z => self.depth,
        };
        (0..extent)
            .map(|value| {
                self.pattern
                    .iter()
                    .enumerate()
                    .filter(|(_, bit)| bit.axis == axis && (value >> bit.index) & 1 == 1)
                    .fold(0, |acc, (position, _)| acc | (1 << position))
            })
            .collect()
    }
}

// ---------------------------------------------------------------------------
// Layout planning
// ---------------------------------------------------------------------------

/// Validated shape facts shared by every surface family.
struct Plan {
    shape: TextureShape,
    kind: SurfaceKind,
    format: FormatInfo,
    elem_log2: usize,
    levels: u32,
}

/// One mip chain of a single slice, before slice placement.
struct Chain {
    first_tail: u32,
    mips: Vec<MipLayout>,
    /// Bytes of every non-tail mip, by mip index.
    sizes: Vec<u64>,
    /// Bytes of one slice's chain: the tail tile (when present) plus every
    /// non-tail mip.
    bytes: u64,
}

impl Plan {
    /// Validate `shape`. Checks run in a fixed order so that a descriptor
    /// with several faults always reports the same one: the texel size, then
    /// the surface family's structural fields, then the format, then the
    /// mip count.
    fn new(shape: &TextureShape) -> io::Result<Self> {
        if shape.width == 0 || shape.height == 0 {
            return Err(invalid_input(format!(
                "texture size {}x{} has a zero dimension",
                shape.width, shape.height
            )));
        }
        let kind = surface_kind(shape)?;
        let format = format_info(shape.dxgi).ok_or_else(|| {
            unsupported(format!("unsupported or unknown DXGI format {}", shape.dxgi))
        })?;
        if !format.element_bytes.is_power_of_two() {
            return Err(unsupported(format!(
                "no layout rule for {}-byte elements",
                format.element_bytes
            )));
        }
        if kind == SurfaceKind::Volume3D && format.block != 1 {
            return Err(unsupported(format!(
                "no layout rule for block-compressed 3D volumes (DXGI {})",
                shape.dxgi
            )));
        }
        let mut largest = shape.width.max(shape.height);
        if kind == SurfaceKind::Volume3D {
            largest = largest.max(shape.depth);
        }
        let levels = u32::BITS - largest.leading_zeros();
        if shape.mips == 0 || shape.mips > levels {
            return Err(invalid_input(format!(
                "mip count {} is outside 1..={levels} for {}x{}",
                shape.mips, shape.width, shape.height
            )));
        }
        Ok(Plan {
            shape: *shape,
            kind,
            format,
            elem_log2: format.element_bytes.trailing_zeros() as usize,
            levels,
        })
    }

    fn thin_tiling(&self) -> Tiling {
        if self.kind == SurfaceKind::Array2D || gfx10_tile_bytes(self.shape.mode) == 65_536 {
            Tiling::new(BIG_TILE_BYTES, SW_64KB_D[self.elem_log2])
        } else {
            Tiling::new(PAGE_BYTES, SW_4KB_S[self.elem_log2])
        }
    }

    /// Lay out one slice's mip chain with addrlib's Gfx10 tail rules. Offsets
    /// are filled in by the caller because arrays and faces order mips
    /// differently.
    fn chain(&self, tiling: &Tiling) -> io::Result<Chain> {
        let mips = self.shape.mips;
        let block = self.format.block;
        let base_w = self.shape.width.div_ceil(block);
        let base_h = self.shape.height.div_ceil(block);
        let (tail_w, tail_h) = (tiling.width / 2, tiling.height);
        let tile_log2 = tiling.bytes.trailing_zeros();
        let max_in_tail = if tile_log2 <= 11 {
            1 + (1 << (tile_log2 - 9))
        } else {
            tile_log2 - 4
        };
        let elem = u64::from(self.format.element_bytes);

        let mut first_tail = mips;
        let mut sizes = Vec::with_capacity(mips as usize);
        let mut out = Vec::with_capacity(mips as usize);
        for index in 0..mips {
            let blocks_w = shift_ceil(base_w, index);
            let blocks_h = shift_ceil(base_h, index);
            if first_tail == mips
                && mips > 1
                && blocks_w <= tail_w
                && blocks_h <= tail_h
                && mips - index <= max_in_tail
            {
                first_tail = index;
            }
            let mut level = MipLayout {
                index,
                offset: 0,
                region: tiling.bytes,
                slice_stride: 0,
                blocks_w,
                blocks_h,
                blocks_d: 1,
                padded_w: tiling.width,
                padded_h: tiling.height,
                pixels_w: (self.shape.width >> index).max(1),
                pixels_h: (self.shape.height >> index).max(1),
                pixels_d: 1,
                tile_x: 0,
                tile_y: 0,
                in_tail: false,
                tail_offset: None,
            };
            if index >= first_tail {
                let slot = max_in_tail - 1 - (index - first_tail);
                let tail_offset = if slot > 6 { 16 << slot } else { slot << 8 };
                let (micro_w, micro_h) = MICRO_BLOCK_2D[self.elem_log2];
                let (cx, cy) = tail_coordinates(tail_offset);
                level.tile_x = cx * micro_w;
                level.tile_y = cy * micro_h;
                level.in_tail = true;
                level.tail_offset = Some(tail_offset);
                sizes.push(0);
            } else {
                level.padded_w = align_up(blocks_w, tiling.width)?;
                level.padded_h = align_up(blocks_h, tiling.height)?;
                level.region = u64::from(level.padded_w)
                    .checked_mul(u64::from(level.padded_h))
                    .and_then(|n| n.checked_mul(elem))
                    .ok_or_else(|| invalid_input("mip size overflows"))?;
                sizes.push(level.region);
            }
            out.push(level);
        }
        let tail = if first_tail < mips { tiling.bytes } else { 0 };
        let bytes = sizes
            .iter()
            .try_fold(tail, |acc, size| acc.checked_add(*size))
            .ok_or_else(|| invalid_input("mip chain size overflows"))?;
        Ok(Chain {
            first_tail,
            mips: out,
            sizes,
            bytes,
        })
    }

    fn base(&self, tiling: &Tiling, chain: &Chain) -> SurfaceLayout {
        SurfaceLayout {
            total_bytes: 0,
            kind: self.kind,
            tile: tiling.bytes as u32,
            element_bytes: self.format.element_bytes,
            block: self.format.block,
            first_tail: chain.first_tail,
            block_w: tiling.width,
            block_h: tiling.height,
            block_d: tiling.depth,
            levels: self.levels,
            depth: 1,
            slices: 1,
            data_offset: 0,
            face_size: 0,
            slice_size: 0,
            padded_full_bytes: 0,
            padded_d: 1,
            z_tile_stride: 0,
            snapshots: 1,
            mips: Vec::new(),
        }
    }

    /// Place a chain whose slices are stored one whole chain after another:
    /// the tail tile first, then the non-tail mips from smallest to largest.
    fn place_slice_major(chain: &mut Chain, stride: u64) -> io::Result<()> {
        let mut cursor = chain.bytes - chain.sizes.iter().sum::<u64>();
        for index in (0..chain.first_tail as usize).rev() {
            chain.mips[index].offset = cursor;
            cursor = cursor
                .checked_add(chain.sizes[index])
                .ok_or_else(|| invalid_input("mip offset overflows"))?;
        }
        for level in &mut chain.mips {
            level.slice_stride = stride;
        }
        Ok(())
    }

    fn texture_2d(&self) -> io::Result<SurfaceLayout> {
        let tiling = self.thin_tiling();
        let mut chain = self.chain(&tiling)?;
        Self::place_slice_major(&mut chain, 0)?;
        let mut out = self.base(&tiling, &chain);
        out.total_bytes = chain.bytes;
        out.mips = chain.mips;
        Ok(out)
    }

    /// 2D arrays store every slice's copy of a mip together: the slices'
    /// tail tiles first, then each non-tail mip from smallest to largest.
    fn array_2d(&self) -> io::Result<SurfaceLayout> {
        let tiling = self.thin_tiling();
        let mut chain = self.chain(&tiling)?;
        let slices = u64::from(self.shape.depth);
        let overflow = || invalid_input("array size overflows");
        let mut cursor = if chain.first_tail < self.shape.mips {
            tiling.bytes.checked_mul(slices).ok_or_else(overflow)?
        } else {
            0
        };
        for index in (0..chain.first_tail as usize).rev() {
            chain.mips[index].offset = cursor;
            let span = chain.sizes[index]
                .checked_mul(slices)
                .ok_or_else(overflow)?;
            cursor = cursor.checked_add(span).ok_or_else(overflow)?;
        }
        for level in &mut chain.mips {
            level.slice_stride = level.region;
        }
        let mut out = self.base(&tiling, &chain);
        out.total_bytes = chain.bytes.checked_mul(slices).ok_or_else(overflow)?;
        out.depth = self.shape.depth;
        out.slices = self.shape.depth;
        out.slice_size = chain.bytes;
        out.mips = chain.mips;
        Ok(out)
    }

    /// Cubemaps store six whole face chains. A streaming cubemap's final
    /// snapshot is padded to 64 KiB once it reaches 36 pages, and earlier
    /// snapshots precede it in the allocation.
    fn cubemap(&self, chunk_pages: Option<&[u32]>) -> io::Result<SurfaceLayout> {
        let tiling = self.thin_tiling();
        let mut chain = self.chain(&tiling)?;
        let face = chain.bytes;
        Self::place_slice_major(&mut chain, face)?;
        let overflow = || invalid_input("cubemap size overflows");
        let faces = face
            .checked_mul(u64::from(CUBE_FACES))
            .ok_or_else(overflow)?;
        let streaming = self.shape.non_tail > 0;
        let full = if streaming && faces / PAGE_BYTES >= CUBE_PAD_MIN_PAGES {
            faces
                .checked_next_multiple_of(BIG_TILE_BYTES)
                .ok_or_else(overflow)?
        } else {
            faces
        };
        let earlier = earlier_chunks(self.shape.non_tail, full, chunk_pages)?;
        let mut out = self.base(&tiling, &chain);
        out.total_bytes = earlier.checked_add(full).ok_or_else(overflow)?;
        out.depth = CUBE_FACES;
        out.slices = CUBE_FACES;
        out.data_offset = earlier;
        out.face_size = face;
        out.slice_size = face;
        out.padded_full_bytes = full;
        out.snapshots = self.shape.non_tail + 1;
        out.mips = chain.mips;
        Ok(out)
    }

    /// Single-mip volumes: thick 4 KiB tiles in X, then Y, then Z order.
    fn volume(&self) -> io::Result<SurfaceLayout> {
        let tiling = Tiling::new(PAGE_BYTES, VOLUME_4KB[self.elem_log2]);
        let shape = &self.shape;
        let padded_w = align_up(shape.width, tiling.width)?;
        let padded_h = align_up(shape.height, tiling.height)?;
        let padded_d = align_up(shape.depth, tiling.depth)?;
        let overflow = || invalid_input("volume size overflows");
        let row_tiles = u64::from(padded_w / tiling.width)
            .checked_mul(u64::from(padded_h / tiling.height))
            .ok_or_else(overflow)?;
        let z_tile_stride = row_tiles.checked_mul(tiling.bytes).ok_or_else(overflow)?;
        let total = z_tile_stride
            .checked_mul(u64::from(padded_d / tiling.depth))
            .ok_or_else(overflow)?;
        let level = MipLayout {
            index: 0,
            offset: 0,
            region: total,
            slice_stride: 0,
            blocks_w: shape.width,
            blocks_h: shape.height,
            blocks_d: shape.depth,
            padded_w,
            padded_h,
            pixels_w: shape.width,
            pixels_h: shape.height,
            pixels_d: shape.depth,
            tile_x: 0,
            tile_y: 0,
            in_tail: false,
            tail_offset: None,
        };
        Ok(SurfaceLayout {
            total_bytes: total,
            kind: SurfaceKind::Volume3D,
            tile: tiling.bytes as u32,
            element_bytes: self.format.element_bytes,
            block: self.format.block,
            first_tail: 1,
            block_w: tiling.width,
            block_h: tiling.height,
            block_d: tiling.depth,
            levels: self.levels,
            depth: shape.depth,
            slices: shape.depth,
            data_offset: 0,
            face_size: 0,
            slice_size: 0,
            padded_full_bytes: 0,
            padded_d,
            z_tile_stride,
            snapshots: 1,
            mips: vec![level],
        })
    }
}

/// The surface family of a descriptor, after checking the fields that family
/// constrains (slice count, cubemap snapshot fields, descriptor mode and the
/// volume mip count).
fn surface_kind(shape: &TextureShape) -> io::Result<SurfaceKind> {
    match shape.dimension {
        1 => {
            if shape.depth == 0 {
                return Err(invalid_input("a 2D texture needs at least one slice"));
            }
            if shape.depth == 1 {
                return Ok(SurfaceKind::Texture2D);
            }
            if shape.mode != ARRAY_MODE {
                return Err(unsupported(format!(
                    "2D arrays are only known in descriptor mode {ARRAY_MODE}, got {}",
                    shape.mode
                )));
            }
            Ok(SurfaceKind::Array2D)
        }
        2 => {
            if shape.depth != CUBE_FACES {
                return Err(unsupported(format!(
                    "a cubemap has {CUBE_FACES} faces, got depth {}",
                    shape.depth
                )));
            }
            if shape.non_tail > CUBE_MAX_NON_TAIL {
                return Err(unsupported(format!(
                    "cubemap non_tail {} is above {CUBE_MAX_NON_TAIL}",
                    shape.non_tail
                )));
            }
            let expected = CUBE_BASE_MODE + 2 * shape.non_tail;
            if shape.mode != expected {
                return Err(unsupported(format!(
                    "cubemap mode {} does not match non_tail {} (expected {expected})",
                    shape.mode, shape.non_tail
                )));
            }
            Ok(SurfaceKind::Cubemap)
        }
        3 => {
            if shape.mips != 1 {
                return Err(unsupported(format!(
                    "only single-mip 3D volumes have a layout rule, got {} mips",
                    shape.mips
                )));
            }
            if shape.mode != VOLUME_MODE {
                return Err(unsupported(format!(
                    "3D volumes are only known in descriptor mode {VOLUME_MODE}, got {}",
                    shape.mode
                )));
            }
            if shape.depth == 0 {
                return Err(invalid_input("a 3D volume needs a nonzero depth"));
            }
            Ok(SurfaceKind::Volume3D)
        }
        other => Err(unsupported(format!(
            "descriptor dimension {other} has no layout rule"
        ))),
    }
}

/// Bytes of the streaming snapshots stored before the final cubemap, after
/// checking the chunk page list against the computed final chunk.
fn earlier_chunks(non_tail: u32, full: u64, chunk_pages: Option<&[u32]>) -> io::Result<u64> {
    let Some(pages) = chunk_pages else {
        return Ok(0);
    };
    if non_tail == 0 {
        if pages.is_empty() || (pages.len() == 1 && u64::from(pages[0]) * PAGE_BYTES == full) {
            return Ok(0);
        }
        return Err(invalid_input(format!(
            "chunk pages {pages:?} do not describe a single {full}-byte cubemap chunk"
        )));
    }
    let expected = non_tail as usize + 1;
    if pages.len() != expected {
        return Err(invalid_input(format!(
            "streaming cubemap has {expected} chunks, chunk pages list {}",
            pages.len()
        )));
    }
    let (last, earlier) = pages.split_last().expect("chunk list is not empty");
    let last_bytes = u64::from(*last) * PAGE_BYTES;
    if last_bytes != full {
        return Err(invalid_input(format!(
            "final cubemap chunk is {last_bytes} bytes, layout needs {full}"
        )));
    }
    Ok(earlier.iter().map(|p| u64::from(*p) * PAGE_BYTES).sum())
}

/// Element coordinate (in 256-byte micro blocks) of a mip-tail offset inside
/// its tile. Odd bits of the offset above bit 8 select X, even bits select
/// Y, as in `Gfx10Lib::ComputeSurfaceInfoMacroTiled`. Both tile sizes used
/// here have an even log2 size, so addrlib's odd-size swap never applies.
fn tail_coordinates(offset: u32) -> (u32, u32) {
    let mut cx = 0;
    let mut cy = 0;
    for step in 0..6 {
        cy |= ((offset >> (8 + 2 * step)) & 1) << step;
        cx |= ((offset >> (9 + 2 * step)) & 1) << step;
    }
    (cx, cy)
}

// ---------------------------------------------------------------------------
// Detiling
// ---------------------------------------------------------------------------

/// A validated detile request.
struct Detile<'a> {
    layout: &'a SurfaceLayout,
    level: &'a MipLayout,
    data: &'a [u8],
    tiling: Tiling,
    z: u32,
}

impl<'a> Detile<'a> {
    fn prepare(
        shape: &TextureShape,
        layout: &'a SurfaceLayout,
        data: &'a [u8],
        mip: u32,
        slice: u32,
    ) -> io::Result<Self> {
        let format = format_info(shape.dxgi).ok_or_else(|| {
            unsupported(format!("unsupported or unknown DXGI format {}", shape.dxgi))
        })?;
        let kind = match (shape.dimension, shape.depth) {
            (1, 1) => SurfaceKind::Texture2D,
            (1, _) => SurfaceKind::Array2D,
            (2, _) => SurfaceKind::Cubemap,
            (3, _) => SurfaceKind::Volume3D,
            (other, _) => {
                return Err(unsupported(format!(
                    "descriptor dimension {other} has no layout rule"
                )));
            }
        };
        if kind != layout.kind {
            return Err(invalid_data(format!(
                "shape is a {kind:?} but the layout is a {:?}",
                layout.kind
            )));
        }
        if format.element_bytes != layout.element_bytes || format.block != layout.block {
            return Err(invalid_data(format!(
                "DXGI {} uses {}-byte elements of {}x{} texels, the layout uses {}-byte elements of {}x{}",
                shape.dxgi,
                format.element_bytes,
                format.block,
                format.block,
                layout.element_bytes,
                layout.block,
                layout.block
            )));
        }
        if shape.mips as usize != layout.mips.len() {
            return Err(invalid_data(format!(
                "shape has {} mips, the layout has {}",
                shape.mips,
                layout.mips.len()
            )));
        }
        let level = layout.mip(mip)?;
        check_slice(layout, level, slice)?;
        if (data.len() as u64) < level.region {
            return Err(invalid_data(format!(
                "mip {mip} needs {} bytes of storage, got {}",
                level.region,
                data.len()
            )));
        }
        let elem_log2 = layout.element_bytes.trailing_zeros() as usize;
        let tiling = match layout.kind {
            SurfaceKind::Volume3D => Tiling::new(PAGE_BYTES, VOLUME_4KB[elem_log2]),
            _ if layout.tile as u64 == BIG_TILE_BYTES => {
                Tiling::new(BIG_TILE_BYTES, SW_64KB_D[elem_log2])
            }
            _ => Tiling::new(PAGE_BYTES, SW_4KB_S[elem_log2]),
        };
        let z = if layout.kind == SurfaceKind::Volume3D {
            slice
        } else {
            0
        };
        Ok(Detile {
            layout,
            level,
            data,
            tiling,
            z,
        })
    }

    /// Copy the top-left `cols` x `rows` elements of the mip into row-major
    /// order.
    fn run(&self, cols: u32, rows: u32) -> io::Result<Vec<u8>> {
        let elem = self.layout.element_bytes as usize;
        let tiling = &self.tiling;
        let xs = tiling.axis_table(Axis::X);
        let ys = tiling.axis_table(Axis::Y);
        let zs = tiling.axis_table(Axis::Z);
        let level = self.level;
        let overflow = || invalid_data("element address overflows");
        let tiles_per_row = u64::from(level.padded_w / tiling.width);
        let tiles_per_layer = tiles_per_row
            .checked_mul(u64::from(level.padded_h / tiling.height))
            .ok_or_else(overflow)?;
        let z_tile = u64::from(self.z / tiling.depth);
        let z_bits = zs[(self.z % tiling.depth) as usize];
        let layer = z_tile.checked_mul(tiles_per_layer).ok_or_else(overflow)?;

        let out_len = (cols as usize)
            .checked_mul(rows as usize)
            .and_then(|n| n.checked_mul(elem))
            .ok_or_else(|| invalid_data("detiled size overflows"))?;
        let mut out = Vec::with_capacity(out_len);
        for row in 0..rows {
            let gy = level.tile_y.checked_add(row).ok_or_else(overflow)?;
            let tile_row = u64::from(gy / tiling.height)
                .checked_mul(tiles_per_row)
                .and_then(|n| n.checked_add(layer))
                .ok_or_else(overflow)?;
            let row_bits = ys[(gy % tiling.height) as usize] | z_bits;
            for col in 0..cols {
                let gx = level.tile_x.checked_add(col).ok_or_else(overflow)?;
                let index = u64::from(row_bits | xs[(gx % tiling.width) as usize]);
                let start = tile_row
                    .checked_add(u64::from(gx / tiling.width))
                    .and_then(|tile| tile.checked_mul(tiling.bytes))
                    .and_then(|base| base.checked_add(index * elem as u64))
                    .and_then(|start| usize::try_from(start).ok())
                    .ok_or_else(overflow)?;
                let bytes = start
                    .checked_add(elem)
                    .and_then(|end| self.data.get(start..end))
                    .ok_or_else(|| invalid_data("element lies outside the mip region"))?;
                out.extend_from_slice(bytes);
            }
        }
        Ok(out)
    }
}

// ---------------------------------------------------------------------------
// Small helpers
// ---------------------------------------------------------------------------

/// Columns and rows of elements that hold visible texels at this mip.
fn visible_grid(level: &MipLayout, block: u32) -> io::Result<(u32, u32)> {
    if block == 0 {
        return Err(invalid_data("layout has a zero block size"));
    }
    Ok((
        level.pixels_w.div_ceil(block),
        level.pixels_h.div_ceil(block),
    ))
}

fn check_slice(layout: &SurfaceLayout, level: &MipLayout, slice: u32) -> io::Result<()> {
    let limit = match layout.kind {
        SurfaceKind::Volume3D => level.pixels_d,
        _ => layout.slices,
    };
    if slice >= limit {
        return Err(invalid_input(format!(
            "slice {slice} is outside the {limit} slices of mip {}",
            level.index
        )));
    }
    Ok(())
}

/// `ceil(value / 2^shift)`, matching addrlib's `ShiftCeil`.
fn shift_ceil(value: u32, shift: u32) -> u32 {
    let unit = 1u64 << shift;
    u64::from(value).div_ceil(unit) as u32
}

fn align_up(value: u32, alignment: u32) -> io::Result<u32> {
    value
        .checked_next_multiple_of(alignment)
        .ok_or_else(|| invalid_input(format!("{value} overflows when aligned to {alignment}")))
}

fn to_usize(value: u64) -> io::Result<usize> {
    usize::try_from(value).map_err(|_| invalid_data("size exceeds the address space"))
}

fn invalid_input(message: impl Into<String>) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidInput, message.into())
}

fn invalid_data(message: impl Into<String>) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message.into())
}

fn unsupported(message: impl Into<String>) -> io::Error {
    io::Error::new(io::ErrorKind::Unsupported, message.into())
}
