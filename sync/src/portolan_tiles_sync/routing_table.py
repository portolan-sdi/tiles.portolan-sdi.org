"""Publish the desired routing table to the CloudFront KeyValueStore as a
diff, with optimistic concurrency (docs/contracts.md §11, §12; spec D2, D5;
multi-region gateway plan Task 10).

**Design intent (spec D2, D5): every region can serve every tileset, so the
routing table is only an optimisation.** Everything in this module follows
from that one fact:

* A failure of any kind here -- a missing dependency, access denied,
  throttling, a concurrent-modification conflict that persists, a
  malformed/missing ``manifest/routing.json`` or ``manifest/full.json``, or
  the store ARN not being configured -- is reported through
  ``RoutingPublishResult.warnings``/``errors`` and leaves the KeyValueStore
  exactly as it was. It never raises (every public function here is called
  from ``cli.py`` strictly AFTER the site publish has already succeeded,
  and its own failure must never change that command's exit code).
* The dangerous direction is guarded explicitly: a ``manifest/routing.json``
  that is missing, unparsable, the wrong schema, or otherwise not a
  well-formed document with an explicit ``keys`` object is NEVER treated as
  "the desired table is empty" -- that would delete every KeyValueStore
  entry from a build whose routing step never ran (or produced garbage).
  Only a document that explicitly says ``{"schema": 1, "keys": {...}}`` is
  applied; its ``keys`` MAY legitimately be ``{}`` (nothing routed away
  from home this run), which is the one case allowed to mean "delete
  everything". The same distrust applies to ``manifest/full.json``'s
  ``gateway_routing.regions`` (fix round 1, M1): a ``routing.json`` whose
  own ``full.json`` has no usable region list is not trusted either -- the
  table is left untouched, never guessed at from `routing.json` alone.
* Keys and values read from either side of the diff are untrusted (the
  document comes from a build that read the registry; the store could in
  principle hold whatever a previous run or a human wrote): every DESIRED
  entry is checked for the routing key's fixed shape (docs/contracts.md
  §11: the first 32 lowercase hex characters of a SHA-256 digest) and a
  value that is actually one of this run's configured non-home
  ``gatewayRegions`` (fix round 1, M1: not merely region-SHAPED -- read
  from ``manifest/full.json``'s ``gateway_routing.regions``, the same list
  Task 9's ``desired_routing_keys`` validated against). Anything else is
  dropped with a warning, never written. An EXISTING store key that does
  not have the 32-lowercase-hex shape was never written by this job --
  presumably a manual entry -- and is left alone entirely: never deleted,
  never overwritten, only counted and reported (fix round 1, M2).
* One run's blast radius is bounded: deleting an unexpectedly large share
  of the keys THIS JOB manages (the shape-valid subset, never the manually
  -entered ones) refuses (``--force-routing`` overrides -- a separate flag
  from the site publish's own ``--force``, fix round 1, I1: the two guard
  unrelated things and must not be coupled), the same percentage-plus-floor
  shape as ``manifest.evaluate_circuit_breaker``'s tileset breaker
  (contracts.md §7) -- looser here (50% / floor 20 vs. that breaker's 5% /
  floor 20) because losing a routing entry only costs an optimisation,
  never correctness (D2), so this brake exists to catch an obviously-wrong
  diff before it reaches the live store, not to block a legitimate large
  swing (e.g. a region dropped from ``gatewayRegions`` moving every one of
  its groups home in a single run).
* **No exception MESSAGE text, and no value read from the store or the
  document, is ever echoed unsanitized** (fix round 1, C1): every exception
  this module reports is described with ``regionprobe.describe_exception_safely``
  (class name, plus a validated AWS error code for a ``ClientError`` --
  never its message, which routinely carries the account id and resource
  ARNs). A key or value worth naming in a warning is echoed only when it
  already matches its expected shape (``_safe_echo_key``/``_safe_echo_region``);
  anything else is reported as ``"invalid"``. The store's ARN itself is
  never printed -- every message below says "the routing table", not the
  ARN it was built from.

Dependency note: the KeyValueStore data-plane API
(``cloudfront-keyvaluestore``) signs with SigV4A, which plain ``botocore``
cannot do -- building the client succeeds, but any real call raises
``botocore.exceptions.MissingDependencyException`` until the ``awscrt``
extra (``botocore[crt]``) is installed (confirmed against this checkout's
botocore 1.44.11; see ``.superpowers/sdd/2026-12-02-multi-region-gateway/spike-result.md``).
Shelling out to the AWS CLI (which bundles its own CRT build) was
considered and rejected: ``publish`` is boto3 throughout, and a subprocess
would make the optimistic-concurrency retry below untestable with
``botocore.stub.Stubber``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from botocore.exceptions import ClientError

from .regionprobe import describe_exception_safely

#: CloudFront KeyValueStore ``UpdateKeys`` limit: at most this many Puts +
#: Deletes combined per call (spike A3; contracts.md §11). Fix round 1, M3:
#: reused below as the ``list_keys`` page size purely for convenience --
#: pagination via ``NextToken`` handles any page size, so nothing here
#: depends on 50 being ``list_keys``'s own limit too; it is UpdateKeys'
#: limit that this constant names and that the spike measured.
KVS_BATCH_LIMIT = 50

#: contracts.md §11: the KeyValueStore routing key is the first 32 lowercase
#: hex characters of a SHA-256 digest (``routing.routing_key``).
_ROUTING_KEY_RE = re.compile(r"^[0-9a-f]{32}$")

#: AWS region name shape. Fix round 1, M1: no longer used to ACCEPT a
#: value (that now requires the value to be one of this run's configured
#: non-home ``gatewayRegions``, read from ``manifest/full.json``) -- kept
#: only as the shape check for ``_safe_echo_region``, so a warning can name
#: a plausible-looking region value without ever echoing arbitrary text.
_REGION_RE = re.compile(r"^[a-z]{2}(-[a-z]+)+-\d$")

#: How many individual malformed-entry warnings ``publish_routing_table``
#: emits before collapsing the rest into one "...and N more" line (same
#: bounded-warnings shape used throughout this package, e.g. guard.py's
#: MAX_WARNINGS_PER_KIND).
_MAX_ENTRY_WARNINGS = 20

#: Blast-radius circuit breaker on the *delete* side of the diff only --
#: puts are always safe (D2: every region can serve every tileset), so only
#: an unexpectedly large wave of deletes needs a brake. See module
#: docstring for why these numbers differ from the tileset breaker's.
DELETE_THRESHOLD_FRACTION = 0.5
DELETE_THRESHOLD_MINIMUM = 20


@dataclass(frozen=True, slots=True)
class RoutingDiff:
    """The KeyValueStore changes ``desired`` requires given ``existing``:
    ``puts`` are entries absent or changed, ``deletes`` are existing keys
    ``desired`` no longer names. Callers pass only the subset of
    ``existing`` this job actually manages (fix round 1, M2) -- a key
    outside that subset never reaches this function at all."""

    puts: dict[str, str]
    deletes: list[str]


@dataclass(frozen=True, slots=True)
class RoutingPublishResult:
    """One ``publish_routing_table`` call's outcome. ``applied_puts``/
    ``applied_deletes`` count what was (or, under ``dry_run``, would be)
    written; ``batches`` is how many ``UpdateKeys`` calls actually went out
    (0 for a no-op diff or a dry run). ``warnings`` are operator-facing
    notes that never affect the outcome; ``errors`` name why nothing (or
    not everything) was applied -- never raised, only reported. Neither
    list ever contains an exception message, a store ARN, or an unvalidated
    echo of a key/value (fix round 1, C1)."""

    applied_puts: int
    applied_deletes: int
    batches: int
    dry_run: bool
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


class _ConflictPersisted(Exception):
    """Internal: ``UpdateKeys`` conflicted (``InvalidIfMatchVersion``)
    twice in a row for one batch -- the one re-read-and-retry spike A2/A3
    allows has been exhausted."""


def _safe_echo_key(value: Any) -> str:
    """``repr(value)`` only when ``value`` already has the routing key's
    exact shape (32 lowercase hex characters); ``"invalid"`` for anything
    else. Fix round 1, C1: a key worth naming in a warning is echoed only
    when it is already known-safe -- never raw, untrusted text."""
    if isinstance(value, str) and _ROUTING_KEY_RE.fullmatch(value):
        return repr(value)
    return "invalid"


def _safe_echo_region(value: Any) -> str:
    """``repr(value)`` only when ``value`` is a short, region-shaped
    string; ``"invalid"`` for anything else (fix round 1, C1) -- this is a
    SHAPE check only (for safe echoing), never an acceptance check; see
    ``_validate_desired_keys`` for the actual configured-region check."""
    if isinstance(value, str) and _REGION_RE.fullmatch(value):
        return repr(value)
    return "invalid"


def load_routing_document(site_dir: Path) -> dict[str, str] | None:
    """``manifest/routing.json`` (contracts.md §12), validated at the
    document level only -- individual entries are validated by
    ``publish_routing_table``, not here, so this function's signature
    (``dict[str, str] | None``, no warnings) stays honest.

    Returns the raw ``keys`` mapping when the document exists, parses as
    JSON, has an object root, ``schema == 1``, and an explicit ``keys``
    member that is itself an object -- ``{}`` is a legitimate answer
    (nothing routed away from home this run).

    Returns ``None`` for anything else: a missing file, unreadable bytes,
    invalid JSON, a non-object root, a missing or wrong ``schema``, or a
    missing/non-object ``keys``. ``None`` must never be treated as "the
    desired table is empty" by a caller -- see the module docstring.
    """
    path = site_dir / "manifest" / "routing.json"
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        document = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(document, Mapping):
        return None
    if document.get("schema") != 1:
        return None
    keys = document.get("keys")
    if not isinstance(keys, Mapping):
        return None
    return dict(keys)


def _is_partial_or_unreadable(site_dir: Path) -> bool:
    """Final fix wave, M3: ``manifest/full.json``'s ``partial`` flag
    (contracts.md §6), read defensively. ``True`` here means
    ``publish_routing_table`` must leave the routing table untouched this
    run: the flag is literally ``True``, or it cannot be read as a boolean
    at all (missing file, unreadable bytes, invalid JSON, a non-object
    root, or a missing/non-boolean ``partial`` member). Only an explicit
    ``partial: false`` returns ``False`` and lets publishing proceed -- a
    partial build's `gateway_routing` state describes only part of the
    catalog this run (``cli.py`` already carries the previous assignment
    forward untouched for exactly this reason), so applying it to the live
    KeyValueStore could move a group whose current region simply wasn't
    re-probed this run."""
    path = site_dir / "manifest" / "full.json"
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return True
    try:
        document = json.loads(raw)
    except ValueError:
        return True
    if not isinstance(document, Mapping):
        return True
    partial = document.get("partial")
    if not isinstance(partial, bool):
        return True
    return partial


def _load_configured_non_home_regions(site_dir: Path) -> list[str] | None:
    """The non-home entries of ``manifest/full.json``'s
    ``gateway_routing.regions`` (contracts.md §6) -- the exact configured
    ``gatewayRegions`` list (home first) that Task 9's own
    ``desired_routing_keys`` validated its values against. Fix round 1,
    M1: a ``routing.json`` is trusted only alongside the state that
    produced it -- ``None`` here means "routing state absent", and the
    caller must not touch the KeyValueStore at all, never guess at the
    desired table from ``routing.json`` alone.

    Returns ``None`` when ``manifest/full.json`` is missing, unreadable,
    not valid JSON, not an object, or ``gateway_routing``/``regions`` is
    missing, not a list, empty, or contains anything other than non-empty
    strings.
    """
    path = site_dir / "manifest" / "full.json"
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        document = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(document, Mapping):
        return None
    section = document.get("gateway_routing")
    if not isinstance(section, Mapping):
        return None
    regions = section.get("regions")
    if not isinstance(regions, list) or not regions:
        return None
    if not all(isinstance(region, str) and region for region in regions):
        return None
    return list(regions[1:])


def _validate_desired_keys(
    raw_keys: Mapping[Any, Any], *, valid_regions: Sequence[str]
) -> tuple[dict[str, str], list[str]]:
    """Every entry of a loaded routing document's ``keys`` that is safe to
    write: the key matches contracts.md §11's 32-lowercase-hex shape AND
    the value is one of ``valid_regions`` (fix round 1, M1: this run's
    configured non-home ``gatewayRegions``, not merely region-shaped).
    Anything else is dropped with a bounded warning that never echoes
    unvalidated text (fix round 1, C1) -- untrusted input never reaches
    the KeyValueStore unchecked."""
    valid_region_set = set(valid_regions)
    valid: dict[str, str] = {}
    warnings: list[str] = []
    dropped = 0
    for key, value in raw_keys.items():
        if (
            isinstance(key, str)
            and _ROUTING_KEY_RE.fullmatch(key)
            and isinstance(value, str)
            and value in valid_region_set
        ):
            valid[key] = value
            continue
        dropped += 1
        if len(warnings) < _MAX_ENTRY_WARNINGS:
            warnings.append(
                "gateway_routing: manifest/routing.json entry "
                f"{_safe_echo_key(key)} -> {_safe_echo_region(value)} is not a 32-lowercase-hex "
                "key mapped to one of this run's configured non-home regions; skipped, never "
                "written"
            )
    if dropped > len(warnings):
        warnings.append(
            f"gateway_routing: {dropped - len(warnings)} further malformed "
            "manifest/routing.json entries skipped (not shown)"
        )
    return valid, warnings


def read_existing_keys(kvs_client: Any, kvs_arn: str) -> tuple[dict[str, str], str]:
    """Every key -> value currently in the KeyValueStore, paginated via
    ``list_keys``, plus the data-plane ``ETag`` from
    ``describe_key_value_store`` (contracts.md §11). Spike A2: this is the
    DATA-plane ETag -- the only one valid as ``update_keys``' ``IfMatch`` --
    never the control-plane ETag the plain ``cloudfront`` service's own
    ``describe-key-value-store``/``delete-key-value-store`` use; mixing the
    two fails with ``InvalidIfMatchVersion``.

    Raises whatever ``kvs_client`` raises -- this function makes no attempt
    to swallow a failure; ``publish_routing_table`` is the one place that
    turns any exception from here into a reported error instead of
    letting it propagate.
    """
    etag = kvs_client.describe_key_value_store(KvsARN=kvs_arn)["ETag"]
    keys: dict[str, str] = {}
    next_token: str | None = None
    while True:
        kwargs: dict[str, Any] = {"KvsARN": kvs_arn, "MaxResults": KVS_BATCH_LIMIT}
        if next_token:
            kwargs["NextToken"] = next_token
        response = kvs_client.list_keys(**kwargs)
        for item in response.get("Items", []):
            keys[item["Key"]] = item["Value"]
        next_token = response.get("NextToken")
        if not next_token:
            break
    return keys, etag


def _split_existing_by_shape(existing: Mapping[str, str]) -> tuple[dict[str, str], int]:
    """``existing`` split into the subset this job manages (keys with the
    routing key's exact shape) and a count of everything else -- an
    existing key without that shape was never written by this job
    (presumably a manual entry) and must never be deleted or overwritten
    (fix round 1, M2); only the managed subset is ever handed to
    ``plan_routing_diff`` or counted against the blast-radius threshold."""
    ours = {key: value for key, value in existing.items() if _ROUTING_KEY_RE.fullmatch(key)}
    return ours, len(existing) - len(ours)


def plan_routing_diff(desired: Mapping[str, str], existing: Mapping[str, str]) -> RoutingDiff:
    """The KeyValueStore changes needed to make it match ``desired``
    (contracts.md §11). ``puts``: every ``desired`` entry absent from
    ``existing`` or whose value differs. ``deletes``: every ``existing``
    key ``desired`` no longer names. An entry present and unchanged in both
    is in neither list -- an unchanged table yields an empty diff, and
    ``publish_routing_table`` sends no ``UpdateKeys`` call at all for one.

    Callers must pass only the subset of the real existing table this job
    manages (fix round 1, M2) -- this function deletes every ``existing``
    key absent from ``desired``, with no shape check of its own.
    """
    puts = {key: value for key, value in desired.items() if existing.get(key) != value}
    deletes = sorted(key for key in existing if key not in desired)
    return RoutingDiff(puts=puts, deletes=deletes)


def _is_conflict(exc: ClientError) -> bool:
    return exc.response.get("Error", {}).get("Code") == "InvalidIfMatchVersion"


def _apply_batch(
    kvs_client: Any,
    kvs_arn: str,
    etag: str,
    puts_batch: list[dict[str, str]],
    deletes_batch: list[dict[str, str]],
) -> str:
    """One ``UpdateKeys`` call, with the one re-read-and-retry spike
    A2/A3 allows for a concurrent-write conflict. Returns the new ETag on
    success; raises ``_ConflictPersisted`` if the retry also conflicts, or
    whatever the client raised for anything else (including a
    non-conflict ``ClientError``) -- the caller decides what that means."""
    kwargs: dict[str, Any] = {"KvsARN": kvs_arn, "IfMatch": etag}
    if puts_batch:
        kwargs["Puts"] = puts_batch
    if deletes_batch:
        kwargs["Deletes"] = deletes_batch
    try:
        response = kvs_client.update_keys(**kwargs)
    except ClientError as exc:
        if not _is_conflict(exc):
            raise
        fresh_etag = kvs_client.describe_key_value_store(KvsARN=kvs_arn)["ETag"]
        try:
            response = kvs_client.update_keys(**{**kwargs, "IfMatch": fresh_etag})
        except ClientError as retry_exc:
            if _is_conflict(retry_exc):
                raise _ConflictPersisted from retry_exc
            raise
    return response["ETag"]


def _chunks(items: list[Any], size: int) -> list[list[Any]]:
    return [items[start : start + size] for start in range(0, len(items), size)]


def publish_routing_table(
    *,
    site_dir: Path,
    kvs_arn: str,
    kvs_client_factory: Callable[[], Any],
    dry_run: bool = False,
    force_routing: bool = False,
) -> RoutingPublishResult:
    """Apply ``manifest/routing.json``'s desired table to the KeyValueStore
    as a diff, with optimistic concurrency (contracts.md §11, §12; spec
    D2, D5). **Never raises** -- see the module docstring for the full
    list of failure kinds this absorbs and reports instead, and for why no
    exception message, store ARN, or unvalidated echo ever appears in the
    result (fix round 1, C1).

    ``kvs_client_factory`` is called at most once, inside this function's
    own guard, so a failure building the client (fix round 1, C1's "client
    creation" failure kind) is reported exactly like any other AWS failure
    here -- never an uncaught exception from ``cli.py``.

    ``force_routing`` governs ONLY this function's own delete-blast-radius
    breaker (fix round 1, I1); it is deliberately a separate flag from the
    site publish's own ``--force`` (the S3 delete-percentage guard), since
    the two guard unrelated things.

    Called from ``cli.py`` only after the site publish itself has already
    exited 0; its own outcome never changes that command's exit code.
    """
    warnings: list[str] = []
    errors: list[str] = []
    try:
        raw_keys = load_routing_document(site_dir)
        if raw_keys is None:
            warnings.append(
                "gateway_routing: manifest/routing.json is missing, unparsable, or not a "
                "well-formed schema-1 document with a 'keys' object; leaving the routing "
                "table unchanged this run"
            )
            return RoutingPublishResult(0, 0, 0, dry_run, warnings, errors)

        valid_regions = _load_configured_non_home_regions(site_dir)
        if valid_regions is None:
            warnings.append(
                "gateway_routing: manifest/full.json has no usable gateway_routing.regions "
                "state (routing state absent); leaving the routing table unchanged this run"
            )
            return RoutingPublishResult(0, 0, 0, dry_run, warnings, errors)

        if _is_partial_or_unreadable(site_dir):
            warnings.append(
                "gateway_routing: manifest/full.json says this build is partial (or its "
                "'partial' flag could not be read as a boolean); a partial run's routing "
                "state is incomplete, so the routing table is left unchanged this run"
            )
            return RoutingPublishResult(0, 0, 0, dry_run, warnings, errors)

        desired, entry_warnings = _validate_desired_keys(raw_keys, valid_regions=valid_regions)
        warnings.extend(entry_warnings)

        try:
            kvs_client = kvs_client_factory()
            existing, etag = read_existing_keys(kvs_client, kvs_arn)
        except Exception as exc:  # noqa: BLE001 - D5/C1: report, never raise, never leak
            errors.append(
                f"gateway_routing: could not read the routing table "
                f"({describe_exception_safely(exc)}); leaving it unchanged this run"
            )
            return RoutingPublishResult(0, 0, 0, dry_run, warnings, errors)

        existing_ours, ignored_count = _split_existing_by_shape(existing)
        if ignored_count:
            warnings.append(
                f"gateway_routing: {ignored_count} existing routing table key(s) do not have "
                "this job's key shape (32 lowercase hex); left alone, never deleted or "
                "overwritten"
            )

        diff = plan_routing_diff(desired, existing_ours)
        if not diff.puts and not diff.deletes:
            return RoutingPublishResult(0, 0, 0, dry_run, warnings, errors)

        if existing_ours and not force_routing:
            threshold = max(
                len(existing_ours) * DELETE_THRESHOLD_FRACTION, DELETE_THRESHOLD_MINIMUM
            )
            if len(diff.deletes) > threshold:
                errors.append(
                    f"gateway_routing: refusing to delete {len(diff.deletes)} of "
                    f"{len(existing_ours)} managed routing table keys (over the "
                    f"{threshold:.0f}-key blast-radius threshold); pass --force-routing to "
                    "apply this diff anyway. The routing table is unchanged this run."
                )
                return RoutingPublishResult(0, 0, 0, dry_run, warnings, errors)

        if dry_run:
            return RoutingPublishResult(
                len(diff.puts), len(diff.deletes), 0, dry_run, warnings, errors
            )

        combined: list[tuple[str, str | None]] = [
            (key, value) for key, value in sorted(diff.puts.items())
        ] + [(key, None) for key in diff.deletes]

        applied_puts = 0
        applied_deletes = 0
        batches = 0
        current_etag = etag
        for batch in _chunks(combined, KVS_BATCH_LIMIT):
            puts_batch = [{"Key": key, "Value": value} for key, value in batch if value is not None]
            deletes_batch = [{"Key": key} for key, value in batch if value is None]
            try:
                current_etag = _apply_batch(
                    kvs_client, kvs_arn, current_etag, puts_batch, deletes_batch
                )
            except _ConflictPersisted:
                errors.append(
                    "gateway_routing: a concurrent routing table write conflicted twice in a "
                    f"row (batch {batches + 1}); stopping with {applied_puts} puts and "
                    f"{applied_deletes} deletes already applied this run"
                )
                break
            except Exception as exc:  # noqa: BLE001 - D5/C1: report, never raise, never leak
                errors.append(
                    f"gateway_routing: routing table update failed "
                    f"({describe_exception_safely(exc)}); stopping with {applied_puts} puts "
                    f"and {applied_deletes} deletes already applied this run"
                )
                break
            batches += 1
            applied_puts += len(puts_batch)
            applied_deletes += len(deletes_batch)

        return RoutingPublishResult(
            applied_puts, applied_deletes, batches, dry_run, warnings, errors
        )
    except Exception as exc:  # noqa: BLE001 - D5/C1: never raise, never leak a message
        errors.append(f"gateway_routing: routing publish failed ({describe_exception_safely(exc)})")
        return RoutingPublishResult(0, 0, 0, dry_run, warnings, errors)
