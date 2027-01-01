"""config.py: load_config(env) (task 6 brief's exact field list and
defaults; docs/contracts.md §17; the two engine-internal-document access
modes added by the final review's C1 ruling, §18)."""

from __future__ import annotations

import pytest

from portolan_raster_data.config import (
    DEFAULT_DATASET_CACHE_SIZE,
    DEFAULT_MANIFEST_REFRESH_S,
    DEFAULT_MAX_IMAGE_BYTES,
    DEFAULT_PUBLIC_BASE,
    DEFAULT_TILE_TIMEOUT_S,
    load_config,
)

MINIMAL_ENV = {"RASTER_MANIFEST_URL": "https://example.com/manifest/raster.json"}


def test_defaults_match_the_brief_exactly():
    cfg = load_config(MINIMAL_ENV)
    assert cfg.public_base == DEFAULT_PUBLIC_BASE
    assert cfg.raster_manifest_url == MINIMAL_ENV["RASTER_MANIFEST_URL"]
    assert cfg.dataset_cache_size == DEFAULT_DATASET_CACHE_SIZE == 32
    assert cfg.tile_timeout_s == DEFAULT_TILE_TIMEOUT_S == 25
    assert cfg.manifest_refresh_s == DEFAULT_MANIFEST_REFRESH_S == 60
    assert cfg.max_image_bytes == DEFAULT_MAX_IMAGE_BYTES == 4194304
    assert cfg.titiler_version


def test_every_variable_can_be_overridden():
    env = {
        **MINIMAL_ENV,
        "PUBLIC_BASE": "https://example.org",
        "DATASET_CACHE_SIZE": "4",
        "TILE_TIMEOUT_S": "5",
        "MANIFEST_REFRESH_S": "30",
        "MAX_IMAGE_BYTES": "1024",
    }
    cfg = load_config(env)
    assert cfg.public_base == "https://example.org"
    assert cfg.dataset_cache_size == 4
    assert cfg.tile_timeout_s == 5
    assert cfg.manifest_refresh_s == 30
    assert cfg.max_image_bytes == 1024


def test_missing_raster_manifest_url_raises_naming_the_variable():
    with pytest.raises(ValueError, match="RASTER_MANIFEST_URL"):
        load_config({})


@pytest.mark.parametrize(
    "name", ["DATASET_CACHE_SIZE", "TILE_TIMEOUT_S", "MANIFEST_REFRESH_S", "MAX_IMAGE_BYTES"]
)
def test_non_numeric_value_raises_naming_the_variable(name):
    env = {**MINIMAL_ENV, name: "not-a-number"}
    with pytest.raises(ValueError, match=name):
        load_config(env)


@pytest.mark.parametrize(
    "name", ["DATASET_CACHE_SIZE", "TILE_TIMEOUT_S", "MANIFEST_REFRESH_S", "MAX_IMAGE_BYTES"]
)
def test_out_of_range_value_raises_naming_the_variable(name):
    env = {**MINIMAL_ENV, name: "0"}
    with pytest.raises(ValueError, match=name):
        load_config(env)

    env = {**MINIMAL_ENV, name: "-5"}
    with pytest.raises(ValueError, match=name):
        load_config(env)


def test_empty_raster_manifest_url_is_also_required():
    with pytest.raises(ValueError, match="RASTER_MANIFEST_URL"):
        load_config({"RASTER_MANIFEST_URL": ""})


# ---------------------------------------------------------------------------
# Final review, C1: the production S3 access mode.
# ---------------------------------------------------------------------------


def test_s3_mode_loads_with_bucket_and_key_and_no_url():
    cfg = load_config(
        {"RASTER_DOCUMENTS_BUCKET": "portolan-site", "RASTER_MANIFEST_KEY": "manifest/raster.json"}
    )
    assert cfg.raster_documents_bucket == "portolan-site"
    assert cfg.raster_manifest_key == "manifest/raster.json"
    assert cfg.raster_manifest_url is None


def test_url_mode_leaves_bucket_and_key_none():
    cfg = load_config(MINIMAL_ENV)
    assert cfg.raster_documents_bucket is None
    assert cfg.raster_manifest_key is None


def test_bucket_without_key_raises_naming_the_variable():
    with pytest.raises(ValueError, match="RASTER_MANIFEST_KEY"):
        load_config({"RASTER_DOCUMENTS_BUCKET": "portolan-site"})


def test_key_without_bucket_raises_naming_the_variable():
    with pytest.raises(ValueError, match="RASTER_DOCUMENTS_BUCKET"):
        load_config({"RASTER_MANIFEST_KEY": "manifest/raster.json"})


def test_url_and_bucket_together_are_mutually_exclusive():
    with pytest.raises(ValueError, match="mutually exclusive"):
        load_config(
            {
                **MINIMAL_ENV,
                "RASTER_DOCUMENTS_BUCKET": "portolan-site",
                "RASTER_MANIFEST_KEY": "manifest/raster.json",
            }
        )


def test_neither_url_nor_bucket_raises_naming_both():
    with pytest.raises(ValueError, match="RASTER_MANIFEST_URL"):
        load_config({})
    with pytest.raises(ValueError, match="RASTER_DOCUMENTS_BUCKET"):
        load_config({})
