"""FastAPI application: the generation server (Scryfall resolution,
download+upscale pipeline, task queue, gallery, PDF assembly). Project
management lives client-side now — see ARCHITECTURE.md."""

from __future__ import annotations

import logging

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse

from proxy_scaler import debuglog, orphan_watch

# Before the routers import their modules. Non-frozen runs reach this as
# `python -m uvicorn proxy_scaler.api:app`, with no other setup point; a
# frozen api role already called setup("api") in supervisor.frozen_main,
# and setup is idempotent.
debuglog.setup("api")

from proxy_scaler.api.routers import (  # noqa: E402 — after logging setup
    backs,
    cards,
    customs,
    export,
    gallery,
    generation,
    imported_models,
    library,
    misc,
    mpc_catalog,
    mpcfill,
    pdf,
    resolve,
    sets,
)

log = logging.getLogger(__name__)

app = FastAPI(title="proxy-scaler API")

# Under a supervisor, don't outlive it (see orphan_watch). Inert anywhere
# else: `make api-dev`, the tests, a remote server run by hand.
orphan_watch.start_if_supervised()

if debuglog.DEBUG:

    @app.exception_handler(Exception)
    async def _log_unhandled(request: Request, exc: Exception) -> PlainTextResponse:
        """Debug Mode only: name the request that blew up. uvicorn already
        prints the traceback, but not which endpoint it came from, and a
        polling client makes the two hard to pair up in a busy log. The
        response is Starlette's own default 500, and Starlette still
        re-raises afterwards, so nothing else about the failure changes."""
        log.error(
            "unhandled error in %s %s", request.method, request.url.path, exc_info=exc
        )
        return PlainTextResponse("Internal Server Error", status_code=500)


# The Tauri webview (tauri://localhost in a packaged build,
# http://localhost:<vite-port> in `cargo tauri dev`) and, in Remote mode,
# an arbitrary LAN/Tailscale host all need to reach this — Streamlit's
# same-origin browser-navigation model never needed CORS handling at all.
# Permissive because this is a locally-run/LAN app, not a public service.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(misc.router)
app.include_router(imported_models.router)
app.include_router(generation.router)
app.include_router(pdf.router)
app.include_router(gallery.router)
app.include_router(resolve.router)
app.include_router(cards.router)
app.include_router(backs.router)
app.include_router(customs.router)
app.include_router(export.router)
app.include_router(library.router)
app.include_router(sets.router)
app.include_router(mpcfill.router)
app.include_router(mpc_catalog.router)
