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
