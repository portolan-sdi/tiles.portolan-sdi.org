"""The container's production ASGI entrypoint (task 9 brief).

``entrypoint.sh`` execs ``uvicorn`` (the real HTTP server AWS Lambda Web
Adapter proxies every invocation to -- see the Dockerfile's own header
comment and ``pyproject.toml``'s correction note on why ``uvicorn`` is a
main dependency now) with ``--factory`` pointed at
:func:`create_app_factory` below, never at a bare ``module:app`` import:
``create_app`` takes a :class:`~portolan_raster_data.config.Config`, not
nothing, so there is no already-built ASGI app object to import. This
module is the *production* counterpart of ``bin/local.py`` (task 7) --
the same two calls (``load_config`` from the environment, then
``create_app``), but with none of ``local.py``'s own dev-tool behaviour:
no eager/synchronous manifest load, no manifest-scheme validation, no
``sys.exit``. The manifest's first load happens exactly where it always
has, through ``create_app``'s own ASGI lifespan -- which is what makes
``/healthz`` (task 9, ``app.py``) answer 503 for the brief window between
this process accepting connections and that first refresh finishing, and
200 from then on.

Never imported by any test (every test module here builds ``create_app``
directly, exactly as this module does, with its own in-memory ``Config``)
and never imported by ``bin/local.py`` -- the two entrypoints are
siblings, not layered on each other.
"""

from __future__ import annotations

import os

from fastapi import FastAPI

from portolan_raster_data.app import create_app
from portolan_raster_data.config import load_config


def create_app_factory() -> FastAPI:
    """``uvicorn --factory portolan_raster_data.bin.serve:create_app_factory``'s
    own target: builds ``create_app(load_config(os.environ))`` at server
    start-up, after the container's real environment (``RASTER_MANIFEST_
    URL`` etc., set by Lambda's own environment-variable configuration --
    never anything this module reads itself) is already in place -- never
    at import time, which ``--factory`` exists precisely to defer."""
    return create_app(load_config(os.environ))
