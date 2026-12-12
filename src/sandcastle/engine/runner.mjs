/**
 * Sandcastle runner - executes Claude Agent SDK inside E2B sandbox.
 * Reads request from SANDCASTLE_REQUEST env var, streams JSON events to stdout.
 *
 * Reads token usage from the result message (falling back to per-step input
 * tokens) and calculates cost using MODEL_INPUT_PRICE / MODEL_OUTPUT_PRICE
 * env vars (USD per 1M tokens).
 */
import { query } from "@anthropic-ai/claude-agent-sdk";

// --- Emit helper ---

function emit(event) {
    process.stdout.write(JSON.stringify(event) + "\n");
}

// --- Parse and validate request ---

if (!process.env.SANDCASTLE_REQUEST) {
    emit({ type: "error", error: "SANDCASTLE_REQUEST env var is not set" });
    process.exit(1);
}

let request;
try {
    request = JSON.parse(process.env.SANDCASTLE_REQUEST);
} catch (err) {
    emit({ type: "error", error: `Failed to parse SANDCASTLE_REQUEST: ${err.message}` });
    process.exit(1);
}

if (!request.prompt || typeof request.prompt !== "string") {
    emit({ type: "error", error: "SANDCASTLE_REQUEST must contain a non-empty 'prompt' string" });
    process.exit(1);
}

// --- Setup ---

// Validate max_turns to prevent unbounded execution
const rawMaxTurns = parseInt(request.max_turns, 10);
const maxTurns = (Number.isFinite(rawMaxTurns) && rawMaxTurns > 0)
    ? Math.min(rawMaxTurns, 200)
    : 10;

const options = {
    allowedTools: ["Bash", "Read", "Write", "Edit", "Glob", "Grep"],
    permissionMode: "bypassPermissions",
    model: request.model || "sonnet",
    maxTurns,
};
// Pin a low sampling temperature for deterministic step output (best-effort —
// honoured by SDKs that expose it). Default 0.2; per-request override wins.
const _stepTemp = process.env.STEP_TEMPERATURE
    ? parseFloat(process.env.STEP_TEMPERATURE)
    : 0.2;
if (Number.isFinite(_stepTemp)) options.temperature = _stepTemp;
if (request.output_format) options.outputFormat = request.output_format;
// Cost cap set by the executor (the smaller of the step's max_cost_usd and what
// remains of the run budget). The SDK enforces it between turns with its own
// price table and ends with an `error_max_budget_usd` result. Anything that is
// not a finite positive number means "no cap".
const rawBudget = Number(request.max_budget_usd);
const maxBudgetUsd = (request.max_budget_usd !== null
    && request.max_budget_usd !== undefined
    && Number.isFinite(rawBudget) && rawBudget > 0)
    ? rawBudget
    : null;
if (maxBudgetUsd !== null) options.maxBudgetUsd = maxBudgetUsd;
if (request.timeout) options.timeoutMs = request.timeout * 1000;

// --- Pricing helpers ---

const inputPrice = parseFloat(process.env.MODEL_INPUT_PRICE || "0") / 1_000_000;
const outputPrice = parseFloat(process.env.MODEL_OUTPUT_PRICE || "0") / 1_000_000;

let totalInputTokens = 0;
let totalOutputTokens = 0;

// Token accounting follows https://code.claude.com/docs/en/agent-sdk/cost-tracking
// - An assistant message's usage.output_tokens is the placeholder the API
//   reported at message_start, not the final count, so it is never summed.
// - The result message carries the cumulative totals; modelUsage covers the
//   whole tree (subagents included), usage only the top-level loop.
// - Per-step input tokens (counted once per API message id, main loop only)
//   are kept as the fallback for a result whose totals are zeroed (session
//   crash); output tokens cannot be recovered from per-step usage.
const countedMessageIds = new Set();

function trackUsage(message) {
    if (message.parent_tool_use_id) return;
    const usage = message.message?.usage;
    if (!usage) return;
    const id = message.message?.id;
    if (id) {
        if (countedMessageIds.has(id)) return;
        countedMessageIds.add(id);
    }
    totalInputTokens += usage.input_tokens || 0;
}

function applyResultUsage(result) {
    let input = 0;
    let output = 0;
    const perModel = Object.values(result.modelUsage || {});
    if (perModel.length > 0) {
        for (const m of perModel) {
            input += m?.inputTokens || 0;
            output += m?.outputTokens || 0;
        }
    } else if (result.usage) {
        input = result.usage.input_tokens || 0;
        output = result.usage.output_tokens || 0;
    }
    if (input > 0 || output > 0) {
        totalInputTokens = input;
        totalOutputTokens = output;
    }
}

function totalCost() {
    return totalInputTokens * inputPrice + totalOutputTokens * outputPrice;
}

// --- Unhandled rejection safety net ---

process.on("unhandledRejection", (err) => {
    emit({ type: "error", error: `Unhandled rejection: ${err?.message || err}` });
    process.exit(1);
});

// --- Main loop ---

try {
    for await (const message of query({
        prompt: request.prompt,
        options,
    })) {
        if (message.type === "assistant") {
            trackUsage(message);
        }

        if (message.type === "result") {
            applyResultUsage(message);
            // Override cost with our own calculation based on registry pricing
            const cost = totalCost();
            const patched = {
                ...message,
                total_cost_usd: cost > 0 ? cost : (message.total_cost_usd || 0),
                input_tokens: totalInputTokens,
                output_tokens: totalOutputTokens,
            };
            if (message.subtype === "error_max_budget_usd") {
                patched.budget_exceeded = true;
                patched.budget_cap_usd = maxBudgetUsd;
            }
            emit(patched);
        } else {
            emit(message);
        }
    }
} catch (err) {
    emit({ type: "error", error: `Runner error: ${err?.message || String(err)}` });
    process.exit(1);
}
