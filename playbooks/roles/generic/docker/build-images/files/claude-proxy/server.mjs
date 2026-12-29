// Answers OpenAI chat completion requests by running the Claude Code CLI, so an
// app that speaks that API draws on the Claude subscription CLAUDE_CODE_OAUTH_TOKEN
// signs in to. Each request must carry API_KEY as its bearer token.
import { spawn } from "node:child_process";
import { createHash, randomUUID, timingSafeEqual } from "node:crypto";
import { createServer } from "node:http";

const PORT = Number(process.env.PORT ?? 8080);
const MODEL = process.env.CLAUDE_MODEL ?? "haiku";
const CONCURRENCY = Number(process.env.CONCURRENCY ?? 2);
const TIMEOUT_MS = Number(process.env.TIMEOUT_SECONDS ?? 300) * 1000;
const MAX_BODY = 8 * 1024 * 1024;
const USAGE_POLICY = "https://www.anthropic.com/legal/aup";
const REFUSAL = /anthropic\.com\/legal\/aup|safeguards flagged/i;
// Graphiti's serve.py drops a save whose error has this type.
const REFUSED = "usage_policy_refusal";
const NO_RETRY = { "x-should-retry": "false" };
const RETRY = { "x-should-retry": "true" };

if (!process.env.API_KEY) {
  console.error("API_KEY is not set");
  process.exit(1);
}
const digest = (value) => createHash("sha256").update(value).digest();
const KEY_DIGEST = digest(`Bearer ${process.env.API_KEY}`);
const authorized = (req) => timingSafeEqual(digest(req.headers.authorization ?? ""), KEY_DIGEST);

let running = 0;
const waiting = [];

async function acquire() {
  if (running < CONCURRENCY) {
    running++;
    return;
  }
  await new Promise((resolve) => waiting.push(resolve));
}

function release() {
  const next = waiting.shift();
  if (next) next();
  else running--;
}

function text(content) {
  if (typeof content === "string") return content;
  if (Array.isArray(content)) return content.filter((part) => part.type === "text").map((part) => part.text).join("");
  return "";
}

// Each value goes as one --flag=value word, so no prompt text can read as a flag.
function runClaude({ system, prompt, schema }) {
  const args = [
    "-p",
    "--output-format=json",
    `--model=${MODEL}`,
    "--tools=",
    "--setting-sources=",
    "--strict-mcp-config",
    "--no-session-persistence",
  ];
  if (system) args.push(`--system-prompt=${system}`);
  if (schema) args.push(`--json-schema=${JSON.stringify(schema)}`);
  return new Promise((resolve, reject) => {
    const child = spawn("claude", args, { timeout: TIMEOUT_MS, killSignal: "SIGKILL" });
    let out = "";
    let err = "";
    child.stdout.on("data", (chunk) => (out += chunk));
    child.stderr.on("data", (chunk) => (err += chunk));
    child.on("error", reject);
    child.on("close", (code, signal) => {
      try {
        resolve(JSON.parse(out));
      } catch {
        if (child.killed) reject(Object.assign(new Error(`claude ran past ${TIMEOUT_MS / 1000} s`), { status: 504 }));
        else reject(new Error(signal ? `claude was stopped by ${signal}` : `claude exited ${code}: ${err.trim().slice(-300)}`));
      }
    });
    child.stdin.end(prompt);
  });
}

async function complete(body) {
  const messages = Array.isArray(body.messages) ? body.messages : [];
  const system = messages.filter((m) => m.role === "system").map((m) => text(m.content)).join("\n\n");
  const prompt = messages.filter((m) => m.role !== "system").map((m) => text(m.content)).join("\n\n");
  const format = body.response_format ?? {};
  const schema = format.type === "json_schema" ? format.json_schema?.schema : undefined;

  await acquire();
  let result;
  try {
    result = await runClaude({ system, prompt, schema });
  } finally {
    release();
  }

  if (result.is_error || (schema && result.structured_output == null)) {
    const reply = String(result.result ?? "");
    const api = result.api_error_status;
    // Graphiti's queue, graphiti-core and the OpenAI SDK each resend a 429 or 5xx, up to 48 calls for one
    // failing request. x-should-retry sets what the SDK alone does: it resends only a reply without the
    // structured output, which often succeeds sent again. A refusal would only be flagged again, and an
    // API 4xx such as an expired token fails the same way, so those are 400s that nothing resends. Only the
    // CLI's own error text counts as a refusal: the model's reply can quote a note that mentions one.
    if (result.stop_reason === "refusal" || (result.is_error && REFUSAL.test(reply))) {
      return [400, failure(`Claude refused this under its usage policy (${USAGE_POLICY}): ${reply}`, REFUSED), NO_RETRY];
    }
    if (!result.is_error || result.subtype === "error_max_structured_output_retries") {
      return [400, failure(`Claude returned no structured output${reply && `: ${reply}`}`), RETRY];
    }
    if (api === 429) return [429, failure(reply || "Claude is rate limited"), NO_RETRY];
    if (api >= 400 && api < 500) return [400, failure(reply || `Claude API error ${api}`), NO_RETRY];
    return [502, failure(reply || "Claude returned an error"), NO_RETRY];
  }
  const usage = result.usage ?? {};
  const input = (usage.input_tokens ?? 0) + (usage.cache_creation_input_tokens ?? 0) + (usage.cache_read_input_tokens ?? 0);
  const output = usage.output_tokens ?? 0;
  return [
    200,
    {
      id: `chatcmpl-${randomUUID()}`,
      object: "chat.completion",
      created: Math.floor(Date.now() / 1000),
      model: MODEL,
      choices: [
        {
          index: 0,
          message: { role: "assistant", content: schema ? JSON.stringify(result.structured_output) : result.result },
          finish_reason: "stop",
        },
      ],
      usage: { prompt_tokens: input, completion_tokens: output, total_tokens: input + output },
    },
  ];
}

function failure(message, type = "claude_error") {
  return { error: { message: message.slice(0, 300), type } };
}

function send(res, status, body, headers = {}) {
  res.writeHead(status, { "content-type": "application/json", ...headers });
  res.end(JSON.stringify(body));
}

const server = createServer(async (req, res) => {
  if (req.method === "GET" && req.url === "/health") return send(res, 200, { ok: true });
  if (req.method !== "POST" || req.url !== "/v1/chat/completions") return send(res, 404, { error: { message: "not found" } });
  if (!authorized(req)) return send(res, 401, { error: { message: "missing or wrong API key" } });

  const chunks = [];
  let size = 0;
  for await (const chunk of req) {
    size += chunk.length;
    if (size > MAX_BODY) return send(res, 413, { error: { message: "request too large" } });
    chunks.push(chunk);
  }
  let body;
  try {
    body = JSON.parse(Buffer.concat(chunks).toString("utf8"));
  } catch {
    return send(res, 400, { error: { message: "body is not JSON" } });
  }

  const started = Date.now();
  try {
    const [status, reply, headers] = await complete(body);
    console.log(`${status} in ${Date.now() - started} ms, ${reply.usage?.total_tokens ?? 0} tokens${status === 200 ? "" : `: ${reply.error.message}`}`);
    send(res, status, reply, headers);
  } catch (error) {
    const status = error.status ?? 502;
    console.log(`${status} in ${Date.now() - started} ms: ${error.message}`);
    send(res, status, { error: { message: error.message, type: "claude_error" } }, NO_RETRY);
  }
});

server.listen(PORT, () => console.log(`listening on ${PORT}, ${CONCURRENCY} at a time, model ${MODEL}`));
