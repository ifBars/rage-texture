# Third-party code and licenses

The combined project is GPL-3.0-only. LICENSE contains the full GPL text.
LICENSE-MIT records the original reader foundation's additional grant; it does
not relicense the GPL-derived files listed below.

## Bundled sources

- `src/bc6h.rs`: adapted from SixNG contributors' existing PR #23,
  https://github.com/holdmysocks/SixNG/pull/23, revision
  `2979c57fdeb35863bb8885e6b48d09090cd1f7de`, GPL-3.0-only. The adaptation
  adds checked image bounds, RGB half-float output and canonical signed-zero
  handling. Retain the upstream credit; the decoder correction is not claimed
  as a new project invention. bcdec is used only as an external test oracle,
  not bundled or linked into the library.

- `src/bc3pack*.rs`, `src/bc45pack*.rs`, `src/bc6pack*.rs`, `src/bc7pack*.rs`:
  SixNG contributors, https://github.com/holdmysocks/SixNG, revision
  `7881042c294f3eeea1e8153e7bcafd84f9d787b9`, GPL-3.0-only. Copies carry
  attribution headers; their algorithms and fitted tables remain upstream code.
- `src/bc7pack_tables.rs` additionally incorporates SixNG's 34 fitted endpoint
  presets from revision `d724355df2398a646eb771d6d3da17c3b1bafe11` (PR #31),
  GPL-3.0-only. These remain provisional; they do not establish confirmed
  initial history or original-pixel accuracy.
- `src/layout.rs`: project code. The Gfx10 2D swizzle patterns
  (`GFX10_SW_4K_S`, `GFX10_SW_64K_D_RBPLUS`), block sizes and mip-tail rules
  follow AMD addrlib, https://github.com/GPUOpen-Drivers/pal
  (`src/core/imported/addrlib/`, revision
  `c5e800072a32f68b6ccc4422936d96167c6e0728`), MIT:

  > Copyright (c) 2007-2024 Advanced Micro Devices, Inc. All Rights Reserved.
  >
  > Permission is hereby granted, free of charge, to any person obtaining a copy
  > of this software and associated documentation files (the "Software"), to deal
  > in the Software without restriction, including without limitation the rights
  > to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
  > copies of the Software, and to permit persons to whom the Software is
  > furnished to do so, subject to the following conditions:
  >
  > The above copyright notice and this permission notice shall be included in all
  > copies or substantial portions of the Software.
  >
  > THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
  > IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
  > FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
  > AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
  > LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
  > OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
  > SOFTWARE.

  Array, cubemap and volume placement and the volume bit orders are not in
  addrlib. They were reproduced from black-box output checks against this
  project's earlier build, without its source.
- `src/dds.rs`: project code, written from Microsoft's DDS_HEADER,
  DDS_HEADER_DXT10 and DDS_PIXELFORMAT documentation.
- RDS5 reader, cache/source-generation guards, catalog integration, CLI and
  preview glue are project code. Format observations were checked against the
  caller's local files; no game data is bundled.

## Direct Rust dependencies

- **bcpack-rs by Ahmet Dedeler**, https://github.com/Ahmet-Dedeler/bcpack-rs,
  revision `5bf5cc56ed56f1ababf1f9592300bd182ff90bd8`: MIT OR Apache-2.0.
  This is a dependency, not copied source. Its entropy tables include Microsoft's
  MIT-licensed silicon-rans work; retain the upstream THIRD_PARTY_NOTICES.md.
- flate2 and zlib-rs: MIT OR Apache-2.0.
- serde, serde_json, sha2, png, texture2ddecoder: MIT OR Apache-2.0.
- same-file: Unlicense OR MIT.
- tempfile: MIT OR Apache-2.0.
- ddsfile 0.5.2: MIT; development-only independent DDS container QA.

Cargo.lock pins the transitive graph. Dependency source distributions retain
individual license files. Binary redistribution must include applicable
third-party notices as well as corresponding GPL source; no binary publication
has been performed by this project.

`scripts/sixng-reference`, `scripts/sixng-corpus-reference` and
`scripts/bc7-current-reference` are separate GPL
validation harnesses depending on the unmodified pinned SixNG core (including
its own dependencies). Neither is linked into the main library or CLI.

Fitted BCPack output remains provisional even when no unfitted blocks are
reported. Matching another fitted decoder is compatibility evidence, not an
independent original-pixel accuracy certificate.

`bindings/python` is an optional, separately built extension using PyO3
0.30.1 (MIT OR Apache-2.0). Its wheel includes this notice and GPL license;
public binary redistribution still requires the complete dependency-license
and corresponding-source requirements above. Local wheels are development
artifacts; the SDK has not been published.
