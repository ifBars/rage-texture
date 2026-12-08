# rage-texture

A Rust library and CLI for extracting textures from RDS5/TTPF stores, with
DDS export, PNG previews and optional Python bindings.

I'm building this as a foundation for asset tools: fast reads, usable APIs,
and output quality you can check. It reuses work from SixNG and bcpack-rs,
with attribution. The combined project is GPL-3.0-only.

**Early development.** Tested against one Xbox build. Independent confirmation
of the original BC6H/BC7 initial histories is still open, and PS5/PC adapters
aren't implemented. Multi-mip volumes and broader build coverage also remain open.

## What works

- Indexed reads with checked chunk bounds and strict raw/zlib validation.
- BC1/3/4/5/6H/7 BCPack decoding with explicit quality diagnostics.
- DDS export preserving format, compressed blocks, HDR, mip chains and slices.
- Gfx10 surface layouts for 2D textures, arrays, cubemaps and single-mip volumes.
- Typed PNG previews, full-precision BC6H half-float decoding, and batch DDS export.
- A [local research MCP](integrations/mcp/) to find texture keys in game stores, inspect crops and read lettering with OCR.
- Optional per-store caching, source-change checks and explicit refresh.
- Python bindings.

Lossless raw/zlib decoding is the default. Fitted reconstruction requires
opt-in and stays labelled provisional, even when every preset is available.
Matching another fitted decoder doesn't prove the original history is correct.

## Build and use

Install a current stable Rust toolchain, then build from source:

```sh
git clone https://github.com/ifBars/rage-texture.git
cd rage-texture
cargo build --release --locked
```

On Windows, the executable is `target/release/rage-texture.exe`.
On Linux, use `target/release/rage-texture`.

```sh
rage-texture list pool.ttpf
rage-texture export pool.ttpf 0 texture.dds
rage-texture export pool.ttpf 0 preview.png --mip 0 --slice 0
rage-texture export-all pool.ttpf exports --allow-fitted
rage-texture bench-export pool.ttpf 0 7 --no-cache
```

For `export`, `mip-hash` and `bench-export`, pass a decimal catalog index or a
hexadecimal asset key prefixed with `0x`. Rust callers can use
`store.texture_by_key(key)?`. A duplicate key requires selection by index.

Use the executable's full path or add its directory to PATH. Run `--help` for
all commands. Sources are read-only inputs. Export commands preserve existing
files; batch export supports byte-verified resumption.

### Rust

```rust,no_run
use rage_texture::{DecodePolicy, Store};

fn main() -> std::io::Result<()> {
    let mut store = Store::open("pool.ttpf", 0, DecodePolicy::LosslessOnly)?;
    let textures = store.textures()?;
    let output = store.texture_dds(&textures[0])?;
    std::fs::write("texture.dds", output.dds)?;
    Ok(())
}
```

The zero in `Store::open` disables the decoded cache. Higher-level APIs include
`texture_mip`, `texture_dds_mips`, `texture_rgba` (decoded RGBA8 pixels),
`texture_png` and batched reads. The API may change during development.
[Python setup](bindings/python/README.md) is separate from the Rust build.

## What we've checked

The frozen full-corpus run compares all **1,026,833 chunks across 57 stores**
with pinned SixNG. All **357,115 DDS exports** pass independent container checks.
A later check covers every affected BC7 chunk after adopting SixNG's 34 added
presets: all 5,167 match, with zero missing-preset flags. This update remains
provisional and is recorded separately from the full run.

Current CLI and Python exports retain 1,076 saved full DDS reference matches.
Independent DirectXTex checks cover 631 sampled mip/slice subresources across
all 20 observed formats, with exact and quantized comparisons reported separately.
These corpus results were recorded before the Gfx10 layout and DDS writer were
rewritten. The rewrite matches the earlier build byte for byte across 1.36
million synthetic shapes in black-box differential tests; the corpus runs
haven't been repeated since. The synthetic suites include 105 Rust tests, 23
Python tests and 13 MCP tests. Game data and raw local reports are excluded
from this repository.

## Cache behaviour

The decoded cache belongs to one store, source generation and decode policy.
It's optional and doesn't persist between sessions. Normal source updates or
path replacements make the store stale until `refresh()` reparses it; reload
texture descriptors afterward.
Changes that preserve file identity and every timestamp require explicit refresh.
Concurrent writes aren't snapshotted. Tests cover replacement, refresh,
cross-file isolation, eviction and a zero-byte cache budget.

## Contributing

Bug reports with a small synthetic fixture or reproducible command are useful.
Please keep game files and extracted assets out of issues and pull requests.

```sh
cargo fmt --check
cargo clippy --locked --all-targets -- -D warnings
cargo test --locked --all-targets
```

The tests use synthetic fixtures. External-corpus scripts need your own local
inputs; run each script with `--help` for inputs and options.

## License and credits

The combined project is [GPL-3.0-only](LICENSE). The historical MIT grant in
`LICENSE-MIT` doesn't relicense the GPL-derived code or this combined project.
[Third-party notices](THIRD_PARTY_NOTICES.md) record the source revisions and
adaptations, including:

- [SixNG](https://github.com/holdmysocks/SixNG): BCPack decoders, fitted presets
  and the existing BC6H decoder work.
- [bcpack-rs](https://github.com/Ahmet-Dedeler/bcpack-rs): entropy decoding.
- [AMD addrlib](https://github.com/GPUOpen-Drivers/pal): Gfx10 swizzle patterns
  and mip-tail rules (MIT).

No game data or game executable is included. This is an independent project.
