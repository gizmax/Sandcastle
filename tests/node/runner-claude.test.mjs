/**
 * runner.mjs (Claude Agent SDK) against a stub Messages API.
 *
 * The stub streams the way the Messages API does: `message_start` carries a
 * placeholder output count (1) and `message_delta` at the end of the stream
 * carries the real one (7). The runner must report the final count, which the
 * SDK puts on the result message.
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import { missingPackage, runRunner, sendJson, startStub } from "./harness.mjs";

const skip = missingPackage("@anthropic-ai/claude-agent-sdk");

function anthropicStub({ input = 11, placeholderOutput = 1, finalOutput = 7 } = {}) {
  return startStub((req, body, res) => {
    if (!req.url.startsWith("/v1/messages") || req.url.includes("count_tokens")) {
      sendJson(res, 200, req.url.includes("count_tokens") ? { input_tokens: input } : {});
      return;
    }
    const usage = {
      input_tokens: input,
      output_tokens: finalOutput,
      cache_creation_input_tokens: 0,
      cache_read_input_tokens: 0,
    };
    const model = body.model || "stub";
    if (!body.stream) {
      sendJson(res, 200, {
        id: "msg_stub_1",
        type: "message",
        role: "assistant",
        model,
        content: [{ type: "text", text: "stub reply" }],
        stop_reason: "end_turn",
        stop_sequence: null,
        usage,
      });
      return;
    }
    res.writeHead(200, { "content-type": "text/event-stream", "cache-control": "no-cache" });
    const ev = (type, data) => res.write(`event: ${type}\ndata: ${JSON.stringify({ type, ...data })}\n\n`);
    ev("message_start", {
      message: {
        id: "msg_stub_1",
        type: "message",
        role: "assistant",
        model,
        content: [],
        stop_reason: null,
        stop_sequence: null,
        usage: { ...usage, output_tokens: placeholderOutput },
      },
    });
    ev("content_block_start", { index: 0, content_block: { type: "text", text: "" } });
    ev("content_block_delta", { index: 0, delta: { type: "text_delta", text: "stub reply" } });
    ev("content_block_stop", { index: 0 });
    ev("message_delta", { delta: { stop_reason: "end_turn", stop_sequence: null }, usage: { output_tokens: finalOutput } });
    ev("message_stop", {});
    res.end();
  });
}

function claudeEnv(stubUrl, extra = {}) {
  return {
    SANDCASTLE_REQUEST: JSON.stringify({ prompt: "say hi", model: "sonnet", max_turns: 2 }),
    ANTHROPIC_API_KEY: "sk-ant-test-not-a-real-key",
    ANTHROPIC_BASE_URL: stubUrl,
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC: "1",
    MODEL_INPUT_PRICE: "3",
    MODEL_OUTPUT_PRICE: "15",
    ...extra,
  };
}

test("result reports the final streamed output tokens, not the message_start placeholder", { skip }, async () => {
  const stub = await anthropicStub();
  try {
    const { events, stderr } = await runRunner("runner.mjs", claudeEnv(stub.url));
    const result = events.find((e) => e.type === "result");
    assert.ok(result, `no result event; stderr: ${stderr.slice(0, 500)}; events: ${JSON.stringify(events).slice(0, 800)}`);
    // The per-step assistant message still carries the placeholder; the
    // runner must not use it.
    const assistant = events.find((e) => e.type === "assistant");
    assert.equal(assistant?.message?.usage?.output_tokens, 1, "stub should produce the placeholder on the assistant message");
    assert.equal(result.input_tokens, 11);
    assert.equal(result.output_tokens, 7);
    // Cost is computed from registry prices: 11 * 3/1M + 7 * 15/1M.
    assert.ok(Math.abs(result.total_cost_usd - (11 * 3 + 7 * 15) / 1_000_000) < 1e-12, `cost ${result.total_cost_usd}`);
    assert.equal(result.result, "stub reply");
  } finally {
    await stub.close();
  }
});

test("without registry prices the SDK estimate is passed through and tokens are still final", { skip }, async () => {
  const stub = await anthropicStub();
  try {
    const { events } = await runRunner("runner.mjs", claudeEnv(stub.url, { MODEL_INPUT_PRICE: "0", MODEL_OUTPUT_PRICE: "0" }));
    const result = events.find((e) => e.type === "result");
    assert.ok(result);
    assert.equal(result.output_tokens, 7);
    assert.ok(result.total_cost_usd > 0, "falls back to the SDK's own total_cost_usd");
  } finally {
    await stub.close();
  }
});
