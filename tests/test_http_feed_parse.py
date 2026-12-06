"""http_config.parse: feed and http_config.max_chars."""

from __future__ import annotations

from sandcastle.engine.dag import parse_yaml_string, validate
from sandcastle.engine.executor import _parse_feed, _truncated_text_output

RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>News &amp; more</title>
<item><title>BTL launches &lt;b&gt;AI&lt;/b&gt; EKG</title><link>https://ex.cz/a</link>
<pubDate>Mon, 13 Oct 2026 08:00:00 GMT</pubDate><source url="https://ex.cz">Ex</source>
<description>&lt;a href="x"&gt;Story&lt;/a&gt; text</description></item>
<item><title>Second</title><link>https://ex.cz/b</link></item>
</channel></rss>"""

ATOM = """<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><title>A</title>
<entry><title>Atom one</title><link rel="alternate" href="https://ex.cz/atom"/>
<updated>2026-10-13T08:00:00Z</updated><summary>Sum</summary></entry></feed>"""

BOMB = """<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">
<!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;">]><rss><channel><title>&lol2;</title></channel></rss>"""


def test_rss_items_are_flattened_and_stripped():
    out = _parse_feed(RSS, "s")
    assert out["title"] == "News & more"
    assert out["count"] == 2
    first = out["items"][0]
    assert first == {
        "title": "BTL launches AI EKG",
        "link": "https://ex.cz/a",
        "published": "Mon, 13 Oct 2026 08:00:00 GMT",
        "source": "Ex",
        "summary": "Story text",
    }
    assert out["items"][1]["published"] == ""


def test_atom_entries_use_alternate_link():
    out = _parse_feed(ATOM, "s")
    assert out["items"] == [{
        "title": "Atom one",
        "link": "https://ex.cz/atom",
        "published": "2026-10-13T08:00:00Z",
        "source": "",
        "summary": "Sum",
    }]


def test_not_a_feed_returns_error_not_exception():
    out = _parse_feed("<html><body>nope", "s")
    assert out["items"] == [] and out["count"] == 0 and "error" in out


def test_entity_expansion_is_refused():
    out = _parse_feed(BOMB, "s")
    assert out["items"] == [] and "error" in out


class _Resp:
    status_code = 200

    def __init__(self, text: str):
        self.text = text


def test_max_chars_caps_text_and_flags_truncation():
    assert _truncated_text_output(_Resp("x" * 20), 10, "s") == {
        "status_code": 200, "text": "x" * 10, "_truncated": True,
    }
    assert _truncated_text_output(_Resp("abc"), 10, "s")["_truncated"] is False


def _wf(http_config: str) -> str:
    return f"""
name: t
steps:
  - id: f
    type: http
    http_config:
      url: https://ex.cz/rss
{http_config}
"""


def test_validation_accepts_feed_and_rejects_unknown_parse_mode():
    assert validate(parse_yaml_string(_wf("      parse: feed\n      max_chars: 20000"))) == []
    errors = validate(parse_yaml_string(_wf("      parse: xml")))
    assert any("http_config.parse" in e for e in errors)
    errors = validate(parse_yaml_string(_wf("      max_chars: 0")))
    assert any("max_chars" in e for e in errors)


def test_defaults_keep_todays_behaviour():
    step = parse_yaml_string(_wf("")).steps[0]
    assert step.http_config.parse == "" and step.http_config.max_chars == 5000


def test_claude_sampling_only_sent_to_models_that_accept_it():
    from sandcastle.engine.executor import _claude_accepts_sampling

    for model in ("claude-haiku-4-5", "claude-sonnet-4-6", "claude-opus-4-6",
                  "claude-3-5-sonnet-20241022"):
        assert _claude_accepts_sampling(model), model
    for model in ("claude-opus-4-7", "claude-opus-4-8", "claude-sonnet-5", "claude-sonnet-5-5",
                  "claude-opus-5", "claude-opus-5-5", "claude-haiku-5-5", "claude-fable-5-1"):
        assert not _claude_accepts_sampling(model), model


def test_claude_response_text_skips_thinking_blocks():
    from sandcastle.engine.providers import claude_response_text

    data = {"content": [{"type": "thinking", "thinking": ""},
                        {"type": "text", "text": "Hello"}, {"type": "text", "text": " world"}]}
    assert claude_response_text(data) == "Hello world"
    import pytest

    with pytest.raises(KeyError):
        claude_response_text({"content": [{"type": "thinking", "thinking": ""}]})


def test_claude_aliases_resolve_to_real_model_ids():
    from sandcastle.engine.providers import claude_api_model_id

    assert claude_api_model_id("sonnet") == "claude-sonnet-5-5"
    assert claude_api_model_id("haiku") == "claude-haiku-5-5"
    assert claude_api_model_id("opus") == "claude-opus-5-5"
    assert claude_api_model_id("claude-opus-4-6") == "claude-opus-4-6"


def test_max_parallel_parses_and_validates():
    wf = parse_yaml_string(_wf("").replace("    type: http\n", "    type: http\n    max_parallel: 3\n"))
    assert wf.steps[0].max_parallel == 3 and validate(wf) == []
    bad = parse_yaml_string(_wf("").replace("    type: http\n", "    type: http\n    max_parallel: -1\n"))
    assert any("max_parallel" in e for e in validate(bad))


async def test_fan_out_respects_max_parallel(monkeypatch):
    import asyncio

    from sandcastle.engine import executor
    from sandcastle.engine.executor import StepResult

    running = 0
    peak = 0

    async def fake(step, ctx, *a, **kw):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1
        return StepResult(step_id=step.id, status="completed", output=kw.get("parallel_index"))

    monkeypatch.setattr(executor, "execute_step_with_retry", fake)
    wf = parse_yaml_string("""
name: t
steps:
  - id: f
    type: transform
    parallel_over: "input.xs"
    max_parallel: 2
    transform_config: {template: "x"}
""")
    ctx = executor.RunContext(run_id="r", input={"xs": list(range(7))})
    await executor._prepare_and_run_step("f", wf, ctx, None, None, [], None, 0)
    assert peak == 2
    assert ctx.step_outputs["f"] == list(range(7))


def _feed_step(fail_on_error: bool):
    from sandcastle.engine.dag import HttpConfig, StepDefinition

    return StepDefinition(
        id="feed", type="http", timeout=30,
        http_config=HttpConfig(url="https://news.example.test/rss", parse="feed",
                               fail_on_error=fail_on_error),
    )


async def _run_feed_step(body: str, fail_on_error: bool = True):
    from unittest.mock import AsyncMock, MagicMock, patch

    from sandcastle.engine.executor import RunContext, _execute_http_step

    response = MagicMock()
    response.status_code = 200
    response.text = body
    response.reason_phrase = "OK"
    client = AsyncMock()
    client.__aenter__.return_value = client
    client.__aexit__.return_value = False
    client.request.return_value = response
    with patch("httpx.AsyncClient", return_value=client):
        return await _execute_http_step(
            _feed_step(fail_on_error), RunContext(run_id="r", input={}, step_outputs={})
        )


async def test_feed_step_returns_items():
    result = await _run_feed_step(RSS)
    assert result.status == "completed"
    assert result.output["count"] == 2 and result.output["status_code"] == 200


async def test_empty_feed_body_fails_retryably_unless_opted_out():
    result = await _run_feed_step("")
    assert result.status == "failed" and result.retryable
    passthrough = await _run_feed_step("", fail_on_error=False)
    assert passthrough.status == "completed" and passthrough.output["items"] == []


def test_claude_sampling_reads_dated_and_prefixed_ids():
    from sandcastle.engine.executor import _claude_accepts_sampling

    for model in ("claude-sonnet-4-20250514", "claude-opus-4-1-20250805",
                  "claude-sonnet-4-5-20250929", "us.anthropic.claude-sonnet-4-5",
                  "anthropic.claude-haiku-4-5-20251001-v1:0", "claude-sonnet-4-5@20250929",
                  "us.anthropic.claude-3-5-sonnet-20241022-v2:0"):
        assert _claude_accepts_sampling(model), model
    for model in ("us.anthropic.claude-opus-4-7", "claude-opus-4-7-20260401",
                  "claude-opus-4-10", "gpt-5", ""):
        assert not _claude_accepts_sampling(model), model


def test_current_claude_lineup_gets_no_sampling_parameters():
    """The ids the registry and alias map now name (2026-12) all reject temperature."""
    from sandcastle.engine.executor import _claude_accepts_sampling
    from sandcastle.engine.providers import CLAUDE_MODEL_ALIASES, PROVIDER_REGISTRY

    for model in ("claude-fable-5-2", "claude-mythos-5-2", "claude-fable-5",
                  "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5",
                  "anthropic.claude-opus-5-5", "global.anthropic.claude-fable-5-2",
                  *CLAUDE_MODEL_ALIASES.values()):
        assert not _claude_accepts_sampling(model), model
    claude_ids = {
        info.api_model_id for info in PROVIDER_REGISTRY.values() if info.provider == "claude"
    }
    # Haiku 4.5 is the one registry model that still takes sampling parameters.
    assert {m for m in claude_ids if _claude_accepts_sampling(m)} == {"claude-haiku-4-5"}


def test_integer_fields_reject_junk_with_the_field_name():
    import pytest

    null_chars = parse_yaml_string(_wf("      max_chars: null"))
    assert null_chars.steps[0].http_config.max_chars == 5000
    with pytest.raises(ValueError, match="http_config.max_chars must be an integer"):
        parse_yaml_string(_wf("      max_chars: lots"))
    with pytest.raises(ValueError, match="max_parallel must be an integer"):
        parse_yaml_string(_wf("").replace("    type: http\n", "    type: http\n    max_parallel: many\n"))
    with pytest.raises(ValueError, match="max_parallel must be an integer"):
        parse_yaml_string(_wf("").replace("    type: http\n", "    type: http\n    max_parallel: 2.5\n"))


def test_claude_refusal_is_named_and_still_a_key_error():
    import pytest

    from sandcastle.engine.providers import ClaudeRefusal, claude_response_text

    data = {"model": "claude-sonnet-5-5", "content": [], "stop_reason": "refusal",
            "stop_details": {"type": "refusal", "category": "cyber", "explanation": "Declined."}}
    with pytest.raises(KeyError) as exc:
        claude_response_text(data)
    assert isinstance(exc.value, ClaudeRefusal) and exc.value.category == "cyber"
    assert "claude-sonnet-5-5" in str(exc.value) and "(cyber)" in str(exc.value)
    # A null category is a normal value, and partial text is discarded.
    partial = {"content": [{"type": "text", "text": "half an ans"}], "stop_reason": "refusal",
               "stop_details": {"type": "refusal", "category": None, "explanation": None}}
    with pytest.raises(ClaudeRefusal):
        claude_response_text(partial)
