# rage-research-mcp

A local MCP server for investigating GTA VI game files. Search for a lead,
see exactly where it came from, and replay the evidence before drawing a
conclusion.

A question this is built for: **What UFO-related content is in these files,
and is there evidence it connects to GTA V?**

## Setup

Use Bun and 64-bit Python 3.11 or newer. Build and install the
[rage-texture Python binding](../../bindings/python/README.md) from this checkout.
Install Pillow in the same Python environment. Activate that environment
or set `RAGE_RESEARCH_PYTHON` to its absolute Python executable.

From the repository root:

```sh
cd integrations/mcp
bun install --frozen-lockfile
bun test
```

Copy `config.example.json` to `config.local.json` and set the source directories.
Use a separate source for each game or build. For GTA V, point at a directory
of already readable loose or extracted resources.

Configure your MCP client to launch the server over stdio. Use absolute paths:

```json
{
  "mcpServers": {
    "rage-research": {
      "command": "bun",
      "args": [
        "D:/tools/rage-texture/integrations/mcp/src/server.ts",
        "D:/tools/rage-texture/integrations/mcp/config.local.json"
      ]
    }
  }
}
```

If Python isn't available as `python`, set `RAGE_RESEARCH_PYTHON` to the path
of the interpreter in your server environment.

## Run from the terminal

From the MCP package directory, each command starts a short-lived local server
from the current checkout. It uses the same tool schemas and read-only workers
as the MCP client. New tools are available without restarting Codex.

~~~powershell
bun run research tools
bun run research list_sources
'{"source":"my-source","name":"example_prop_01a"}' | bun run research find_placements -
~~~

Use --config to select another configuration file or set RAGE_RESEARCH_CONFIG.
The default is this package's config.local.json. The CLI uses
RAGE_RESEARCH_PYTHON if set, then the package's .venv if available, then
python on PATH. Use --preview with a JPEG path to save an image response.
Results stay on stdout as JSON. A failed request prints its error to stderr
and exits nonzero.

The MCP server runs up to three tool requests at once per session. Further
requests wait in arrival order for a worker. To send several calls through
one CLI session, pass an array of up to 12 requests to `batch`.

~~~powershell
'[{"name":"list_sources"},{"name":"find_files","arguments":{"source":"my-source","query":"common.rpf"}},{"name":"find_files","arguments":{"source":"my-source","query":"levels.rpf"}}]' | bun run research batch -
~~~

Batch JSON stays in input order. Each entry has its tool `name` and either a
`result` or an `error`. A failed call leaves the other results available and
sets the CLI exit status to 1.

## Investigate a lead

Ask the question above or use the `investigate_ufo` prompt in an MCP client
that supports prompts. The same tools work with other search terms.

| Tool | What it does |
| --- | --- |
| `list_sources` | Lists configured game and build labels. |
| `find_files` | Filters loose filenames within one source. |
| `search_evidence` | Finds literal ASCII and UTF-16LE matches in loose bytes or verified RPF9 zlib streams. |
| `find_archive_refs` | Scans indexed RPF9 entries for exact little-endian hashes and resolves ASCII labels to 32-bit JOAAT values. Returns entry IDs, offsets, digests and coverage. |
| `inspect_stream` | Reopens the exact stream and checks its SHA-256 before showing more context. |
| `compare_evidence` | Compares a verified stream with another stream or a loose file of up to 8 MiB. |
| `find_texture` | Looks up a 64-bit asset key across a build's TTPF catalogs. |
| `inspect_game_texture` | Decodes a selected store record in memory for visual inspection or OCR. |
| `inspect_texture` | Shows an exported PNG or crop and optionally reads English lettering. |
| `used_by` | Finds a texture's materials, other texture slots, and models using a SixNG index. |
| `find_placements` | Locates placed models by name, archetype, map ID or world-space radius. |
| `search_world_text` | Searches OCR text read from texture art, such as plaques, posters and decals. |

Search reports include byte offsets, coverage counters and a continuation
offset. A stream match records the archive-relative offset, payload SHA-256
and each match's offset within the decoded stream. Resume with `nextOffset`.
Raw byte hits may occur by chance, especially on short terms. Check nearby
text and look for corroboration across resources. Matching payloads prove
byte identity. Differing payloads can still contain related or re-encoded
content.

## Read lettering on a texture

Starting from a texture hash in a material, call `find_texture` with the
source and 16-digit hex `textureHash`. Follow `nextAfter` with `after`
until it is null to see all matches. Each page reports any unreadable stores.
Catalogs identify textures by key. For a clue known only by its wording,
start with `search_evidence` or an identified model's texture references.

Pass the returned `path`, `catalogIndex` and `textureHash` with the same
source to `inspect_game_texture`. It opens the store with the decoded cache
disabled and renders mip 0, slice 0 by default. Select another `mip` or
`slice` as needed. Lossless decoding is the default. If you explicitly
request `decodePolicy: "fitted"`, check the returned chunk quality counts
and diagnostics before citing the image. Pass the returned PNG `sha256` to
pin follow-up crops. The original game file stays read-only.

For previously exported images, add your decoded PNG export directory as its own source. Use `find_files`
to locate an atlas, then call `inspect_texture` with its source and relative
path. You get a preview and the SHA-256 of the original PNG. To zoom in,
pass that digest as `sha256` and a `crop` with `x`, `y`, `width`, and
`height` in original pixels from the top left.

Set `ocr: true` to run local Tesseract with English language data on the
selected region. Install Tesseract on PATH or set `RAGE_RESEARCH_TESSERACT`
to the executable. The server also checks its default Windows installation.
Each word has a confidence score and a box in the original atlas. Check
handwriting against the preview. Searches never start an OCR scan.

The loose-image tool accepts one static PNG of up to 32 MiB and 16 megapixels. The
preview is a JPEG up to 768 pixels on its longest side, composited on
white. OCR processes the selected region separately. Keep your export
manifest to trace the PNG digest back to its game archive.

## Search text painted into textures

Text tables hold only the strings the game prints. Lettering on plaques,
posters, noticeboards and decals lives in texture pixels, so `search_evidence`
cannot find it. Build a world-text index once per build, outside the
repository:

```sh
python src/world_text.py build --root <game-root> --out <local-index>.sqlite <game-root>/data/ttdb/interiors/<store>.ttpf ...
```

The builder decodes colour textures (RGBA8 and BC1/2/3/7) of at least 64 pixels
per side, using the first mip at or below 2048 pixels. It reads each one with
Tesseract (English, sparse text) and keeps words with a confidence of 50 or
more. When a texture's colour is flat and its alpha varies, it reads the
inverted alpha instead, which catches decals cut out by transparency. BCPack
records that only decode as a fitted reconstruction are read that way and
labelled `-fitted` in `ocrMode`. A full build reads hundreds of thousands of
textures and takes hours with Tesseract. It commits as it goes, so rerunning
the same command resumes it, and a store whose size or modification time has
changed is rescanned. The index records the decoder and OCR settings and
refuses to mix them, so each engine needs its own index file.

`--engine` selects how textures are read:

| Engine | Needs | Notes |
| --- | --- | --- |
| `tesseract` (default) | Tesseract on PATH | CPU only, one process per worker. |
| `rapidocr-gpu` | `rapidocr` and a CUDA build of `torch` | PP-OCR on the GPU, one model per worker process. About three workers fit an 8 GB card. |
| `batched-gpu` | the same | One PP-OCR model for the whole build. `--workers` sets the reader threads; 4 to 6 is enough. |

`batched-gpu` uses the same models and thresholds as `rapidocr-gpu` and removes
the work around them. It decodes BC1, BC3 and RGBA8 on the GPU, tiles textures
into fixed-size canvases so every detector call is full, and cuts text lines on
the GPU for recognition. It needs about 5.5 GB of GPU memory. `--det-side`
(default 2048) caps the mip used for detection. Lower values are faster and
miss fine print. `--det-floor` enlarges small textures before detection and is
off by default.

On one 8 GB RTX 3060 Ti, a full 22-store build of about 213,000 textures took
22.8 minutes with `batched-gpu`. `rapidocr-gpu` ran at about 22 textures a
second on the same machine, roughly 2 hours 50 minutes for the same build.
These are observed figures from that machine, not guarantees.

The per-texture engines read decoded pixels with `Store.texture_rgba` when the
installed `rage_texture` wheel provides it, and fall back to a PNG round trip
on older wheels. Both give the same pixels, so existing indexes stay valid.

Add `"worldTextIndex": "<local-index>.sqlite"` to the source. `search_world_text`
matches any of up to eight terms, case-insensitively, anywhere in a texture's
recognised text. Each hit gives the store path, `textureHash` and
`catalogIndex` for `inspect_game_texture`, the mip that was read, and the
matching word boxes in that mip's pixels. `coverage` reports how many stores
and textures the index has scanned so far. OCR misreads small, stylised and
handwritten lettering, so an empty result is not proof of absence. Check every
hit against the decoded texture before citing it. Then follow the hash with
`used_by` and `find_placements` to find where it appears in the world.

## Trace a model to world placements

Use [SixNG's placements export](https://github.com/holdmysocks/SixNG) and an
archive from the same build. Keep the exported maps and database outside the
repository. For an existing export, start with the second command.

```sh
sixng placements levels --game <game-root> --work <sixng-workspace> --out <export-root>
python src/placements.py --export <export-root>/placements/levels --archive <game-root>/levels.rpf --out <local-index>.sqlite
```

Add `"placementsIndex": "<local-index>.sqlite"` to the corresponding source in
`config.local.json`. Pass a `name` (case-insensitive exact match, or use
`prefix: true` or `contains: true`), an 8-digit `archetypeHash`, a `mapId`, or
`near: {"x": 0, "y": 0, "radius": 50}`. Multiple filters intersect.
Results include the SixNG map and model IDs, original XYZ, LOD, flags and
instance identifiers.

A radius measures horizontal world distance. When the export directory also
holds SixNG's `interiors.jsonl`, the index places each interior's entities in
the world through every placed instance of that interior, using the instance
position and its `rotation_world` quaternion. A radius hit inside an interior
reports its interior-local `position`, its computed `worldPosition` and the
`interiorInstance` (parent map, instance index, interior archetype, and whether
it belongs to an entity set). One interior entity can appear once per placed
copy. Pass `near.interiors: false` for world maps only. A parent map that holds
only interior instances has no entity file in the export. Its instances are still
placed from their own transform, and the parent is recorded by locator alone.
Instances whose interior map is missing from the export are counted in
`interiorInstancesUnresolved` and cannot match a radius. Entities in `group`
maps keep local coordinates and are found by name, hash or map. Indexes built
before interior support (schema 1) must be rebuilt.

To continue a page, pass `nextAfter` as `after` with the same `snapshot` and
filters. Re-export and rebuild when the game archive changes. The importer
checks SixNG's map catalog against its records and relies on the operator to
pair that export with the source archive that produced it. Indexed entities
describe placed data. Script spawns and activation conditions require
separate evidence.

The [GTA VI tool directory](https://github.com/Ahmet-Dedeler/awesome-gta6-reverse-engineering)
also points to [PercyStar](https://github.com/rpatty-dev/PercyStar) for archive
media and [rage9-re](https://github.com/Ahmet-Dedeler/rage9-re) for typed
script data. Those formats have separate workflows. Placement queries use
SixNG's exported JSON and SQLite.

## Follow a texture to its materials

SixNG's **Used By** panel starts with a texture hash and shows the materials
that use it. Use the same index in the MCP to answer questions like “Which
normal and roughness maps belong with this base colour, and which models use
them?” [SixNG issue #18](https://github.com/holdmysocks/SixNG/issues/18)

Build an index in SixNG or reuse one from your existing workspace. For a
small first pass, index just `data` and build its material references:

```sh
sixng --game <game-root> --work <sixng-workspace> index data
sixng --game <game-root> --work <sixng-workspace> texture-users data
```

Set `textureUsersIndex` on the matching source in `config.local.json` to
`<sixng-workspace>/index/texture_users.jsonl.gz`. Relative paths resolve
against the config folder. The server reads that configured file on demand.
Keep a separate index for each build and regenerate it when your sources
change. The index schema does not include a source build fingerprint.

Call `used_by` with the source ID and a 16-digit hexadecimal texture hash
from a texture catalog or material. Each result gives the shader, the matching
parameters, sibling slots and the models listed for that material. Use
`nextOffset` for more materials and `nextModelOffset` for more models.
Pass the returned `indexSha256` when paging. The index digest and one-based
JSONL row numbers identify the evidence. Results cover the models SixNG
indexed successfully for those archives. Large material slot lists return
up to 64 slots with the full slot count.

## Coverage

RPF9 search scans for readable, aligned zlib streams in the data area. It
checks stream completion and bounds the input, output and work per call.
It can miss content stored through other codecs, packed across streams
or encoded without searchable text. It does not resolve the archive table
of contents, decode script logic, read GTA V RPF7 archives or establish
whether a resource appears in playable content. A missed match only covers
the bytes and methods reported by the search.

The server reads local files under explicitly configured roots. It has no
export or write tool. Search snippets are returned to your MCP client, so
choose a client and model appropriate for the data you're reading. Keep
local configs, game files and investigation reports out of Git.

The RPF9 header and observed alignment were cross-checked against the public
[SixNG format notes](https://github.com/holdmysocks/SixNG/blob/702435cd56fd09de4f456ddc94d60886de7365ee/crates/sixng-core/src/rpf9.rs).
The scanner is independently implemented using Python's standard library.
### Follow an identifier across archive entries

Set `archiveIndexDirectory` on the configured source to the directory containing
the SixNG archive JSON indexes for that install. Use a source-relative archive
path and the hash as written in a wardrobe, actor or placement record.
If all you have is a label, pass it in `labels`. The result includes the
lowercase label and its 32-bit JOAAT value. You can combine labels and hashes
in one request with up to 16 distinct resolved values.

```sh
printf '%s' '{"source":"my-source","archive":"pack/example/example_script.rpf","hashes":["0123abcd","0123456789abcdef"]}' | bun run research find_archive_refs -
printf '%s' '{"source":"my-source","archive":"data.rpf","labels":["EXAMPLE_LABEL"]}' | bun run research find_archive_refs -
```

The search defaults to the indexed PSO, RBF, BIN, XML and TXT streams. Use
`extensions` to choose other indexed entry formats. Indexed entries may mix
zlib streams and uncompressed 64 KiB chunks. The search reports skipped
rows and decode failures. When `nextAfter` is present, send it as `after` with
the returned `snapshot` and the same query. Offsets are relative to the
concatenated decoded streams of each entry. An exact value can occur in an
unrelated field, so verify the field before attributing a scene or interaction.
