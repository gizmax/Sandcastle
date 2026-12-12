/**
 * Cost caps inside the runners (request.max_budget_usd).
 *
 * The Python executor passes the step's effective cap - the smaller of the
 * step's own max_cost_usd and what remains of the run budget - as
 * max_budget_usd. These tests check what each runner does with it against a
 * stub that would let the agent loop forever: every reply asks for another
 * tool call, and every turn costs a fixed, known amount.
 *
 * Stubs only; nothing here reaches a real API.
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import { missingPackage, runRunner, sendJson, startStub } from "./harness.mjs";

const skipOpenai = missingPackage("openai");
const skipClaude = missingPackage("@anthropic-ai/claude-agent-sdk");

// A tool call the runner refuses without touching the file system.
const OUTSIDE_ROOT = '{"path":"/etc/hostname"}';

// 1,000,000 input tokens at $1 per million: every turn costs exactly $1.
const TURN_INPUT_TOKENS = 1_000_000;

function openaiEnv(stubUrl, request, extra = {}) {
  return {
    SANDCASTLE_REQUEST: JSON.stringify(request),
    MODEL_API_KEY: "sk-test-not-a-real-key",
    MODEL_BASE_URL: `${stubUrl}/v1`,
    MODEL_ID: "stub-model",
    MODEL_INPUT_PRICE: "1",
    MODEL_OUTPUT_PRICE: "0",
    STEP_TEMPERATURE: "0.2",
    MODEL_API_MODE: "chat",
    ...extra,
  };
}

function endlessChatStub() {
  return startStub((req, body, res, n) => {
    if (req.url !== "/v1/chat/completions") {
      sendJson(res, 404, { error: { message: `unexpected ${req.url}` } });
      return;
    }
    sendJson(res, 200, {
      id: `chatcmpl_${n}`,
      object: "chat.completion",
      created: 1,
      model: "stub-model",
      choices: [
        {
          index: 0,
          finish_reason: "tool_calls",
          message: {
            role: "assistant",
            content: null,
            tool_calls: [
              { id: `call_${n}`, type: "function", function: { name: "read_file", arguments: OUTSIDE_ROOT } },
            ],
          },
        },
      ],
      usage: { prompt_tokens: TURN_INPUT_TOKENS, completion_tokens: 0, total_tokens: TURN_INPUT_TOKENS },
    });
  });
}

function endlessResponsesStub() {
  return startStub((req, body, res, n) => {
    if (req.url !== "/v1/responses") {
      sendJson(res, 404, { error: { message: `unexpected ${req.url}` } });
      return;
    }
    sendJson(res, 200, {
      id: `resp_${n}`,
      object: "response",
      created_at: 1,
      status: "completed",
      model: "stub-model",
      output: [
        {
          type: "function_call",
          id: `fc_${n}`,
          call_id: `call_${n}`,
          name: "read_file",
          arguments: OUTSIDE_ROOT,
          status: "completed",
        },
      ],
      usage: {
        input_tokens: TURN_INPUT_TOKENS,
        input_tokens_details: { cached_tokens: 0 },
        output_tokens: 0,
        output_tokens_details: { reasoning_tokens: 0 },
        total_tokens: TURN_INPUT_TOKENS,
      },
    });
  });
}

function assertStoppedAtCap(events, requests, stderr, { cap, turns }) {
  assert.equal(requests.length, turns, `expected ${turns} API calls; stderr: ${stderr.slice(0, 500)}`);
  const result = events.find((e) => e.type === "result");
  assert.ok(result, `no result event: ${JSON.stringify(events).slice(0, 800)}`);
  assert.equal(result.budget_exceeded, true);
  assert.equal(result.subtype, "error_max_budget_usd");
  assert.equal(result.budget_cap_usd, cap);
  assert.equal(result.total_cost_usd, turns);
  assert.equal(result.num_turns, turns);
  assert.ok(!events.some((e) => e.type === "error"), "a budget stop is a result, not an error");
}

test("OpenAI runner (chat): stops before the call that would start past max_budget_usd", { skip: skipOpenai }, async () => {
  const stub = await endlessChatStub();
  try {
    const { events, stderr } = await runRunner(
      "runner-openai.mjs",
      openaiEnv(stub.url, { prompt: "loop", max_turns: 20, max_budget_usd: 2.5 }),
    );
    // $1, $2 (< $2.50, so a third call starts), $3 (>= $2.50, stop).
    assertStoppedAtCap(events, stub.requests, stderr, { cap: 2.5, turns: 3 });
  } finally {
    await stub.close();
  }
});

test("OpenAI runner (responses): the same cap holds on the Responses path", { skip: skipOpenai }, async () => {
  const stub = await endlessResponsesStub();
  try {
    const { events, stderr } = await runRunner(
      "runner-openai.mjs",
      openaiEnv(stub.url, { prompt: "loop", max_turns: 20, max_budget_usd: 2 }, { MODEL_API_MODE: "responses" }),
    );
    // $1, then $2 reaches the cap exactly: no third call.
    assertStoppedAtCap(events, stub.requests, stderr, { cap: 2, turns: 2 });
  } finally {
    await stub.close();
  }
});

test("OpenAI runner: without max_budget_usd only max_turns bounds the loop", { skip: skipOpenai }, async () => {
  const stub = await endlessChatStub();
  try {
    const { events } = await runRunner(
      "runner-openai.mjs",
      openaiEnv(stub.url, { prompt: "loop", max_turns: 4 }),
    );
    assert.equal(stub.requests.length, 4);
    const result = events.find((e) => e.type === "result");
    assert.equal(result.budget_exceeded, undefined);
    assert.equal(result.total_cost_usd, 4);
  } finally {
    await stub.close();
  }
});

test("OpenAI runner: a malformed max_budget_usd is ignored, not treated as zero", { skip: skipOpenai }, async () => {
  for (const bad of ["abc", -1, 0, null]) {
    const stub = await endlessChatStub();
    try {
      await runRunner("runner-openai.mjs", openaiEnv(stub.url, { prompt: "loop", max_turns: 2, max_budget_usd: bad }));
      assert.equal(stub.requests.length, 2, `max_budget_usd=${JSON.stringify(bad)}`);
    } finally {
      await stub.close();
    }
  }
});

// --- Claude runner ---------------------------------------------------------
//
// The Claude Agent SDK enforces maxBudgetUsd itself, with its own price table,
// and ends with an `error_max_budget_usd` result. The runner has to hand the
// cap over and mark that result so the Python side can tell it apart from a
// normal finish.

function endlessAnthropicStub() {
  return startStub((req, body, res, n) => {
    if (!req.url.startsWith("/v1/messages") || req.url.includes("count_tokens")) {
      sendJson(res, 200, req.url.includes("count_tokens") ? { input_tokens: 10 } : {});
      return;
    }
    const usage = {
      input_tokens: TURN_INPUT_TOKENS,
      output_tokens: 5,
      cache_creation_input_tokens: 0,
      cache_read_input_tokens: 0,
    };
    const model = body.model || "stub";
    const toolUse = { type: "tool_use", id: `toolu_${n}`, name: "Read", input: { file_path: "/nonexistent/sc-budget-test" } };
    if (!body.stream) {
      sendJson(res, 200, {
        id: `msg_${n}`,
        type: "message",
        role: "assistant",
        model,
        content: [toolUse],
        stop_reason: "tool_use",
        stop_sequence: null,
        usage,
      });
      return;
    }
    res.writeHead(200, { "content-type": "text/event-stream", "cache-control": "no-cache" });
    const ev = (type, data) => res.write(`event: ${type}\ndata: ${JSON.stringify({ type, ...data })}\n\n`);
    ev("message_start", {
      message: { id: `msg_${n}`, type: "message", role: "assistant", model, content: [], stop_reason: null, stop_sequence: null, usage: { ...usage, output_tokens: 1 } },
    });
    ev("content_block_start", { index: 0, content_block: { ...toolUse, input: {} } });
    ev("content_block_delta", { index: 0, delta: { type: "input_json_delta", partial_json: JSON.stringify(toolUse.input) } });
    ev("content_block_stop", { index: 0 });
    ev("message_delta", { delta: { stop_reason: "tool_use", stop_sequence: null }, usage: { output_tokens: 5 } });
    ev("message_stop", {});
    res.end();
  });
}

test("Claude runner: max_budget_usd reaches the SDK and the budget stop is marked", { skip: skipClaude }, async () => {
  const stub = await endlessAnthropicStub();
  try {
    const { events, stderr } = await runRunner("runner.mjs", {
      SANDCASTLE_REQUEST: JSON.stringify({ prompt: "loop", model: "sonnet", max_turns: 20, max_budget_usd: 0.5 }),
      ANTHROPIC_API_KEY: "sk-ant-test-not-a-real-key",
      ANTHROPIC_BASE_URL: stub.url,
      CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC: "1",
      MODEL_INPUT_PRICE: "1",
      MODEL_OUTPUT_PRICE: "0",
    });
    const result = events.find((e) => e.type === "result");
    assert.ok(result, `no result event; stderr: ${stderr.slice(0, 500)}; events: ${JSON.stringify(events).slice(0, 800)}`);
    assert.equal(result.subtype, "error_max_budget_usd");
    assert.equal(result.budget_exceeded, true);
    assert.equal(result.budget_cap_usd, 0.5);
    const messageCalls = stub.requests.filter((r) => r.url.startsWith("/v1/messages") && !r.url.includes("count_tokens"));
    // Each turn costs far more than the cap, so the SDK stops after the first
    // one instead of running to max_turns.
    assert.ok(messageCalls.length <= 2, `${messageCalls.length} message calls`);
    // Our own registry price (1M input tokens at $1/M per turn) is what is reported.
    assert.ok(result.total_cost_usd >= 1, `cost ${result.total_cost_usd}`);
  } finally {
    await stub.close();
  }
});
