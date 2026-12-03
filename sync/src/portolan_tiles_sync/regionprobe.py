"""Measure per-region read times for storage groups (multi-region gateway
plan, Task 9; docs/contracts.md §10, §6; spec D4).

``probe_regions`` is the sync job's side of the region-probe Lambda
(``engines/region-probe/handler.py``, contracts.md §10): one synchronous
``invoke`` per region per chunk of sampled archive URLs, the timings fed
back as per-group, per-region medians for ``routing.assign_group``.

**Untrusted input, every region.** The probe Lambda can only be invoked by
the sync job's own role, but its *response* is still treated as hostile:
a region that raises, throttles, times out, returns ``FunctionError``,
returns unparseable JSON, or answers for a different region than the one
invoked costs only that region's measurement -- excluded with a warning,
never a raised exception (Review Focus 5: "A probe invocation failing in
one region must not silently move every group somewhere else").

**Review fix round 1, C1: a usable sample, and per-group coverage.** The
probe returns a status for every URL "whatever status code it got" --
untrusted all the same, since a host answering 403/404/416 (or any
redirect) quickly would otherwise contribute a fast, meaningless reading
that could win a group outright. A single result entry counts as a usable
sample only when its ``status`` is exactly ``206`` (the range was
honoured) AND its ``ms`` is a finite, non-negative real number
(``_usable_sample``); an ``"error"`` entry, any other status (including a
plain ``200``), and a non-numeric/boolean ``status`` or ``ms`` are all
simply dropped, never counted as a zero-millisecond read. Beyond that, a
region counts as having *reported for a given group* only when it
produced usable samples for at least half (rounded up) of that group's
sampled URLs this run -- a region whose reads mostly fail can never win a
group on one lucky fast read. The median for a region that clears this bar
is taken over its usable samples only. A region dropped from one or more
groups this way gets one bounded warning naming it, how many groups it
was dropped from, and how many non-usable answers it gave this run --
never one line per URL.

``client_factory`` is the same dependency-injection seam every AWS call in
this package uses (``publish.py``'s ``s3_client``/``cloudfront_client``):
tests pass a fake with no boto3 calls and no network; ``cli.py`` passes
one that builds a real, region-scoped ``boto3.client("lambda", ...)``.

**Review fix round 1, I1: an overall wall-clock budget.** Regions are
invoked sequentially (contracts.md §10's own Lambda deadline covers one
invocation, not the whole step), so ``probe_regions`` also takes a
``budget_seconds``/``clock`` pair: once the budget is spent, every region
(or mid-region, every chunk) not yet invoked is treated exactly like any
other "did not report" region -- excluded with a warning, never a raised
exception and never a reason to fail the whole step on its own.

**Review fix round 2: no exception message, or probe-supplied string, may
reach a warning.** Every warning in this module ends up in
``manifest/full.json["warnings"]`` and a CI workflow log, both public. A
real AWS error (notably ``botocore.exceptions.ClientError`` from an
AccessDenied, since the permission to invoke the probes arrives in a later
task) routinely carries the account id, role ARN and function ARN in its
*message* -- never its exception class or (for a ``ClientError``) its
short service error code, which are what every exception-derived warning
here uses instead (``describe_exception_safely``). A string that came out
of the probe's own response (a payload's ``region``, say) gets the same
treatment in reverse: echoed only through ``guard.item_hint`` AND only
when it is itself a short, plain token (``_safe_echo``) -- anything else,
including anything the bounded-echo helper had to touch, is simply
``"invalid"``.
"""

from __future__ import annotations

import json
import math
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from botocore.exceptions import ClientError

from . import guard, routing

#: Review fix round 2: a region name, an AWS error code, and anything else
#: this module ever echoes from an exception or a probe-supplied value are
#: all short, plain identifiers -- letters, digits, ``.``, ``_`` and ``-``.
#: Anything else is refused outright rather than echoed.
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


def describe_exception_safely(exc: BaseException) -> str:
    """``exc``, described WITHOUT its message -- only its class name, plus,
    for a ``botocore.exceptions.ClientError``, the AWS service's own short
    error code when it matches ``_SAFE_TOKEN_RE`` (Review fix round 2: a
    ``ClientError``'s message routinely contains the account id, role ARN
    and function ARN, and every description this module builds reaches
    ``manifest/full.json`` and a public workflow log; the class name and
    the bare error code never do)."""
    name = type(exc).__name__
    if isinstance(exc, ClientError):
        error = exc.response.get("Error") if isinstance(exc.response, dict) else None
        code = error.get("Code") if isinstance(error, dict) else None
        if isinstance(code, str) and _SAFE_TOKEN_RE.fullmatch(code):
            return f"{name} (code={code})"
    return name


def _safe_echo(value: Any) -> str:
    """``repr(value)`` when ``value`` is a string short and plain enough to
    be its own ``guard.item_hint`` AND match ``_SAFE_TOKEN_RE`` --
    ``"invalid"`` for anything else (a different type, control characters,
    an overlong string, or just one that doesn't look like a region name).
    Review fix round 2: a hostile probe payload's ``region`` (or any other
    value this module might someday echo) must never smuggle arbitrary
    text into a warning this way."""
    if not isinstance(value, str):
        return "invalid"
    if guard.item_hint(value) != value or not _SAFE_TOKEN_RE.fullmatch(value):
        return "invalid"
    return repr(value)

#: contracts.md §10 / plan Global Constraints: the one name, everywhere.
PROBE_FUNCTION_NAME = "portolan-region-probe"

#: How many archive URLs ``probe_regions`` samples per storage group
#: (``routing.sample_urls``'s own default is 4; named here too so a caller
#: never has to import both modules to know the default).
DEFAULT_SAMPLE_PER_GROUP = 4

#: contracts.md §10 allows up to 64 URLs per invocation, but the final fix
#: wave's I1 ruling lowers the sync side's own chunk size to 12 (the
#: probe's own limit is unchanged -- a hostile or future caller could still
#: send up to 64): measured read times from the far region (157-398 ms per
#: 16 KiB read, plus connection setup per URL --
#: .superpowers/sdd/2026-12-02-multi-region-gateway/multiregion-measurements.md)
#: mean a 64-URL chunk can take 20-50 s, past the probe's own
#: ``deadline_ms``. The tail of such a chunk then comes back ``"deadline"``
#: for every URL after the cutoff -- and because URLs used to be flattened
#: in sorted GROUP order (no interleaving), the alphabetically later groups
#: starved on EVERY run (``moved=0`` forever, visible only as a coverage
#: warning). 12 keeps one chunk's worst case comfortably inside
#: ``PROBE_DEADLINE_MS`` below, and ``_ordered_samples`` no longer flattens
#: group-by-group -- see its own docstring.
MAX_URLS_PER_INVOKE = 12

#: Review fix round 1 (final fix wave), I1: sent explicitly as every
#: invoke's ``deadline_ms`` (contracts.md §10 clamps this field to
#: 1,000-25,000; 25000 is the top of that range) -- comfortably above one
#: 12-URL chunk's worst measured case. ``attempts`` is deliberately left
#: at the probe's own default (2, unsent): the second read on the same
#: connection is the steady-state number this assignment should use.
PROBE_DEADLINE_MS = 25000

#: Review fix round 1 (final fix wave), I1: regions are invoked one after
#: another (never in parallel -- the plan's own constraint), so the whole
#: measuring phase gets one overall wall-clock budget rather than relying
#: solely on each invocation's own client-side timeout. Arithmetic: groups
#: x samples / 12 (urls per chunk, rounded up) = chunks; chunks x regions x
#: up to 25 s (``PROBE_DEADLINE_MS``), sequential. Today's real catalog (13
#: storage groups x 4 samples/group = 52 sampled URLs -> ceil(52/12) = 5
#: chunks) needs at most 5 x 25 s = 125 s PER region, so 600 s covers every
#: region configured today (2) many times over and leaves headroom as the
#: catalog or the region count grows (up to ``MAX_GATEWAY_REGIONS`` = 6,
#: infra/lib/config.ts) -- a region the budget runs out before reaching is
#: simply excluded, exactly like any other region that did not report
#: (D2: every region can serve every tileset, so this never fails the
#: build, only loses an optimisation for that run).
ROUTING_STEP_BUDGET_SECONDS = 600.0


@dataclass(frozen=True, slots=True)
class RegionProbeResult:
    """One run's measurements, ready for ``routing.assign_group``/
    ``routing.routing_state``.

    ``medians_by_group`` holds only the (group, region) pairs where the
    region both reported at the transport level AND cleared the per-group
    coverage bar (``_usable_sample``/``_coverage_required``) -- a group
    with no region clearing that bar is simply absent, not an empty dict.
    ``regions_reported`` is every region whose invokes all came back
    parseable and self-consistent this run (a transport-level notion,
    independent of per-group coverage), in the order probed.
    ``samples_by_group`` is how many archive URLs were sampled for each
    group this run (``routing_state``'s own ``samples`` field), regardless
    of how many of them any region managed to read usably.
    """

    medians_by_group: dict[str, dict[str, float]]
    regions_reported: list[str]
    samples_by_group: dict[str, int]
    warnings: list[str]


def _usable_sample(entry: Mapping[str, Any]) -> float | None:
    """``entry``'s ``ms``, or ``None`` when it is not a usable sample
    (Review fix round 1, C1): usable means ``status`` is exactly the
    integer ``206`` (the range was honoured -- an ``"error"`` entry has no
    ``status`` at all, and any other status, including a plain ``200``, is
    not a range read) AND ``ms`` is a finite, non-negative real number
    (``bool`` excluded, same rule as ``routing._usable_medians``)."""
    status = entry.get("status")
    if isinstance(status, bool) or not isinstance(status, int) or status != 206:
        return None
    ms = entry.get("ms")
    if isinstance(ms, bool) or not isinstance(ms, (int, float)):
        return None
    ms = float(ms)
    if not math.isfinite(ms) or ms < 0:
        return None
    return ms


def _chunks(items: Sequence[str], size: int) -> list[list[str]]:
    return [list(items[start : start + size]) for start in range(0, len(items), size)]


def _parse_invoke_response(
    response: Any, *, region: str
) -> tuple[list[Any] | None, str | None]:
    """One chunk's invoke response, parsed (contracts.md §10).

    Returns ``(results, None)`` on success, or ``(None, reason)`` when this
    invoke must be treated as the region not reporting at all -- a
    ``FunctionError``, a missing/unreadable ``Payload``, unparseable JSON,
    a non-object payload, a missing/non-list ``results``, or a ``region``
    in the payload that does not match the one asked.
    """
    if not isinstance(response, Mapping):
        return None, f"invoke response for region {region!r} was not an object"
    if response.get("FunctionError"):
        return None, f"region {region!r} invoke returned a FunctionError"
    payload_obj = response.get("Payload")
    if payload_obj is None:
        return None, f"region {region!r} invoke response had no Payload"
    try:
        raw = payload_obj.read()
    except Exception as exc:  # noqa: BLE001 - any read failure excludes the region, never raises
        return None, (
            f"region {region!r} invoke response Payload could not be read: "
            f"{describe_exception_safely(exc)}"
        )
    try:
        data = json.loads(raw)
    except (TypeError, ValueError) as exc:
        return None, (
            f"region {region!r} invoke returned unparseable JSON: {describe_exception_safely(exc)}"
        )
    if not isinstance(data, Mapping):
        return None, f"region {region!r} invoke returned a non-object payload"
    reported_region = data.get("region")
    if reported_region != region:
        return None, (
            f"region {region!r} invoke returned a payload naming a different "
            f"region ({_safe_echo(reported_region)})"
        )
    results = data.get("results")
    if not isinstance(results, list):
        return None, f"region {region!r} invoke returned a payload with no 'results' list"
    return results, None


def _ordered_samples(
    members_by_group: Mapping[str, Sequence[str]], *, sample_limit: int
) -> tuple[dict[str, list[str]], list[str]]:
    """``(samples_by_group, all_urls)``: a deterministic sample per group
    (``routing.sample_urls``), and the flat, deduplicated list of every
    sampled URL across every group.

    Review fix round 1 (final fix wave), I1: ``all_urls`` is INTERLEAVED
    round-robin across groups (in sorted group-key order; each group's own
    samples kept in their existing deterministic order) rather than
    flattened group-by-group -- so a chunk boundary, or the routing step's
    overall budget running out, cuts across every group roughly evenly
    instead of exhausting a few groups' full sample before touching the
    rest. Before this change, URLs were flattened group-by-group in sorted
    order, so once one invoke's chunk (or the whole run) ran out of time,
    the alphabetically LATER groups starved on every run. Still fully
    deterministic: the same ``members_by_group`` always interleaves the
    same way.
    """
    samples_by_group: dict[str, list[str]] = {
        group: routing.sample_urls(urls, limit=sample_limit)
        for group, urls in members_by_group.items()
    }
    ordered_groups = sorted(samples_by_group)
    max_samples = max((len(urls) for urls in samples_by_group.values()), default=0)
    seen: set[str] = set()
    all_urls: list[str] = []
    for round_index in range(max_samples):
        for group in ordered_groups:
            urls = samples_by_group[group]
            if round_index >= len(urls):
                continue
            url = urls[round_index]
            if url not in seen:
                seen.add(url)
                all_urls.append(url)
    return samples_by_group, all_urls


def _probe_one_region(
    client: Any,
    region: str,
    chunks: Sequence[Sequence[str]],
    *,
    deadline_at: float,
    clock: Callable[[], float],
) -> tuple[dict[str, float] | None, int, str | None]:
    """Every chunk's invoke for one region. Returns ``(url -> ms,
    non_usable_count, None)`` when every chunk's invoke reported cleanly,
    or ``(None, 0, reason)`` for the first chunk that did not -- the whole
    region is excluded then, per contracts.md §10's "a region is
    'reported' only if every one of its invokes returned a parseable
    payload whose region equals the region asked" -- including, per
    Review fix round 1 I1, a chunk the ``ROUTING_STEP_BUDGET_SECONDS``
    budget ran out before this region could reach.

    ``url_ms`` holds only *usable* samples (``_usable_sample``, C1);
    ``non_usable_count`` is how many result entries this region returned
    that were not (an error, a non-206 status, a non-numeric ``ms``, or a
    malformed entry), for the one bounded, per-region coverage warning the
    caller may add -- never one line per URL.
    """
    url_ms: dict[str, float] = {}
    non_usable_count = 0
    for chunk in chunks:
        if clock() >= deadline_at:
            return None, 0, (
                f"region {region!r} was not probed: the "
                f"{ROUTING_STEP_BUDGET_SECONDS:g}s routing-step budget was already spent"
            )
        try:
            response = client.invoke(
                FunctionName=PROBE_FUNCTION_NAME,
                Payload=json.dumps(
                    {"urls": list(chunk), "deadline_ms": PROBE_DEADLINE_MS}
                ).encode("utf-8"),
            )
        except Exception as exc:  # noqa: BLE001 - a region's own failure, never the build's
            return None, 0, f"region {region!r} invoke raised {describe_exception_safely(exc)}"
        results, reason = _parse_invoke_response(response, region=region)
        if results is None:
            return None, 0, reason
        for entry in results:
            if not isinstance(entry, Mapping):
                non_usable_count += 1
                continue
            url = entry.get("url")
            ms = _usable_sample(entry)
            if ms is None:
                non_usable_count += 1
                continue
            if not isinstance(url, str):
                non_usable_count += 1
                continue
            url_ms[url] = ms
    return url_ms, non_usable_count, None


def _coverage_required(sampled_count: int) -> int:
    """Review fix round 1, C1(b): a region must produce usable samples for
    at least half of a group's sampled URLs this run, rounded UP (so one
    sampled URL still requires one usable reading, not zero)."""
    return -(-sampled_count // 2)  # ceil division without importing math.ceil for ints


def probe_regions(
    *,
    members_by_group: Mapping[str, Sequence[str]],
    regions: Sequence[str],
    client_factory: Callable[[str], Any],
    sample_limit: int = DEFAULT_SAMPLE_PER_GROUP,
    budget_seconds: float = ROUTING_STEP_BUDGET_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> RegionProbeResult:
    """Time a bounded sample of each storage group's archives from every
    region (contracts.md §10), one synchronous ``invoke`` per region per
    chunk of at most ``MAX_URLS_PER_INVOKE`` sampled URLs, within one
    overall ``budget_seconds`` wall-clock budget for the whole call
    (Review fix round 1, I1; ``clock`` is injectable for tests).

    ``client_factory(region)`` builds (or fakes) the Lambda client for one
    region; it is called at most once per region. A region whose
    ``client_factory`` call itself raises, whose ``invoke`` raises, whose
    response fails ``_parse_invoke_response`` for any reason, or that the
    budget ran out before reaching, is excluded from ``regions_reported``
    with a warning naming the region and the reason -- never a raised
    exception (Review Focus 5).

    Within a region that DID report at the transport level, a group's
    median only includes that region when it cleared the per-group
    coverage bar (``_coverage_required``, C1(b)); a region dropped from
    one or more groups this way gets one bounded warning (counts, not
    URLs).
    """
    samples_by_group, all_urls = _ordered_samples(members_by_group, sample_limit=sample_limit)
    sample_counts = {group: len(urls) for group, urls in samples_by_group.items()}

    if not all_urls:
        return RegionProbeResult(
            medians_by_group={}, regions_reported=[], samples_by_group=sample_counts, warnings=[]
        )

    chunks = _chunks(all_urls, MAX_URLS_PER_INVOKE)
    deadline_at = clock() + budget_seconds

    warnings: list[str] = []
    regions_reported: list[str] = []
    per_region_url_ms: dict[str, dict[str, float]] = {}
    per_region_non_usable: dict[str, int] = {}
    for region in regions:
        if clock() >= deadline_at:
            warnings.append(
                f"gateway_routing: region {region!r} excluded: the "
                f"{budget_seconds:g}s routing-step budget was already spent"
            )
            continue
        try:
            client = client_factory(region)
        except Exception as exc:  # noqa: BLE001 - one region's client must not fail the run
            warnings.append(
                f"gateway_routing: region {region!r} excluded: could not build its client "
                f"({describe_exception_safely(exc)})"
            )
            continue
        url_ms, non_usable_count, reason = _probe_one_region(
            client, region, chunks, deadline_at=deadline_at, clock=clock
        )
        if url_ms is None:
            warnings.append(f"gateway_routing: region {region!r} excluded: {reason}")
            continue
        regions_reported.append(region)
        per_region_url_ms[region] = url_ms
        per_region_non_usable[region] = non_usable_count

    medians_by_group: dict[str, dict[str, float]] = {}
    #: Review fix round 1, C1(d): per region, how many groups it was
    #: dropped from for insufficient coverage -- one bounded warning per
    #: region after the loop below, never one line per URL or per group.
    dropped_groups_by_region: dict[str, int] = {}
    for group, urls in samples_by_group.items():
        required = _coverage_required(len(urls))
        group_medians: dict[str, float] = {}
        for region, url_ms in per_region_url_ms.items():
            values = [url_ms[url] for url in urls if url in url_ms]
            if len(values) < required:
                if required > 0:
                    dropped_groups_by_region[region] = dropped_groups_by_region.get(region, 0) + 1
                continue
            median = routing.median_ms(values)
            if median is not None:
                group_medians[region] = median
        if group_medians:
            medians_by_group[group] = group_medians

    for region, dropped_count in dropped_groups_by_region.items():
        warnings.append(
            f"gateway_routing: region {region!r} did not meet the coverage "
            f"threshold for {dropped_count} group(s) this run "
            f"({per_region_non_usable.get(region, 0)} non-usable answers)"
        )

    return RegionProbeResult(
        medians_by_group=medians_by_group,
        regions_reported=regions_reported,
        samples_by_group=sample_counts,
        warnings=warnings,
    )
