// Claude Code runs this before each tool call that changes the graph or the knowledge base:
// node edit-cap.mjs <changes allowed per run> <hands-off article IDs, comma-separated>
import { readFileSync, writeFileSync } from "node:fs";

const COUNTER = "/tmp/gardener/edits";
const limit = Number(process.argv[2]);
const handsOff = process.argv[3].split(",");
const call = JSON.parse(readFileSync(0, "utf8"));

function deny(reason) {
  console.log(
    JSON.stringify({ hookSpecificOutput: { hookEventName: "PreToolUse", permissionDecision: "deny", permissionDecisionReason: reason } }),
  );
  process.exit(0);
}

const article = String(call.tool_input.articleId ?? "").toUpperCase();
if (call.tool_name === "mcp__youtrack__update_article" && handsOff.includes(article)) {
  deny(`${article} is hands-off. Put the change you would make in needs_derek instead.`);
}
let made = 0;
try {
  made = Number(readFileSync(COUNTER, "utf8"));
} catch {}
if (made >= limit) deny(`This run has made its ${limit} changes. Make no more; list the rest in the summary for the next run.`);
writeFileSync(COUNTER, String(made + 1));
