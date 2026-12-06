/**
 * runner-openai.mjs: rate-limit retries honour the server's retry hint.
 *
 * The stub answers the first request with 429 and `x-should-retry: false`, so
 * the openai SDK's own retry loop stands aside and the runner's retry decides
 * the wait. The gap between the two requests is the wait the runner chose.
 * Without a usable hint the runner backs off 1000 ms before the first retry.
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import { missingPackage, runRunner, sendJson, startStub } from "./harness.mjs";

const skip = missingPackage("openai");

function chatCompletion(model, content) {
  return {
    id: "chatcmpl-stub",
    object: "chat.completion",
    created: 1,
    model,
    choices: [{ index: 0, message: { role: "assistant", content }, finish_reason: "stop" }],
    usage: { prompt_tokens: 10, completion_tokens: 5, total_tokens: 15 },
  };
}

function rateLimitedOnce(retryHeaders) {
  return startStub((req, body, res, n) => {
    if (n === 1) {
      sendJson(
        res,
        429,
        { error: { message: "Rate limit reached", type: "requests", code: "rate_limit_exceeded" } },
        { "x-should-retry": "false", ...retryHeaders },
      );
      return;
    }
    sendJson(res, 200, chatCompletion(body.model, "after retry"));
  });
}

function env(stubUrl) {
  return {
    SANDCASTLE_REQUEST: JSON.stringify({ prompt: "hi", max_turns: 3 }),
    MODEL_API_KEY: "sk-test-not-a-real-key",
    MODEL_BASE_URL: `${stubUrl}/v1`,
    MODEL_ID: "stub-model",
  };
}

async function gapAfter429(retryHeaders) {
  const stub = await rateLimitedOnce(retryHeaders);
  try {
    const { events, stderr } = await runRunner("runner-openai.mjs", env(stub.url));
    const result = events.find((e) => e.type === "result");
    assert.ok(result, `no result; stderr: ${stderr.slice(0, 400)} events: ${JSON.stringify(events)}`);
    assert.equal(result.result, "after retry");
    assert.equal(stub.requests.length, 2);
    return stub.requests[1].at - stub.requests[0].at;
  } finally {
    await stub.close();
  }
}

test("429 with retry-after (seconds) waits as long as the server asks", { skip }, async () => {
  const gap = await gapAfter429({ "retry-after": "2" });
  assert.ok(gap >= 1900, `waited ${gap} ms, server asked for 2000 ms`);
  assert.ok(gap < 4000, `waited ${gap} ms`);
});

test("429 with retry-after-ms waits the given milliseconds instead of backing off", { skip }, async () => {
  const gap = await gapAfter429({ "retry-after-ms": "50" });
  assert.ok(gap < 800, `waited ${gap} ms, server asked for 50 ms (backoff would be 1000 ms)`);
});

test("429 with an HTTP-date retry-after is honoured", { skip }, async () => {
  // HTTP dates have one-second resolution, so ask for ~3 s and accept >= 1.5 s.
  const when = new Date(Date.now() + 3000).toUTCString();
  const gap = await gapAfter429({ "retry-after": when });
  assert.ok(gap >= 1500, `waited ${gap} ms for ${when}`);
});

test("Responses path: 429 with retry-after is honoured the same way", { skip }, async () => {
  const stub = await startStub((req, body, res, n) => {
    if (n === 1) {
      sendJson(res, 429, { error: { message: "Rate limit reached" } }, { "x-should-retry": "false", "retry-after": "2" });
      return;
    }
    sendJson(res, 200, {
      id: "resp_1",
      object: "response",
      status: "completed",
      model: body.model,
      output: [{ type: "message", id: "m1", role: "assistant", status: "completed", content: [{ type: "output_text", text: "after retry", annotations: [] }] }],
      usage: { input_tokens: 10, output_tokens: 5, total_tokens: 15 },
    });
  });
  try {
    const { events } = await runRunner("runner-openai.mjs", { ...env(stub.url), MODEL_API_MODE: "responses" });
    assert.equal(events.at(-1).result, "after retry");
    assert.deepEqual(stub.requests.map((r) => r.url), ["/v1/responses", "/v1/responses"]);
    const gap = stub.requests[1].at - stub.requests[0].at;
    assert.ok(gap >= 1900 && gap < 4000, `waited ${gap} ms`);
  } finally {
    await stub.close();
  }
});

test("429 without a hint falls back to exponential backoff", { skip }, async () => {
  const gap = await gapAfter429({});
  assert.ok(gap >= 900 && gap < 2500, `waited ${gap} ms`);
});
