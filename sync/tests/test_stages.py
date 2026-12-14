"""``stages.stage``: the coarse per-stage wall-clock logging added for #50.

Why this has tests at all: the #50 outage was diagnosable only by local
reproduction, because every cancelled ``sync.yml`` run logged nothing
between uv's "Installed 43 packages" line and the cancel. The two
properties that fix that -- a START line before the work and an END line
even when the work raises -- are exactly the two a refactor could quietly
drop, so they are asserted rather than assumed.
"""

from __future__ import annotations

import logging

import pytest

from portolan_tiles_sync import stages


def test_stage_logs_a_start_and_an_end_line_with_elapsed(caplog):
    with caplog.at_level(logging.INFO, logger="portolan_tiles_sync.stages"):
        with stages.stage("widgets"):
            pass
    messages = [record.getMessage() for record in caplog.records]
    assert messages[0] == "stage widgets start"
    assert messages[1].startswith("stage widgets end elapsed=")
    assert messages[1].endswith("s")


def test_stage_logs_the_fields_it_was_given_on_both_lines(caplog):
    with caplog.at_level(logging.INFO, logger="portolan_tiles_sync.stages"):
        with stages.stage("mosaic build", admitted=3):
            pass
    messages = [record.getMessage() for record in caplog.records]
    assert messages[0] == "stage mosaic build start admitted=3"
    assert messages[1].endswith(" admitted=3")


def test_stage_carries_fields_assigned_while_it_runs(caplog):
    """A stage that only learns its counts as it works assigns into the
    yielded dict, and the END line carries them."""
    with caplog.at_level(logging.INFO, logger="portolan_tiles_sync.stages"):
        with stages.stage("registry crawl") as fields:
            fields["collections"] = 22753
    messages = [record.getMessage() for record in caplog.records]
    assert messages[0] == "stage registry crawl start"
    assert messages[1].endswith(" collections=22753")


def test_stage_logs_its_end_even_when_the_body_raises(caplog):
    """The interesting run is the one that failed: without this, a build
    that blew up inside a stage left an unmatched START line and no
    elapsed time at all."""
    with caplog.at_level(logging.INFO, logger="portolan_tiles_sync.stages"):
        with pytest.raises(ValueError), stages.stage("documents"):
            raise ValueError("boom")
    messages = [record.getMessage() for record in caplog.records]
    assert messages[0] == "stage documents start"
    assert messages[1].startswith("stage documents end elapsed=")


def test_stage_does_not_swallow_the_exception():
    with pytest.raises(ValueError, match="boom"):
        with stages.stage("documents"):
            raise ValueError("boom")
