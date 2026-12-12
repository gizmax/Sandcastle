/**
 * runner-openai.mjs: Responses API path for OpenAI's own API, Chat Completions
 * path for OpenAI-compatible providers.
 *
 * Stubs only; nothing here reaches a real API. The auto-selection test points
 * the runner at https://api.openai.com/v1 but routes Node's fetch through a
 * local proxy (NODE_USE_ENV_PROXY) that refuses every CONNECT, so the request
 * never leaves the machine.
 */
import assert from "node:assert/strict";
import http from "node:http";
import { test } from "node:test";

import { missingPackage, runRunner, sendJson, startStub } from "./harness.mjs";

const skip = missingPackage("openai");

const TOOL_NAMES = ["bash", "read_file", "write_file"];

function baseEnv(stubUrl, request, extra = {}) {
  return {
    SANDCASTLE_REQUEST: JSON.stringify(request),
    MODEL_API_KEY: "sk-test-not-a-real-key",
    MODEL_BASE_URL: `${stubUrl}/v1`,
    MODEL_ID: "gpt-6.2-astra",
    MODEL_INPUT_PRICE: "8",
    MODEL_OUTPUT_PRICE: "40",
    STEP_TEMPERATURE: "0.2",
    ...extra,
  };
}

function response(id, output, usage) {
  return {
    id,
    object: "response",
    created_at: 1,
    status: "completed",
    model: "gpt-6.2-astra",
    output,
    usage: {
      input_tokens: usage[0],
      input_tokens_details: { cached_tokens: 0 },
      output_tokens: usage[1],
      output_tokens_details: { reasoning_tokens: 3 },
      total_tokens: usage[0] + usage[1],
    },
  };
}

const reasoning = (n) => ({ type: "reasoning", id: `rs_${n}`, summary: [], encrypted_content: `enc-${n}` });

// Turn 1: reasoning + a valid call (read_file outside the sandbox root, which
// the runner refuses without touching the file system).
// Turn 2: reasoning + a call with malformed JSON arguments.
// Turn 3: reasoning + the final message.
const RESPONSES_SCRIPT = [
  response(
    "resp_1",
    [
      reasoning(1),
      {
        type: "function_call",
        id: "fc_1",
        call_id: "call_1",
        name: "read_file",
        arguments: '{"path":"/etc/hostname"}',
        status: "completed",
        created_by: "stub",
      },
    ],
    [100, 20],
  ),
  response(
    "resp_2",
    [reasoning(2), { type: "function_call", id: "fc_2", call_id: "call_2", name: "bash", arguments: "{not json", status: "completed" }],
    [150, 30],
  ),
  response(
    "resp_3",
    [
      reasoning(3),
      {
        type: "message",
        id: "msg_3",
        role: "assistant",
        status: "completed",
        content: [{ type: "output_text", text: "final answer", annotations: [] }],
      },
    ],
    [200, 40],
  ),
];

function responsesStub(script = RESPONSES_SCRIPT) {
  return startStub((req, body, res, n) => {
    if (req.url !== "/v1/responses") {
      sendJson(res, 404, { error: { message: `unexpected ${req.method} ${req.url}` } });
      return;
    }
    sendJson(res, 200, script[Math.min(n, script.length) - 1]);
  });
}

test("Responses path: multi-turn tool loop replays reasoning items and tool outputs in order", { skip }, async () => {
  const stub = await responsesStub();
  try {
    const { events, stderr } = await runRunner(
      "runner-openai.mjs",
      baseEnv(stub.url, { prompt: "inspect", max_turns: 5 }, { MODEL_API_MODE: "responses" }),
    );
    assert.deepEqual(
      stub.requests.map((r) => r.url),
      ["/v1/responses", "/v1/responses", "/v1/responses"],
      stderr,
    );
    const [r1, r2, r3] = stub.requests.map((r) => r.body);

    for (const body of [r1, r2, r3]) {
      assert.equal(body.model, "gpt-6.2-astra");
      assert.equal(body.store, false);
      assert.equal(body.tool_choice, "auto");
      assert.equal("temperature" in body, false, "no temperature on the Responses path");
      assert.equal("messages" in body, false);
      assert.equal("previous_response_id" in body, false);
      assert.deepEqual(
        body.tools.map((t) => [t.type, t.name, t.strict]),
        TOOL_NAMES.map((name) => ["function", name, false]),
      );
    }

    assert.deepEqual(r1.input, [{ role: "user", content: "inspect" }]);

    // Turn 2 input: prompt, then turn-1 output as returned (created_by
    // stripped), then the tool result.
    assert.deepEqual(r2.input.slice(0, 3), [
      { role: "user", content: "inspect" },
      { type: "reasoning", id: "rs_1", summary: [], encrypted_content: "enc-1" },
      { type: "function_call", id: "fc_1", call_id: "call_1", name: "read_file", arguments: '{"path":"/etc/hostname"}', status: "completed" },
    ]);
    assert.equal(r2.input.length, 4);
    assert.equal(r2.input[3].type, "function_call_output");
    assert.equal(r2.input[3].call_id, "call_1");
    assert.match(r2.input[3].output, /outside sandbox root/);

    // Turn 3 input keeps everything from turn 2 unchanged (no prefix edits)
    // and appends turn-2 output plus the parse-error tool result.
    assert.deepEqual(r3.input.slice(0, 4), r2.input);
    assert.deepEqual(
      r3.input.slice(4).map((i) => [i.type, i.id ?? i.call_id]),
      [
        ["reasoning", "rs_2"],
        ["function_call", "fc_2"],
        ["function_call_output", "call_2"],
      ],
    );
    assert.equal(r3.input[4].encrypted_content, "enc-2");
    assert.equal(r3.input[6].output, "Error: Could not parse tool arguments as JSON: {not json");

    // Emitted events: same protocol as the chat path.
    assert.deepEqual(
      events.map((e) => e.type),
      ["system", "tool_use", "tool_use", "assistant", "result"],
    );
    assert.equal(events[0].message, "Starting OpenAI agent (model=gpt-6.2-astra, api=responses)");
    assert.equal(events[1].tool, "read_file");
    assert.deepEqual(events[1].args, { path: "/etc/hostname" });
    assert.deepEqual(events[2], {
      type: "tool_use",
      tool: "bash",
      args: {},
      result: "Error: Could not parse tool arguments as JSON: {not json",
    });
    assert.deepEqual(events[3], { type: "assistant", content: [{ type: "text", text: "final answer" }] });
    const result = events[4];
    assert.deepEqual(Object.keys(result).sort(), ["num_turns", "result", "total_cost_usd", "type"]);
    assert.equal(result.result, "final answer");
    assert.equal(result.num_turns, 3);
    // input 450 * $8/M + output 90 * $40/M
    assert.ok(Math.abs(result.total_cost_usd - (450 * 8 + 90 * 40) / 1_000_000) < 1e-12, String(result.total_cost_usd));
  } finally {
    await stub.close();
  }
});

test("Responses path: max_turns stops the loop with the same result shape", { skip }, async () => {
  const stub = await responsesStub();
  try {
    const { events } = await runRunner(
      "runner-openai.mjs",
      baseEnv(stub.url, { prompt: "inspect", max_turns: 1 }, { MODEL_API_MODE: "responses" }),
    );
    assert.equal(stub.requests.length, 1);
    const { total_cost_usd: cost, ...rest } = events.at(-1);
    assert.deepEqual(rest, { type: "result", result: "", num_turns: 1 });
    assert.ok(Math.abs(cost - (100 * 8 + 20 * 40) / 1_000_000) < 1e-12, String(cost));
  } finally {
    await stub.close();
  }
});

test("Responses path: the history cap never splits a call from its reasoning or output", { skip }, async () => {
  const toolTurns = 35; // 3 input items per turn, so the 80-item cap is crossed
  const script = [];
  for (let i = 1; i <= toolTurns; i++) {
    script.push(
      response(
        `resp_${i}`,
        [reasoning(i), { type: "function_call", id: `fc_${i}`, call_id: `call_${i}`, name: "read_file", arguments: '{"path":"/etc/x"}', status: "completed" }],
        [1, 1],
      ),
    );
  }
  script.push(response("resp_end", [{ type: "message", id: "m_end", role: "assistant", status: "completed", content: [{ type: "output_text", text: "done", annotations: [] }] }], [1, 1]));
  const stub = await responsesStub(script);
  try {
    const { events } = await runRunner(
      "runner-openai.mjs",
      baseEnv(stub.url, { prompt: "loop", max_turns: 50 }, { MODEL_API_MODE: "responses" }),
    );
    assert.equal(events.at(-1).result, "done");
    assert.equal(events.at(-1).num_turns, toolTurns + 1);
    let trimmed = false;
    for (const { body } of stub.requests) {
      const input = body.input;
      assert.ok(input.length <= 80, `input has ${input.length} items`);
      assert.deepEqual(input[0], { role: "user", content: "loop" });
      if (input.length > 1) assert.equal(input[1].type, "reasoning", "history resumes at a response boundary");
      if (input.length > 1 && input[1].id !== "rs_1") trimmed = true;
      for (let k = 1; k < input.length; k++) {
        if (input[k].type === "function_call") {
          assert.equal(input[k - 1].type, "reasoning");
          assert.equal(input[k - 1].id, input[k].id.replace("fc_", "rs_"));
          assert.equal(input[k + 1]?.call_id, input[k].call_id);
        }
        if (input[k].type === "function_call_output") assert.equal(input[k - 1].call_id, input[k].call_id);
      }
    }
    assert.ok(trimmed, "the cap was exercised");
  } finally {
    await stub.close();
  }
});

test("Responses path: an API error surfaces as the same error event", { skip }, async () => {
  const stub = await startStub((req, body, res) =>
    sendJson(res, 400, { error: { message: "Unsupported parameter: 'x'", type: "invalid_request_error" } }),
  );
  try {
    const { events } = await runRunner(
      "runner-openai.mjs",
      baseEnv(stub.url, { prompt: "inspect", max_turns: 3 }, { MODEL_API_MODE: "responses" }),
    );
    const error = events.find((e) => e.type === "error");
    assert.match(error.error, /^API call failed: 400 /);
    assert.deepEqual(events.at(-1), { type: "result", result: "", total_cost_usd: 0, num_turns: 1 });
  } finally {
    await stub.close();
  }
});

// --- Chat Completions path (OpenAI-compatible providers) ---

function chatStub() {
  return startStub((req, body, res, n) => {
    if (req.url !== "/v1/chat/completions") {
      sendJson(res, 404, { error: { message: `unexpected ${req.method} ${req.url}` } });
      return;
    }
    const message =
      n === 1
        ? {
            role: "assistant",
            content: null,
            tool_calls: [{ id: "c1", type: "function", function: { name: "read_file", arguments: '{"path":"/etc/hostname"}' } }],
          }
        : { role: "assistant", content: "final answer" };
    sendJson(res, 200, {
      id: `chatcmpl-${n}`,
      object: "chat.completion",
      created: 1,
      model: body.model,
      choices: [{ index: 0, message, finish_reason: n === 1 ? "tool_calls" : "stop" }],
      usage: { prompt_tokens: 10, completion_tokens: 5, total_tokens: 15 },
    });
  });
}

const CHAT_TOOLS = [
  {
    type: "function",
    function: {
      name: "bash",
      description: "Execute a bash command and return stdout/stderr.",
      parameters: {
        type: "object",
        properties: { command: { type: "string", description: "The bash command to execute." } },
        required: ["command"],
      },
    },
  },
  {
    type: "function",
    function: {
      name: "read_file",
      description: "Read the contents of a file.",
      parameters: {
        type: "object",
        properties: { path: { type: "string", description: "Absolute file path to read." } },
        required: ["path"],
      },
    },
  },
  {
    type: "function",
    function: {
      name: "write_file",
      description: "Write content to a file, creating directories as needed.",
      parameters: {
        type: "object",
        properties: {
          path: { type: "string", description: "Absolute file path to write." },
          content: { type: "string", description: "Content to write." },
        },
        required: ["path", "content"],
      },
    },
  },
];

for (const [label, extra] of [
  ["auto (compatible base URL)", {}],
  ["forced with MODEL_API_MODE=chat", { MODEL_API_MODE: "chat" }],
]) {
  test(`Chat Completions path, ${label}: requests and events are unchanged`, { skip }, async () => {
    const stub = await chatStub();
    try {
      const { events } = await runRunner(
        "runner-openai.mjs",
        baseEnv(stub.url, { prompt: "inspect", max_turns: 5 }, { MODEL_ID: "mistral-large-latest", ...extra }),
      );
      assert.deepEqual(stub.requests.map((r) => r.url), ["/v1/chat/completions", "/v1/chat/completions"]);
      const [b1, b2] = stub.requests.map((r) => r.body);
      assert.deepEqual(b1, {
        model: "mistral-large-latest",
        messages: [{ role: "user", content: "inspect" }],
        tools: CHAT_TOOLS,
        tool_choice: "auto",
        temperature: 0.2,
      });
      assert.deepEqual(Object.keys(b2), ["model", "messages", "tools", "tool_choice", "temperature"]);
      assert.deepEqual(b2.messages.slice(0, 2), [
        { role: "user", content: "inspect" },
        {
          role: "assistant",
          content: null,
          tool_calls: [{ id: "c1", type: "function", function: { name: "read_file", arguments: '{"path":"/etc/hostname"}' } }],
        },
      ]);
      assert.equal(b2.messages[2].role, "tool");
      assert.equal(b2.messages[2].tool_call_id, "c1");
      assert.match(b2.messages[2].content, /outside sandbox root/);

      assert.deepEqual(events[0], { type: "system", message: "Starting OpenAI-compatible agent (model=mistral-large-latest)" });
      assert.equal(events[1].type, "tool_use");
      assert.deepEqual(events.slice(2), [
        { type: "assistant", content: [{ type: "text", text: "final answer" }] },
        { type: "result", result: "final answer", total_cost_usd: (20 * 8 + 10 * 40) / 1_000_000, num_turns: 2 },
      ]);
    } finally {
      await stub.close();
    }
  });
}

// --- Auto-selection for OpenAI's own host, confined to a local proxy ---

async function refusingProxy() {
  const connects = [];
  const server = http.createServer((req, res) => {
    connects.push(`HTTP ${req.url}`);
    res.writeHead(502);
    res.end();
  });
  server.on("connect", (req, socket) => {
    connects.push(req.url);
    socket.end("HTTP/1.1 502 Bad Gateway\r\n\r\n");
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  return { url: `http://127.0.0.1:${server.address().port}`, connects, close: () => new Promise((r) => server.close(r)) };
}

const [nodeMajor] = process.versions.node.split(".").map(Number);
const proxySkip = skip || (nodeMajor < 24 ? "NODE_USE_ENV_PROXY needs Node 24+" : false);

for (const [label, extra, expected] of [
  ["auto", {}, "Starting OpenAI agent (model=gpt-6.2-astra, api=responses)"],
  ["forced chat", { MODEL_API_MODE: "chat" }, "Starting OpenAI-compatible agent (model=gpt-6.2-astra)"],
]) {
  test(`api.openai.com base URL, ${label}: picks the expected path`, { skip: proxySkip }, async () => {
    const proxy = await refusingProxy();
    try {
      const { events } = await runRunner("runner-openai.mjs", {
        ...baseEnv("unused", { prompt: "inspect", max_turns: 1 }, extra),
        MODEL_BASE_URL: "https://api.openai.com/v1",
        NODE_USE_ENV_PROXY: "1",
        HTTPS_PROXY: proxy.url,
        HTTP_PROXY: proxy.url,
        NO_PROXY: "",
      });
      assert.equal(events[0].message, expected);
      assert.ok(proxy.connects.length > 0, "request went through the local proxy");
      assert.ok(proxy.connects.every((c) => c === "api.openai.com:443"), JSON.stringify(proxy.connects));
      assert.equal(events.find((e) => e.type === "error")?.error.startsWith("API call failed:"), true);
    } finally {
      await proxy.close();
    }
  });
}
