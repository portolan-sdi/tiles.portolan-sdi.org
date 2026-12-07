"""End-to-end ``build`` CLI tests for the region-probe routing step
(multi-region gateway plan, Task 9; docs/contracts.md §6/§11/§12).

Drives ``cli.main`` with a faked ``manifest.prepare_manifests`` (same
pattern as ``test_cli.py``) and a fake Lambda client factory monkeypatched
onto ``cli._lambda_client_factory`` -- the CLI's own injection seam for the
one AWS call this step makes, network-free per global-constraints.md.
"""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path

from botocore.exceptions import ClientError

from portolan_tiles_sync import cli, manifest, probe, regionprobe
from portolan_tiles_sync.manifest import BreakerResult, PrepareResult

GATEWAY_URL = "https://storage.googleapis.com/carto-open-catalogs/a.pmtiles"
GATEWAY_GROUP = "https://storage.googleapis.com/carto-open-catalogs"
GATEWAY_KEY = "carto/boundaries"


def _routing_key(gateway_key: str) -> str:
    return hashlib.sha256(gateway_key.encode()).hexdigest()[:32]


def _tileset_record(**overrides) -> dict:
    record = {
        "catalog": "carto",
        "collection_id": "boundaries",
        "collection_href": "https://example.com/collection.json",
        "title": "Boundaries",
        "description": "Boundaries",
        "kind": "vector",
        "href": GATEWAY_URL,
        "read_url": GATEWAY_URL,
        "version": "111111111111",
        "size": 999,
        "etag": '"abc"',
        "last_modified": "Sun, 01 Jan 2025 00:00:00 GMT",
        "header": {
            "tile_type": "mvt",
            "tile_compression": "none",
            "minzoom": 0,
            "maxzoom": 4,
            "bounds": [-1.0, -1.0, 1.0, 1.0],
            "center": [0.0, 0.0, 0],
        },
        "vector_layers": [],
        "default_layers": [],
        "attribution": None,
        "license": None,
        "status": "ok",
        "first_seen": "2026-01-01T00:00:00+00:00",
        "last_ok": "2026-11-18T00:00:00+00:00",
        "last_probed": "2026-11-18T00:00:00+00:00",
        "fail_count": 0,
        "fail_reason": None,
        "retired_since": None,
        "styles": [],
    }
    record.update(overrides)
    return record


def make_result(
    *,
    with_gateway_entry: bool = True,
    tripped: bool = False,
    previous_full: dict | None = None,
) -> PrepareResult:
    warnings: list[str] = []
    full = {
        "schema": 1,
        "generated": "2026-11-25T00:00:00+00:00",
        "registry_generated": "2026-11-24T00:00:00+00:00",
        "catalogs": {},
        "tilesets": {GATEWAY_KEY: _tileset_record()} if with_gateway_entry else {},
        "rasters": {},
        "styles": {},
        "basemaps": {},
        "warnings": warnings,
    }
    gateway_vector = (
        {GATEWAY_KEY: {"u": GATEWAY_URL, "v": "abc", "t": "mvt", "z": [0, 10]}}
        if with_gateway_entry
        else {}
    )
    gateway = {
        "schema": 1,
        "generated": full["generated"],
        "vector": gateway_vector,
        "basemaps": {},
    }
    breaker = BreakerResult(tripped=tripped, changed_or_removed=3, removed=0, threshold=20)
    return PrepareResult(
        full=full,
        gateway=gateway,
        breaker=breaker,
        status_counts={"ok": 10},
        # The same list object as full["warnings"] (matches how
        # manifest.assemble_manifests builds a real PrepareResult) so that
        # cli.py's result.warnings.extend(...) calls are visible on
        # result.full["warnings"] too, exactly like the real pipeline.
        warnings=warnings,
        freshness=probe.FreshnessSummary(),
        previous_full=previous_full,
    )


async def _fake_prepare(**kwargs):
    return _fake_prepare.result  # set by each test


def _payload(data: object) -> io.BytesIO:
    return io.BytesIO(json.dumps(data).encode("utf-8"))


class _FakeLambdaClient:
    def __init__(self, region: str, ms: float | None, *, raises: bool = False) -> None:
        self.region = region
        self.ms = ms
        self.raises = raises

    def invoke(self, *, FunctionName: str, Payload: bytes) -> dict:
        if self.raises:
            raise RuntimeError("AccessDeniedException: not authorized")
        urls = json.loads(Payload)["urls"]
        results = [{"url": url, "ms": self.ms, "status": 206} for url in urls]
        return {
            "StatusCode": 200,
            "Payload": _payload({"region": self.region, "results": results}),
        }


def _client_factory(ms_by_region: dict[str, float], *, failing_regions: frozenset = frozenset()):
    def factory(region: str) -> _FakeLambdaClient:
        if region in failing_regions:
            return _FakeLambdaClient(region, None, raises=True)
        return _FakeLambdaClient(region, ms_by_region.get(region, 1.0))

    return factory


def _read_full(tmp_path) -> dict:
    return json.loads((tmp_path / "manifest" / "full.json").read_text())


def test_build_writes_gateway_routing_and_manifest_routing_json(tmp_path, monkeypatch) -> None:
    result = make_result()
    _fake_prepare.result = result
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)
    monkeypatch.setattr(
        cli,
        "_lambda_client_factory",
        _client_factory({"us-west-2": 398.0, "eu-central-1": 41.0}),
    )

    exit_code = cli.main(
        [
            "build",
            "--out",
            str(tmp_path),
            "--gateway-regions",
            "us-west-2,eu-central-1",
        ]
    )

    assert exit_code == 0
    full = _read_full(tmp_path)
    group = full["gateway_routing"]["groups"][GATEWAY_GROUP]
    assert group["region"] == "eu-central-1"
    assert group["reason"] == "new group"
    routing_doc = json.loads((tmp_path / "manifest" / "routing.json").read_text())
    assert routing_doc["keys"] == {_routing_key(GATEWAY_KEY): "eu-central-1"}


def test_build_without_gateway_regions_writes_neither(tmp_path, monkeypatch) -> None:
    result = make_result()
    _fake_prepare.result = result
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)

    exit_code = cli.main(["build", "--out", str(tmp_path), "--skip-basemaps"])

    assert exit_code == 0
    full = _read_full(tmp_path)
    assert "gateway_routing" not in full
    assert not (tmp_path / "manifest" / "routing.json").exists()


def test_build_with_only_the_home_region_writes_an_empty_key_map(tmp_path, monkeypatch) -> None:
    result = make_result()
    _fake_prepare.result = result
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)
    monkeypatch.setattr(cli, "_lambda_client_factory", _client_factory({"us-west-2": 10.0}))

    exit_code = cli.main(
        ["build", "--out", str(tmp_path), "--gateway-regions", "us-west-2"]
    )

    assert exit_code == 0
    full = _read_full(tmp_path)
    group = full["gateway_routing"]["groups"][GATEWAY_GROUP]
    assert group["region"] == "us-west-2"
    routing_doc = json.loads((tmp_path / "manifest" / "routing.json").read_text())
    assert routing_doc["keys"] == {}


def test_a_failed_routing_step_carries_the_previous_state_forward_and_warns(
    tmp_path, monkeypatch
) -> None:
    previous_full = {
        "gateway_routing": {
            "schema": 1,
            "measured": "2026-11-01T00:00:00Z",
            "regions": ["us-west-2", "eu-central-1"],
            "groups": {
                GATEWAY_GROUP: {
                    "region": "eu-central-1",
                    "pending_region": None,
                    "pending_runs": 0,
                    "medians_ms": {"us-west-2": 398.0, "eu-central-1": 41.0},
                    "samples": 1,
                    "tilesets": 1,
                    "reason": "new group",
                }
            },
        }
    }
    result = make_result(previous_full=previous_full)
    _fake_prepare.result = result
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)
    # Every region fails the same way an AccessDenied would (role not yet
    # permitted to invoke the probes) -- indistinguishable from any other
    # region failure to this step.
    monkeypatch.setattr(
        cli,
        "_lambda_client_factory",
        _client_factory({}, failing_regions=frozenset({"us-west-2", "eu-central-1"})),
    )

    exit_code = cli.main(
        [
            "build",
            "--out",
            str(tmp_path),
            "--gateway-regions",
            "us-west-2,eu-central-1",
        ]
    )

    assert exit_code == 0  # Review Focus 5 / plan constraints: never affects the exit code
    full = _read_full(tmp_path)
    group = full["gateway_routing"]["groups"][GATEWAY_GROUP]
    assert group["region"] == "eu-central-1"  # unchanged, carried forward verbatim
    assert full["gateway_routing"]["measured"] == "2026-11-01T00:00:00Z"
    routing_doc = json.loads((tmp_path / "manifest" / "routing.json").read_text())
    assert routing_doc["keys"] == {_routing_key(GATEWAY_KEY): "eu-central-1"}
    assert any("routing step failed" in warning for warning in full["warnings"])


def test_a_partial_run_skips_routing_and_carries_the_previous_state(tmp_path, monkeypatch) -> None:
    previous_full = {
        "gateway_routing": {
            "schema": 1,
            "measured": "2026-11-01T00:00:00Z",
            "regions": ["us-west-2", "eu-central-1"],
            "groups": {
                GATEWAY_GROUP: {
                    "region": "eu-central-1",
                    "pending_region": None,
                    "pending_runs": 0,
                    "medians_ms": {"us-west-2": 398.0, "eu-central-1": 41.0},
                    "samples": 1,
                    "tilesets": 1,
                    "reason": "new group",
                }
            },
        }
    }
    result = make_result(previous_full=previous_full)
    _fake_prepare.result = result
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)

    class _MustNotBeCalled:
        def invoke(self, **kwargs: object) -> dict:
            raise AssertionError("a partial run must never probe")

    monkeypatch.setattr(cli, "_lambda_client_factory", lambda region: _MustNotBeCalled())

    exit_code = cli.main(
        [
            "build",
            "--out",
            str(tmp_path),
            "--gateway-regions",
            "us-west-2,eu-central-1",
            "--catalog",
            "carto",
        ]
    )

    assert exit_code == 0
    full = _read_full(tmp_path)
    assert full["partial"] is True
    group = full["gateway_routing"]["groups"][GATEWAY_GROUP]
    assert group["region"] == "eu-central-1"
    routing_doc = json.loads((tmp_path / "manifest" / "routing.json").read_text())
    assert routing_doc["keys"] == {_routing_key(GATEWAY_KEY): "eu-central-1"}


def test_build_skip_routing_flag_skips_even_with_gateway_regions(tmp_path, monkeypatch) -> None:
    result = make_result()
    _fake_prepare.result = result
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)

    class _MustNotBeCalled:
        def invoke(self, **kwargs: object) -> dict:
            raise AssertionError("--skip-routing must never probe")

    monkeypatch.setattr(cli, "_lambda_client_factory", lambda region: _MustNotBeCalled())

    exit_code = cli.main(
        [
            "build",
            "--out",
            str(tmp_path),
            "--gateway-regions",
            "us-west-2,eu-central-1",
            "--skip-routing",
        ]
    )

    assert exit_code == 0
    full = _read_full(tmp_path)
    assert "gateway_routing" not in full
    assert not (tmp_path / "manifest" / "routing.json").exists()


def test_home_region_not_reporting_does_not_move_groups_currently_assigned_home(
    tmp_path, monkeypatch
) -> None:
    # Review fix round 1, minor 1: the HOME region is nothing special to
    # this step -- a group currently assigned home must stay home when
    # home does not report, even though another region DID report and
    # the step as a whole succeeds (it is not "no region reported").
    previous_full = {
        "gateway_routing": {
            "schema": 1,
            "measured": "2026-11-01T00:00:00Z",
            "regions": ["us-west-2", "eu-central-1"],
            "groups": {
                GATEWAY_GROUP: {
                    "region": "us-west-2",
                    "pending_region": None,
                    "pending_runs": 0,
                    "medians_ms": {"us-west-2": 50.0, "eu-central-1": 45.0},
                    "samples": 1,
                    "tilesets": 1,
                    "reason": "new group",
                }
            },
        }
    }
    result = make_result(previous_full=previous_full)
    _fake_prepare.result = result
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)
    monkeypatch.setattr(
        cli,
        "_lambda_client_factory",
        _client_factory({"eu-central-1": 10.0}, failing_regions=frozenset({"us-west-2"})),
    )

    exit_code = cli.main(
        [
            "build",
            "--out",
            str(tmp_path),
            "--gateway-regions",
            "us-west-2,eu-central-1",
        ]
    )

    assert exit_code == 0
    full = _read_full(tmp_path)
    group = full["gateway_routing"]["groups"][GATEWAY_GROUP]
    assert group["region"] == "us-west-2"  # unchanged -- home itself didn't report
    assert "us-west-2" in group["reason"]


def test_lambda_client_factory_sets_connect_read_timeouts_and_retries(monkeypatch) -> None:
    # Review fix round 1, I1: an explicit botocore Config, through the
    # existing factory seam -- never boto3's bare defaults.
    captured: dict = {}

    def fake_boto3_client(service: str, **kwargs: object) -> str:
        captured["service"] = service
        captured.update(kwargs)
        return "fake-client"

    monkeypatch.setattr(cli.boto3, "client", fake_boto3_client)

    client = cli._lambda_client_factory("eu-central-1")

    assert client == "fake-client"
    assert captured["service"] == "lambda"
    assert captured["region_name"] == "eu-central-1"
    config = captured["config"]
    assert config.connect_timeout == 5
    assert config.read_timeout == 40
    assert config.retries == {"max_attempts": 2, "mode": "standard"}


def test_routing_summary_line_format_on_success(tmp_path, monkeypatch, capsys) -> None:
    result = make_result()
    _fake_prepare.result = result
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)
    monkeypatch.setattr(
        cli,
        "_lambda_client_factory",
        _client_factory({"us-west-2": 398.0, "eu-central-1": 41.0}),
    )

    cli.main(
        ["build", "--out", str(tmp_path), "--gateway-regions", "us-west-2,eu-central-1"]
    )

    out = capsys.readouterr().out
    assert (
        "Gateway routing: regions_reported=2/2 groups=1 moved=0 pending=0 carried_forward=no"
        in out
    )


def test_routing_summary_line_format_on_carried_forward(tmp_path, monkeypatch, capsys) -> None:
    previous_full = {
        "gateway_routing": {
            "schema": 1,
            "measured": "2026-11-01T00:00:00Z",
            "regions": ["us-west-2", "eu-central-1"],
            "groups": {
                GATEWAY_GROUP: {
                    "region": "eu-central-1",
                    "pending_region": None,
                    "pending_runs": 0,
                    "medians_ms": {"us-west-2": 398.0, "eu-central-1": 41.0},
                    "samples": 1,
                    "tilesets": 1,
                    "reason": "new group",
                }
            },
        }
    }
    result = make_result(previous_full=previous_full)
    _fake_prepare.result = result
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)
    monkeypatch.setattr(
        cli,
        "_lambda_client_factory",
        _client_factory({}, failing_regions=frozenset({"us-west-2", "eu-central-1"})),
    )

    cli.main(
        ["build", "--out", str(tmp_path), "--gateway-regions", "us-west-2,eu-central-1"]
    )

    out = capsys.readouterr().out
    assert (
        "Gateway routing: regions_reported=0/2 groups=1 moved=0 pending=0 carried_forward=yes"
        in out
    )


def test_full_json_validates_against_the_schema_with_gateway_routing(tmp_path, monkeypatch) -> None:
    import jsonschema

    result = make_result()
    _fake_prepare.result = result
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)
    monkeypatch.setattr(
        cli,
        "_lambda_client_factory",
        _client_factory({"us-west-2": 398.0, "eu-central-1": 41.0}),
    )

    exit_code = cli.main(
        [
            "build",
            "--out",
            str(tmp_path),
            "--gateway-regions",
            "us-west-2,eu-central-1",
        ]
    )
    assert exit_code == 0

    full = _read_full(tmp_path)
    schema_path = Path(__file__).parent.parent.parent / "schema" / "manifest-full.schema.json"
    schema = json.loads(schema_path.read_text())
    jsonschema.validate(full, schema)


def test_a_clienterror_during_the_routing_step_never_leaks_into_full_json_or_output(
    tmp_path, monkeypatch, capsys
) -> None:
    # Review fix round 2: an AccessDenied's message routinely carries the
    # account id, role ARN and function ARN -- none of that may reach
    # manifest/full.json or the (public, CI-logged) stdout/stderr.
    result = make_result()
    _fake_prepare.result = result
    monkeypatch.setattr(manifest, "prepare_manifests", _fake_prepare)

    hostile_response = {
        "Error": {
            "Code": "AccessDeniedException",
            "Message": (
                "User: arn:aws:sts::123456789012:assumed-role/gha-sync/session is not "
                "authorized to perform: lambda:InvokeFunction on resource: "
                "arn:aws:lambda:us-west-2:123456789012:function:portolan-region-probe"
            ),
        }
    }

    class RaisingClient:
        def invoke(self, **kwargs: object) -> dict:
            raise ClientError(hostile_response, "Invoke")

    monkeypatch.setattr(cli, "_lambda_client_factory", lambda region: RaisingClient())

    exit_code = cli.main(
        ["build", "--out", str(tmp_path), "--gateway-regions", "us-west-2,eu-central-1"]
    )

    assert exit_code == 0
    out, err = capsys.readouterr()
    full = _read_full(tmp_path)
    full_text = json.dumps(full)
    for leaked in ("123456789012", "arn:aws"):
        assert leaked not in out
        assert leaked not in err
        assert leaked not in full_text
    assert "ClientError" in full_text
    assert "AccessDeniedException" in full_text


def test_lambda_client_read_timeout_exceeds_the_probe_deadline_with_margin() -> None:
    # Fix round 1 (final fix wave), I1: "the Lambda client's read_timeout
    # (40 s) already exceeds the 25 s deadline + margin; leave it, but
    # assert the relation in a test so the two cannot drift." Converted to
    # seconds so a future change to either constant (regionprobe.py's
    # PROBE_DEADLINE_MS, in ms, or cli.py's _LAMBDA_CLIENT_CONFIG, in
    # seconds) that breaks the relation fails this test rather than being
    # discovered against a real, hung invocation.
    deadline_seconds = regionprobe.PROBE_DEADLINE_MS / 1000
    margin_seconds = 5
    assert cli._LAMBDA_CLIENT_CONFIG.read_timeout >= deadline_seconds + margin_seconds
