"""Request-shape tests for the 0.49 connector follow-ups (abra, helios, shopify,
gcs, websearch).

Same method as tests/test_connectors_048.py and tests/test_connectors_049.py:
each connector runs in real Node with `globalThis.fetch` replaced by a
recorder, and we assert on exactly what it would send - URL, method, headers,
body - against shapes taken from the vendor's current documentation, plus how
the documented response is mapped back. Reasoning and source URLs are in
docs/design/049-connectors.md ("Follow-up round"). No account or network is
involved.
"""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.test_connectors_048 import _node_missing
from tests.test_connectors_049 import call

pytestmark = pytest.mark.skipif(_node_missing(), reason="node not available")


def _query(url: str) -> dict[str, list[str]]:
    return parse_qs(urlsplit(url).query, keep_blank_values=True)


# ---------------------------------------------------------------------------
# gcs - list_objects follows nextPageToken
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def gcs_env():
    from tests.test_connectors_048 import _rsa_key_pem

    sa = {"client_email": "bot@proj.iam.gserviceaccount.com", "private_key": _rsa_key_pem()}
    return {"TOOL_GCS_SERVICE_ACCOUNT_JSON": json.dumps(sa), "TOOL_GCS_PROJECT_ID": "proj"}


_GCS_TOKEN = {"status": 200, "body": {"access_token": "ya29.gcs", "expires_in": 3600}}
_GCS_LIST = "https://storage.googleapis.com/storage/v1/b/my-bucket/o"


def _objs(*names):
    return [
        {"name": n, "size": "1", "contentType": "text/plain", "updated": "2026-12-01T00:00:00Z"}
        for n in names
    ]


class TestGcsPagination:
    def test_single_page_request_shape(self, gcs_env):
        out = call(
            "gcs",
            "list_objects",
            ["my-bucket", "logs/", "2"],
            env=gcs_env,
            responses=[_GCS_TOKEN, {"status": 200, "body": {"items": _objs("logs/a", "logs/b")}}],
        )
        assert out["ok"], out["error"]
        assert out["calls"][0]["url"] == "https://oauth2.googleapis.com/token"
        c = out["calls"][1]
        assert c["method"] == "GET"
        assert c["url"] == f"{_GCS_LIST}?maxResults=2&prefix=logs%2F"
        assert c["headers"]["authorization"] == "Bearer ya29.gcs"
        assert out["result"] == {
            "objects": [
                {"name": "logs/a", "size": "1", "contentType": "text/plain",
                 "updated": "2026-12-01T00:00:00Z"},
                {"name": "logs/b", "size": "1", "contentType": "text/plain",
                 "updated": "2026-12-01T00:00:00Z"},
            ],
            "nextPageToken": None,
        }

    def test_follows_next_page_token_until_the_limit(self, gcs_env):
        out = call(
            "gcs",
            "list_objects",
            ["my-bucket", "", 5],
            env=gcs_env,
            responses=[
                _GCS_TOKEN,
                {"status": 200, "body": {"items": _objs("a", "b"), "nextPageToken": "t1"}},
                # A short (even empty) page with a token is not the end.
                {"status": 200, "body": {"items": [], "nextPageToken": "t2"}},
                {"status": 200, "body": {"items": _objs("c", "d", "e"), "nextPageToken": "t3"}},
            ],
        )
        assert out["ok"], out["error"]
        urls = [c["url"] for c in out["calls"][1:]]
        assert urls == [
            f"{_GCS_LIST}?maxResults=5",
            f"{_GCS_LIST}?maxResults=3&pageToken=t1",
            f"{_GCS_LIST}?maxResults=3&pageToken=t2",
        ]
        assert [o["name"] for o in out["result"]["objects"]] == ["a", "b", "c", "d", "e"]
        # The limit was reached with more to come: the caller can resume.
        assert out["result"]["nextPageToken"] == "t3"

    def test_stops_when_the_listing_ends(self, gcs_env):
        out = call(
            "gcs",
            "list_objects",
            ["my-bucket", "", 100],
            env=gcs_env,
            responses=[
                _GCS_TOKEN,
                {"status": 200, "body": {"items": _objs("a"), "nextPageToken": "t1"}},
                {"status": 200, "body": {"items": _objs("b")}},
            ],
        )
        assert out["ok"], out["error"]
        assert len(out["calls"]) == 3
        assert [o["name"] for o in out["result"]["objects"]] == ["a", "b"]
        assert out["result"]["nextPageToken"] is None

    def test_resumes_from_a_caller_page_token(self, gcs_env):
        out = call(
            "gcs",
            "list_objects",
            ["my-bucket", "p/", "10", "tok-9"],
            env=gcs_env,
            responses=[_GCS_TOKEN, {"status": 200, "body": {"items": _objs("p/z")}}],
        )
        assert out["ok"], out["error"]
        assert out["calls"][1]["url"] == f"{_GCS_LIST}?maxResults=10&prefix=p%2F&pageToken=tok-9"

    def test_page_size_is_capped_at_the_documented_1000(self, gcs_env):
        out = call(
            "gcs",
            "list_objects",
            ["my-bucket", "", 2500],
            env=gcs_env,
            responses=[
                _GCS_TOKEN,
                {"status": 200, "body": {"items": _objs("a"), "nextPageToken": "t1"}},
                {"status": 200, "body": {"items": _objs("b")}},
            ],
        )
        assert out["ok"], out["error"]
        assert _query(out["calls"][1]["url"])["maxResults"] == ["1000"]
        assert _query(out["calls"][2]["url"])["maxResults"] == ["1000"]

    def test_total_is_capped(self, gcs_env):
        out = call(
            "gcs",
            "list_objects",
            ["my-bucket", "", 10**9],
            env=gcs_env,
            responses=[_GCS_TOKEN, {"status": 200, "body": {"items": []}}],
        )
        assert out["ok"], out["error"]
        assert _query(out["calls"][1]["url"])["maxResults"] == ["1000"]

    def test_invalid_limit_fails_before_listing(self, gcs_env):
        out = call("gcs", "list_objects", ["my-bucket", "", "-3"], env=gcs_env)
        assert not out["ok"]
        assert "max_results must be a positive integer" in out["error"]
        assert out["calls"] == []

    def test_error_on_a_later_page_is_raised(self, gcs_env):
        out = call(
            "gcs",
            "list_objects",
            ["my-bucket", "", 10],
            env=gcs_env,
            responses=[
                _GCS_TOKEN,
                {"status": 200, "body": {"items": _objs("a"), "nextPageToken": "t1"}},
                {"status": 403, "body": {"error": {"message": "denied"}}},
            ],
        )
        assert not out["ok"]
        assert out["error"].startswith("GCS list 403")

    def test_registry_declares_page_token(self):
        from sandcastle.engine.tools.registry import TOOL_REGISTRY

        fn = next(f for f in TOOL_REGISTRY["gcs"].functions if f.name == "list_objects")
        assert list(fn.parameters["properties"]) == [
            "bucket", "prefix", "max_results", "page_token",
        ]


# ---------------------------------------------------------------------------
# websearch - no contract behind the keyless scrape; fail loudly, never empty
# ---------------------------------------------------------------------------

_DDG = "https://r.jina.ai/https://html.duckduckgo.com/html/?q="
_SERP_MD = (
    "DuckDuckGo results\n"
    "## [Sponsored](https://duckduckgo.com/y.js?ad_domain=x)\nad text\n"
    "## [Sandcastle docs](https://duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fdocs&rut=1)\n"
    "Sandcastle is a workflow engine.\n"
    "## [Other page](https://example.org/page)\nAnother snippet.\n"
)


def _reader(content, title="Results"):
    return {"status": 200, "body": {"code": 200, "data": {"title": title, "content": content}}}


class TestWebsearchHonestFailures:
    def test_keyless_search_request_shape_and_mapping(self):
        out = call(
            "websearch",
            "search",
            ["sandcastle engine", {"max_results": 2}],
            responses=[
                _reader(_SERP_MD),
                _reader("# Docs page\nfull text"),
                _reader("# Other\nmore text"),
            ],
        )
        assert out["ok"], out["error"]
        first = out["calls"][0]
        assert first["method"] == "GET"
        assert first["url"] == _DDG + "sandcastle%20engine"
        assert first["headers"]["accept"] == "application/json"
        assert "authorization" not in first["headers"]
        assert [c["url"] for c in out["calls"][1:]] == [
            "https://r.jina.ai/https://example.com/docs",
            "https://r.jina.ai/https://example.org/page",
        ]
        assert out["result"] == {
            "answer": None,
            "query": "sandcastle engine",
            "results": [
                {"title": "Sandcastle docs", "url": "https://example.com/docs",
                 "content": "# Docs page\nfull text", "score": None, "published_date": None},
                {"title": "Other page", "url": "https://example.org/page",
                 "content": "# Other\nmore text", "score": None, "published_date": None},
            ],
        }

    def test_page_shape_change_is_an_error_not_an_empty_list(self):
        out = call(
            "websearch",
            "search",
            ["anything"],
            responses=[_reader("Please complete the security check to continue.",
                               title="DuckDuckGo anomaly")],
        )
        assert not out["ok"]
        assert out["error"].startswith("PAGE_SHAPE: websearch:")
        assert "no result blocks in the expected shape" in out["error"]
        assert 'page title: "DuckDuckGo anomaly"' in out["error"]
        assert "tavily, exa or firecrawl" in out["error"]

    def test_only_ads_is_reported_as_page_shape(self):
        out = call(
            "websearch",
            "search",
            ["x"],
            responses=[_reader("top\n## [Ad](https://duckduckgo.com/y.js?ad=1)\nbuy\n")],
        )
        assert not out["ok"]
        assert "had 1 result blocks but none was an organic result" in out["error"]

    def test_empty_reader_page_is_an_error(self):
        out = call("websearch", "search", ["x"], responses=[_reader("")])
        assert not out["ok"]
        assert out["error"].startswith("PAGE_SHAPE:")
        assert "empty DuckDuckGo results page" in out["error"]

    def test_reader_rate_limit_is_named(self):
        out = call("websearch", "search", ["x"], responses=[{"status": 429, "body": "slow down"}])
        assert not out["ok"]
        assert out["error"].startswith("RATE_LIMIT: websearch:")
        assert "HTTP 429" in out["error"] and "not an empty result" in out["error"]
        assert len(out["calls"]) == 1

    def test_reader_out_of_balance_is_named(self):
        out = call("websearch", "search", ["x"], responses=[{"status": 402, "body": "pay"}])
        assert not out["ok"]
        assert out["error"].startswith("RATE_LIMIT:") and "HTTP 402" in out["error"]

    def test_other_reader_errors_carry_the_status(self):
        out = call("websearch", "search", ["x"], responses=[{"status": 503, "body": "down"}])
        assert not out["ok"]
        assert out["error"] == "READER_ERROR: websearch: Jina Reader returned HTTP 503: down"

    def test_keyed_failure_is_reported_alongside_the_keyless_one(self):
        out = call(
            "websearch",
            "search",
            ["x"],
            env={"TOOL_JINA_API_KEY": "jina_k"},
            responses=[{"status": 401, "body": "bad key"}, {"status": 429, "body": "slow"}],
        )
        assert not out["ok"]
        keyed = out["calls"][0]
        assert keyed["url"] == "https://s.jina.ai/?q=x"
        assert keyed["headers"]["authorization"] == "Bearer jina_k"
        assert out["error"].startswith("RATE_LIMIT:")
        assert "(keyed search also failed: s.jina.ai returned HTTP 401)" in out["error"]

    def test_keyed_success_maps_to_the_tavily_shape(self):
        out = call(
            "websearch",
            "search",
            ["x", {"max_results": 1}],
            env={"TOOL_JINA_API_KEY": "jina_k"},
            responses=[{
                "status": 200,
                "body": {"data": [
                    {"title": "T", "url": "https://a.example", "content": "C",
                     "date": "2026-12-01"},
                    {"title": "U", "url": "https://b.example", "content": "D"},
                ]},
            }],
        )
        assert out["ok"], out["error"]
        assert len(out["calls"]) == 1
        assert out["result"]["results"] == [
            {"title": "T", "url": "https://a.example", "content": "C", "score": None,
             "published_date": "2026-12-01"},
        ]

    def test_extract_reports_an_empty_page_as_failed(self):
        out = call(
            "websearch",
            "extract",
            [["https://a.example", "https://b.example"]],
            responses=[_reader("real text"), _reader("   ")],
        )
        assert out["ok"], out["error"]
        assert out["result"] == {
            "results": [{"url": "https://a.example", "raw_content": "real text"}],
            "failed": [{"url": "https://b.example", "error": "Jina Reader returned no content"}],
        }

    def test_registry_points_at_the_supported_connectors(self):
        from sandcastle.engine.tools.registry import TOOL_REGISTRY

        desc = TOOL_REGISTRY["websearch"].description
        assert "undocumented" in desc
        for name in ("tavily", "exa", "firecrawl"):
            assert name in desc
            assert name in TOOL_REGISTRY and not TOOL_REGISTRY[name].retired
