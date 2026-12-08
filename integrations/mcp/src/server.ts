import { execFile } from "node:child_process";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import { z } from "zod";

const config = process.argv[2];
if (!config) throw new Error("Usage: bun src/server.ts <config.json>");
const worker = fileURLToPath(new URL("./research.py", import.meta.url));
const run = promisify(execFile);
const server = new McpServer({ name: "rage-research", version: "0.1.0" });
const source = z.string().min(1).max(64);
const path = z.string().min(1).max(512);
const offset = z.number().int().nonnegative().max(Number.MAX_SAFE_INTEGER);
const term = z.string().min(2).max(64);
const locator = z.object({
  source,
  path,
  offset,
  sha256: z.string().regex(/^[a-f0-9]{64}$/),
});
const workerLimit = 3;
let activeWorkers = 0;
const waiting: Array<() => void> = [];

async function acquireWorker(signal: AbortSignal) {
  signal.throwIfAborted();
  if (activeWorkers < workerLimit) {
    activeWorkers++;
    return;
  }
  await new Promise<void>((resolve, reject) => {
    const start = () => {
      signal.removeEventListener("abort", cancel);
      resolve();
    };
    const cancel = () => {
      waiting.splice(waiting.indexOf(start), 1);
      reject(signal.reason);
    };
    waiting.push(start);
    signal.addEventListener("abort", cancel, { once: true });
  });
}

function releaseWorker() {
  const next = waiting.shift();
  if (next) next();
  else activeWorkers--;
}

function tool(name: string, description: string, inputSchema: z.ZodRawShape) {
  server.registerTool(name, { description, inputSchema, annotations: { readOnlyHint: true } },
    async (args, { signal }) => {
      await acquireWorker(signal);
      try {
        signal.throwIfAborted();
        const { stdout } = await run(process.env.RAGE_RESEARCH_PYTHON ?? "python",
          ["-I", worker, config, name, JSON.stringify(args)],
          { signal, timeout: 90_000, maxBuffer: 2 * 1024 * 1024, windowsHide: true });
        const result = JSON.parse(stdout);
        if (name === "inspect_texture" || name === "inspect_game_texture") {
          const { previewBase64, ...metadata } = result;
          return { structuredContent: metadata, content: [
            { type: "text", text: JSON.stringify(metadata) },
            { type: "image", mimeType: "image/jpeg", data: previewBase64 },
          ] };
        }
        return { structuredContent: result, content: [{ type: "text", text: stdout }] };
      } catch (error) {
        signal.throwIfAborted();
        const stderr = (error as { stderr?: string }).stderr?.trim();
        return { isError: true, content: [{ type: "text", text: stderr?.slice(0, 500) || "Research worker failed or timed out." }] };
      } finally {
        releaseWorker();
      }
    });
}

tool("list_sources", "List configured build labels and their game names.", {});
tool("find_files", "Search loose filenames under one configured source. Archive entries are not filesystem paths.", {
  source, query: term, after: path.optional(), limit: z.number().int().min(1).max(100).optional(),
});
tool("search_evidence", "Search a bounded data window for literal ASCII and UTF-16LE terms. RPF9 mode checks readable zlib streams in the data area. Hits are leads, not proof of an Easter egg or cross-game reuse. Resume using nextOffset.", {
  source, path, mode: z.enum(["raw", "rpf9"]), terms: z.array(term).min(1).max(8),
  offset: offset.optional(), bytes: z.number().int().min(1).max(64 * 1024 * 1024).optional(),
  limit: z.number().int().min(1).max(100).optional(),
});
tool("inspect_stream", "Replay a zlib lead at its archive offset and verify its decoded payload digest before returning context.", {
  locator, terms: z.array(term).min(1).max(8),
});
tool("find_archive_refs", "Search indexed RPF9 payloads for exact little-endian hashes. Accepts 32-bit and 64-bit hashes and ASCII labels converted to lowercase 32-bit JOAAT values. Supply up to 16 distinct values. Returns entry IDs, decoded offsets, digests and coverage. Resume with nextAfter and snapshot. Byte matches need field-level verification.", {
  source,
  archive: path.regex(/^[a-z0-9_.\/-]+\.rpf$/i),
  hashes: z.array(z.string().regex(/^(?:0x)?(?:[0-9a-f]{8}|[0-9a-f]{16})$/i)).min(1).max(16).optional(),
  labels: z.array(z.string().min(1).max(160).regex(/^[a-z0-9_.\/:-]+$/i)).min(1).max(16).optional(),
  extensions: z.array(z.string().regex(/^[a-z0-9]{1,12}$/)).min(1).max(12).optional(),
  alignment: z.union([z.literal(1), z.literal(2), z.literal(4), z.literal(8)]).optional(),
  limit: z.number().int().min(1).max(100).optional(),
  after: offset.optional(),
  snapshot: z.string().regex(/^[0-9a-f]{64}$/).optional(),
});
tool("compare_evidence", "Compare an RPF9 stream with another verified stream or an already extracted loose file, such as a GTA V resource in a separate source. Different bytes allow for re-encoding. Equal bytes establish content identity only.", {
  left: locator, right: z.union([locator.strict(), z.object({ source, path }).strict()]),
});
const imageFields = {
  source, path, sha256: z.string().regex(/^[a-f0-9]{64}$/).optional(), ocr: z.boolean().optional(),
  crop: z.object({ x: offset, y: offset, width: z.number().int().positive(), height: z.number().int().positive() }).optional(),
};
const textureHash = z.string().regex(/^(?:0x)?[0-9a-fA-F]{16}$/);
tool("inspect_texture", "View an exported PNG or crop from a configured source. Enable optional English OCR for candidate words with confidence and original pixel boxes [left, top, right, bottom]. Inspect the preview to verify handwriting or uncertain readings.", {
  ...imageFields,
});
tool("find_texture", "Find a 64-bit asset key in TTPF catalogs under a game source. Resume with nextAfter. Check errors for unreadable catalogs.", {
  source, textureHash, after: path.optional(), storeLimit: z.number().int().min(1).max(64).optional(),
});
tool("inspect_game_texture", "Decode a TTPF texture in memory by path and key from find_texture. Returns a preview, decoded PNG digest and quality diagnostics. Crops and optional English OCR use coordinates of the selected mip. Fitted decoding requires explicit opt-in.", {
  ...imageFields, textureHash, catalogIndex: offset.optional(), mip: offset.optional(), slice: offset.optional(),
  decodePolicy: z.enum(["lossless", "fitted"]).optional(),
});
tool("used_by", "Find the materials and indexed models using a 64-bit texture hash. Follow other slots on each material for related maps. Results come from the configured SixNG texture-users index. Pass indexSha256 when paging to pin the same index.", {
  source,
  textureHash: z.string().regex(/^(?:0x)?[0-9a-fA-F]{16}$/),
  offset: offset.optional(),
  limit: z.number().int().min(1).max(20).optional(),
  modelOffset: offset.optional(),
  modelLimit: z.number().int().min(1).max(10).optional(),
  indexSha256: z.string().regex(/^[0-9a-f]{64}$/).optional(),
});
tool("find_placements", "Query a configured SixNG placement index by model name (exact, prefix or substring), archetype hash, map locator, or horizontal world-space radius. Each hit carries the original map and model IDs. A radius also matches interior entities through each placed interior instance, reporting worldPosition and the interiorInstance; set near.interiors false for world maps only. Pass nextAfter as after with the same snapshot and filters to continue.", {
  source,
  name: z.string().min(1).max(160).optional(),
  prefix: z.boolean().optional(),
  contains: z.boolean().optional(),
  archetypeHash: z.string().regex(/^(?:0x)?[0-9a-f]{8}$/i).optional(),
  mapId: z.string().regex(/^[a-z0-9_.\/-]+\.rpf@[0-9a-f]+$/i).max(256).optional(),
  near: z.object({ x: z.number().finite(), y: z.number().finite(), radius: z.number().positive().max(2500),
    interiors: z.boolean().optional() }).optional(),
  limit: z.number().int().min(1).max(100).optional(),
  after: offset.optional(),
  snapshot: z.string().regex(/^[0-9a-f]{32}$/).optional(),
});

tool("search_world_text", "Search OCR text read from texture art (plaques, posters, noticeboards, decals): text that game text tables do not contain. Matches any term, case-insensitive. Each hit gives the TTPF store path, texture hash and catalog index for inspect_game_texture, the OCR mip and matched word boxes in that mip's pixels. OCR can misread; verify against the texture. Coverage reports how many textures the index has scanned. Resume with nextAfter.", {
  source, terms: z.array(term).min(1).max(8), limit: z.number().int().min(1).max(50).optional(), after: offset.optional(),
});

server.registerPrompt("investigate_ufo", {
  description: "Investigate UFO-related leads and possible links between configured GTA VI and GTA V sources.",
}, () => ({
  messages: [{ role: "user", content: { type: "text", text:
    "What UFO-related content or Easter eggs are supported by the local game files, and is there evidence of a GTA V connection? List the sources. Search loose filenames and bounded readable RPF9 windows for UFO, saucer, Chiliad, and alien. Prioritize smaller script, common, and data archives if present. For useful leads, replay the evidence and cite the source, relative archive path, byte offset and digest. For texture hashes, locate stores with find_texture and inspect candidates with inspect_game_texture. Inspect relevant exported PNGs with inspect_texture and verify any OCR against the crop. Group names, text and exact payload matches by what they support. Treat shared words as leads. Explain the scan coverage, and report GTA V as unavailable if no matching source is configured." } }],
}));

await server.connect(new StdioServerTransport());
