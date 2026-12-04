"""Checks on the ``Stats`` step's gating condition in
``.github/workflows/sync.yml`` (review finding 3): the step must never run
with an unconfigured log bucket. Before the fix the step's ``if:`` gated
only on ``vars.STATS_ENABLED``, so a stale/unconfigured ``STATS_LOG_BUCKET``
(renamed, deleted, or just never set) would still have run the step with an
empty ``--log-bucket``, which the CLI now rejects (test_cli_stats.py) but
which should never even be attempted.

Reads the real workflow file's text rather than re-parsing YAML (the
condition is a GitHub Actions expression, not standard YAML) -- same
"check what CI will actually run" spirit as
scripts/tests/test-sync-publish-step.sh.
"""

from __future__ import annotations

from pathlib import Path

SYNC_YML = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "sync.yml"


def _stats_step_text() -> str:
    text = SYNC_YML.read_text()
    marker = "- name: Stats"
    start = text.index(marker)
    # Up to the next "- name:" (the next step) or end of file.
    next_step = text.find("\n      - name:", start + len(marker))
    return text[start : next_step if next_step != -1 else len(text)]


def test_stats_step_exists():
    assert "- name: Stats" in SYNC_YML.read_text()


def test_stats_step_is_gated_on_both_enabled_and_log_bucket_vars():
    step_text = _stats_step_text()
    assert "if: vars.STATS_ENABLED == 'true' && vars.STATS_LOG_BUCKET != ''" in step_text


def test_stats_step_passes_the_locally_built_manifest_for_known_tileset_ids():
    step_text = _stats_step_text()
    assert "--manifest build/site/manifest/full.json" in step_text
