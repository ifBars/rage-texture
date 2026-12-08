import { parseArgs } from "node:util";
import { fileURLToPath } from "node:url";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StdioClientTransport } from "@modelcontextprotocol/sdk/client/stdio.js";
import { z } from "zod";

const usage =
  "Usage: bun run research [--config <config.json>] [--preview <image.jpg>] <tools|tool_name|batch> [<arguments-json>|-]\n" +
  "Use - to read from stdin. Batch input is an array of {name, arguments} calls. Results are JSON on stdout.";

const toolArguments = z.record(z.string(), z.unknown());
const batchInput = z.array(z.strictObject({
  name: z.string().min(1),
  arguments: toolArguments.optional(),
})).min(1).max(12);
const workerTimeout = 95_000;

async function callTool(client: Client, name: string, args: Record<string, unknown>, timeout: number) {
  const result = await client.callTool({ name, arguments: args }, undefined, { timeout });
  const content = Array.isArray(result.content) ? result.content : [];
  if (result.isError) {
    const messages = content.filter((item) => item.type === "text").map((item) => item.text);
    throw new Error(messages.join("\n") || "Research tool failed.");
  }
  return { content, data: result.structuredContent ?? content };
}

async function main() {
  const { values, positionals } = parseArgs({
    args: process.argv.slice(2),
    allowPositionals: true,
    options: {
      config: { type: "string" },
      preview: { type: "string" },
      help: { type: "boolean", short: "h" },
    },
  });
  if (values.help) {
    console.log(usage);
    return;
  }
  const [command, input] = positionals;
  if (!command || positionals.length > 2 || (command === "tools" && input !== undefined)
      || ((command === "tools" || command === "batch") && values.preview)) {
    throw new Error(usage);
  }
  const decoded: unknown = JSON.parse(input === "-" ? await Bun.stdin.text() : input ?? "{}");
  const batch = command === "batch" ? batchInput.parse(decoded) : undefined;
  const args = batch ? {} : toolArguments.parse(decoded);
  const config = values.config ?? process.env.RAGE_RESEARCH_CONFIG ??
    fileURLToPath(new URL("../config.local.json", import.meta.url));
  const venvExecutable = process.platform === "win32" ? "Scripts/python.exe" : "bin/python";
  const venvPython = fileURLToPath(new URL("../.venv/" + venvExecutable, import.meta.url));
  const python = process.env.RAGE_RESEARCH_PYTHON ??
    (await Bun.file(venvPython).exists() ? venvPython : "python");
  const env: Record<string, string> = { RAGE_RESEARCH_PYTHON: python };
  if (process.env.RAGE_RESEARCH_TESSERACT) {
    env.RAGE_RESEARCH_TESSERACT = process.env.RAGE_RESEARCH_TESSERACT;
  }
  const client = new Client({ name: "rage-research-cli", version: "0.1.0" });
  const transport = new StdioClientTransport({
    command: process.execPath,
    args: [fileURLToPath(new URL("./server.ts", import.meta.url)), config],
    env,
  });
  try {
    await client.connect(transport);
    if (command === "tools") {
      console.log(JSON.stringify(await client.listTools(), null, 2));
      return;
    }
    if (batch) {
      // Each request's MCP timeout includes the time it spends waiting for a worker.
      const timeout = workerTimeout * batch.length;
      const results = await Promise.all(batch.map(async ({ name, arguments: inputArgs }) => {
        try {
          const result = await callTool(client, name, inputArgs ?? {}, timeout);
          return { name, result: result.data };
        } catch (error) {
          return { name, error: error instanceof Error ? error.message : String(error) };
        }
      }));
      console.log(JSON.stringify(results, null, 2));
      if (results.some((result) => "error" in result)) process.exitCode = 1;
      return;
    }
    const { content, data } = await callTool(client, command, args, workerTimeout);
    if (values.preview) {
      const image = content.find((item) => item.type === "image");
      if (!image) throw new Error("This tool response contains no preview image.");
      await Bun.write(values.preview, Buffer.from(image.data, "base64"));
    }
    console.log(JSON.stringify(data, null, 2));
  } finally {
    await client.close();
  }
}

try {
  await main();
} catch (error) {
  console.error(error instanceof Error ? error.message : String(error));
  process.exitCode = 1;
}
