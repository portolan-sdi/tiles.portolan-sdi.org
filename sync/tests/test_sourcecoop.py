"""Unit tests for ``sourcecoop.py`` (Source Cooperative mirror lookup).

No real network: every test builds its own ``httpx.MockTransport`` fake for
the two public API endpoints this module reads.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from portolan_tiles_sync import sourcecoop
from portolan_tiles_sync.sourcecoop import SOURCE_COOP_S3_PREFIX, SourceCoopLookup

CONNECTIONS_URL = "https://source.coop/api/v1/data-connections"


def _product_url(account: str, product: str) -> str:
    return f"https://source.coop/api/v1/products/{account}/{product}"


#: Trimmed samples of the real shapes (task brief): three real products,
#: each on a different ``s3`` connection.
CONNECTIONS = [
    {
        "data_connection_id": "conn-eu",
        "details": {
            "provider": "s3",
            "bucket": "eu-central-1.opendata.source.coop",
            "base_prefix": "",
            "region": "eu-central-1",
        },
    },
    {
        "data_connection_id": "conn-ca",
        "details": {
            "provider": "s3",
            "bucket": "ca-central-1.opendata.source.coop",
            "base_prefix": "",
            "region": "ca-central-1",
        },
    },
    {
        "data_connection_id": "conn-ftw",
        "details": {
            "provider": "s3",
            "bucket": "us-west-2.opendata.source.coop",
            "base_prefix": "",
            "region": "us-west-2",
        },
    },
    {
        "data_connection_id": "conn-gcs",
        "details": {
            "provider": "gcs",
            "bucket": "some-gcs-bucket",
            "base_prefix": "",
            "region": "us-central1",
        },
    },
    {
        "data_connection_id": "conn-azure",
        "details": {
            "provider": "azure",
            "bucket": "some-container",
            "base_prefix": "",
            "region": "eastus",
        },
    },
    {
        "data_connection_id": "conn-custom-endpoint",
        "details": {
            "provider": "s3",
            "bucket": "custom-bucket",
            "base_prefix": "",
            "region": "us-west-2",
            "endpoint": "https://minio.example.com",
        },
    },
]


def _product_doc(*, primary_mirror: str, mirror_connection_id: str, prefix: str) -> dict:
    return {
        "metadata": {
            "primary_mirror": primary_mirror,
            "mirrors": {
                primary_mirror: {
                    "connection_id": mirror_connection_id,
                    "is_primary": True,
                    "prefix": prefix,
                }
            },
        }
    }


PRODUCTS = {
    ("fieldmaps", "international"): _product_doc(
        primary_mirror="m1", mirror_connection_id="conn-eu", prefix="fieldmaps/international/"
    ),
    ("jbants", "summerland-open-data"): _product_doc(
        primary_mirror="m1",
        mirror_connection_id="conn-ca",
        prefix="jbants/summerland-open-data/",
    ),
    ("ftw", "global-data"): _product_doc(
        primary_mirror="m1", mirror_connection_id="conn-ftw", prefix="tge-labs/ftw-global-data/"
    ),
    ("someone", "gcs-product"): _product_doc(
        primary_mirror="m1", mirror_connection_id="conn-gcs", prefix="someone/gcs-product/"
    ),
    ("someone", "azure-product"): _product_doc(
        primary_mirror="m1", mirror_connection_id="conn-azure", prefix="someone/azure-product/"
    ),
    ("someone", "custom-endpoint-product"): _product_doc(
        primary_mirror="m1",
        mirror_connection_id="conn-custom-endpoint",
        prefix="someone/custom-endpoint-product/",
    ),
}


def make_api_handler(*, products: dict = PRODUCTS, connections: list | None = None, calls=None):
    """A transport handler serving the two Source Cooperative API endpoints
    from in-memory fixtures. ``calls`` (a list) records every URL fetched,
    so a test can assert how many requests were made."""
    connections = CONNECTIONS if connections is None else connections

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if calls is not None:
            calls.append(url)
        if url == CONNECTIONS_URL:
            return httpx.Response(200, json=connections)
        for (account, product), doc in products.items():
            if url == _product_url(account, product):
                return httpx.Response(200, json=doc)
        return httpx.Response(404, json={"error": "not found"})

    return handler


def make_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# source_coop_rewrite (legacy guess, unchanged)
# ---------------------------------------------------------------------------


def test_source_coop_rewrite_builds_the_legacy_guess():
    assert sourcecoop.source_coop_rewrite(
        "https://data.source.coop/someone/thing/file.pmtiles"
    ) == f"{SOURCE_COOP_S3_PREFIX}someone/thing/file.pmtiles"


def test_source_coop_rewrite_returns_none_for_other_publishers():
    assert sourcecoop.source_coop_rewrite("https://example.com/a.pmtiles") is None


# ---------------------------------------------------------------------------
# candidates(): the three real products
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("account", "product", "rest", "expected_api_url"),
    [
        (
            "fieldmaps",
            "international",
            "file.pmtiles",
            "https://s3.eu-central-1.amazonaws.com/eu-central-1.opendata.source.coop/"
            "fieldmaps/international/file.pmtiles",
        ),
        (
            "jbants",
            "summerland-open-data",
            "file.pmtiles",
            "https://s3.ca-central-1.amazonaws.com/ca-central-1.opendata.source.coop/"
            "jbants/summerland-open-data/file.pmtiles",
        ),
        (
            "ftw",
            "global-data",
            "file.pmtiles",
            # prefix differs from the public account/product path (task brief).
            "https://s3.us-west-2.amazonaws.com/us-west-2.opendata.source.coop/"
            "tge-labs/ftw-global-data/file.pmtiles",
        ),
    ],
)
def test_candidates_resolve_real_products_to_the_api_derived_url(
    account, product, rest, expected_api_url
):
    client = make_client(make_api_handler())
    lookup = SourceCoopLookup(client)
    href = f"https://data.source.coop/{account}/{product}/{rest}"

    async def go():
        async with client:
            return await lookup.candidates(href)

    result = run(go())
    legacy = sourcecoop.source_coop_rewrite(href)
    assert result == [expected_api_url, legacy]


def test_candidates_order_is_api_then_legacy_first_match_wins():
    client = make_client(make_api_handler())
    lookup = SourceCoopLookup(client)
    href = "https://data.source.coop/fieldmaps/international/file.pmtiles"

    async def go():
        async with client:
            return await lookup.candidates(href)

    result = run(go())
    assert len(result) == 2
    assert result[0].startswith("https://s3.eu-central-1.amazonaws.com/")
    assert result[1] == sourcecoop.source_coop_rewrite(href)


# ---------------------------------------------------------------------------
# ineligible connections: gcs, azure, custom endpoint -> legacy guess only
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "product",
    ["gcs-product", "azure-product", "custom-endpoint-product"],
)
def test_ineligible_connection_yields_only_the_legacy_guess(product):
    client = make_client(make_api_handler())
    lookup = SourceCoopLookup(client)
    href = f"https://data.source.coop/someone/{product}/file.pmtiles"

    async def go():
        async with client:
            return await lookup.candidates(href)

    result = run(go())
    assert result == [sourcecoop.source_coop_rewrite(href)]
    assert lookup.lookup_failures == 0


# ---------------------------------------------------------------------------
# review round 1, item 1: only Source Cooperative's own managed buckets are
# trusted (the header check proves shape, not content; any account holder
# can register an s3 connection to a bucket they themselves control)
# ---------------------------------------------------------------------------


def test_bucket_outside_the_opendata_source_coop_convention_yields_only_the_legacy_guess():
    connections = [
        {
            "data_connection_id": "conn-self-owned",
            "details": {
                "provider": "s3",
                # A real, well-formed, same-region bucket -- just not one
                # Source Cooperative itself manages.
                "bucket": "allen-atlas-assets",
                "base_prefix": "",
                "region": "us-west-2",
            },
        }
    ]
    products = {
        ("someone", "self-owned"): _product_doc(
            primary_mirror="m1",
            mirror_connection_id="conn-self-owned",
            prefix="someone/self-owned/",
        )
    }
    client = make_client(make_api_handler(products=products, connections=connections))
    lookup = SourceCoopLookup(client)
    href = "https://data.source.coop/someone/self-owned/file.pmtiles"

    async def go():
        async with client:
            return await lookup.candidates(href)

    result = run(go())
    assert result == [sourcecoop.source_coop_rewrite(href)]
    assert lookup.lookup_failures == 0


def test_bucket_region_mismatch_yields_only_the_legacy_guess():
    connections = [
        {
            "data_connection_id": "conn-mismatch",
            "details": {
                "provider": "s3",
                # A real opendata.source.coop bucket name -- but for a
                # DIFFERENT region than the connection itself claims.
                "bucket": "eu-central-1.opendata.source.coop",
                "base_prefix": "",
                "region": "us-west-2",
            },
        }
    ]
    products = {
        ("someone", "mismatch"): _product_doc(
            primary_mirror="m1", mirror_connection_id="conn-mismatch", prefix="someone/mismatch/"
        )
    }
    client = make_client(make_api_handler(products=products, connections=connections))
    lookup = SourceCoopLookup(client)
    href = "https://data.source.coop/someone/mismatch/file.pmtiles"

    async def go():
        async with client:
            return await lookup.candidates(href)

    result = run(go())
    assert result == [sourcecoop.source_coop_rewrite(href)]
    assert lookup.lookup_failures == 0


def test_known_good_products_still_resolve_under_the_bucket_restriction():
    # The three real products from fixtures above all use their own
    # region's official opendata.source.coop bucket already -- confirming
    # the new restriction doesn't regress them.
    client = make_client(make_api_handler())
    lookup = SourceCoopLookup(client)
    hrefs = [
        f"https://data.source.coop/{account}/{product}/file.pmtiles"
        for account, product in [
            ("fieldmaps", "international"),
            ("jbants", "summerland-open-data"),
            ("ftw", "global-data"),
        ]
    ]

    async def go():
        async with client:
            return [await lookup.candidates(href) for href in hrefs]

    results = run(go())
    for href, result in zip(hrefs, results, strict=True):
        assert len(result) == 2, href


# ---------------------------------------------------------------------------
# hostile / malformed API data -> no API candidate, never raises
# ---------------------------------------------------------------------------


def test_hostile_bucket_with_embedded_path_yields_no_api_candidate():
    connections = [
        {
            "data_connection_id": "conn-evil",
            "details": {
                "provider": "s3",
                "bucket": "evil.com/x",
                "base_prefix": "",
                "region": "us-west-2",
            },
        }
    ]
    products = {
        ("acct", "prod"): _product_doc(
            primary_mirror="m1", mirror_connection_id="conn-evil", prefix="acct/prod/"
        )
    }
    client = make_client(make_api_handler(products=products, connections=connections))
    lookup = SourceCoopLookup(client)
    href = "https://data.source.coop/acct/prod/file.pmtiles"

    async def go():
        async with client:
            return await lookup.candidates(href)

    result = run(go())
    assert result == [sourcecoop.source_coop_rewrite(href)]
    assert lookup.lookup_failures == 0


def test_hostile_region_yields_no_api_candidate():
    connections = [
        {
            "data_connection_id": "conn-evil",
            "details": {
                "provider": "s3",
                "bucket": "some-bucket",
                "base_prefix": "",
                "region": "us-west-2.attacker.example",
            },
        }
    ]
    products = {
        ("acct", "prod"): _product_doc(
            primary_mirror="m1", mirror_connection_id="conn-evil", prefix="acct/prod/"
        )
    }
    client = make_client(make_api_handler(products=products, connections=connections))
    lookup = SourceCoopLookup(client)
    href = "https://data.source.coop/acct/prod/file.pmtiles"

    async def go():
        async with client:
            return await lookup.candidates(href)

    result = run(go())
    assert result == [sourcecoop.source_coop_rewrite(href)]


def test_hostile_prefix_traversal_yields_no_api_candidate():
    connections = [
        {
            "data_connection_id": "conn-x",
            "details": {
                "provider": "s3",
                "bucket": "some-bucket",
                "base_prefix": "",
                "region": "us-west-2",
            },
        }
    ]
    products = {
        ("acct", "prod"): _product_doc(
            primary_mirror="m1", mirror_connection_id="conn-x", prefix="../"
        )
    }
    client = make_client(make_api_handler(products=products, connections=connections))
    lookup = SourceCoopLookup(client)
    href = "https://data.source.coop/acct/prod/file.pmtiles"

    async def go():
        async with client:
            return await lookup.candidates(href)

    result = run(go())
    assert result == [sourcecoop.source_coop_rewrite(href)]


def test_non_dict_product_json_yields_no_api_candidate_and_counts_as_a_failure():
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == CONNECTIONS_URL:
            return httpx.Response(200, json=CONNECTIONS)
        return httpx.Response(200, json=["not", "a", "dict"])

    client = make_client(handler)
    lookup = SourceCoopLookup(client)
    href = "https://data.source.coop/acct/prod/file.pmtiles"

    async def go():
        async with client:
            return await lookup.candidates(href)

    result = run(go())
    assert result == [sourcecoop.source_coop_rewrite(href)]
    assert lookup.lookup_failures == 1


def test_huge_body_yields_no_api_candidate_and_counts_as_a_failure():
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == CONNECTIONS_URL:
            return httpx.Response(200, json=CONNECTIONS)
        huge = json.dumps({"x": "y" * (sourcecoop.MAX_API_RESPONSE_BYTES + 10)})
        return httpx.Response(200, content=huge.encode("utf-8"))

    client = make_client(handler)
    lookup = SourceCoopLookup(client)
    href = "https://data.source.coop/acct/prod/file.pmtiles"

    async def go():
        async with client:
            return await lookup.candidates(href)

    result = run(go())
    assert result == [sourcecoop.source_coop_rewrite(href)]
    assert lookup.lookup_failures == 1


def test_http_500_yields_no_api_candidate_and_counts_as_a_failure():
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == CONNECTIONS_URL:
            return httpx.Response(200, json=CONNECTIONS)
        return httpx.Response(500, content=b"internal error")

    client = make_client(handler)
    lookup = SourceCoopLookup(client)
    href = "https://data.source.coop/acct/prod/file.pmtiles"

    async def go():
        async with client:
            return await lookup.candidates(href)

    result = run(go())
    assert result == [sourcecoop.source_coop_rewrite(href)]
    assert lookup.lookup_failures == 1


def test_http_404_from_the_product_endpoint_is_not_a_lookup_failure():
    # Review round 1, item 5: an unlisted or restricted product is a
    # permanent, expected state (the product simply doesn't exist, or
    # isn't public) -- an ordinary "no API candidate" outcome, never
    # counted the same as the API itself being unreachable/broken.
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == CONNECTIONS_URL:
            return httpx.Response(200, json=CONNECTIONS)
        return httpx.Response(404, json={"error": "not found"})

    client = make_client(handler)
    lookup = SourceCoopLookup(client)
    href = "https://data.source.coop/acct/prod/file.pmtiles"

    async def go():
        async with client:
            return await lookup.candidates(href)

    result = run(go())
    assert result == [sourcecoop.source_coop_rewrite(href)]
    assert lookup.lookup_failures == 0


def test_timeout_yields_no_api_candidate_and_counts_as_a_failure():
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == CONNECTIONS_URL:
            return httpx.Response(200, json=CONNECTIONS)
        raise httpx.TimeoutException("timed out")

    client = make_client(handler)
    lookup = SourceCoopLookup(client)
    href = "https://data.source.coop/acct/prod/file.pmtiles"

    async def go():
        async with client:
            return await lookup.candidates(href)

    result = run(go())
    assert result == [sourcecoop.source_coop_rewrite(href)]
    assert lookup.lookup_failures == 1


def test_connections_fetch_failure_fails_every_product_lookup_this_build():
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == CONNECTIONS_URL:
            return httpx.Response(500)
        return httpx.Response(200, json=PRODUCTS[("fieldmaps", "international")])

    client = make_client(handler)
    lookup = SourceCoopLookup(client)
    href = "https://data.source.coop/fieldmaps/international/file.pmtiles"

    async def go():
        async with client:
            return await lookup.candidates(href)

    result = run(go())
    assert result == [sourcecoop.source_coop_rewrite(href)]
    assert lookup.lookup_failures == 1


# ---------------------------------------------------------------------------
# non-source-coop URLs
# ---------------------------------------------------------------------------


def test_candidates_empty_for_non_source_coop_url():
    client = make_client(make_api_handler())
    lookup = SourceCoopLookup(client)

    async def go():
        async with client:
            return await lookup.candidates("https://example.com/a.pmtiles")

    assert run(go()) == []


# ---------------------------------------------------------------------------
# percent-encoded / unicode paths preserved in <rest>
# ---------------------------------------------------------------------------


def test_percent_encoded_rest_is_preserved_exactly():
    client = make_client(make_api_handler())
    lookup = SourceCoopLookup(client)
    href = "https://data.source.coop/fieldmaps/international/caf%C3%A9%20data/file%2Bv2.pmtiles"

    async def go():
        async with client:
            return await lookup.candidates(href)

    result = run(go())
    assert result[0] == (
        "https://s3.eu-central-1.amazonaws.com/eu-central-1.opendata.source.coop/"
        "fieldmaps/international/caf%C3%A9%20data/file%2Bv2.pmtiles"
    )
    assert result[1] == sourcecoop.source_coop_rewrite(href)


# ---------------------------------------------------------------------------
# caching: one connections fetch, one product fetch per distinct product,
# safe under concurrency
# ---------------------------------------------------------------------------


def test_one_connections_fetch_and_one_product_fetch_per_distinct_product_under_concurrency():
    calls: list[str] = []
    client = make_client(make_api_handler(calls=calls))
    lookup = SourceCoopLookup(client)
    hrefs = [
        f"https://data.source.coop/fieldmaps/international/file-{i}.pmtiles" for i in range(10)
    ] + [
        f"https://data.source.coop/jbants/summerland-open-data/file-{i}.pmtiles" for i in range(10)
    ]

    async def go():
        async with client:
            return await asyncio.gather(*(lookup.candidates(href) for href in hrefs))

    results = run(go())
    assert all(len(result) == 2 for result in results)
    assert calls.count(CONNECTIONS_URL) == 1
    assert calls.count(_product_url("fieldmaps", "international")) == 1
    assert calls.count(_product_url("jbants", "summerland-open-data")) == 1


def test_a_failed_product_lookup_is_not_retried_within_the_same_build():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append(url)
        if url == CONNECTIONS_URL:
            return httpx.Response(200, json=CONNECTIONS)
        return httpx.Response(500)

    client = make_client(handler)
    lookup = SourceCoopLookup(client)
    href = "https://data.source.coop/acct/prod/file.pmtiles"

    async def go():
        async with client:
            await lookup.candidates(href)
            await lookup.candidates(href)

    run(go())
    assert calls.count(_product_url("acct", "prod")) == 1
    assert lookup.lookup_failures == 1


# ---------------------------------------------------------------------------
# review round 1, item 2: a cancelled connections fetch must not disable
# the lookup for the rest of the build
# ---------------------------------------------------------------------------


def test_a_cancelled_connections_fetch_is_retried_not_cached_as_unavailable():
    release = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == CONNECTIONS_URL:
            await release.wait()
            return httpx.Response(200, json=CONNECTIONS)
        for (account, product), doc in PRODUCTS.items():
            if str(request.url) == _product_url(account, product):
                return httpx.Response(200, json=doc)
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    lookup = SourceCoopLookup(client)
    href = "https://data.source.coop/fieldmaps/international/file.pmtiles"

    async def go():
        async with client:
            task = asyncio.ensure_future(lookup.candidates(href))
            await asyncio.sleep(0)  # let it reach, and block on, the connections fetch
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            # The cancelled call must not have marked the lookup as
            # permanently unavailable -- a second call, now able to
            # complete, must still get the real API candidate.
            release.set()
            return await lookup.candidates(href)

    result = asyncio.run(go())
    assert len(result) == 2
    assert result[0].startswith("https://s3.eu-central-1.amazonaws.com/")


# ---------------------------------------------------------------------------
# the 2,000-product cap
# ---------------------------------------------------------------------------


def test_product_lookup_cap_falls_back_to_the_legacy_guess_only():
    client = make_client(make_api_handler())
    lookup = SourceCoopLookup(client, max_products=1)
    href_a = "https://data.source.coop/fieldmaps/international/file.pmtiles"
    href_b = "https://data.source.coop/jbants/summerland-open-data/file.pmtiles"

    async def go():
        async with client:
            first = await lookup.candidates(href_a)
            second = await lookup.candidates(href_b)
            return first, second

    first, second = run(go())
    assert len(first) == 2  # under the cap: api candidate present
    assert second == [sourcecoop.source_coop_rewrite(href_b)]  # over the cap: legacy only
