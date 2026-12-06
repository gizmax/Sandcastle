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
