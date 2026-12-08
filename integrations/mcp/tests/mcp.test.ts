import { afterAll, expect, test } from "bun:test";
import { mkdtemp, mkdir, rm, stat, utimes, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { deflateSync, gzipSync } from "node:zlib";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StdioClientTransport } from "@modelcontextprotocol/sdk/client/stdio.js";

const scratch = await mkdtemp(join(tmpdir(), "rage-research-test-"));
const vi = join(scratch, "vi");
const v = join(scratch, "v");
await mkdir(vi);
await mkdir(v);
const config = join(scratch, "fixtures.json");
const textureIndex = join(scratch, "texture_users.jsonl.gz");
const placementIndex = join(scratch, "placements.sqlite");
const mapExport = join(scratch, "placements");
const placementArchive = join(vi, "levels.rpf");
const target = "ffffffffffffffa1";
const related = "00000000000000b2";
function writeIndex(rows: object[]) {
  return writeFile(textureIndex, gzipSync(rows.map((row) => JSON.stringify(row)).join("\n") + "\n"));
}
const materials = [
  { m: ["decal", [["diffuse", target]]] },
  { m: ["standard", [["diffuse", target], ["normal", related]]] },
  { m: ["other", [["packed", related]]] },
];
const models = [
  { id: "levels.rpf@40#prop", name: "prop", mats: [0, 1, 1] },
  { id: "levels.rpf@80", name: "prop_lod", mats: [1] },
  { id: "levels.rpf@100", name: "unrelated", mats: [2] },
];
const indexRows = [{ texture_users: 1, materials: 3, models: 3 }, ...materials, ...models];
await writeIndex(indexRows);
await mkdir(mapExport);
await writeFile(placementArchive, "synthetic placement source");
const maps = ["world", "interior"].map((space, i) => ({
  id: "levels.rpf@" + (i + 16).toString(16),
  space, name_hash: "12345678", parent_hash: "00000000", entities: i ? 1 : 3,
}));
await writeFile(join(mapExport, "index.jsonl"), maps.map(row => JSON.stringify(row)).join("\n"));
for (const [i, row] of maps.entries()) {
  const positions = i ? [[2, 0, 0]] : [[0, 0, 0], [60, 0, -5], [20, 20, 1]];
  const entities = positions.map((position, n) => ({
    name: n === 1 ? "artXextra" : "art_globe",
    position, archetype: n === 1 ? 0xdeadbeef : 0x1234abcd,
    model_id: "levels.rpf@70", guid: i + "-" + n,
  }));
  await writeFile(join(mapExport, row.id.split("@")[1] + ".json"), JSON.stringify({ ...row, entities }));
}
// One placed copy of the interior, turned 90 degrees about Z, so local (2, 0, 0) lands at world (100, 2, 0).
const quarterTurn = [0, 0, Math.SQRT1_2, Math.SQRT1_2];
// The second instance's parent map holds only the instance, so SixNG exports no entity file for it.
// The third names an interior whose entities were not exported and cannot be placed.
await writeFile(join(mapExport, "interiors.jsonl"), [
  { map: maps[0].id, instance: 7, interior_file: maps[1].id, archetype: "6c3e8826",
    position: [100, 0, 0], rotation_world: quarterTurn, entities: [0], entity_set_entities: [] },
  { map: "levels.rpf@99", instance: 0, interior_file: maps[1].id, archetype: "6c3e8826",
    position: [300, 0, 0], rotation_world: [0, 0, 0, 1], entities: [], entity_set_entities: [0] },
  { map: maps[0].id, instance: 9, interior_file: "levels.rpf@98", archetype: "00000001",
    position: [500, 0, 0], rotation_world: [0, 0, 0, 1], entities: [], entity_set_entities: [] },
].map(row => JSON.stringify(row)).join("\n"));
const python = process.env.RAGE_RESEARCH_PYTHON ?? "python";
const build = Bun.spawnSync([python, "src/placements.py", "--export", mapExport, "--archive", placementArchive, "--out", placementIndex]);
if (build.exitCode !== 0) throw new Error(build.stderr.toString());
const worldTextIndex = join(scratch, "world-text.sqlite");
const worldTextStore = join(vi, "signs.ttpf");
await writeFile(worldTextStore, "synthetic texture store");
const worldTextRows = join(scratch, "world-text.jsonl");
const plaqueWords = [{ text: "CITIZENS", confidence: 91, box: [10, 40, 90, 52] }];
await writeFile(worldTextRows, [
  { store: "signs.ttpf", catalogIndex: 3, textureHash: "0x00000000000000C3", width: 512, height: 256, mip: 1,
    text: "DEDICATION CAPSTONE LAID BY THE CITIZENS", words: plaqueWords, confidence: 91 },
  { store: "signs.ttpf", catalogIndex: 4, textureHash: "00000000000000c4", width: 256, height: 256, text: "Citizens Bank" },
  { store: "signs.ttpf", catalogIndex: 5, textureHash: "00000000000000c5", width: 256, height: 256, text: "OPEN 24 HOURS" },
].map(row => JSON.stringify(row)).join("\n"));
const worldTextBuild = Bun.spawnSync([python, "src/world_text.py", "import", "--root", vi, "--out", worldTextIndex, worldTextRows]);
if (worldTextBuild.exitCode !== 0) throw new Error(worldTextBuild.stderr.toString());
await writeFile(config, JSON.stringify({ sources: [
  { id: "vi", root: vi, game: "Synthetic VI", textureUsersIndex: "texture_users.jsonl.gz", placementsIndex: placementIndex, archiveIndexDirectory: scratch, worldTextIndex },
  { id: "v", root: v, game: "Synthetic V", placementsIndex: placementIndex },
] }));

const header = Buffer.alloc(64);
header.write("9FPR");
header.writeUInt32LE(64, 4);
const payload = Buffer.concat([Buffer.from("obj_ufo_marker UFOlogy\0"), Buffer.from("Flying Saucer", "utf16le")]);
const hidden = Buffer.from("alien clue in second stream");
const frame = (data: Buffer) => {
  const stream = deflateSync(data);
  return Buffer.concat([stream, Buffer.alloc((16 - stream.length % 16) % 16)]);
};
await writeFile(join(vi, "sample.rpf"), Buffer.concat([header, frame(payload), frame(hidden)]));
const indexedArchive = join(vi, "refs.rpf");
const refEntry = Buffer.concat([Buffer.from("0000"), Buffer.from("f619e3dcd6399d27a204b3b5412b4e68", "hex")]);
const storedChunk = Buffer.alloc(64 * 1024);
refEntry.copy(storedChunk, 0, 6);
const refParts = [refEntry.subarray(0, 6), storedChunk];
const extra = Buffer.from("fff619e3dc", "hex");
const refBuffers = [frame(refParts[0]), storedChunk, frame(extra)];
const offsets = [64, 64 + refBuffers[0].length, 64 + refBuffers[0].length + refBuffers[1].length];
await writeFile(indexedArchive, Buffer.concat([header, ...refBuffers]));
const refStat = await stat(indexedArchive);
const span = (data: Buffer, i: number) => [offsets[i], i === 1 ? data.length : deflateSync(data).length, data.length];
const referenceCatalog = {
  archive: "refs.rpf", path: indexedArchive, container: "rpf9", size: refStat.size,
  mtime: Math.floor(refStat.mtimeMs / 1000), entries: [
    { id: "refs.rpf@40", ext: "pso", streams: refParts.map(span) },
    { id: "refs.rpf@60", ext: "pso", streams: [span(extra, 2)] },
    { id: "refs.rpf@70", ext: "pso", streams: [[refStat.size, 8, 8]] },
  ],
};
await writeFile(join(scratch, "refs.json"), JSON.stringify(referenceCatalog));
await writeFile(join(vi, "ufo-notes.txt"), "xx UFO xx UFO");
await writeFile(join(vi, "bad.rpf"), Buffer.from("wrong header"));
await writeFile(join(v, "ufo-resource.bin"), payload);
await writeFile(join(v, "changed.bin"), Buffer.concat([payload, Buffer.from(" extra")]));

const client = new Client({ name: "integration-test", version: "1.0.0" });
await client.connect(new StdioClientTransport({ command: process.execPath, args: ["src/server.ts", config],
  env: { RAGE_RESEARCH_PYTHON: process.env.RAGE_RESEARCH_PYTHON ?? "python" } }));
afterAll(async () => {
  await client.close();
  await rm(scratch, { recursive: true, force: true });
});
const call = (name: string, args: Record<string, unknown> = {}) => client.callTool({ name, arguments: args });
async function data(name: string, args?: Record<string, unknown>) {
  const result = await call(name, args);
  if (result.isError) throw new Error(JSON.stringify(result.content));
  return result.structuredContent as any;
}

test("discovers sources, tools and the UFO prompt over stdio", async () => {
  expect((await client.listTools()).tools).toHaveLength(12);
  expect((await data("list_sources")).sources.map((s: { id: string }) => s.id)).toEqual(["vi", "v"]);
  expect((await client.getPrompt({ name: "investigate_ufo" })).messages[0].role).toBe("user");
  expect((await data("find_files", { source: "vi", query: "ufo" })).files).toEqual(["ufo-notes.txt"]);
});

test("serves overlapping calls and drains the queue after a worker error", async () => {
  const query = { source: "vi", query: "ufo" };
  const calls = await Promise.all([
    call("find_files", query),
    call("find_files", { ...query, source: "missing" }),
    call("list_sources"),
    call("find_files", query),
    call("find_files", { ...query, query: "sample" }),
  ]);
  expect(calls.map((result) => Boolean(result.isError))).toEqual([false, true, false, false, false]);
  expect(calls[0].structuredContent).toMatchObject({ files: ["ufo-notes.txt"] });
  expect(calls[3].structuredContent).toEqual(calls[0].structuredContent);
  expect(calls[4].structuredContent).toMatchObject({ files: ["sample.rpf"] });
});

test("finds indexed hash references across streams and pins pagination to the source and query", async () => {
  const query = { source: "vi", archive: "refs.rpf", hashes: ["0xDCE319F6", "b5b304a2279d39d6"], limit: 1 };
  const first = await data("find_archive_refs", query);
  expect(first.results[0]).toMatchObject({
    entryId: "refs.rpf@40", streamOffsets: offsets.slice(0, 2),
    matches: {
      dce319f6: { decodedOffsets: [4], truncated: false },
      b5b304a2279d39d6: { decodedOffsets: [8], truncated: false },
    },
  });
  const second = await data("find_archive_refs", { ...query, after: first.nextAfter, snapshot: first.snapshot });
  expect(second.results[0].matches.dce319f6.decodedOffsets).toEqual([1]);
  const aligned = await data("find_archive_refs", { ...query, alignment: 4, limit: 10 });
  expect(aligned.results.map((row: { entryId: string }) => row.entryId)).toEqual(["refs.rpf@40"]);
  expect(aligned.coverage.failed).toEqual({ "invalid-stream-range": 1 });
  expect(aligned.nextAfter).toBeNull();
  expect((await call("find_archive_refs", { ...query, alignment: 4, after: first.nextAfter, snapshot: first.snapshot })).isError).toBe(true);
  expect((await call("find_archive_refs", { ...query, source: "v" })).isError).toBe(true);
  const later = new Date(refStat.mtimeMs + 120_000);
  await utimes(indexedArchive, later, later);
  try {
    const stale = await call("find_archive_refs", query);
    expect(stale.isError).toBe(true);
    expect(JSON.stringify(stale.content)).toContain("Archive index does not match");
  } finally {
    await utimes(indexedArchive, refStat.atime, refStat.mtime);
  }
});

test("runs the current tools from a fresh CLI process", () => {
  const cli = [process.execPath, "src/cli.ts", "--config", config];
  const listed = Bun.spawnSync([...cli, "tools"]);
  expect(listed.exitCode).toBe(0);
  expect(JSON.parse(listed.stdout.toString()).tools.map((tool: { name: string }) => tool.name))
    .toContain("find_placements");

  const found = Bun.spawnSync([...cli, "find_files", "-"], {
    stdin: Buffer.from(JSON.stringify({ source: "vi", query: "ufo" })),
  });
  expect(found.exitCode).toBe(0);
  expect(JSON.parse(found.stdout.toString()).files).toEqual(["ufo-notes.txt"]);

  const rejected = Bun.spawnSync([...cli, "find_files", "{}"]);
  expect(rejected.exitCode).toBe(1);
  expect(rejected.stdout.toString()).toBe("");
  expect(rejected.stderr.toString()).toContain("source");
});

test("resolves labels and reports missing indexes through MCP and the CLI", async () => {
  const query = {
    source: "vi", archive: "refs.rpf", labels: ["EXCONPHOTOOPLOCATION096", "exconphotooplocation096"],
    hashes: ["684e2b41", "dce319f6"], alignment: 4,
  };
  const result = await data("find_archive_refs", query);
  expect(result.labels).toEqual({ exconphotooplocation096: "684e2b41" });
  expect(result.results[0].matches["684e2b41"].decodedOffsets).toEqual([16]);
  const missingIndex = await call("find_archive_refs", { ...query, archive: "sample.rpf" });
  expect(missingIndex.isError).toBe(true);
  expect(JSON.stringify(missingIndex.content)).toContain("Expected sample.json in archiveIndexDirectory");
  const noValues = await call("find_archive_refs", { source: "vi", archive: "refs.rpf" });
  expect(noValues.isError).toBe(true);

  const cli = [process.execPath, "src/cli.ts", "--config", config, "find_archive_refs", "-"];
  const found = Bun.spawnSync(cli, { stdin: Buffer.from(JSON.stringify(query)) });
  expect(found.exitCode).toBe(0);
  expect(JSON.parse(found.stdout.toString())).toEqual(result);

  const missingConfig = join(scratch, "missing-index-config.json");
  await writeFile(missingConfig, JSON.stringify({
    sources: [{ id: "vi", root: vi, game: "Synthetic VI", archiveIndexDirectory: "missing-index-dir" }],
  }));
  const stale = Bun.spawnSync(
    [process.execPath, "src/cli.ts", "--config", missingConfig, "find_archive_refs", "-"],
    { stdin: Buffer.from(JSON.stringify(query)) },
  );
  expect(stale.exitCode).toBe(1);
  expect(stale.stderr.toString()).toContain("The configured archiveIndexDirectory is missing");
});

test("runs a CLI batch in one session and reports partial failures in input order", () => {
  const batch = Bun.spawnSync([process.execPath, "src/cli.ts", "--config", config, "batch", "-"], {
    stdin: Buffer.from(JSON.stringify([
      { name: "find_files", arguments: { source: "vi", query: "ufo" } },
      { name: "find_files", arguments: { source: "missing", query: "ufo" } },
      { name: "list_sources" },
    ])),
  });
  expect(batch.exitCode).toBe(1);
  const results = JSON.parse(batch.stdout.toString());
  expect(results).toHaveLength(3);
  expect(results[0]).toMatchObject({ name: "find_files", result: { files: ["ufo-notes.txt"] } });
  expect(results[1]).toMatchObject({ name: "find_files", error: expect.stringContaining("missing") });
  expect(results[2].result.sources).toHaveLength(2);
});

test("searches OCR world text, pages results and refuses changed stores or unconfigured sources", async () => {
  const query = { source: "vi", terms: ["citizens"], limit: 1 };
  const first = await data("search_world_text", query);
  expect(first.coverage).toMatchObject({ stores: 1, storesComplete: 1 });
  expect(first.results[0]).toMatchObject({
    path: "signs.ttpf", textureHash: "00000000000000c3", catalogIndex: 3, ocrMip: 1, ocrMode: "imported",
    matchedWords: plaqueWords, meanConfidence: 91,
  });
  expect(first.results[0].snippet).toContain("CITIZENS");
  const second = await data("search_world_text", { ...query, after: first.nextAfter });
  expect(second.results.map((row: { catalogIndex: number }) => row.catalogIndex)).toEqual([4]);
  expect(second.nextAfter).toBeNull();
  const either = await data("search_world_text", { source: "vi", terms: ["24 hours", "capstone"] });
  expect(either.results.map((row: { catalogIndex: number }) => row.catalogIndex)).toEqual([3, 5]);
  expect((await data("search_world_text", { source: "vi", terms: ["c_t"] })).results).toEqual([]);
  expect(JSON.stringify((await call("search_world_text", { source: "v", terms: ["citizens"] })).content))
    .toContain("No worldTextIndex configured");
  const original = await stat(worldTextStore);
  const later = new Date(original.mtimeMs + 120_000);
  await utimes(worldTextStore, later, later);
  try {
    const stale = await call("search_world_text", query);
    expect(stale.isError).toBe(true);
    expect(JSON.stringify(stale.content)).toContain("changed since it was indexed");
  } finally {
    await utimes(worldTextStore, original.atime, original.mtime);
  }
});

test("finds placed models and places interior entities in the world through their instances", async () => {
  const query = { source: "vi", name: "ART_", prefix: true, near: { x: 0, y: 0, radius: 70 }, limit: 1 };
  const first = await data("find_placements", query);
  expect(first.indexedEntities).toBe(4);
  expect(first.results[0]).toMatchObject({ name: "art_globe", mapId: maps[0].id, modelId: "levels.rpf@70", position: [0, 0, 0] });
  const second = await data("find_placements", { ...query, snapshot: first.snapshot, after: first.nextAfter });
  expect(second.results[0].position).toEqual([20, 20, 1]);
  expect(second.nextAfter).toBeNull();
  expect((await call("find_placements", { ...query, after: first.nextAfter })).isError).toBe(true);
  expect((await data("find_placements", { source: "vi", archetypeHash: "0xdeadbeef" })).results[0].name).toBe("artXextra");
  expect((await data("find_placements", { source: "vi", mapId: maps[1].id })).results[0].space).toBe("interior");
  const inside = await data("find_placements", { source: "vi", near: { x: 100, y: 2, radius: 1 } });
  expect(inside.interiorPlacements).toBe(2);
  expect(inside.interiorInstancesUnresolved).toBe(1);
  const instanceOnly = await data("find_placements", { source: "vi", near: { x: 302, y: 0, radius: 1 } });
  expect(instanceOnly.results[0]).toMatchObject({ name: "art_globe", worldPosition: [302, 0, 0],
    interiorInstance: { mapId: "levels.rpf@99", instance: 0, entitySet: true } });
  expect(inside.results).toHaveLength(1);
  expect(inside.results[0]).toMatchObject({ name: "art_globe", space: "interior", position: [2, 0, 0],
    interiorInstance: { mapId: maps[0].id, instance: 7, archetype: "6c3e8826", entitySet: false } });
  inside.results[0].worldPosition.forEach((value: number, i: number) => expect(value).toBeCloseTo([100, 2, 0][i], 5));
  expect((await data("find_placements", { source: "vi", near: { x: 100, y: 2, radius: 1, interiors: false } })).results).toEqual([]);
  const named = await data("find_placements", { source: "vi", name: "x", contains: true });
  expect(named.results.map((row: { name: string }) => row.name)).toEqual(["artXextra"]);
  expect((await call("find_placements", { source: "vi", name: "x", contains: true, prefix: true })).isError).toBe(true);
  // A different source with the same named archive must not inherit the evidence.
  await writeFile(join(v, "levels.rpf"), "synthetic placement source");
  expect((await call("find_placements", { source: "v", name: "art_globe" })).isError).toBe(true);
  await writeFile(placementArchive, "updated synthetic placement source");
  const stale = await call("find_placements", query);
  expect(stale.isError).toBe(true);
  expect(JSON.stringify(stale.content)).toContain("Source archive changed");
});

test("ranks materials, returns exact sibling hashes and pages model evidence", async () => {
  const query = { source: "vi", textureHash: "0x" + target.toUpperCase(), limit: 1, modelLimit: 1 };
  const first = await data("used_by", query);
  expect(first.textureHash).toBe(target);
  expect(first.matchedMaterials).toBe(2);
  expect(first.matchedModels).toBe(2);
  expect(first.materials[0].materialId).toBe(1);
  expect(first.materials[0].indexLine).toBe(3);
  expect(first.materials[0].slots).toEqual([
    { parameter: "diffuse", textureHash: target, matchesTarget: true },
    { parameter: "normal", textureHash: related, matchesTarget: false },
  ]);
  expect(first.materials[0].models[0].id).toBe("levels.rpf@40#prop");
  const pinned = { ...query, indexSha256: first.indexSha256 };
  const moreModels = await data("used_by", { ...pinned, modelOffset: first.materials[0].nextModelOffset });
  expect(moreModels.materials[0].models[0].name).toBe("prop_lod");
  expect(moreModels.materials[0].nextModelOffset).toBeNull();
  const moreMaterials = await data("used_by", { ...pinned, offset: first.nextOffset });
  expect(moreMaterials.materials[0].shader).toBe("decal");
  expect(moreMaterials.nextOffset).toBeNull();
  const missing = await data("used_by", { ...query, textureHash: "0000000000000001" });
  expect(missing.matchedMaterials).toBe(0);
  expect((await call("used_by", { ...query, source: "v" })).isError).toBe(true);
  expect((await call("used_by", { ...query, textureHash: "0000000000000000" })).isError).toBe(true);
  await writeIndex(indexRows.slice(0, -1));
  try {
    const changed = await call("used_by", pinned);
    expect(JSON.stringify(changed.content)).toContain("index changed");
    const truncated = await call("used_by", query);
    expect(truncated.isError).toBe(true);
  } finally {
    await writeIndex(indexRows);
  }
});

test("scans verified streams, resumes, replays and compares evidence across game roots", async () => {
  const search = { source: "vi", path: "sample.rpf", mode: "rpf9", terms: ["ufo", "saucer", "alien"], limit: 1 };
  const first = await data("search_evidence", search);
  expect(first.results[0].matches.map((m: { encoding: string }) => m.encoding)).toEqual(["ascii", "utf-16le"]);
  expect(first.results[0].matches[0].context).toContain("obj_ufo_marker");
  expect(first.results[0].matches).toHaveLength(2);
  const loc = first.results[0].locator;
  expect(loc.offset).toBe(64);
  const second = await data("search_evidence", { ...search, offset: first.nextOffset });
  expect(second.results[0].matches[0].term).toBe("alien");
  expect((await data("inspect_stream", { locator: loc, terms: ["saucer"] })).matches).toHaveLength(1);
  expect((await data("compare_evidence", { left: loc, right: { source: "v", path: "ufo-resource.bin" } })).relation).toBe("identical-decoded-payload");
  expect((await data("compare_evidence", { left: loc, right: { source: "v", path: "changed.bin" } })).relation).toBe("different-decoded-payload");
  expect((await call("inspect_stream", { locator: { ...loc, sha256: "0".repeat(64) }, terms: ["ufo"] })).isError).toBe(true);
});

test("finds hits crossing raw window boundaries and rejects escaping paths or bad archives", async () => {
  const search = { source: "vi", path: "ufo-notes.txt", mode: "raw", terms: ["ufo"], bytes: 4 };
  const first = await data("search_evidence", search);
  expect(first.results[0].byteOffset).toBe(3);
  expect((await data("search_evidence", { ...search, offset: first.nextOffset })).results).toHaveLength(0);
  expect((await call("search_evidence", { ...search, path: "../v/changed.bin" })).isError).toBe(true);
  expect((await call("search_evidence", { ...search, mode: "rpf9", path: "bad.rpf" })).isError).toBe(true);
});

test("previews original-pixel crops and pins them to the exported PNG", async () => {
  const png = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAgAAAAGCAIAAABxZ0isAAAAFElEQVR4nGP8//8/AzbAhFWUThIAvm0DCRxYCEQAAAAASUVORK5CYII=", "base64");
  await writeFile(join(vi, "atlas.png"), png);
  const query = { source: "vi", path: "atlas.png", crop: { x: 3, y: 1, width: 5, height: 2 } };
  const result = await call("inspect_texture", query);
  expect(result.isError).toBeFalsy();
  const digest = new Bun.CryptoHasher("sha256").update(png).digest("hex");
  expect(result.structuredContent).toEqual({ source: "vi", path: "atlas.png", sha256: digest,
    width: 8, height: 6, crop: query.crop });
  expect(result.content).toContainEqual(expect.objectContaining({ type: "image", mimeType: "image/jpeg" }));
  expect((await call("inspect_texture", { ...query, sha256: "0".repeat(64) })).isError).toBe(true);
  expect((await call("inspect_texture", { ...query, crop: { ...query.crop, x: 4 } })).isError).toBe(true);
  expect((await call("inspect_texture", { ...query, path: "../v/changed.bin" })).isError).toBe(true);
});

test("finds, decodes and pins a catalog record directly from a synthetic TTPF", async () => {
  const path = join(vi, "pool.ttpf");
  const fixture = Bun.spawnSync([process.env.RAGE_RESEARCH_PYTHON ?? "python", "-I", "-c",
    "import runpy,sys; from pathlib import Path; runpy.run_path(sys.argv[1])['make_texture_fixture'](Path(sys.argv[2]))",
    "../../bindings/python/tests/test_binding.py", path]);
  expect(fixture.exitCode).toBe(0);
  await writeFile(join(vi, "bad.ttpf"), "invalid");
  const key = { source: "vi", textureHash: "000000000000007b" };
  const first = await data("find_texture", { ...key, storeLimit: 1 });
  expect(first.errors[0].path).toBe("bad.ttpf");
  const page = await data("find_texture", { ...key, after: first.nextAfter });
  expect(page.nextAfter).toBeNull();
  expect(page.matches).toHaveLength(1);
  expect(page.matches[0]).toMatchObject({ path: "pool.ttpf", catalogIndex: 0, width: 64 });
  const input = { ...key, path: "pool.ttpf", catalogIndex: 0 };
  const preview = await data("inspect_game_texture", input);
  expect(preview.quality).toEqual({ lossless: 1 });
  expect(preview.width).toBe(64);
  const crop = { x: 6, y: 8, width: 10, height: 12 };
  expect((await data("inspect_game_texture", { ...input, sha256: preview.sha256, crop })).crop).toEqual(crop);
  for (const change of [{ sha256: "0".repeat(64) }, { catalogIndex: 1 }, { mip: 1 },
                        { textureHash: "0000000000000001" }, { path: "../v/changed.bin" }]) {
    expect((await call("inspect_game_texture", { ...input, ...change })).isError).toBe(true);
  }
});
