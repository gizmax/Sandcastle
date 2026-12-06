"""OPENAI_API_MODE setting -> MODEL_API_MODE for runner-openai.mjs.

The runner picks the Responses API for api.openai.com and Chat Completions
for every other base URL on its own; the setting only forces a path. These
tests pin that the default passes nothing (the runner's own choice applies),
that an explicit mode reaches the non-Claude runner, and that unknown values
fall back to "auto".
"""

from __future__ import annotations

import pytest

from sandcastle.config import Settings, settings
from sandcastle.engine.sandshore import SandshoreRuntime


def _runtime() -> SandshoreRuntime:
    runtime = SandshoreRuntime.__new__(SandshoreRuntime)
    runtime.anthropic_api_key = "sk-test"
    runtime.e2b_api_key = "e2b-test"
    runtime._sandbox_backend_type = "e2b"
    return runtime


@pytest.mark.parametrize("model", ["openai/codex", "mistral/large"])
def test_auto_passes_no_override(monkeypatch, model):
    monkeypatch.setattr(settings, "openai_api_mode", "auto")
    envs, runner_file, use_claude, _ = _runtime()._build_env({"model": model, "prompt": "x"})
    assert runner_file == "runner-openai.mjs"
    assert use_claude is False
    assert "MODEL_API_MODE" not in envs


@pytest.mark.parametrize("mode", ["responses", "chat"])
def test_explicit_mode_reaches_openai_runner(monkeypatch, mode):
    monkeypatch.setattr(settings, "openai_api_mode", mode)
    envs, runner_file, _, _ = _runtime()._build_env({"model": "mistral/large", "prompt": "x"})
    assert runner_file == "runner-openai.mjs"
    assert envs["MODEL_API_MODE"] == mode


def test_claude_runner_never_gets_the_override(monkeypatch):
    monkeypatch.setattr(settings, "openai_api_mode", "responses")
    envs, runner_file, use_claude, _ = _runtime()._build_env({"model": "sonnet", "prompt": "x"})
    assert use_claude is True
    assert runner_file == "runner.mjs"
    assert "MODEL_API_MODE" not in envs


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("RESPONSES", "responses"), (" chat ", "chat"), ("auto", "auto"), ("bogus", "auto")],
)
def test_setting_is_normalised(monkeypatch, raw, expected):
    monkeypatch.setenv("OPENAI_API_MODE", raw)
    assert Settings().openai_api_mode == expected
