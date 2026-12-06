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


# ---------------------------------------------------------------------------
# shopify - product functions on the GraphQL Admin API, the rest stays REST
# ---------------------------------------------------------------------------

SHOPIFY_ENV = {"TOOL_SHOPIFY_STORE": "acme", "TOOL_SHOPIFY_ACCESS_TOKEN": "shpat_x"}
_GQL = "https://acme.myshopify.com/admin/api/2026-10/graphql.json"


def _gql(data):
    return {"status": 200, "body": {"data": data}}


def _assert_gql_call(c):
    assert c["url"] == _GQL
    assert c["method"] == "POST"
    assert c["headers"]["x-shopify-access-token"] == "shpat_x"
    assert c["headers"]["content-type"] == "application/json"
    assert set(c["json"]) == {"query", "variables"}


_GQL_PRODUCT = {
    "id": "gid://shopify/Product/632910392",
    "legacyResourceId": "632910392",
    "title": "IPod Nano - 8GB",
    "descriptionHtml": "<p>It's the small iPod.</p>",
    "vendor": "Apple",
    "productType": "Cult Products",
    "createdAt": "2026-11-01T10:00:00Z",
    "handle": "ipod-nano",
    "updatedAt": "2026-11-02T10:00:00Z",
    "publishedAt": None,
    "templateSuffix": None,
    "status": "ACTIVE",
    "tags": ["Emotive", "Flash Memory"],
    "options": [
        {"id": "gid://shopify/ProductOption/594680422", "name": "Color", "position": 1,
         "values": ["Pink", "Red"]},
    ],
    "variants": {"nodes": [
        {
            "id": "gid://shopify/ProductVariant/808950810",
            "legacyResourceId": "808950810",
            "title": "Pink",
            "price": "199.00",
            "sku": "IPOD2008PINK",
            "position": 1,
            "inventoryPolicy": "CONTINUE",
            "compareAtPrice": None,
            "selectedOptions": [{"name": "Color", "value": "Pink"}],
            "createdAt": "2026-11-01T10:00:00Z",
            "updatedAt": "2026-11-02T10:00:00Z",
            "taxable": True,
            "inventoryQuantity": 10,
            "barcodes": {"nodes": [{"value": "1234_pink"}]},
            "inventoryItem": {"legacyResourceId": "808950810"},
        },
    ]},
    "media": {"nodes": [
        {"id": "gid://shopify/MediaImage/1", "alt": "front",
         "image": {"url": "https://cdn.shopify.com/a.jpg", "altText": "Front",
                   "width": 100, "height": 120}},
        {},  # a non-image medium (e.g. Video) selects no fields
    ]},
}


class TestShopifyGraphQL:
    def test_get_products_request_and_mapping(self):
        out = call(
            "shopify",
            "get_products",
            [{"limit": 5, "collection_id": 841564295, "vendor": "Acme Co"}],
            env=SHOPIFY_ENV,
            responses=[_gql({"products": {"nodes": [{
                "legacyResourceId": "632910392", "title": "IPod Nano - 8GB",
                "status": "ACTIVE", "vendor": "Apple", "productType": "Cult Products",
                "createdAt": "2026-11-01T10:00:00Z", "variantsCount": {"count": 4},
            }]}})],
        )
        assert out["ok"], out["error"]
        c = out["calls"][0]
        _assert_gql_call(c)
        assert "products(first: $first, query: $query)" in c["json"]["query"]
        assert c["json"]["variables"] == {
            "first": 5,
            "query": 'collection_id:841564295 AND vendor:"Acme Co"',
        }
        assert out["result"] == [{
            "id": 632910392, "title": "IPod Nano - 8GB", "status": "active",
            "vendor": "Apple", "product_type": "Cult Products", "variants": 4,
            "created_at": "2026-11-01T10:00:00Z",
        }]

    def test_get_products_defaults_and_caps_page_size(self):
        out = call("shopify", "get_products", [{}], env=SHOPIFY_ENV,
                   responses=[_gql({"products": {"nodes": []}})])
        assert out["calls"][0]["json"]["variables"] == {"first": 50, "query": None}
        out = call("shopify", "get_products", [{"limit": 1000}], env=SHOPIFY_ENV,
                   responses=[_gql({"products": {"nodes": []}})])
        assert out["calls"][0]["json"]["variables"]["first"] == 250

    def test_get_product_maps_back_to_the_rest_shape(self):
        out = call("shopify", "get_product", ["632910392"], env=SHOPIFY_ENV,
                   responses=[_gql({"product": _GQL_PRODUCT})])
        assert out["ok"], out["error"]
        c = out["calls"][0]
        _assert_gql_call(c)
        assert c["json"]["variables"] == {"id": "gid://shopify/Product/632910392"}
        assert "product(id: $id)" in c["json"]["query"]
        assert out["result"] == {
            "id": 632910392,
            "title": "IPod Nano - 8GB",
            "body_html": "<p>It's the small iPod.</p>",
            "vendor": "Apple",
            "product_type": "Cult Products",
            "created_at": "2026-11-01T10:00:00Z",
            "handle": "ipod-nano",
            "updated_at": "2026-11-02T10:00:00Z",
            "published_at": None,
            "template_suffix": None,
            "status": "active",
            "tags": "Emotive, Flash Memory",
            "admin_graphql_api_id": "gid://shopify/Product/632910392",
            "variants": [{
                "id": 808950810,
                "product_id": 632910392,
                "title": "Pink",
                "price": "199.00",
                "sku": "IPOD2008PINK",
                "position": 1,
                "inventory_policy": "continue",
                "compare_at_price": None,
                "created_at": "2026-11-01T10:00:00Z",
                "updated_at": "2026-11-02T10:00:00Z",
                "taxable": True,
                "barcode": "1234_pink",
                "inventory_item_id": 808950810,
                "inventory_quantity": 10,
                "admin_graphql_api_id": "gid://shopify/ProductVariant/808950810",
                "option1": "Pink",
                "option2": None,
                "option3": None,
            }],
            "options": [{"id": "gid://shopify/ProductOption/594680422",
                         "product_id": 632910392, "name": "Color", "position": 1,
                         "values": ["Pink", "Red"]}],
            "images": [{"id": "gid://shopify/MediaImage/1", "product_id": 632910392,
                        "position": 1, "alt": "Front", "width": 100, "height": 120,
                        "src": "https://cdn.shopify.com/a.jpg"}],
            "image": {"id": "gid://shopify/MediaImage/1", "product_id": 632910392,
                      "position": 1, "alt": "Front", "width": 100, "height": 120,
                      "src": "https://cdn.shopify.com/a.jpg"},
        }

    def test_get_product_accepts_a_gid_and_404s_on_null(self):
        out = call("shopify", "get_product", ["gid://shopify/Product/1"], env=SHOPIFY_ENV,
                   responses=[_gql({"product": None})])
        assert out["calls"][0]["json"]["variables"] == {"id": "gid://shopify/Product/1"}
        assert not out["ok"]
        assert out["error"] == "Shopify 404: product gid://shopify/Product/1 not found"

    def test_top_level_errors_on_http_200_are_raised(self):
        out = call(
            "shopify", "get_products", [{}], env=SHOPIFY_ENV,
            responses=[{"status": 200, "body": {"errors": [
                {"message": "Throttled", "extensions": {"code": "THROTTLED"}},
            ]}}],
        )
        assert not out["ok"]
        assert out["error"] == "Shopify GraphQL: THROTTLED: Throttled"

    def test_create_product_without_variants(self):
        out = call(
            "shopify", "create_product",
            [{"title": "Burton Custom", "body_html": "<b>Good</b>", "vendor": "Burton",
              "product_type": "Snowboard", "tags": "Barnes & Noble, Big Air",
              "status": "draft"}],
            env=SHOPIFY_ENV,
            responses=[_gql({"productCreate": {
                "product": {"id": "gid://shopify/Product/1072481", "legacyResourceId": "1072481",
                            "title": "Burton Custom", "handle": "burton-custom",
                            "variants": {"nodes": [{"id": "gid://shopify/ProductVariant/9"}]}},
                "userErrors": [],
            }})],
        )
        assert out["ok"], out["error"]
        assert len(out["calls"]) == 1
        c = out["calls"][0]
        _assert_gql_call(c)
        assert "productCreate(product: $product)" in c["json"]["query"]
        assert c["json"]["variables"] == {"product": {
            "title": "Burton Custom",
            "descriptionHtml": "<b>Good</b>",
            "vendor": "Burton",
            "productType": "Snowboard",
            "status": "DRAFT",
            "tags": ["Barnes & Noble", "Big Air"],
        }}
        assert out["result"] == {"id": 1072481, "title": "Burton Custom",
                                 "handle": "burton-custom"}

    def test_create_product_with_option_variants_uses_bulk_create(self):
        out = call(
            "shopify", "create_product",
            [{
                "title": "Tee",
                "options": [{"name": "Size"}],
                "variants": [
                    {"option1": "S", "price": "10.00", "sku": "TEE-S"},
                    {"option1": "M", "price": 12, "compare_at_price": "15.00",
                     "barcode": "0001", "inventory_policy": "deny", "grams": 200},
                ],
                "published_scope": "web",
            }],
            env=SHOPIFY_ENV,
            responses=[
                _gql({"productCreate": {
                    "product": {"id": "gid://shopify/Product/7", "legacyResourceId": "7",
                                "title": "Tee", "handle": "tee",
                                "variants": {"nodes": [{"id": "gid://shopify/ProductVariant/1"}]}},
                    "userErrors": [],
                }}),
                _gql({"productVariantsBulkCreate": {
                    "productVariants": [{"id": "a"}, {"id": "b"}], "userErrors": []}}),
            ],
        )
        assert out["ok"], out["error"]
        create, bulk = out["calls"]
        assert create["json"]["variables"]["product"] == {
            "title": "Tee",
            "productOptions": [{"name": "Size", "values": [{"name": "S"}, {"name": "M"}]}],
        }
        _assert_gql_call(bulk)
        assert "strategy: REMOVE_STANDALONE_VARIANT" in bulk["json"]["query"]
        assert bulk["json"]["variables"] == {
            "productId": "gid://shopify/Product/7",
            "variants": [
                {"price": "10.00", "inventoryItem": {"sku": "TEE-S"},
                 "optionValues": [{"optionName": "Size", "name": "S"}]},
                {"price": "12", "compareAtPrice": "15.00", "inventoryPolicy": "DENY",
                 "barcodes": [{"value": "0001"}],
                 "optionValues": [{"optionName": "Size", "name": "M"}]},
            ],
        }
        assert out["result"] == {
            "id": 7, "title": "Tee", "handle": "tee",
            "warnings": [
                "ignored product field 'published_scope' (no GraphQL mapping)",
                "ignored variant field 'grams' (no GraphQL mapping)",
            ],
        }

    def test_single_variant_without_options_updates_the_initial_variant(self):
        out = call(
            "shopify", "create_product",
            [{"title": "Mug", "variants": [{"price": "9.50", "sku": "MUG"}]}],
            env=SHOPIFY_ENV,
            responses=[
                _gql({"productCreate": {
                    "product": {"id": "gid://shopify/Product/8", "legacyResourceId": "8",
                                "title": "Mug", "handle": "mug",
                                "variants": {"nodes": [{"id": "gid://shopify/ProductVariant/80"}]}},
                    "userErrors": [],
                }}),
                _gql({"productVariantsBulkUpdate": {"productVariants": [{"id": "x"}],
                                                    "userErrors": []}}),
            ],
        )
        assert out["ok"], out["error"]
        upd = out["calls"][1]
        assert "productVariantsBulkUpdate(productId: $productId, variants: $variants)" in (
            upd["json"]["query"]
        )
        assert upd["json"]["variables"] == {
            "productId": "gid://shopify/Product/8",
            "variants": [{"id": "gid://shopify/ProductVariant/80", "price": "9.50",
                          "inventoryItem": {"sku": "MUG"}}],
        }

    def test_user_errors_fail_the_call(self):
        out = call(
            "shopify", "create_product", [{"title": "X"}], env=SHOPIFY_ENV,
            responses=[_gql({"productCreate": {"product": None, "userErrors": [
                {"field": ["handle"], "message": "Handle has already been taken"}]}})],
        )
        assert not out["ok"]
        assert out["error"] == "Shopify productCreate: handle: Handle has already been taken"

    def test_variant_failure_says_the_product_exists(self):
        out = call(
            "shopify", "create_product",
            [{"title": "Tee", "options": [{"name": "Size"}], "variants": [{"option1": "S"}]}],
            env=SHOPIFY_ENV,
            responses=[
                _gql({"productCreate": {
                    "product": {"id": "gid://shopify/Product/7", "legacyResourceId": "7",
                                "title": "Tee", "handle": "tee",
                                "variants": {"nodes": [{"id": "v"}]}},
                    "userErrors": [],
                }}),
                _gql({"productVariantsBulkCreate": {"productVariants": None, "userErrors": [
                    {"field": ["variants", "0", "price"], "message": "Price is invalid"}]}}),
            ],
        )
        assert not out["ok"]
        assert out["error"] == (
            "Shopify productVariantsBulkCreate: variants.0.price: Price is invalid "
            "(product 7 was created; its variants were not set)"
        )

    def test_option_values_without_option_names_fail_before_network(self):
        out = call("shopify", "create_product",
                   [{"title": "T", "variants": [{"option1": "S"}]}], env=SHOPIFY_ENV)
        assert not out["ok"] and "no options[] names them" in out["error"]
        assert out["calls"] == []

    def test_orders_and_inventory_stay_on_rest(self):
        out = call("shopify", "get_orders", [{"status": "any", "limit": 2}], env=SHOPIFY_ENV,
                   responses=[{"status": 200, "body": {"orders": []}}])
        assert out["calls"][0]["url"] == (
            "https://acme.myshopify.com/admin/api/2026-10/orders.json?status=any&limit=2"
        )
        out = call("shopify", "get_order", ["450789469"], env=SHOPIFY_ENV,
                   responses=[{"status": 200, "body": {"order": {"id": 450789469}}}])
        assert out["calls"][0]["url"] == (
            "https://acme.myshopify.com/admin/api/2026-10/orders/450789469.json"
        )
        assert out["result"] == {"id": 450789469}


# ---------------------------------------------------------------------------
# abra - rewritten onto the ABRA Gen Web API (help.abra.eu, Part53_API)
# ---------------------------------------------------------------------------

ABRA_ENV = {
    "TOOL_ABRA_BASE_URL": "https://abra.example.cz:699/",
    "TOOL_ABRA_CONNECTION": "data",
    "TOOL_ABRA_USERNAME": "Supervisor",
    "TOOL_ABRA_PASSWORD": "1234",
}
# The help's own example: "Supervisor:1234" -> U3VwZXJ2aXNvcjoxMjM0
_ABRA_AUTH = "Basic U3VwZXJ2aXNvcjoxMjM0"
_ABRA = "https://abra.example.cz:699/data"


def _abra_get(c, collection):
    assert c["method"] == "GET"
    assert c["url"].split("?")[0] == f"{_ABRA}/{collection}"
    assert c["headers"]["authorization"] == _ABRA_AUTH
    assert c["headers"]["accept"] == "application/json"
    assert c["body"] is None
    return {k: v[0] for k, v in _query(c["url"]).items()}


class TestAbraGen:
    def test_get_firms_query_and_mapping(self):
        out = call(
            "abra", "get_firms", ["Abra Soft", 5], env=ABRA_ENV,
            responses=[{"status": 200, "body": [{
                "ID": "7R00000101", "Code": "112", "Name": "ABRA Software a.s.",
                "OrgIdentNumber": "25097563", "VATIdentNumber": "CZ25097563",
                "City": "Praha", "EMail": "",
            }]}],
        )
        assert out["ok"], out["error"]
        q = _abra_get(out["calls"][0], "firms")
        assert q == {
            "select": (
                "ID,Code,Name,OrgIdentNumber,VATIdentNumber,"
                "ResidenceAddress_ID.City as City,ResidenceAddress_ID.EMail as EMail"
            ),
            "where": (
                "Firm_ID = null and Hidden = 'N' and "
                "(lower(Name) like '*abra soft*' or OrgIdentNumber eq 'Abra Soft')"
            ),
            "orderby": "Name",
            "take": "5",
        }
        # Spaces travel as '+', the form ABRA's own examples use.
        assert "+as+City" in out["calls"][0]["url"]
        assert out["result"] == [{
            "id": "7R00000101", "code": "112", "name": "ABRA Software a.s.",
            "ico": "25097563", "dic": "CZ25097563", "email": None, "city": "Praha",
        }]

    def test_response_keys_are_matched_case_insensitively(self):
        out = call("abra", "get_firms", [], env=ABRA_ENV,
                   responses=[{"status": 200, "body": [{"id": "1", "name": "x", "city": "Brno"}]}])
        assert out["result"][0]["id"] == "1" and out["result"][0]["city"] == "Brno"
        assert "where" in _abra_get(out["calls"][0], "firms")

    def test_get_issued_invoices(self):
        out = call(
            "abra", "get_issued_invoices", ["3000000101", "", 3, "Amount gt 1000"],
            env=ABRA_ENV,
            responses=[{"status": 200, "body": [{
                "ID": "1130000101", "DisplayName": "FV-1/2026", "FirmName": "Acme",
                "Amount": 8330, "CurrencyCode": "CZK",
                "DocDate$DATE": "2026-11-14T23:00:00.000Z",
                "DueDate$DATE": "2026-11-28T23:00:00.000Z",
            }]}],
        )
        assert out["ok"], out["error"]
        q = _abra_get(out["calls"][0], "issuedinvoices")
        assert q == {
            "select": (
                "ID,DisplayName,Firm_ID.Name as FirmName,Amount,"
                "Currency_ID.Code as CurrencyCode,DocDate$DATE,DueDate$DATE"
            ),
            "where": "Firm_ID eq '3000000101' and (Amount gt 1000)",
            "orderby": "DocDate$DATE desc",
            "take": "3",
        }
        assert out["result"] == [{
            "id": "1130000101", "document_number": "FV-1/2026", "firm_name": "Acme",
            "total": 8330, "currency": "CZK", "status": None,
            "date_issued": "2026-11-14T23:00:00.000Z",
            "date_due": "2026-11-28T23:00:00.000Z",
        }]

    def test_invoice_status_filter_is_refused_with_guidance(self):
        out = call("abra", "get_issued_invoices", ["", "paid"], env=ABRA_ENV)
        assert not out["ok"]
        assert "no single status field" in out["error"] and "`where`" in out["error"]
        assert out["calls"] == []

    def test_create_issued_invoice(self):
        out = call(
            "abra", "create_issued_invoice",
            ["3000000101",
             [{"text": "Consulting", "quantity": 3, "unit_price": 1000.5,
               "division_id": "2100000101", "vatrate_id": "02100X0000"},
              {"text": "Travel", "unit_price": 250}],
             30, "5600000101"],
            env=ABRA_ENV,
            responses=[{"status": 201, "headers": {"location": "/data/issuedinvoices/1130000101"},
                        "body": {"ID": "1130000101", "DisplayName": "FV-7/2026",
                                 "Amount": 3251.5}}],
        )
        assert out["ok"], out["error"]
        c = out["calls"][0]
        assert c["method"] == "POST"
        assert c["url"] == f"{_ABRA}/issuedinvoices?select=ID%2CDisplayName%2CAmount"
        assert c["headers"]["authorization"] == _ABRA_AUTH
        assert c["headers"]["content-type"] == "application/json"
        assert c["json"] == {
            "DocQueue_ID": "5600000101",
            "Firm_ID": "3000000101",
            "DueTerm": 30,
            "Rows": [
                {"RowType": 1, "Text": "Consulting", "TotalPrice": 3001.5,
                 "Division_ID": "2100000101", "VATRate_ID": "02100X0000"},
                {"RowType": 1, "Text": "Travel", "TotalPrice": 250},
            ],
        }
        assert out["result"] == {"id": "1130000101", "document_number": "FV-7/2026",
                                 "total": 3251.5}

    def test_create_uses_the_default_docqueue_and_cli_json_rows(self):
        env = {**ABRA_ENV, "TOOL_ABRA_INVOICE_DOCQUEUE_ID": "DQ1"}
        out = call("abra", "create_issued_invoice",
                   ["F1", json.dumps([{"text": "A", "unit_price": "10"}])], env=env,
                   responses=[{"status": 201, "body": {"id": "X"}}])
        assert out["ok"], out["error"]
        assert out["calls"][0]["json"]["DocQueue_ID"] == "DQ1"
        assert out["calls"][0]["json"]["DueTerm"] == 14

    def test_create_without_docqueue_fails_before_network(self):
        out = call("abra", "create_issued_invoice", ["F1", [{"text": "A", "unit_price": 1}]],
                   env=ABRA_ENV)
        assert not out["ok"] and "TOOL_ABRA_INVOICE_DOCQUEUE_ID" in out["error"]
        assert out["calls"] == []

    def test_get_orders_uses_received_orders(self):
        out = call(
            "abra", "get_orders", ["5000000101"], env=ABRA_ENV,
            responses=[{"status": 200, "body": [{
                "ID": "O400000101", "DisplayName": "OP-3/2026", "FirmName": "Acme",
                "Amount": 505, "PMStateCode": "NEW", "DocDate$DATE": "2026-10-01T00:00:00.000Z",
            }]}],
        )
        assert out["ok"], out["error"]
        q = _abra_get(out["calls"][0], "receivedorders")
        assert q == {
            "select": (
                "ID,DisplayName,Firm_ID.Name as FirmName,Amount,"
                "PMState_ID.Code as PMStateCode,DocDate$DATE"
            ),
            "where": "Firm_ID eq '5000000101'",
            "orderby": "DocDate$DATE desc",
            "take": "20",
        }
        assert out["result"] == [{
            "id": "O400000101", "document_number": "OP-3/2026", "firm_name": "Acme",
            "total": 505, "status": "NEW", "date_created": "2026-10-01T00:00:00.000Z",
        }]

    def test_get_store_cards_reads_store_subcards(self):
        out = call(
            "abra", "get_store_cards", ["Kabel", "2100000101"], env=ABRA_ENV,
            responses=[{"status": 200, "body": [{
                "StoreCard_ID": "3100000101", "Code": "K-1", "Name": "Kabel USB-C",
                "Store_ID": "2100000101", "StoreName": "Hlavní sklad", "Quantity": 42,
                "Unit": "ks",
            }]}],
        )
        assert out["ok"], out["error"]
        q = _abra_get(out["calls"][0], "storesubcards")
        assert q == {
            "select": (
                "StoreCard_ID,StoreCard_ID.Code as Code,StoreCard_ID.Name as Name,Store_ID,"
                "Store_ID.Name as StoreName,Quantity,StoreCard_ID.MainUnitCode as Unit"
            ),
            "where": (
                "Store_ID eq '2100000101' and "
                "(lower(StoreCard_ID.Name) like '*kabel*' or StoreCard_ID.Code eq 'Kabel')"
            ),
            "orderby": "StoreCard_ID.Code",
            "take": "50",
        }
        assert out["result"] == [{
            "id": "3100000101", "code": "K-1", "name": "Kabel USB-C",
            "store_id": "2100000101", "store_name": "Hlavní sklad", "quantity": 42,
            "unit": "ks",
        }]

    def test_error_body_title_description_and_code(self):
        out = call(
            "abra", "get_orders", [], env=ABRA_ENV,
            responses=[{"status": 500, "body": {
                "title": "Chyba při importu dokladu",
                "description": "Chyba v zadání položky Řada skladových dokladů",
                "error_code": 1520}}],
        )
        assert not out["ok"]
        assert out["error"] == (
            "ABRA API 500: Chyba při importu dokladu - "
            "Chyba v zadání položky Řada skladových dokladů (error_code 1520)"
        )

    def test_unauthorized_error_body(self):
        out = call("abra", "get_firms", [], env=ABRA_ENV,
                   responses=[{"status": 401, "body": {"error": "Unauthorized"}}])
        assert out["error"] == "ABRA API 401: Unauthorized"

    def test_apostrophe_in_a_literal_is_refused(self):
        out = call("abra", "get_firms", ["O'Neil"], env=ABRA_ENV)
        assert not out["ok"] and "apostrophe" in out["error"]
        assert out["calls"] == []

    @pytest.mark.parametrize(
        "override, needle",
        [
            ({"TOOL_ABRA_CONNECTION": ""}, "missing TOOL_ABRA_CONNECTION"),
            ({"TOOL_ABRA_USERNAME": "a:b"}, "may not contain ':'"),
            ({"TOOL_ABRA_PASSWORD": "tok;lock"}, "may not contain ';'"),
        ],
    )
    def test_bad_configuration_fails_before_network(self, override, needle):
        out = call("abra", "get_firms", [], env={**ABRA_ENV, **override})
        assert not out["ok"] and needle in out["error"]
        assert out["calls"] == []

    def test_no_legacy_paths_remain(self):
        from pathlib import Path

        src = (Path(__file__).resolve().parents[1]
               / "src/sandcastle/engine/tools/connectors/abra.mjs").read_text()
        for gone in ("}/api/v1", "issued-invoices", "sales-orders", "store-cards", "data.items"):
            assert gone not in src

    def test_registry_requires_the_connection(self):
        from sandcastle.engine.tools.registry import TOOL_REGISTRY

        tool = TOOL_REGISTRY["abra"]
        assert "TOOL_ABRA_CONNECTION" in tool.credential_env_vars
        assert tool.optional_credential_env_vars == ["TOOL_ABRA_INVOICE_DOCQUEUE_ID"]
        fn = next(f for f in tool.functions if f.name == "get_issued_invoices")
        assert list(fn.parameters["properties"]) == ["firm_id", "status", "limit", "where"]


# ---------------------------------------------------------------------------
# helios - rewritten onto the Helios iNuvio REST API (public OpenAPI specs)
# ---------------------------------------------------------------------------

HELIOS_ENV = {
    "TOOL_HELIOS_BASE_URL": "https://inuvio.example.cz/",
    "TOOL_HELIOS_USERNAME": "Hetogo",
    "TOOL_HELIOS_PASSWORD": "Hetogo@12345",
    "TOOL_HELIOS_DATABASE": "HeO3_Beta",
}
_HE = "https://inuvio.example.cz"
_HE_TOKEN = {"status": 200, "body": {"token": "jwt-1", "licenseSystemAPI": True}}


def _rows(*rows):
    return {"status": 200, "body": {"count": len(rows), "rows": [{"row": r} for r in rows]}}


def _assert_login(c, windows=False):
    assert c["url"] == f"{_HE}/api/token"
    assert c["method"] == "POST"
    assert c["headers"]["content-type"] == "application/json"
    assert c["json"] == {
        "username": "Hetogo", "password": "Hetogo@12345", "windowsAuthentication": windows,
    }


def _browse(c, ident):
    assert c["method"] == "GET"
    assert c["url"].split("?")[0] == f"{_HE}/api/v1/browses/data/HeO3_Beta/{ident}"
    assert c["headers"]["authorization"] == "Bearer jwt-1"
    return {k: v[0] for k, v in _query(c["url"]).items()}


class TestHeliosInuvio:
    def test_get_contacts_logs_in_then_reads_browse_1(self):
        out = call(
            "helios", "get_contacts", ["O'Brien", 5], env=HELIOS_ENV,
            responses=[_HE_TOKEN, _rows({
                "TabCisOrg.ID": 17, "TabCisOrg.CisloOrg": 201, "TabCisOrg.Nazev": "O'Brien s.r.o.",
                "TabCisOrg.ICO": "12345678", "TabCisOrg.DIC": "CZ12345678",
                "TabCisOrg.Misto": "Brno",
            })],
        )
        assert out["ok"], out["error"]
        _assert_login(out["calls"][0])
        q = _browse(out["calls"][1], 1)
        assert q == {
            "select": (
                "TabCisOrg.ID,TabCisOrg.CisloOrg,TabCisOrg.Nazev,TabCisOrg.ICO,"
                "TabCisOrg.DIC,TabCisOrg.Misto"
            ),
            # Apostrophes doubled, N'' Unicode literals, per the filter grammar.
            "filter": "(TabCisOrg.Nazev LIKE N'%O''Brien%' OR TabCisOrg.ICO = N'O''Brien')",
            "orderby": "TabCisOrg.Nazev",
            "top": "5",
        }
        assert out["result"] == [{
            "id": 17, "number": 201, "name": "O'Brien s.r.o.", "ico": "12345678",
            "dic": "CZ12345678", "email": None, "city": "Brno",
        }]

    def test_windows_auth_flag(self):
        env = {**HELIOS_ENV, "TOOL_HELIOS_WINDOWS_AUTH": "true"}
        out = call("helios", "get_contacts", [], env=env, responses=[_HE_TOKEN, _rows()])
        _assert_login(out["calls"][0], windows=True)
        assert "filter" not in _browse(out["calls"][1], 1)

    def test_expired_token_is_reissued_once(self):
        out = call(
            "helios", "get_orders", [], env=HELIOS_ENV,
            responses=[
                _HE_TOKEN,
                {"status": 401, "body": {"title": "Unauthorized", "status": 401}},
                {"status": 200, "body": {"token": "jwt-1"}},
                _rows(),
            ],
        )
        assert out["ok"], out["error"]
        assert [c["url"].split("?")[0] for c in out["calls"]] == [
            f"{_HE}/api/token",
            f"{_HE}/api/v1/browses/data/HeO3_Beta/959",
            f"{_HE}/api/token",
            f"{_HE}/api/v1/browses/data/HeO3_Beta/959",
        ]
        assert out["result"] == []

    def test_login_failure_surfaces_the_error_result(self):
        out = call(
            "helios", "get_contacts", [], env=HELIOS_ENV,
            responses=[{"status": 401, "body": {
                "type": "auth", "title": "Neplatné jméno nebo heslo", "status": 401,
                "traceId": "00-ab"}}],
        )
        assert not out["ok"]
        assert out["error"] == (
            "Helios login failed - Helios API 401: Neplatné jméno nebo heslo; traceId 00-ab"
        )

    def test_get_invoices_resolves_contact_number_and_names(self):
        out = call(
            "helios", "get_invoices", ["17", "overdue", 2], env=HELIOS_ENV,
            responses=[
                _HE_TOKEN,
                {"status": 200, "body": {"row": {"TabCisOrg.CisloOrg": 201}}},
                _rows({
                    "TabDokladyZbozi.ID": 9001, "TabDokladyZbozi.ParovaciZnak": "110000123",
                    "TabDokladyZbozi.CisloOrg": 201, "TabDokladyZbozi.SumaKcPoZao": 1210.0,
                    "TabDokladyZbozi.SumaValPoZao": 0.0, "TabDokladyZbozi.Mena": "CZK",
                    "TabDokladyZbozi.DatPovinnostiFa": "2026-10-01T00:00:00",
                    "TabDokladyZbozi.Splatnost": "2026-10-15T00:00:00",
                    "TabDokladyZbozi.DatUhrady": None,
                    "TabDokladyZbozi.DatRealizace": "2026-10-01T00:00:00",
                }),
                _rows({"TabCisOrg.CisloOrg": 201, "TabCisOrg.Nazev": "Acme s.r.o."}),
            ],
        )
        assert out["ok"], out["error"]
        rec = out["calls"][1]
        assert rec["url"] == (
            f"{_HE}/api/v1/browses/data/HeO3_Beta/1/17?select=TabCisOrg.CisloOrg"
        )
        q = _browse(out["calls"][2], 29)
        assert q["filter"] == (
            "(TabDokladyZbozi.DatRealizace IS NOT NULL AND TabDokladyZbozi.DatUhrady IS NULL"
            " AND TabDokladyZbozi.Splatnost < GETDATE()) AND TabDokladyZbozi.CisloOrg = 201"
        )
        assert q["top"] == "2"
        assert q["select"].split(",") == [
            "TabDokladyZbozi.ID", "TabDokladyZbozi.ParovaciZnak", "TabDokladyZbozi.CisloOrg",
            "TabDokladyZbozi.SumaKcPoZao", "TabDokladyZbozi.SumaValPoZao",
            "TabDokladyZbozi.Mena", "TabDokladyZbozi.DatPovinnostiFa",
            "TabDokladyZbozi.Splatnost", "TabDokladyZbozi.DatUhrady",
            "TabDokladyZbozi.DatRealizace",
        ]
        names = _browse(out["calls"][3], 1)
        assert names == {
            "select": "TabCisOrg.CisloOrg,TabCisOrg.Nazev",
            "filter": "TabCisOrg.CisloOrg IN (201)",
            "top": "1",
        }
        assert out["result"] == [{
            "id": 9001, "number": "110000123", "contact": "Acme s.r.o.",
            "contact_number": 201, "total": 1210.0, "total_document_currency": 0.0,
            "currency": "CZK", "status": "overdue",
            "issued_on": "2026-10-01T00:00:00", "due_on": "2026-10-15T00:00:00",
        }]

    @pytest.mark.parametrize(
        "status, fragment",
        [
            ("draft", "TabDokladyZbozi.DatRealizace IS NULL"),
            ("paid", "TabDokladyZbozi.DatUhrady IS NOT NULL"),
            ("issued", "TabDokladyZbozi.Splatnost >= GETDATE()"),
        ],
    )
    def test_invoice_status_filters(self, status, fragment):
        out = call("helios", "get_invoices", ["", status], env=HELIOS_ENV,
                   responses=[_HE_TOKEN, _rows()])
        assert out["ok"], out["error"]
        assert fragment in _browse(out["calls"][1], 29)["filter"]
        assert len(out["calls"]) == 2  # no name lookup for an empty page

    def test_unknown_status_and_non_numeric_contact_fail_before_network(self):
        out = call("helios", "get_invoices", ["", "cancelled"], env=HELIOS_ENV)
        assert not out["ok"] and "status must be one of" in out["error"]
        out = call("helios", "get_invoices", ["1 OR 1=1"], env=HELIOS_ENV,
                   responses=[_HE_TOKEN])
        assert not out["ok"] and "numeric Helios ID" in out["error"]
        assert all("/browses/" not in c["url"] for c in out["calls"])

    def test_create_invoice_posts_to_the_invoices_api(self):
        out = call(
            "helios", "create_invoice",
            ["17", [{"description": "Consulting", "quantity": 2, "unit_price": 1500,
                     "vat_rate": 21},
                    {"description": "Travel", "unit_price": 99.9}], 30, "110"],
            env=HELIOS_ENV,
            responses=[
                _HE_TOKEN,
                {"status": 201, "body": {"invoiceId": 9002, "items": [], "warnings": []}},
                {"status": 200, "body": {"invoices": [{
                    "invoiceId": 9002, "documentNo": "110000124",
                    "currencyAmountTaxInclusive": 3729.9}]}},
            ],
        )
        assert out["ok"], out["error"]
        post = out["calls"][1]
        assert post["method"] == "POST"
        assert post["url"] == f"{_HE}/api/v1/invoices/issued/HeO3_Beta"
        assert post["headers"]["authorization"] == "Bearer jwt-1"
        assert post["headers"]["content-type"] == "application/json"
        body = post["json"]
        from datetime import date, timedelta

        issued = body.pop("issueDate")
        assert body.pop("transactionDate") == issued
        assert date.fromisoformat(body.pop("dueDate")) - date.fromisoformat(
            issued) == timedelta(days=30)
        assert body == {
            "documentType": "110",
            "customer": {"customerId": 17},
            "items": [
                {"description": "Consulting", "descriptionType": "freeItem", "quantity": 2,
                 "currencyAmount": 3000, "vatRate": 21},
                {"description": "Travel", "descriptionType": "freeItem", "quantity": 1,
                 "currencyAmount": 99.9},
            ],
        }
        get = out["calls"][2]
        assert get["method"] == "GET"
        assert get["url"] == f"{_HE}/api/v1/invoices/issued/HeO3_Beta/9002"
        assert out["result"] == {"id": 9002, "number": "110000124", "total": 3729.9}

    def test_create_invoice_needs_a_series(self):
        out = call("helios", "create_invoice", ["17", [{"description": "x", "unit_price": 1}]],
                   env=HELIOS_ENV)
        assert not out["ok"] and "TOOL_HELIOS_INVOICE_SERIES" in out["error"]
        assert out["calls"] == []

    def test_create_invoice_validation_errors_are_reported(self):
        env = {**HELIOS_ENV, "TOOL_HELIOS_INVOICE_SERIES": "110"}
        out = call(
            "helios", "create_invoice", ["17", [{"description": "x", "unit_price": 1}]], env=env,
            responses=[_HE_TOKEN, {"status": 400, "body": {
                "title": "One or more validation errors occurred.", "status": 400,
                "errors": {"documentType": ["Neznámá řada dokladu"]}}}],
        )
        assert out["calls"][1]["json"]["documentType"] == "110"
        assert not out["ok"]
        assert out["error"] == (
            "Helios API 400: One or more validation errors occurred.; "
            "documentType: Neznámá řada dokladu"
        )

    def test_get_orders_reads_browse_959(self):
        out = call(
            "helios", "get_orders", ["NOV", 3], env=HELIOS_ENV,
            responses=[
                _HE_TOKEN,
                _rows({"TabDosleObjH02.ID": 5, "TabDosleObjH02.Rada": "OBJ",
                       "TabDosleObjH02.Cislo": "OBJ-26-0005", "TabDosleObjH02.CisloOrg": 201,
                       "TabDosleObjH02.SumaKcPoZao": 500, "TabDosleObjH02.Mena": "",
                       "TabDosleObjH02.Stav": "NOV", "TabDosleObjH02.Splneno": False,
                       "TabDosleObjH02.DatumPripadu": "2026-11-20T00:00:00"}),
                _rows({"TabCisOrg.CisloOrg": 201, "TabCisOrg.Nazev": "Acme s.r.o."}),
            ],
        )
        assert out["ok"], out["error"]
        q = _browse(out["calls"][1], 959)
        assert q["filter"] == "TabDosleObjH02.Stav = N'NOV'"
        assert q["top"] == "3"
        assert out["result"] == [{
            "id": 5, "number": "OBJ-26-0005", "series": "OBJ", "contact": "Acme s.r.o.",
            "total": 500, "currency": None, "status": "NOV", "fulfilled": False,
            "created_on": "2026-11-20T00:00:00",
        }]

    def test_get_stock_by_product_code(self):
        card = {"TabKmenZbozi.ID": 77, "TabKmenZbozi.SkupZbo": "100",
                "TabKmenZbozi.RegCis": "KAB-1", "TabKmenZbozi.Nazev1": "Kabel",
                "TabKmenZbozi.MJEvidence": "ks"}
        out = call(
            "helios", "get_stock", ["KAB-1", "001"], env=HELIOS_ENV,
            responses=[
                _HE_TOKEN,
                _rows(card),
                _rows({"TabStavSkladu.ID": 1, "TabStavSkladu.IDKmenZbozi": 77,
                       "TabStavSkladu.IDSklad": "001", "TabStavSkladu.Mnozstvi": 12.0,
                       "TabStavSkladu.MnozstviDispo": 10.0}),
            ],
        )
        assert out["ok"], out["error"]
        cards = _browse(out["calls"][1], 2)
        assert cards["filter"] == "TabKmenZbozi.RegCis = N'KAB-1'"
        stock = _browse(out["calls"][2], 8)
        assert stock["filter"] == (
            "TabStavSkladu.IDKmenZbozi IN (77) AND TabStavSkladu.IDSklad = N'001'"
        )
        assert stock["top"] == "100"
        assert out["result"] == [{
            "product_code": "KAB-1", "product_group": "100", "product_name": "Kabel",
            "warehouse": "001", "quantity": 12.0, "available": 10.0, "unit": "ks",
        }]

    def test_get_stock_unknown_code_is_empty_without_a_stock_query(self):
        out = call("helios", "get_stock", ["NOPE"], env=HELIOS_ENV,
                   responses=[_HE_TOKEN, _rows()])
        assert out["ok"] and out["result"] == []
        assert len(out["calls"]) == 2

    def test_get_stock_without_code_joins_cards_afterwards(self):
        out = call(
            "helios", "get_stock", [], env=HELIOS_ENV,
            responses=[
                _HE_TOKEN,
                _rows({"TabStavSkladu.ID": 1, "TabStavSkladu.IDKmenZbozi": 77,
                       "TabStavSkladu.IDSklad": "001", "TabStavSkladu.Mnozstvi": 1,
                       "TabStavSkladu.MnozstviDispo": 1}),
                _rows({"TabKmenZbozi.ID": 77, "TabKmenZbozi.RegCis": "KAB-1",
                       "TabKmenZbozi.Nazev1": "Kabel", "TabKmenZbozi.MJEvidence": "ks"}),
            ],
        )
        assert out["ok"], out["error"]
        assert "filter" not in _browse(out["calls"][1], 8)
        assert _browse(out["calls"][2], 2)["filter"] == "TabKmenZbozi.ID IN (77)"
        assert out["result"][0]["product_name"] == "Kabel"

    def test_static_api_key_is_refused_with_an_explanation(self):
        out = call("helios", "get_contacts", [],
                   env={"TOOL_HELIOS_BASE_URL": _HE, "TOOL_HELIOS_API_KEY": "k"})
        assert not out["ok"]
        assert "no static API keys" in out["error"] and "POST /api/token" in out["error"]
        assert out["calls"] == []

    def test_missing_database_fails_before_network(self):
        env = {k: v for k, v in HELIOS_ENV.items() if k != "TOOL_HELIOS_DATABASE"}
        out = call("helios", "get_contacts", [], env=env)
        assert not out["ok"] and "missing TOOL_HELIOS_DATABASE" in out["error"]
        assert out["calls"] == []

    def test_registry_and_redaction(self):
        from sandcastle.api.routes import _SENSITIVE_KEYS
        from sandcastle.engine.tools.registry import TOOL_REGISTRY

        tool = TOOL_REGISTRY["helios"]
        assert tool.credential_env_vars == [
            "TOOL_HELIOS_BASE_URL", "TOOL_HELIOS_USERNAME", "TOOL_HELIOS_PASSWORD",
            "TOOL_HELIOS_DATABASE",
        ]
        assert "TOOL_HELIOS_API_KEY" not in tool.credential_env_vars
        assert not tool.retired
        assert "tool_helios_password" in _SENSITIVE_KEYS
