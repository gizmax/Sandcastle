"""Runner usage contract: what SandshoreRuntime.query takes from a runner's output.

The executor charges a step with ``SandshoreResult.total_cost_usd``, which the
runner computes from its token counts. These tests pin that the Python side
reads tokens and cost only from the runner's ``result`` event (so per-step
usage on ``assistant`` events is never added on top), and, when Node and the
runner's npm packages are available, that the real ``runner.mjs`` reports the
final streamed output count (7), not the ``message_start`` placeholder (1).

The end-to-end test needs ``node`` on PATH and SANDCASTLE_RUNNER_NODE_MODULES
pointing at a node_modules with ``@anthropic-ai/claude-agent-sdk`` (see
tests/node/harness.mjs); without them it is skipped.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from sandcastle.engine.backends import SSEEvent
from sandcastle.engine.sandshore import SandshoreRuntime

ENGINE = Path(__file__).resolve().parent.parent / "src" / "sandcastle" / "engine"
NODE_MODULES = os.environ.get("SANDCASTLE_RUNNER_NODE_MODULES", "")


def _runtime_replaying(lines: list[str]) -> SandshoreRuntime:
    """A SandshoreRuntime whose stream yields the given runner stdout lines."""
    runtime = SandshoreRuntime.__new__(SandshoreRuntime)
    runtime._metrics = AsyncMock()

    async def _stream(request, cancel_event=None):
        for line in lines:
            data = json.loads(line)
            yield SSEEvent(event=data.get("type", "message"), data=data)

    runtime.query_stream = _stream
    return runtime


async def test_tokens_and_cost_come_only_from_the_result_event():
    lines = [
        json.dumps({"type": "system", "subtype": "init"}),
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "id": "m1",
                    "content": [{"type": "text", "text": "a"}],
                    "usage": {"input_tokens": 11, "output_tokens": 1},
                },
            }
        ),
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "id": "m1",
                    "content": [{"type": "text", "text": "b"}],
                    "usage": {"input_tokens": 11, "output_tokens": 1},
                },
            }
        ),
        json.dumps(
            {
                "type": "result",
                "result": "done",
                "num_turns": 1,
                "usage": {"input_tokens": 11, "output_tokens": 7},
                "input_tokens": 11,
                "output_tokens": 7,
                "total_cost_usd": 0.000138,
            }
        ),
    ]
    result = await _runtime_replaying(lines).query({"prompt": "x"})
    assert result.input_tokens == 11
    assert result.output_tokens == 7
    assert result.total_cost_usd == pytest.approx(0.000138)
    assert result.text == "done"


class _AnthropicStub(BaseHTTPRequestHandler):
    """Streams like the Messages API: placeholder output at start, final at end."""

    def log_message(self, *args):  # keep pytest output clean
        pass

    def _json(self, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        self._json({})

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("content-length") or 0)
        try:
            req = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            req = {}
        if not self.path.startswith("/v1/messages") or "count_tokens" in self.path:
            self._json({"input_tokens": 11} if "count_tokens" in self.path else {})
            return
        usage = {
            "input_tokens": 11,
            "output_tokens": 7,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0,
        }
        model = req.get("model", "stub")
        if not req.get("stream"):
            self._json(
                {
                    "id": "msg_py_1",
                    "type": "message",
                    "role": "assistant",
                    "model": model,
                    "content": [{"type": "text", "text": "stub reply"}],
                    "stop_reason": "end_turn",
                    "stop_sequence": None,
                    "usage": usage,
                }
            )
            return
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()

        def ev(kind: str, data: dict) -> None:
            payload = json.dumps({"type": kind, **data})
            self.wfile.write(f"event: {kind}\ndata: {payload}\n\n".encode())

        ev(
            "message_start",
            {
                "message": {
                    "id": "msg_py_1",
                    "type": "message",
                    "role": "assistant",
                    "model": model,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {**usage, "output_tokens": 1},
                }
            },
        )
        ev("content_block_start", {"index": 0, "content_block": {"type": "text", "text": ""}})
        ev(
            "content_block_delta",
            {"index": 0, "delta": {"type": "text_delta", "text": "stub reply"}},
        )
        ev("content_block_stop", {"index": 0})
        ev(
            "message_delta",
            {
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": {"output_tokens": 7},
            },
        )
        ev("message_stop", {})
        self.wfile.flush()
        self.close_connection = True


_NODE = shutil.which("node")
_SDK_OK = (
    bool(NODE_MODULES)
    and (Path(NODE_MODULES) / "@anthropic-ai" / "claude-agent-sdk" / "package.json").exists()
)


@pytest.mark.skipif(
    not (_NODE and _SDK_OK),
    reason="needs node and SANDCASTLE_RUNNER_NODE_MODULES with the Agent SDK",
)
async def test_claude_runner_final_output_tokens_reach_sandshore_result():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _AnthropicStub)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    work = Path(tempfile.mkdtemp(prefix="sc-runner-py-"))
    try:
        shutil.copy(ENGINE / "runner.mjs", work / "runner.mjs")
        (work / "node_modules").symlink_to(Path(NODE_MODULES).resolve())
        (work / "home").mkdir()
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(work / "home"),
            "SANDCASTLE_REQUEST": json.dumps(
                {"prompt": "say hi", "model": "sonnet", "max_turns": 2}
            ),
            "ANTHROPIC_API_KEY": "sk-ant-test-not-a-real-key",
            "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_address[1]}",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "MODEL_INPUT_PRICE": "3",
            "MODEL_OUTPUT_PRICE": "15",
        }
        proc = subprocess.run(
            [_NODE, str(work / "runner.mjs")],
            cwd=work,
            env=env,
            capture_output=True,
            text=True,
            timeout=50,
        )
        lines = [ln for ln in proc.stdout.splitlines() if ln.strip().startswith("{")]
        assert any('"type":"result"' in ln for ln in lines), proc.stderr[-800:]
        result = await _runtime_replaying(lines).query({"prompt": "say hi"})
    finally:
        server.shutdown()
        server.server_close()
        shutil.rmtree(work, ignore_errors=True)

    assert result.input_tokens == 11
    assert result.output_tokens == 7
    assert result.total_cost_usd == pytest.approx((11 * 3 + 7 * 15) / 1_000_000)
    assert result.text == "stub reply"


class _ResponsesStub(BaseHTTPRequestHandler):
    """Responses API: a reasoning + function_call turn, then the final message."""

    bodies: list[dict] = []

    def log_message(self, *args):
        pass

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("content-length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        type(self).bodies.append({"path": self.path, **body})
        if len(type(self).bodies) == 1:
            output = [
                {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "enc-1"},
                {
                    "type": "function_call",
                    "id": "fc_1",
                    "call_id": "call_1",
                    "name": "read_file",
                    "arguments": '{"path": "/etc/hostname"}',
                    "status": "completed",
                },
            ]
        else:
            output = [
                {"type": "reasoning", "id": "rs_2", "summary": [], "encrypted_content": "enc-2"},
                {
                    "type": "message",
                    "id": "msg_2",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": "final answer", "annotations": []}],
                },
            ]
        payload = json.dumps(
            {
                "id": f"resp_{len(type(self).bodies)}",
                "object": "response",
                "status": "completed",
                "model": body.get("model"),
                "output": output,
                "usage": {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120},
            }
        ).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


_OPENAI_OK = bool(NODE_MODULES) and (Path(NODE_MODULES) / "openai" / "package.json").exists()


@pytest.mark.skipif(
    not (_NODE and _OPENAI_OK),
    reason="needs node and SANDCASTLE_RUNNER_NODE_MODULES with openai",
)
async def test_openai_runner_responses_path_result_reaches_sandshore_result():
    _ResponsesStub.bodies = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ResponsesStub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    work = Path(tempfile.mkdtemp(prefix="sc-runner-py-"))
    try:
        shutil.copy(ENGINE / "runner-openai.mjs", work / "runner-openai.mjs")
        (work / "node_modules").symlink_to(Path(NODE_MODULES).resolve())
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(work),
            "SANDCASTLE_REQUEST": json.dumps({"prompt": "inspect", "max_turns": 5}),
            "MODEL_API_KEY": "sk-test-not-a-real-key",
            "MODEL_BASE_URL": f"http://127.0.0.1:{server.server_address[1]}/v1",
            "MODEL_ID": "gpt-6.2-astra",
            "MODEL_API_MODE": "responses",
            "MODEL_INPUT_PRICE": "8",
            "MODEL_OUTPUT_PRICE": "40",
            "STEP_TEMPERATURE": "0.2",
        }
        proc = subprocess.run(
            [_NODE, str(work / "runner-openai.mjs")],
            cwd=work,
            env=env,
            capture_output=True,
            text=True,
            timeout=50,
        )
        lines = [ln for ln in proc.stdout.splitlines() if ln.strip().startswith("{")]
        assert any('"type":"result"' in ln for ln in lines), proc.stderr[-800:]
        result = await _runtime_replaying(lines).query({"prompt": "inspect"})
    finally:
        server.shutdown()
        server.server_close()
        shutil.rmtree(work, ignore_errors=True)

    bodies = _ResponsesStub.bodies
    assert [b["path"] for b in bodies] == ["/v1/responses", "/v1/responses"]
    assert bodies[1]["input"][1]["encrypted_content"] == "enc-1"
    assert bodies[1]["input"][3]["type"] == "function_call_output"
    assert result.text == "final answer"
    assert result.num_turns == 2
    assert result.total_cost_usd == pytest.approx((200 * 8 + 40 * 40) / 1_000_000)
    # The OpenAI runner reports cost only; token fields stay at their defaults,
    # as they did before the Responses path existed.
    assert (result.input_tokens, result.output_tokens) == (0, 0)
