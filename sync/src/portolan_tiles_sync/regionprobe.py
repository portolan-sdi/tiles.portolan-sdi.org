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
one region must not silently move every group somewhere else"). A single
URL's per-result ``"error"`` entry is simply dropped from that region's
readings, never counted as a zero-millisecond read.

``client_factory`` is the same dependency-injection seam every AWS call in
this package uses (``publish.py``'s ``s3_client``/``cloudfront_client``):
tests pass a fake with no boto3 calls and no network; ``cli.py`` passes
one that builds a real, region-scoped ``boto3.client("lambda", ...)``.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from . import routing

#: contracts.md §10 / plan Global Constraints: the one name, everywhere.
PROBE_FUNCTION_NAME = "portolan-region-probe"

#: How many archive URLs ``probe_regions`` samples per storage group
#: (``routing.sample_urls``'s own default is 4; named here too so a caller
#: never has to import both modules to know the default).
DEFAULT_SAMPLE_PER_GROUP = 4

#: contracts.md §10: the probe Lambda accepts at most 64 URLs per
#: invocation; a larger sampled set is chunked into several invokes.
MAX_URLS_PER_INVOKE = 64


@dataclass(frozen=True, slots=True)
class RegionProbeResult:
    """One run's measurements, ready for ``routing.assign_group``/
    ``routing.routing_state``.

    ``medians_by_group`` holds only regions that reported AND had at least
    one usable (non-error) timing for that group's sample -- a group with
    no successful read anywhere is simply absent, not an empty dict.
    ``regions_reported`` is every region whose invokes all came back
    parseable and self-consistent this run, in the order probed.
    ``samples_by_group`` is how many archive URLs were sampled for each
    group this run (``routing_state``'s own ``samples`` field), regardless
    of how many of them any region managed to read.
    """

    medians_by_group: dict[str, dict[str, float]]
    regions_reported: list[str]
    samples_by_group: dict[str, int]
    warnings: list[str]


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
        return None, f"region {region!r} invoke response Payload could not be read: {exc!r}"
    try:
        data = json.loads(raw)
    except (TypeError, ValueError) as exc:
        return None, f"region {region!r} invoke returned unparseable JSON: {exc!r}"
    if not isinstance(data, Mapping):
        return None, f"region {region!r} invoke returned a non-object payload"
    reported_region = data.get("region")
    if reported_region != region:
        return None, (
            f"region {region!r} invoke returned a payload naming a different "
            f"region ({reported_region!r})"
        )
    results = data.get("results")
    if not isinstance(results, list):
        return None, f"region {region!r} invoke returned a payload with no 'results' list"
    return results, None


def _ordered_samples(
    members_by_group: Mapping[str, Sequence[str]], *, sample_limit: int
) -> tuple[dict[str, list[str]], dict[str, str], list[str]]:
    """``(samples_by_group, url_to_group, all_urls)``: a deterministic sample
    per group (``routing.sample_urls``), and the flat, deduplicated, ordered
    list of every sampled URL across every group (sorted by group key, so
    the resulting invoke chunks never depend on the caller's dict order).
    """
    samples_by_group: dict[str, list[str]] = {
        group: routing.sample_urls(urls, limit=sample_limit)
        for group, urls in members_by_group.items()
    }
    url_to_group: dict[str, str] = {}
    all_urls: list[str] = []
    for group in sorted(samples_by_group):
        for url in samples_by_group[group]:
            if url not in url_to_group:
                url_to_group[url] = group
                all_urls.append(url)
    return samples_by_group, url_to_group, all_urls


def _probe_one_region(
    client: Any, region: str, chunks: Sequence[Sequence[str]]
) -> tuple[dict[str, float] | None, str | None]:
    """Every chunk's invoke for one region. Returns ``(url -> ms, None)``
    when every chunk's invoke reported cleanly, or ``(None, reason)`` for
    the first chunk that did not -- the whole region is excluded then, per
    contracts.md §10's "a region is 'reported' only if every one of its
    invokes returned a parseable payload whose region equals the region
    asked"."""
    url_ms: dict[str, float] = {}
    for chunk in chunks:
        try:
            response = client.invoke(
                FunctionName=PROBE_FUNCTION_NAME,
                Payload=json.dumps({"urls": list(chunk)}).encode("utf-8"),
            )
        except Exception as exc:  # noqa: BLE001 - a region's own failure, never the build's
            return None, f"region {region!r} invoke raised {type(exc).__name__}: {exc}"
        results, reason = _parse_invoke_response(response, region=region)
        if results is None:
            return None, reason
        for entry in results:
            if not isinstance(entry, Mapping):
                continue
            url = entry.get("url")
            if not isinstance(url, str):
                continue
            if "error" in entry:
                # contracts.md §10 / fix round, item 7: dropped, never a
                # zero-millisecond reading.
                continue
            ms = entry.get("ms")
            if isinstance(ms, bool) or not isinstance(ms, (int, float)):
                continue
            url_ms[url] = float(ms)
    return url_ms, None


def probe_regions(
    *,
    members_by_group: Mapping[str, Sequence[str]],
    regions: Sequence[str],
    client_factory: Callable[[str], Any],
    sample_limit: int = DEFAULT_SAMPLE_PER_GROUP,
) -> RegionProbeResult:
    """Time a bounded sample of each storage group's archives from every
    region (contracts.md §10), one synchronous ``invoke`` per region per
    chunk of at most ``MAX_URLS_PER_INVOKE`` sampled URLs.

    ``client_factory(region)`` builds (or fakes) the Lambda client for one
    region; it is called at most once per region. A region whose
    ``client_factory`` call itself raises, whose ``invoke`` raises, or
    whose response fails ``_parse_invoke_response`` for any reason is
    excluded from ``regions_reported`` with a warning naming the region and
    the reason -- never a raised exception (Review Focus 5).
    """
    samples_by_group, _url_to_group, all_urls = _ordered_samples(
        members_by_group, sample_limit=sample_limit
    )
    sample_counts = {group: len(urls) for group, urls in samples_by_group.items()}

    if not all_urls:
        return RegionProbeResult(
            medians_by_group={}, regions_reported=[], samples_by_group=sample_counts, warnings=[]
        )

    chunks = _chunks(all_urls, MAX_URLS_PER_INVOKE)

    warnings: list[str] = []
    regions_reported: list[str] = []
    per_region_url_ms: dict[str, dict[str, float]] = {}
    for region in regions:
        try:
            client = client_factory(region)
        except Exception as exc:  # noqa: BLE001 - one region's client must not fail the run
            warnings.append(
                f"gateway_routing: region {region!r} excluded: could not build its client "
                f"({type(exc).__name__}: {exc})"
            )
            continue
        url_ms, reason = _probe_one_region(client, region, chunks)
        if url_ms is None:
            warnings.append(f"gateway_routing: region {region!r} excluded: {reason}")
            continue
        regions_reported.append(region)
        per_region_url_ms[region] = url_ms

    medians_by_group: dict[str, dict[str, float]] = {}
    for group, urls in samples_by_group.items():
        group_medians: dict[str, float] = {}
        for region, url_ms in per_region_url_ms.items():
            values = [url_ms[url] for url in urls if url in url_ms]
            median = routing.median_ms(values)
            if median is not None:
                group_medians[region] = median
        if group_medians:
            medians_by_group[group] = group_medians

    return RegionProbeResult(
        medians_by_group=medians_by_group,
        regions_reported=regions_reported,
        samples_by_group=sample_counts,
        warnings=warnings,
    )
