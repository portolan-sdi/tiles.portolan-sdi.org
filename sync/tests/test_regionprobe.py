"""Unit tests for ``regionprobe.py`` (docs/contracts.md §10, spec D4).

A fake Lambda client factory stands in for boto3: no network, no AWS. Each
fake client's ``invoke(FunctionName=..., Payload=...)`` returns a canned
response shaped like a real ``boto3`` Lambda ``invoke`` result: a dict with
a ``Payload`` object exposing ``.read()`` (bytes), and optionally
``FunctionError``.
"""

from __future__ import annotations

import io
import json

import pytest
from botocore.exceptions import ClientError

from portolan_tiles_sync.regionprobe import (
    DEFAULT_SAMPLE_PER_GROUP,
    MAX_URLS_PER_INVOKE,
    PROBE_FUNCTION_NAME,
    ROUTING_STEP_BUDGET_SECONDS,
    describe_exception_safely,
    probe_regions,
)


def _payload(data: object) -> io.BytesIO:
    return io.BytesIO(json.dumps(data).encode("utf-8"))


class FakeLambdaClient:
    """Records every ``invoke`` call and answers from a canned queue."""

    def __init__(self, region: str, responses: list[object]) -> None:
        self.region = region
        self._responses = list(responses)
        self.calls: list[dict] = []

    def invoke(self, *, FunctionName: str, Payload: bytes) -> dict:
        self.calls.append({"FunctionName": FunctionName, "urls": json.loads(Payload)["urls"]})
        response = self._responses.pop(0) if self._responses else {"region": self.region}
        return response


def _ok_response(region: str, results: list[dict]) -> dict:
    return {"StatusCode": 200, "Payload": _payload({"region": region, "results": results})}


def _client_factory(responses_by_region: dict[str, list[object]]):
    created: dict[str, FakeLambdaClient] = {}

    def factory(region: str) -> FakeLambdaClient:
        client = FakeLambdaClient(region, list(responses_by_region.get(region, [])))
        created[region] = client
        return client

    factory.created = created  # type: ignore[attr-defined]
    return factory


def test_one_invoke_per_region_with_the_sampled_urls() -> None:
    members_by_group = {
        "g1": ["https://a.example.com/1.pmtiles", "https://a.example.com/2.pmtiles"],
    }
    responses = {
        "us-west-2": [
            _ok_response(
                "us-west-2",
                [
                    {"url": "https://a.example.com/1.pmtiles", "ms": 10.0, "status": 206},
                    {"url": "https://a.example.com/2.pmtiles", "ms": 20.0, "status": 206},
                ],
            )
        ],
        "eu-central-1": [
            _ok_response(
                "eu-central-1",
                [
                    {"url": "https://a.example.com/1.pmtiles", "ms": 5.0, "status": 206},
                    {"url": "https://a.example.com/2.pmtiles", "ms": 6.0, "status": 206},
                ],
            )
        ],
    }
    factory = _client_factory(responses)
    result = probe_regions(
        members_by_group=members_by_group,
        regions=["us-west-2", "eu-central-1"],
        client_factory=factory,
    )
    assert result.regions_reported == ["us-west-2", "eu-central-1"]
    for region in ("us-west-2", "eu-central-1"):
        client = factory.created[region]  # type: ignore[attr-defined]
        assert len(client.calls) == 1
        assert client.calls[0]["FunctionName"] == PROBE_FUNCTION_NAME
        assert set(client.calls[0]["urls"]) == {
            "https://a.example.com/1.pmtiles",
            "https://a.example.com/2.pmtiles",
        }


def test_medians_are_per_group_per_region() -> None:
    members_by_group = {
        "g1": ["https://a.example.com/1.pmtiles", "https://a.example.com/2.pmtiles"],
        "g2": ["https://b.example.com/1.pmtiles"],
    }
    responses = {
        "us-west-2": [
            _ok_response(
                "us-west-2",
                [
                    {"url": "https://a.example.com/1.pmtiles", "ms": 398.0, "status": 206},
                    {"url": "https://a.example.com/2.pmtiles", "ms": 402.0, "status": 206},
                    {"url": "https://b.example.com/1.pmtiles", "ms": 50.0, "status": 206},
                ],
            )
        ],
        "eu-central-1": [
            _ok_response(
                "eu-central-1",
                [
                    {"url": "https://a.example.com/1.pmtiles", "ms": 41.0, "status": 206},
                    {"url": "https://a.example.com/2.pmtiles", "ms": 39.0, "status": 206},
                    {"url": "https://b.example.com/1.pmtiles", "ms": 300.0, "status": 206},
                ],
            )
        ],
    }
    factory = _client_factory(responses)
    result = probe_regions(
        members_by_group=members_by_group,
        regions=["us-west-2", "eu-central-1"],
        client_factory=factory,
    )
    assert result.medians_by_group["g1"] == {"us-west-2": 400.0, "eu-central-1": 40.0}
    assert result.medians_by_group["g2"] == {"us-west-2": 50.0, "eu-central-1": 300.0}
    assert result.samples_by_group == {"g1": 2, "g2": 1}


def test_chunks_more_than_64_urls_into_several_invokes() -> None:
    # 20 groups x 4 samples (the default) = 80 sampled URLs -> 2 chunks.
    members_by_group = {
        f"g{i}": [f"https://host{i}.example.com/{j}.pmtiles" for j in range(4)]
        for i in range(20)
    }
    all_urls = [url for urls in members_by_group.values() for url in urls]
    results = [{"url": url, "ms": 10.0, "status": 206} for url in all_urls]

    def make_response(urls: list[str]) -> dict:
        wanted = set(urls)
        return _ok_response(
            "us-west-2", [entry for entry in results if entry["url"] in wanted]
        )

    class ChunkedClient:
        def __init__(self) -> None:
            self.calls: list[list[str]] = []

        def invoke(self, *, FunctionName: str, Payload: bytes) -> dict:
            urls = json.loads(Payload)["urls"]
            self.calls.append(urls)
            return make_response(urls)

    client = ChunkedClient()
    result = probe_regions(
        members_by_group=members_by_group,
        regions=["us-west-2"],
        client_factory=lambda region: client,
    )
    assert len(client.calls) == 2
    assert all(len(call) <= MAX_URLS_PER_INVOKE for call in client.calls)
    assert sum(len(call) for call in client.calls) == 80
    assert result.regions_reported == ["us-west-2"]


def test_a_region_whose_invoke_raises_is_excluded_with_a_warning() -> None:
    # REVIEW FOCUS 5: a failing region never crashes the build and never
    # drags any other region's result down with it.
    members_by_group = {"g1": ["https://a.example.com/1.pmtiles"]}

    class RaisingClient:
        def invoke(self, **kwargs: object) -> dict:
            raise RuntimeError("boom")

    def factory(region: str):
        if region == "eu-central-1":
            return RaisingClient()
        return FakeLambdaClient(
            region,
            [
                _ok_response(
                    region, [{"url": "https://a.example.com/1.pmtiles", "ms": 10.0, "status": 206}]
                )
            ],
        )

    result = probe_regions(
        members_by_group=members_by_group,
        regions=["us-west-2", "eu-central-1"],
        client_factory=factory,
    )
    assert result.regions_reported == ["us-west-2"]
    assert any("eu-central-1" in warning for warning in result.warnings)
    assert result.medians_by_group["g1"] == {"us-west-2": 10.0}


def test_a_region_returning_FunctionError_is_excluded_with_a_warning() -> None:
    members_by_group = {"g1": ["https://a.example.com/1.pmtiles"]}
    responses = {
        "us-west-2": [
            {
                "StatusCode": 200,
                "FunctionError": "Unhandled",
                "Payload": _payload({"errorMessage": "boom"}),
            }
        ],
        "eu-central-1": [
            _ok_response(
                "eu-central-1",
                [{"url": "https://a.example.com/1.pmtiles", "ms": 5.0, "status": 206}],
            )
        ],
    }
    factory = _client_factory(responses)
    result = probe_regions(
        members_by_group=members_by_group,
        regions=["us-west-2", "eu-central-1"],
        client_factory=factory,
    )
    assert result.regions_reported == ["eu-central-1"]
    assert any("us-west-2" in warning for warning in result.warnings)


def test_a_region_returning_unparseable_json_is_excluded_with_a_warning() -> None:
    members_by_group = {"g1": ["https://a.example.com/1.pmtiles"]}
    responses = {
        "us-west-2": [{"StatusCode": 200, "Payload": io.BytesIO(b"not json")}],
        "eu-central-1": [
            _ok_response(
                "eu-central-1",
                [{"url": "https://a.example.com/1.pmtiles", "ms": 5.0, "status": 206}],
            )
        ],
    }
    factory = _client_factory(responses)
    result = probe_regions(
        members_by_group=members_by_group,
        regions=["us-west-2", "eu-central-1"],
        client_factory=factory,
    )
    assert result.regions_reported == ["eu-central-1"]
    assert any("us-west-2" in warning for warning in result.warnings)


def test_a_per_url_error_entry_is_dropped_not_counted_as_zero() -> None:
    members_by_group = {
        "g1": ["https://a.example.com/1.pmtiles", "https://a.example.com/2.pmtiles"]
    }
    responses = {
        "us-west-2": [
            _ok_response(
                "us-west-2",
                [
                    {"url": "https://a.example.com/1.pmtiles", "ms": 100.0, "status": 206},
                    {"url": "https://a.example.com/2.pmtiles", "error": "OSError: timeout"},
                ],
            )
        ],
    }
    factory = _client_factory(responses)
    result = probe_regions(
        members_by_group=members_by_group, regions=["us-west-2"], client_factory=factory
    )
    # Only the one successful reading counts -- the error entry must never
    # drag the median down toward zero.
    assert result.medians_by_group["g1"] == {"us-west-2": 100.0}


def test_a_group_with_no_successful_read_in_any_region_has_no_medians() -> None:
    members_by_group = {"g1": ["https://a.example.com/1.pmtiles"]}
    responses = {
        "us-west-2": [
            _ok_response(
                "us-west-2", [{"url": "https://a.example.com/1.pmtiles", "error": "boom"}]
            )
        ],
    }
    factory = _client_factory(responses)
    result = probe_regions(
        members_by_group=members_by_group, regions=["us-west-2"], client_factory=factory
    )
    assert result.regions_reported == ["us-west-2"]
    assert "g1" not in result.medians_by_group


def test_a_payload_naming_a_different_region_than_asked_is_rejected() -> None:
    members_by_group = {"g1": ["https://a.example.com/1.pmtiles"]}
    responses = {
        # Invoked as us-west-2, but the payload claims eu-central-1.
        "us-west-2": [
            _ok_response(
                "eu-central-1",
                [{"url": "https://a.example.com/1.pmtiles", "ms": 5.0, "status": 206}],
            )
        ],
    }
    factory = _client_factory(responses)
    result = probe_regions(
        members_by_group=members_by_group, regions=["us-west-2"], client_factory=factory
    )
    assert result.regions_reported == []
    assert any("us-west-2" in warning for warning in result.warnings)


def test_default_sample_per_group_matches_routing_default() -> None:
    assert DEFAULT_SAMPLE_PER_GROUP == 4


def test_no_urls_at_all_reports_nothing_and_never_invokes() -> None:
    class ShouldNotBeCalled:
        def invoke(self, **kwargs: object) -> dict:
            raise AssertionError("must not be invoked when there is nothing to sample")

    result = probe_regions(
        members_by_group={},
        regions=["us-west-2"],
        client_factory=lambda region: ShouldNotBeCalled(),
    )
    assert result.medians_by_group == {}
    assert result.regions_reported == []
    assert result.samples_by_group == {}
    assert result.warnings == []


@pytest.mark.parametrize(
    "bad_response",
    [
        {"StatusCode": 200},  # no Payload
        "not a dict",
    ],
    ids=["no-payload", "not-a-mapping"],
)
def test_a_malformed_invoke_response_is_excluded_with_a_warning(bad_response: object) -> None:
    class OneShotClient:
        def invoke(self, **kwargs: object) -> object:
            return bad_response

    result = probe_regions(
        members_by_group={"g1": ["https://a.example.com/1.pmtiles"]},
        regions=["us-west-2"],
        client_factory=lambda region: OneShotClient(),
    )
    assert result.regions_reported == []
    assert any("us-west-2" in warning for warning in result.warnings)


# ---------------------------------------------------------------------------
# Review fix round 1, C1: a usable sample requires status == 206, and a
# region must clear a per-group coverage bar to count as having reported
# for that group at all.
# ---------------------------------------------------------------------------


def test_a_fast_403_never_wins_a_group_over_a_slow_206() -> None:
    # The whole point of C1: a region that answers FAST with a non-206
    # status must never look like the best (lowest-ms) region.
    members_by_group = {"g1": ["https://a.example.com/1.pmtiles"]}
    responses = {
        "us-west-2": [
            _ok_response(
                "us-west-2",
                [{"url": "https://a.example.com/1.pmtiles", "ms": 300.0, "status": 206}],
            )
        ],
        "eu-central-1": [
            _ok_response(
                "eu-central-1",
                [{"url": "https://a.example.com/1.pmtiles", "ms": 5.0, "status": 403}],
            )
        ],
    }
    factory = _client_factory(responses)
    result = probe_regions(
        members_by_group=members_by_group,
        regions=["us-west-2", "eu-central-1"],
        client_factory=factory,
    )
    # Both regions reported at the transport level...
    assert set(result.regions_reported) == {"us-west-2", "eu-central-1"}
    # ...but eu-central-1's only sample was a non-206, so it never counts
    # as a measurement for this group at all.
    assert result.medians_by_group["g1"] == {"us-west-2": 300.0}
    assert any("eu-central-1" in warning for warning in result.warnings)


def test_a_plain_200_is_not_a_usable_sample() -> None:
    members_by_group = {"g1": ["https://a.example.com/1.pmtiles"]}
    responses = {
        "us-west-2": [
            _ok_response(
                "us-west-2", [{"url": "https://a.example.com/1.pmtiles", "ms": 1.0, "status": 200}]
            )
        ],
    }
    factory = _client_factory(responses)
    result = probe_regions(
        members_by_group=members_by_group, regions=["us-west-2"], client_factory=factory
    )
    assert "g1" not in result.medians_by_group


@pytest.mark.parametrize("bad_status", ["206", True, 206.0, None])
def test_a_non_integer_status_is_not_a_usable_sample(bad_status: object) -> None:
    members_by_group = {"g1": ["https://a.example.com/1.pmtiles"]}
    responses = {
        "us-west-2": [
            _ok_response(
                "us-west-2",
                [{"url": "https://a.example.com/1.pmtiles", "ms": 1.0, "status": bad_status}],
            )
        ],
    }
    factory = _client_factory(responses)
    result = probe_regions(
        members_by_group=members_by_group, regions=["us-west-2"], client_factory=factory
    )
    assert "g1" not in result.medians_by_group


def test_coverage_below_threshold_is_not_reported_for_that_group() -> None:
    # 4 sampled URLs, only 1 usable (206) -> required is ceil(4/2) = 2, so
    # this region does not count as having reported for the group at all.
    urls = [f"https://a.example.com/{i}.pmtiles" for i in range(4)]
    members_by_group = {"g1": urls}
    results = [{"url": urls[0], "ms": 10.0, "status": 206}] + [
        {"url": url, "ms": 1.0, "status": 404} for url in urls[1:]
    ]
    responses = {"us-west-2": [_ok_response("us-west-2", results)]}
    factory = _client_factory(responses)
    result = probe_regions(
        members_by_group=members_by_group,
        regions=["us-west-2"],
        client_factory=factory,
        sample_limit=4,
    )
    assert result.regions_reported == ["us-west-2"]
    assert "g1" not in result.medians_by_group
    assert any(
        "us-west-2" in warning and "coverage" in warning for warning in result.warnings
    )


def test_coverage_at_threshold_is_reported_for_that_group() -> None:
    # Same 4 URLs, but 2 usable this time -> meets ceil(4/2) = 2 exactly.
    urls = [f"https://a.example.com/{i}.pmtiles" for i in range(4)]
    members_by_group = {"g1": urls}
    results = [
        {"url": urls[0], "ms": 10.0, "status": 206},
        {"url": urls[1], "ms": 20.0, "status": 206},
    ] + [{"url": url, "ms": 1.0, "status": 404} for url in urls[2:]]
    responses = {"us-west-2": [_ok_response("us-west-2", results)]}
    factory = _client_factory(responses)
    result = probe_regions(
        members_by_group=members_by_group,
        regions=["us-west-2"],
        client_factory=factory,
        sample_limit=4,
    )
    assert result.medians_by_group["g1"] == {"us-west-2": 15.0}


# ---------------------------------------------------------------------------
# Review fix round 1, I1: an overall wall-clock budget for the whole
# measuring phase, with an injectable clock.
# ---------------------------------------------------------------------------


def test_routing_step_budget_constant_is_180_seconds() -> None:
    assert ROUTING_STEP_BUDGET_SECONDS == 180.0


def test_budget_exhausted_mid_run_excludes_remaining_regions_with_a_warning() -> None:
    members_by_group = {"g1": ["https://a.example.com/1.pmtiles"]}
    responses = {
        "us-west-2": [
            _ok_response(
                "us-west-2", [{"url": "https://a.example.com/1.pmtiles", "ms": 10.0, "status": 206}]
            )
        ],
        "eu-central-1": [
            _ok_response(
                "eu-central-1",
                [{"url": "https://a.example.com/1.pmtiles", "ms": 5.0, "status": 206}],
            )
        ],
    }
    factory = _client_factory(responses)
    # A fake clock that still has budget through the whole first region
    # (its deadline check in the main loop, and its one chunk's own
    # deadline check), then reports the budget spent from the second
    # region's deadline check onward.
    calls = {"n": 0}

    def clock() -> float:
        calls["n"] += 1
        return 0.0 if calls["n"] <= 3 else 1000.0

    result = probe_regions(
        members_by_group=members_by_group,
        regions=["us-west-2", "eu-central-1"],
        client_factory=factory,
        budget_seconds=180.0,
        clock=clock,
    )
    assert result.regions_reported == ["us-west-2"]
    assert any("eu-central-1" in warning and "budget" in warning for warning in result.warnings)
    assert result.medians_by_group["g1"] == {"us-west-2": 10.0}


# ---------------------------------------------------------------------------
# Review fix round 2: no exception message, or probe-supplied string, may
# ever reach a warning -- both end up in manifest/full.json and a public
# CI workflow log.
# ---------------------------------------------------------------------------

_HOSTILE_CLIENT_ERROR_RESPONSE = {
    "Error": {
        "Code": "AccessDeniedException",
        "Message": (
            "User: arn:aws:sts::123456789012:assumed-role/gha-sync/session is not "
            "authorized to perform: lambda:InvokeFunction on resource: "
            "arn:aws:lambda:us-west-2:123456789012:function:portolan-region-probe"
        ),
    }
}


def test_describe_exception_safely_keeps_the_class_and_code_never_the_message() -> None:
    exc = ClientError(_HOSTILE_CLIENT_ERROR_RESPONSE, "Invoke")
    described = describe_exception_safely(exc)
    assert "123456789012" not in described
    assert "arn:aws" not in described
    assert "ClientError" in described
    assert "AccessDeniedException" in described


def test_describe_exception_safely_drops_an_unsafe_error_code() -> None:
    hostile_code = {"Error": {"Code": "evil\narn:aws:iam::123456789012:role/x", "Message": "x"}}
    exc = ClientError(hostile_code, "Invoke")
    described = describe_exception_safely(exc)
    assert "123456789012" not in described
    assert described == "ClientError"


def test_a_clienterror_from_invoke_never_leaks_its_message_into_a_warning() -> None:
    class RaisingClient:
        def invoke(self, **kwargs: object) -> dict:
            raise ClientError(_HOSTILE_CLIENT_ERROR_RESPONSE, "Invoke")

    result = probe_regions(
        members_by_group={"g1": ["https://a.example.com/1.pmtiles"]},
        regions=["us-west-2"],
        client_factory=lambda region: RaisingClient(),
    )
    assert result.regions_reported == []
    assert len(result.warnings) == 1
    warning = result.warnings[0]
    assert "123456789012" not in warning
    assert "arn:aws" not in warning
    assert "ClientError" in warning
    assert "AccessDeniedException" in warning


def test_a_clienterror_building_the_client_never_leaks_its_message() -> None:
    def factory(region: str):
        raise ClientError(_HOSTILE_CLIENT_ERROR_RESPONSE, "GetCallerIdentity")

    result = probe_regions(
        members_by_group={"g1": ["https://a.example.com/1.pmtiles"]},
        regions=["us-west-2"],
        client_factory=factory,
    )
    warning = result.warnings[0]
    assert "123456789012" not in warning
    assert "arn:aws" not in warning
    assert "ClientError" in warning


def test_a_hostile_region_value_in_the_payload_is_not_echoed_raw() -> None:
    hostile = "<script>evil()</script>" + "x" * 200

    class OneShotClient:
        def invoke(self, **kwargs: object) -> dict:
            return _ok_response(hostile, [])

    result = probe_regions(
        members_by_group={"g1": ["https://a.example.com/1.pmtiles"]},
        regions=["us-west-2"],
        client_factory=lambda region: OneShotClient(),
    )
    assert result.regions_reported == []
    warning = result.warnings[0]
    assert hostile not in warning
    assert "invalid" in warning


def test_a_plain_region_like_value_in_the_payload_is_still_echoed() -> None:
    # A SAFE token (another real-looking region name) is still shown --
    # the point is refusing hostile content, not hiding everything.
    class OneShotClient:
        def invoke(self, **kwargs: object) -> dict:
            return _ok_response("ap-southeast-1", [])

    result = probe_regions(
        members_by_group={"g1": ["https://a.example.com/1.pmtiles"]},
        regions=["us-west-2"],
        client_factory=lambda region: OneShotClient(),
    )
    warning = result.warnings[0]
    assert "ap-southeast-1" in warning
