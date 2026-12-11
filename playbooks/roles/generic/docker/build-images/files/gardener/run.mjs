import { spawn } from "node:child_process";
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { createInterface } from "node:readline";

const CONFIG = "/etc/gardener";
const WORK = "/tmp/gardener";
// Under the Job's activeDeadlineSeconds, so a run that hangs is still reported.
const TIMEOUT_MS = 110 * 60 * 1000;
const MAX_TURNS = 400;
const DISCORD_LIMIT = 2000;
const WRITE_TOOLS = [
  "mcp__graphiti__add_memory",
  "mcp__graphiti__delete_entity_edge",
  "mcp__graphiti__merge_entities",
  "mcp__graphiti__build_communities",
  "mcp__youtrack__create_article",
  "mcp__youtrack__update_article",
];
const SCHEMA = {
  type: "object",
  properties: {
    summary: {
      type: "string",
      description: "What this run checked and changed (or would change), in plain words for the user, under 1200 characters.",
    },
    unverified: {
      type: "array",
      items: { type: "string" },
      description: "Facts or articles you could not check against the user's own systems, one line each.",
    },
    needs_derek: {
      type: "array",
      items: { type: "string" },
      description: "Decisions only the user can make, and hands-off articles that look wrong, one line each. Empty when there are none.",
    },
  },
  required: ["summary", "unverified", "needs_derek"],
};

const REPORT_ONLY = `

THIS RUN IS REPORT-ONLY
The tools that change the graph and the knowledge base are switched off for this run. Do every step anyway, and in the summary say what you would have changed.
`;

const read = (name) => readFileSync(`${CONFIG}/${name}`, "utf8");
const log = (line) => console.log(`gardener: ${line}`);
const clip = (text, length) => (text.length > length ? `${text.slice(0, length)}…` : text);

function splitForDiscord(text) {
  const chunks = [""];
  for (const line of text.split("\n")) {
    for (let i = 0; i < Math.max(line.length, 1); i += DISCORD_LIMIT) {
      const part = line.slice(i, i + DISCORD_LIMIT);
      const last = chunks.length - 1;
      if (chunks[last] && chunks[last].length + 1 + part.length > DISCORD_LIMIT) chunks.push(part);
      else chunks[last] = chunks[last] ? `${chunks[last]}\n${part}` : part;
    }
  }
  return chunks.filter(Boolean);
}

// Only the user is ever mentioned, and only when asked: the summary is Claude's text.
async function post(text, mention) {
  const user = process.env.DISCORD_USER_ID;
  const chunks = splitForDiscord(mention ? `<@${user}> ${text}` : text);
  for (const [i, content] of chunks.entries()) {
    const res = await fetch(process.env.DISCORD_WEBHOOK_URL, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ content, allowed_mentions: { parse: [], users: mention && i === 0 ? [user] : [] } }),
    });
    if (!res.ok) throw new Error(`Discord answered ${res.status}`);
  }
}

function logEvent(event) {
  if (event.type === "system" && event.subtype === "init") {
    log(`model ${event.model}, ${event.tools.length} tools`);
    for (const server of event.mcp_servers) log(`MCP server ${server.name}: ${server.status}`);
  } else if (event.type === "assistant") {
    for (const block of event.message.content) {
      if (block.type === "text") log(`says: ${clip(block.text, 2000)}`);
      if (block.type === "tool_use") log(`calls ${block.name} ${clip(JSON.stringify(block.input), 1000)}`);
    }
  } else if (event.type === "user" && Array.isArray(event.message.content)) {
    for (const block of event.message.content) {
      if (block.type !== "tool_result") continue;
      const content = Array.isArray(block.content) ? block.content.map((part) => part.text ?? "").join("") : String(block.content ?? "");
      log(`${block.is_error ? "error" : "result"}: ${clip(content, 500)}`);
    }
  }
}

function runClaude(prompt, editing) {
  const args = [
    "-p",
    "--output-format=stream-json",
    "--verbose",
    "--model=opus",
    "--tools=Bash",
    "--setting-sources=",
    `--settings=${CONFIG}/settings.json`,
    "--strict-mcp-config",
    `--mcp-config=${WORK}/mcp.json`,
    "--no-session-persistence",
    `--max-turns=${MAX_TURNS}`,
    `--json-schema=${JSON.stringify(SCHEMA)}`,
  ];
  if (!editing) args.push(`--disallowedTools=${WRITE_TOOLS.join(",")}`);
  return new Promise((resolve, reject) => {
    const child = spawn("claude", args, { timeout: TIMEOUT_MS, killSignal: "SIGKILL" });
    let result;
    let failedServers = [];
    let err = "";
    createInterface({ input: child.stdout }).on("line", (line) => {
      let event;
      try {
        event = JSON.parse(line);
      } catch {
        log(`output: ${clip(line, 500)}`);
        return;
      }
      logEvent(event);
      if (event.type === "system" && event.subtype === "init") {
        failedServers = event.mcp_servers.filter((server) => server.status !== "connected").map((server) => server.name);
        if (failedServers.length) child.kill("SIGKILL");
      }
      if (event.type === "result") result = event;
    });
    child.stderr.on("data", (chunk) => (err += chunk));
    child.on("error", reject);
    child.on("close", (code, signal) => {
      if (failedServers.length) reject(new Error(`these MCP servers didn't connect: ${failedServers.join(", ")}`));
      else if (result?.subtype === "success" && result.structured_output) resolve(result);
      else if (result) reject(new Error(`Claude ended with ${result.subtype} after ${result.num_turns} turns`));
      else if (signal) reject(new Error(`Claude was stopped by ${signal}, after ${TIMEOUT_MS / 60000} minutes or at the Job's deadline`));
      else reject(new Error(`Claude exited ${code}: ${clip(err.trim().slice(-500), 500)}`));
    });
    child.stdin.end(prompt);
  });
}

function edits() {
  try {
    return Number(readFileSync(`${WORK}/edits`, "utf8"));
  } catch {
    return 0;
  }
}

function report(output, editing) {
  const lines = [
    editing
      ? `**Gardener**: ${edits()} changes this run.`
      : "**Gardener**: report-only run, nothing was changed. Edits turn on from the next run unless you object.",
    output.summary,
  ];
  if (output.unverified.length) lines.push("", "**Couldn't verify**", ...output.unverified.map((item) => `- ${item}`));
  if (output.needs_derek.length) lines.push("", "**Needs you**", ...output.needs_derek.map((item) => `- ${item}`));
  return lines.join("\n");
}

async function main() {
  const editing = read("mode").trim() === "edit";
  log(`starting a run in ${editing ? "edit" : "report-only"} mode`);
  const days = Math.floor((Date.parse(process.env.CLAUDE_TOKEN_EXPIRES) - Date.now()) / 86400000);
  log(`claude token expires in ${days} days`);

  mkdirSync(WORK, { recursive: true, mode: 0o700 });
  const mcp = read("mcp.json").replace(/\$\{(\w+)\}/g, (_, name) => {
    if (process.env[name] === undefined) throw new Error(`mcp.json names ${name}, which isn't set`);
    return JSON.stringify(process.env[name]).slice(1, -1);
  });
  writeFileSync(`${WORK}/mcp.json`, mcp, { mode: 0o600 });

  try {
    const result = await runClaude(read("prompt.md") + (editing ? "" : REPORT_ONLY), editing);
    log(`finished in ${result.num_turns} turns, ${edits()} changes`);
    const output = result.structured_output;
    await post(report(output, editing), !editing || output.needs_derek.length > 0);
    log("run succeeded");
  } catch (error) {
    log(`run failed: ${error.message}`);
    await post(`**Gardener**: the run failed: ${error.message}. Its log is in VictoriaLogs and in the gardener Job's pod in graphiti.`, true);
    process.exitCode = 1;
  }
}

await main();
