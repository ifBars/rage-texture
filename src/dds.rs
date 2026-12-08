//! DX10 DDS container writer for detiled texture data.
//!
//! An independent implementation written from Microsoft's DDS reference
//! pages on learn.microsoft.com ("DDS_HEADER structure", "DDS_HEADER_DXT10
//! structure" and "DDS_PIXELFORMAT structure", under
//! `windows/win32/direct3ddds/`). Every file carries the `DX10` extension
//! header so the original DXGI format is stored without translation.
//! Behavior parity with the crate's earlier writer is checked by black-box
//! differential tests.
//!
//! Layout of the output: the 4-byte magic `"DDS "`, the 124-byte
//! `DDS_HEADER` (whose 32-byte `DDS_PIXELFORMAT` names the `DX10` FourCC),
//! the 20-byte `DDS_HEADER_DXT10`, then the subresources in the order given.

use crate::layout::{self, SurfaceKind, TextureShape};
use std::io;

const MAGIC: &[u8; 4] = b"DDS ";
const HEADER_SIZE: u32 = 124;
const PIXEL_FORMAT_SIZE: u32 = 32;
const PREFIX_BYTES: usize = 4 + 124 + 20;

// DDS_HEADER.dwFlags
const DDSD_CAPS: u32 = 0x1;
const DDSD_HEIGHT: u32 = 0x2;
const DDSD_WIDTH: u32 = 0x4;
const DDSD_PITCH: u32 = 0x8;
const DDSD_PIXELFORMAT: u32 = 0x1000;
const DDSD_MIPMAPCOUNT: u32 = 0x2_0000;
const DDSD_LINEARSIZE: u32 = 0x8_0000;
const DDSD_DEPTH: u32 = 0x80_0000;

// DDS_PIXELFORMAT.dwFlags
const DDPF_FOURCC: u32 = 0x4;

// DDS_HEADER.dwCaps and dwCaps2
const DDSCAPS_COMPLEX: u32 = 0x8;
const DDSCAPS_TEXTURE: u32 = 0x1000;
const DDSCAPS_MIPMAP: u32 = 0x40_0000;
const DDSCAPS2_CUBEMAP: u32 = 0x200;
/// The six `DDSCAPS2_CUBEMAP_POSITIVEX` .. `NEGATIVEZ` face bits.
const DDSCAPS2_CUBEMAP_ALL_FACES: u32 = 0xFC00;
const DDSCAPS2_VOLUME: u32 = 0x20_0000;

// DDS_HEADER_DXT10
const D3D10_RESOURCE_DIMENSION_TEXTURE2D: u32 = 3;
const D3D10_RESOURCE_DIMENSION_TEXTURE3D: u32 = 4;
const DDS_RESOURCE_MISC_TEXTURECUBE: u32 = 0x4;

/// Write a DX10 DDS file from detiled subresources.
///
/// `subresources` is in slice-major order: all mips of the first array slice
/// or cube face (largest first), then all mips of the next one. A plain 2D
/// texture has one slice. A 3D volume has one vector per mip holding every Z
/// slice of that mip, because DX10 subresources do not index Z.
///
/// A leading part of the chain may be written: `N` vectors per slice give an
/// `N`-mip file. Each vector must be exactly the visible size that
/// [`layout::SurfaceLayout::subresource_len`] reports for its mip.
pub fn write_dds(shape: &TextureShape, subresources: &[Vec<u8>]) -> io::Result<Vec<u8>> {
    let surface = layout::layout(shape)?;
    if subresources.is_empty() {
        return Err(invalid_input("no subresources were given"));
    }
    let volume = surface.kind == SurfaceKind::Volume3D;
    let slices = if volume { 1 } else { surface.slices as usize };
    if slices == 0 || !subresources.len().is_multiple_of(slices) {
        return Err(invalid_input(format!(
            "{} subresources do not divide into {slices} slices",
            subresources.len()
        )));
    }
    let mips = subresources.len() / slices;
    if mips > surface.mips.len() {
        return Err(invalid_input(format!(
            "{} subresources mean {mips} mips per slice, the texture has {}",
            subresources.len(),
            surface.mips.len()
        )));
    }
    let mut payload = 0usize;
    for (index, data) in subresources.iter().enumerate() {
        let (slice, mip) = (index / mips, index % mips);
        let expected = surface.subresource_len(mip as u32)?;
        if data.len() != expected {
            return Err(invalid_input(format!(
                "subresource {index} (slice {slice}, mip {mip}) is {} bytes, expected {expected}",
                data.len()
            )));
        }
        payload = payload
            .checked_add(expected)
            .ok_or_else(|| invalid_input("DDS payload size overflows"))?;
    }
    let mips = mips as u32;

    let block_compressed = surface.block > 1;
    let mut flags = DDSD_CAPS | DDSD_HEIGHT | DDSD_WIDTH | DDSD_PIXELFORMAT;
    let pitch_or_linear_size = if block_compressed {
        flags |= DDSD_LINEARSIZE;
        u32::try_from(surface.slice_len(0)?)
            .map_err(|_| invalid_input("top-level linear size does not fit in 32 bits"))?
    } else {
        flags |= DDSD_PITCH;
        shape
            .width
            .checked_mul(surface.element_bytes)
            .ok_or_else(|| invalid_input("row pitch does not fit in 32 bits"))?
    };
    if mips > 1 {
        flags |= DDSD_MIPMAPCOUNT;
    }
    if volume {
        flags |= DDSD_DEPTH;
    }

    let mut caps = DDSCAPS_TEXTURE;
    if mips > 1 || surface.kind != SurfaceKind::Texture2D {
        caps |= DDSCAPS_COMPLEX;
    }
    if mips > 1 {
        caps |= DDSCAPS_MIPMAP;
    }
    let caps2 = match surface.kind {
        SurfaceKind::Cubemap => DDSCAPS2_CUBEMAP | DDSCAPS2_CUBEMAP_ALL_FACES,
        SurfaceKind::Volume3D => DDSCAPS2_VOLUME,
        _ => 0,
    };
    let (dimension, misc_flag, array_size) = match surface.kind {
        SurfaceKind::Volume3D => (D3D10_RESOURCE_DIMENSION_TEXTURE3D, 0, 1),
        SurfaceKind::Cubemap => (
            D3D10_RESOURCE_DIMENSION_TEXTURE2D,
            DDS_RESOURCE_MISC_TEXTURECUBE,
            1,
        ),
        SurfaceKind::Array2D => (D3D10_RESOURCE_DIMENSION_TEXTURE2D, 0, surface.slices),
        SurfaceKind::Texture2D => (D3D10_RESOURCE_DIMENSION_TEXTURE2D, 0, 1),
    };

    let total = PREFIX_BYTES
        .checked_add(payload)
        .ok_or_else(|| invalid_input("DDS size overflows"))?;
    let mut out = Vec::with_capacity(total);
    out.extend_from_slice(MAGIC);
    // DDS_HEADER
    for value in [
        HEADER_SIZE,
        flags,
        shape.height,
        shape.width,
        pitch_or_linear_size,
        if volume { shape.depth } else { 0 },
        mips,
    ] {
        out.extend_from_slice(&value.to_le_bytes());
    }
    out.extend_from_slice(&[0; 11 * 4]); // dwReserved1
    // DDS_PIXELFORMAT: only the FourCC is meaningful for a DX10 file.
    for value in [PIXEL_FORMAT_SIZE, DDPF_FOURCC] {
        out.extend_from_slice(&value.to_le_bytes());
    }
    out.extend_from_slice(b"DX10");
    out.extend_from_slice(&[0; 5 * 4]); // bit count and channel masks
    for value in [caps, caps2, 0, 0, 0] {
        out.extend_from_slice(&value.to_le_bytes()); // caps3, caps4, reserved2
    }
    // DDS_HEADER_DXT10
    for value in [shape.dxgi, dimension, misc_flag, array_size, 0] {
        out.extend_from_slice(&value.to_le_bytes());
    }
    debug_assert_eq!(out.len(), PREFIX_BYTES);
    for data in subresources {
        out.extend_from_slice(data);
    }
    Ok(out)
}

fn invalid_input(message: impl Into<String>) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidInput, message.into())
}
