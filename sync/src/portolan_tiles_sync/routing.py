"""Storage groups, sampling, and the measured region-assignment rule
(docs/contracts.md §6, §11, §12; spec D4).

Pure logic -- no network, no AWS. A later task (9) measures real 16 KiB
range-read times per AWS region through a probe Lambda and feeds the
results through ``assign_group``; this module only groups archives by
storage location, picks a bounded, deterministic sample of URLs per
group, and decides -- given a group's per-region medians and its
previous assignment -- which region should serve it next, with enough
hysteresis that a near-tie never flaps.

**Untrusted input.** Every archive URL this module groups comes from a
publisher (``docs/contracts.md`` §1: the gateway manifest's ``u`` is
"the URL the gateway reads", crawled from registries a pull request can
point anywhere). The group key derived from it is later written into
``manifest/full.json`` and used as a dictionary key, so it must never be
unbounded, non-ASCII-hostile, or capable of raising -- ``storage_group_key``
reuses the package's existing URL checks (``urlsafety.unsafe_url_reasons``,
pure and syntactic; ``sanitize.bounded_url``) instead of writing new
parsing, and returns ``""`` for anything those checks refuse.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import statistics
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from . import guard, sanitize, urlsafety

#: Stability rule (spec D4): a group changes region only when another
#: region's median is better by at least this fraction AND at least
#: ``MARGIN_MS`` on ``CONSECUTIVE_RUNS`` consecutive runs.
MARGIN_FRACTION = 0.25
MARGIN_MS = 20.0
CONSECUTIVE_RUNS = 2

#: The single reason string for every way a group with no sticky history
#: ends up staying in the home region on this run (no measurement for the
#: home region at all, the home region already is the best one, or the
#: best region does not clear the margin) -- as opposed to the "new
#: group" reason used for the one case where it switches immediately.
HOME_REGION_FALLBACK_REASON = (
    "new group: no other region beat the home region by enough to move; staying there"
)

#: Above this many keys, ``routing_size_warnings`` warns (never raises --
#: REVIEW FOCUS-equivalent: a hostile or just large registry must not
#: crash the run, only be reported). The CloudFront KeyValueStore this
#: feeds (contracts.md §11) has its own hard limits; this is this job's
#: own early warning, well under them.
MAX_ROUTING_KEYS = 50_000

#: Above this many serialized bytes of the key -> region table,
#: ``routing_size_warnings`` warns (the KeyValueStore's own size budget).
KVS_SIZE_WARN_BYTES = 4 * 1024 * 1024


# ---------------------------------------------------------------------------
# storage_group_key
# ---------------------------------------------------------------------------

#: Hosts (or host suffixes) that multiplex many publishers behind one
#: hostname, so the group must also include the first path segment (the
#: bucket/account/container) -- spec D4: "scheme + host, plus the bucket /
#: account / container segment for multi-tenant hosts".
_MULTI_TENANT_SUFFIXES = (".blob.core.windows.net", ".r2.cloudflarestorage.com")
_MULTI_TENANT_EXACT_HOSTS = frozenset({"storage.googleapis.com", "s3.amazonaws.com"})

#: Path-style S3 (``s3.<region>.amazonaws.com`` or ``s3-<region>.amazonaws.com``,
#: and the legacy ``s3.amazonaws.com`` handled above). A VIRTUAL-hosted-style
#: bucket (``<bucket>.s3.<region>.amazonaws.com``) does NOT match this --
#: the bucket is already in the host, so the host alone is the group.
_PATH_STYLE_S3_RE = re.compile(r"^s3[.-][a-z0-9-]+\.amazonaws\.com$")


def _is_multi_tenant_host(host: str) -> bool:
    if host in _MULTI_TENANT_EXACT_HOSTS:
        return True
    if host.endswith(_MULTI_TENANT_SUFFIXES):
        return True
    return bool(_PATH_STYLE_S3_RE.fullmatch(host))


def storage_group_key(read_url: str) -> str:
    """The storage group a gateway-manifest ``u`` URL belongs to (spec D4):
    ``scheme://host``, lowercased, plus ``/`` + the first path segment for
    a multi-tenant host. ``""`` for anything unusable -- not ``https``, not
    a well-formed public hostname, too long, or otherwise refused by
    ``urlsafety.unsafe_url_reasons``/``sanitize.bounded_url`` -- so a
    hostile or malformed publisher URL can never raise here and never
    becomes a group of its own with a garbage key.
    """
    if sanitize.bounded_url(read_url) is None:
        return ""
    if urlsafety.unsafe_url_reasons(read_url):
        return ""
    parts = urlsplit(read_url)
    host = (parts.hostname or "").lower()
    if not host:
        return ""
    base = f"{parts.scheme.lower()}://{host}"
    if _is_multi_tenant_host(host):
        segment = parts.path.lstrip("/").split("/", 1)[0]
        if segment:
            return f"{base}/{segment}"
    return base


# ---------------------------------------------------------------------------
# group membership (from the gateway manifest's ``vector``/``basemaps``)
# ---------------------------------------------------------------------------


def _gateway_entries(gateway: Mapping[str, Any]) -> list[tuple[str, str]]:
    """Every ``(gateway key, u)`` pair from ``gateway["vector"]`` and
    ``gateway["basemaps"]`` (contracts.md §3) that is well-shaped enough to
    use; anything else (a non-object section, a non-string key, a non-object
    or url-less entry) is silently skipped rather than raising."""
    pairs: list[tuple[str, str]] = []
    for section in ("vector", "basemaps"):
        entries = gateway.get(section)
        if not isinstance(entries, Mapping):
            continue
        for key, entry in entries.items():
            if not isinstance(key, str) or not isinstance(entry, Mapping):
                continue
            url = entry.get("u")
            if isinstance(url, str):
                pairs.append((key, url))
    return pairs


def group_members(gateway: Mapping[str, Any]) -> dict[str, list[str]]:
    """Storage group -> sorted, unique ``u`` URLs of every ``vector`` and
    ``basemaps`` entry that belongs to it (contracts.md §3). A URL
    ``storage_group_key`` cannot place anywhere is left out entirely."""
    groups: dict[str, set[str]] = defaultdict(set)
    for _key, url in _gateway_entries(gateway):
        group = storage_group_key(url)
        if group:
            groups[group].add(url)
    return {group: sorted(urls) for group, urls in groups.items()}


def gateway_keys_by_group(gateway: Mapping[str, Any]) -> dict[str, list[str]]:
    """Storage group -> sorted gateway-manifest keys (``vector`` tileset
    IDs and ``basemaps`` ``<set>/<build>`` keys together, contracts.md §3)
    of every entry that belongs to it."""
    groups: dict[str, set[str]] = defaultdict(set)
    for key, url in _gateway_entries(gateway):
        group = storage_group_key(url)
        if group:
            groups[group].add(key)
    return {group: sorted(keys) for group, keys in groups.items()}


# ---------------------------------------------------------------------------
# sampling and medians
# ---------------------------------------------------------------------------


def sample_urls(urls: Sequence[str], *, limit: int = 4) -> list[str]:
    """A deterministic, evenly-spaced sample of at most ``limit`` URLs over
    ``sorted(set(urls))`` -- the same input always yields the same sample
    regardless of the caller's original ordering, and a group with at most
    ``limit`` distinct URLs is sampled in full."""
    unique = sorted(set(urls))
    total = len(unique)
    if limit <= 0 or total == 0:
        return []
    if total <= limit:
        return unique
    if limit == 1:
        return [unique[total // 2]]
    step = (total - 1) / (limit - 1)
    indices: list[int] = []
    seen: set[int] = set()
    for i in range(limit):
        index = round(i * step)
        if index in seen:
            continue
        seen.add(index)
        indices.append(index)
    return [unique[index] for index in indices]


def median_ms(values: Sequence[float]) -> float | None:
    """The median of ``values``, or ``None`` for an empty sequence (no
    successful measurement for this region this run)."""
    if not values:
        return None
    return statistics.median(values)


# ---------------------------------------------------------------------------
# assignment
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class GroupAssignment:
    """One storage group's region assignment for this run (spec D4).

    ``pending_region``/``pending_runs`` track hysteresis in progress: a
    candidate region that has met the margin, but not yet on
    ``CONSECUTIVE_RUNS`` consecutive runs, so the group has not switched
    yet. ``reason`` is a human-readable sentence naming which branch of
    the rule decided this -- published in ``gateway_routing`` (contracts.md
    §6) for operators, so it is never empty.
    """

    region: str
    pending_region: str | None
    pending_runs: int
    reason: str


def _usable_medians(medians: Mapping[str, Any]) -> dict[str, float]:
    """Only the entries of ``medians`` that are a real, finite, non-negative
    number (fix round 1, F1): a region reporting ``NaN``, +/-infinity, a
    negative value, ``None``, a string, or anything else non-numeric is
    treated exactly as "that region did not report" -- it is never
    compared, never picked as best, and can never "win" a margin test by
    being smaller than everything else for the wrong reason. ``bool`` is a
    ``int`` subclass in Python but is never a legitimate measurement, so it
    is excluded too."""
    usable: dict[str, float] = {}
    for region, value in medians.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        value = float(value)
        if not math.isfinite(value) or value < 0:
            continue
        usable[region] = value
    return usable


def _safe_pending_runs(value: Any) -> int:
    """``value`` as a non-negative ``int``, or ``0`` for anything else
    (hardening, task 9, left over from task 8's review): a caller that
    bypasses ``previous_routing_groups``'s own shape check -- which already
    enforces this -- could otherwise hand ``assign_group`` a non-numeric
    ``pending_runs`` (a string, say) and ``int(value or 0)`` would raise.
    ``bool`` is excluded (a subclass of ``int`` but never a legitimate
    count), matching ``_usable_medians``'s own rule."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


def _margin_met(current_ms: float, candidate_ms: float) -> bool:
    """Whether ``candidate_ms`` beats ``current_ms`` by at least
    ``MARGIN_FRACTION`` AND at least ``MARGIN_MS`` (spec D4: both, not
    either)."""
    if candidate_ms >= current_ms or current_ms <= 0:
        return False
    improvement = current_ms - candidate_ms
    return (improvement / current_ms) >= MARGIN_FRACTION and improvement >= MARGIN_MS


def _best_region(medians: Mapping[str, float]) -> str:
    """The region with the lowest median, ties broken alphabetically so the
    result never depends on the mapping's iteration order."""
    return min(medians, key=lambda region: (medians[region], region))


def _assign_new_group(*, medians: Mapping[str, float], home_region: str) -> GroupAssignment:
    """spec D4: "A new group with no history goes to the best region
    immediately when that margin is met, otherwise it stays in the home
    region" -- no two-run hysteresis for a first assignment, since there is
    no previous run to be stable relative to."""
    if home_region not in medians:
        return GroupAssignment(
            region=home_region,
            pending_region=None,
            pending_runs=0,
            reason=HOME_REGION_FALLBACK_REASON,
        )
    home_ms = medians[home_region]
    best = _best_region(medians)
    if best == home_region or not _margin_met(home_ms, medians[best]):
        return GroupAssignment(
            region=home_region,
            pending_region=None,
            pending_runs=0,
            reason=HOME_REGION_FALLBACK_REASON,
        )
    return GroupAssignment(region=best, pending_region=None, pending_runs=0, reason="new group")


def assign_group(
    *,
    medians: Mapping[str, Any],
    previous: Mapping[str, Any] | None,
    home_region: str,
    configured_regions: Sequence[str],
) -> GroupAssignment:
    """Decide this run's region for one storage group (spec D4).

    ``medians`` is this run's per-region median read time in ms for the
    group's sample, for every region that reported one -- a region that
    did not report (timed out, errored, or was never asked) is simply
    absent, never a sentinel value. A value that is not a finite,
    non-negative number (``NaN``, infinite, negative, ``None``, a string,
    ...) is treated the same as absent (fix round 1, F1) -- it can never
    win a comparison by being "smaller" than a real measurement for the
    wrong reason. ``previous`` is the group's previous ``gateway_routing``
    entry (``{"region": ..., "pending_region": ..., "pending_runs":
    ...}``), or ``None`` for a group with no history at all.

    ``configured_regions`` (fix round 1, F2) is the full, current
    ``gatewayRegions`` list, home region first -- ``home_region`` must
    equal ``configured_regions[0]`` (``ValueError`` otherwise: a
    programmer error, never data). A measurement for a region no longer in
    this list is ignored, just like a non-numeric one. A *previous*
    ``region`` no longer in this list means the group has effectively no
    history -- it is decided exactly as a brand-new group would be, so a
    decommissioned assignment heals instead of being kept forever (nothing
    can ever route there at the edge, but without this it would also never
    change). A *previous* ``pending_region`` no longer in the list is
    simply cleared (the run count restarts if a real candidate later
    qualifies).

    A group whose *current* region did not report a usable measurement
    this run -- including every region failing at once -- keeps its
    current assignment untouched (region, pending region and pending run
    count all carried forward exactly), since there is nothing new to
    decide from. Otherwise: if the current region is already the best
    one, any pending switch is cleared; if some other region beats it by
    at least ``MARGIN_FRACTION`` and ``MARGIN_MS``, that candidate accrues
    a pending run (restarting at 1 if a *different* region was pending)
    and the group switches once it has accrued ``CONSECUTIVE_RUNS`` in a
    row; otherwise -- a near-tie, or a margin met in only one of the two
    ways -- the group stays put and any pending switch is cleared.
    """
    if not configured_regions or configured_regions[0] != home_region:
        raise ValueError(
            f"home_region {home_region!r} must equal configured_regions[0]; "
            f"got configured_regions={list(configured_regions)!r}"
        )
    configured = set(configured_regions)
    usable = {
        region: value
        for region, value in _usable_medians(medians).items()
        if region in configured
    }

    if previous is not None and previous.get("region") not in configured:
        # F2: a decommissioned current region is "no history" -- the
        # new-group rule decides it fresh rather than keeping it forever.
        previous = None

    if previous is None:
        return _assign_new_group(medians=usable, home_region=home_region)

    pending_region = previous.get("pending_region")
    if pending_region is not None and pending_region not in configured:
        # F2: a decommissioned pending region is cleared, not kept.
        previous = {**previous, "pending_region": None, "pending_runs": 0}

    current_region = previous.get("region") or home_region
    if current_region not in usable:
        return GroupAssignment(
            region=current_region,
            pending_region=previous.get("pending_region"),
            pending_runs=_safe_pending_runs(previous.get("pending_runs")),
            reason=(
                f"region {current_region!r} did not report a usable measurement "
                "this run; keeping its current assignment"
            ),
        )

    current_ms = usable[current_region]
    best = _best_region(usable)

    if best == current_region:
        return GroupAssignment(
            region=current_region,
            pending_region=None,
            pending_runs=0,
            reason=f"{current_region} is already the best-measured region; pending cleared",
        )

    if not _margin_met(current_ms, usable[best]):
        return GroupAssignment(
            region=current_region,
            pending_region=None,
            pending_runs=0,
            reason=(
                f"{best} does not beat {current_region} by at least "
                f"{MARGIN_FRACTION:.0%} and {MARGIN_MS:g} ms; staying at {current_region}"
            ),
        )

    previous_pending_region = previous.get("pending_region")
    previous_pending_runs = _safe_pending_runs(previous.get("pending_runs"))
    pending_runs = previous_pending_runs + 1 if previous_pending_region == best else 1

    if pending_runs >= CONSECUTIVE_RUNS:
        return GroupAssignment(
            region=best,
            pending_region=None,
            pending_runs=0,
            reason=(
                f"switched from {current_region} to {best} after {pending_runs} "
                "consecutive runs meeting the margin"
            ),
        )
    return GroupAssignment(
        region=current_region,
        pending_region=best,
        pending_runs=pending_runs,
        reason=(
            f"{best} met the margin over {current_region} ({pending_runs}/"
            f"{CONSECUTIVE_RUNS} consecutive runs); staying at {current_region} "
            "pending confirmation"
        ),
    )


# ---------------------------------------------------------------------------
# routing keys and the published documents
# ---------------------------------------------------------------------------


def routing_key(gateway_key: str) -> str:
    """The CloudFront KeyValueStore key for a gateway-manifest key
    (contracts.md §11: the first 32 lowercase hex characters of SHA-256 --
    a tileset ID can exceed the store's key-length limit, this never
    does)."""
    return hashlib.sha256(gateway_key.encode()).hexdigest()[:32]


def desired_routing_keys(
    *,
    keys_by_group: Mapping[str, Sequence[str]],
    assignments: Mapping[str, GroupAssignment],
    home_region: str,
) -> tuple[dict[str, str], list[str]]:
    """The full desired KeyValueStore table (contracts.md §11): ``routing_key``
    of every gateway key in a group assigned away from the home region,
    mapped to that region. A group assigned to the home region, or with no
    assignment at all, contributes nothing -- "only non-home assignments
    are stored; an empty store means everything in the home region".

    Returns ``(desired, warnings)`` (fix round 1 minor: collision handling).
    ``routing_key`` only keeps the first 32 hex characters of a SHA-256
    digest, so two distinct gateway keys CAN collide. When they do and
    their assigned regions agree, one entry is written (harmless -- both
    keys wanted the same answer). When their regions disagree, the
    collision is unresolvable: neither is written (both keys fall back to
    the home region, the always-safe default), and a warning names both
    gateway keys so an operator can see it.
    """
    desired: dict[str, str] = {}
    #: routing key -> (first gateway key seen for it, its region) -- kept
    #: even for a key later found to collide, so every further collision
    #: against the same routing key is detected against the same baseline.
    first_seen: dict[str, tuple[str, str]] = {}
    conflicted: set[str] = set()
    warnings: list[str] = []
    for group, keys in keys_by_group.items():
        assignment = assignments.get(group)
        if assignment is None or assignment.region == home_region:
            continue
        for gateway_key in keys:
            key = routing_key(gateway_key)
            if key not in first_seen:
                first_seen[key] = (gateway_key, assignment.region)
                desired[key] = assignment.region
                continue
            other_key, other_region = first_seen[key]
            if other_region != assignment.region:
                conflicted.add(key)
                # Hardening (task 9, left over from task 8's review): the
                # colliding gateway keys come straight from a publisher's
                # tileset IDs, which have no length bound of their own --
                # echo them through the package's existing bounded-echo
                # helper (``guard.item_hint``) rather than raw, so a
                # pathologically long ID can never bloat this warning.
                warnings.append(
                    f"gateway_routing: routing key collision between gateway keys "
                    f"{guard.item_hint(other_key)!r} and {guard.item_hint(gateway_key)!r} "
                    f"(both hash to {key}) with different regions "
                    f"({other_region!r} vs {assignment.region!r}); neither is written, "
                    "both fall back to the home region"
                )
    for key in conflicted:
        desired.pop(key, None)
    return desired, warnings


def routing_state(
    *,
    assignments: Mapping[str, GroupAssignment],
    medians_by_group: Mapping[str, Mapping[str, Any]],
    keys_by_group: Mapping[str, Sequence[str]],
    samples_by_group: Mapping[str, int],
    regions: Sequence[str],
    measured_iso: str,
) -> dict[str, Any]:
    """The ``gateway_routing`` object of ``manifest/full.json`` (contracts.md
    §6): every group's assignment, the medians that decided it, how many
    archive URLs were sampled for it this run (``samples``), and how many
    gateway keys (tilesets, including basemap builds) share it.

    ``regions`` is the full configured ``gatewayRegions`` list (home
    first) -- the same list ``assign_group``'s ``configured_regions`` is
    built from. ``medians_ms`` is filtered to it (and to a finite,
    non-negative number, fix round 1 F1) the same way ``assign_group``
    filters before deciding, so the published state never shows a stray
    median for a decommissioned region or a nonsensical value. ``samples``
    (fix round 1, F4) comes from ``samples_by_group`` -- the number of
    archive URLs the caller sampled for the group this run, NOT the
    number of regions that reported a median; a group missing from
    ``samples_by_group`` is recorded as ``0``.
    """
    configured = set(regions)
    groups: dict[str, Any] = {}
    for group, assignment in assignments.items():
        medians = medians_by_group.get(group, {})
        usable = {
            region: value
            for region, value in _usable_medians(medians).items()
            if region in configured
        }
        groups[group] = {
            "region": assignment.region,
            "pending_region": assignment.pending_region,
            "pending_runs": assignment.pending_runs,
            "medians_ms": usable,
            "samples": int(samples_by_group.get(group, 0)),
            "tilesets": len(keys_by_group.get(group, ())),
            "reason": assignment.reason,
        }
    return {
        "schema": 1,
        "measured": measured_iso,
        "regions": list(regions),
        "groups": groups,
    }


#: The members a previous ``gateway_routing`` group entry must have, and
#: their expected plain-Python types (``previous_routing_groups``'s shape
#: check). ``pending_region`` is checked separately since it may be ``str``
#: or ``None``.
_REQUIRED_GROUP_MEMBERS: tuple[tuple[str, type | tuple[type, ...]], ...] = (
    ("region", str),
    ("pending_runs", int),
    ("medians_ms", dict),
    ("samples", int),
    ("tilesets", int),
    ("reason", str),
)


def _routing_group_shape_errors(entry: Any) -> list[str]:
    """Every way ``entry`` fails the ``gateway_routing`` group shape
    (contracts.md §6). ``[]`` means every field below may be read without a
    crash."""
    if not isinstance(entry, Mapping):
        return [f"not an object (a {type(entry).__name__})"]
    errors: list[str] = []
    for field, expected_type in _REQUIRED_GROUP_MEMBERS:
        if field not in entry:
            errors.append(f"missing {field!r}")
            continue
        value = entry[field]
        # bool is a subclass of int; pending_runs/samples/tilesets must be
        # plain, non-negative ints (counts), never True/False.
        if expected_type is int:
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                errors.append(f"{field!r}: not a non-negative int")
        elif not isinstance(value, expected_type):
            errors.append(f"{field!r}: not a {expected_type.__name__}")
    if "pending_region" not in entry:
        errors.append("missing 'pending_region'")
    elif entry["pending_region"] is not None and not isinstance(entry["pending_region"], str):
        errors.append("'pending_region': not a string or null")
    return errors


def previous_routing_groups(
    previous_full: Mapping[str, Any] | None,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """The previous run's ``gateway_routing.groups`` (contracts.md §6), with
    every entry shape-checked the same way a previous manifest's other
    record kinds are (``manifest.checked_previous_full``'s own pattern): a
    malformed entry is dropped with a warning rather than reaching
    ``assign_group`` and crashing there instead.

    ``({}, [])`` for no previous manifest, or one whose ``gateway_routing``
    (or its ``groups``) is missing or not an object -- an older manifest
    from before this field existed is "no history", not an error.
    """
    if previous_full is None:
        return {}, []
    section = previous_full.get("gateway_routing")
    if not isinstance(section, Mapping):
        return {}, []
    raw_groups = section.get("groups")
    if not isinstance(raw_groups, Mapping):
        return {}, []

    kept: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []
    for group_key, entry in raw_groups.items():
        if not isinstance(group_key, str):
            warnings.append(
                "previous gateway_routing: a group key is not a string; entry dropped"
            )
            continue
        errors = _routing_group_shape_errors(entry)
        if errors:
            warnings.append(
                f"previous gateway_routing: group {group_key!r} has an invalid "
                f"record shape ({'; '.join(errors)}); dropped"
            )
            continue
        kept[group_key] = dict(entry)
    return kept, warnings


def routing_document(keys: Mapping[str, str], *, generated_iso: str) -> dict[str, Any]:
    """``manifest/routing.json`` (contracts.md §12): a private ``manifest/``
    object, never routed by the edge, that mirrors the desired
    KeyValueStore table for operators -- nothing here reaches any public
    per-catalog document."""
    return {"schema": 1, "generated": generated_iso, "keys": dict(keys)}


def routing_size_warnings(keys: Mapping[str, str]) -> list[str]:
    """Warnings (never an error -- this reports, it never stops the run)
    when the desired routing table is large enough to be worth an
    operator's attention: more than ``MAX_ROUTING_KEYS`` entries, or more
    than ``KVS_SIZE_WARN_BYTES`` of serialized ``key: region`` pairs."""
    warnings: list[str] = []
    count = len(keys)
    if count > MAX_ROUTING_KEYS:
        warnings.append(
            f"gateway_routing: {count} keys is over the {MAX_ROUTING_KEYS}-key warning "
            "threshold for the routing table"
        )
    size = len(json.dumps(dict(keys), sort_keys=True).encode("utf-8"))
    if size > KVS_SIZE_WARN_BYTES:
        warnings.append(
            f"gateway_routing: the routing table is {size} bytes, over the "
            f"{KVS_SIZE_WARN_BYTES}-byte warning threshold"
        )
    return warnings
