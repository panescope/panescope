"""Panescope backend entry point: ``uvicorn panescope.main:app --host 127.0.0.1 --port 8765``.

Single worker (D2): later phases keep in-process state (tmux control clients,
process recorder), so never run with --workers > 1.
"""
from __future__ import annotations

import logging

from fastapi import FastAPI

from . import __version__
from . import config
from .config import Settings, get_settings
from .code.manager import get_manager as get_code_manager
from .code.proxy import CodeProxy
from .routers import code as code_routes
from .routers import decisions as decisions_routes
from .hub import collector, passthrough, pushes
from .hub import server as hub_server
from . import member
from .routers import core, procs, sessions, storage, term
from .routers import system as system_routes
from .routers import files as files_routes
from .routers import projects as projects_routes
from .security import GateMiddleware
from . import statelock

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def create_app(settings: Settings | None = None, **gate) -> FastAPI:
    """``gate``: extra keyword arguments for ``GateMiddleware`` (tests: ``google=``)."""
    config.validate_all()  # P18: a bad panescope.toml / PANESCOPE_* value -> ConfigError -> process exits
    settings = settings or get_settings()  # raises ConfigError -> process exits
    app = FastAPI(title="panescope", version=__version__, docs_url=None, redoc_url=None, openapi_url=None)
    statelock.guard(app.router)  # outermost: one server per state dir, before any router's start
    # inside the gate, so the gate stays the only user middleware: a lock refusal at start prints as one line
    app.router.middleware_stack = statelock.QuietRefusal(app.router.middleware_stack)
    app.state.settings = settings
    app.state.hub = hub_server.from_config()  # None unless [hub] enabled; the gate opens its two routes then only
    app.add_middleware(GateMiddleware, settings=settings, hub=app.state.hub is not None, **gate)

    app.include_router(statelock.held_router())  # first: no router starts unless the guard above took the lock
    app.include_router(core.api)
    app.include_router(core.ws)
    app.include_router(sessions.api)  # its router lifespan starts/stops the tmux model + events hub
    app.include_router(sessions.ws)
    app.include_router(term.ws)  # its router lifespan (merged into the app's) GCs its own panescope-<tag>-* sessions on start
    app.include_router(system_routes.api)  # its router lifespan opens/closes the Netdata httpx client
    app.include_router(procs.api)  # its router lifespan starts/stops the process recorder thread (D29)
    app.include_router(storage.api)  # its router lifespan opens the scan store, starts/stops the scheduler (D41)
    app.include_router(files_routes.api)  # /api/files (D48–D56); its lifespan empties the converters' folder, kills them at stop
    app.include_router(projects_routes.api)  # /api/projects (D57–D59), no lifespan
    app.include_router(code_routes.api)  # /api/code (D83); its lifespan runs the idle-stop loop (D79)
    app.include_router(decisions_routes.api)  # /api/decisions, no lifespan
    app.include_router(hub_server.api)  # /hub/join, /hub/link (404 without the role); its lifespan runs the removal watcher
    app.include_router(member.api)  # no routes; its lifespan runs the link client while a join is stored
    app.include_router(passthrough.api)  # GET /api/machines: the SPA's machine picker (this instance alone without the role)
    if app.state.hub is not None:  # /m/<name>/api/…, /m/<name>/ws/…: a hub only, so /m/… answers as before elsewhere
        passthrough.install(app.router)
        app.state.collector = collector.Collector(app, app.state.hub)  # its rounds run in hub_server's lifespan
        collector.install(app.router)  # GET /api/machines/summary, /api/machines/decisions
        app.state.collector.pushes = pushes.from_config(app.state.collector, settings.allowed_origin)  # None: off
        pushes.install(app.router)  # POST /api/machines/mute, /api/machines/unmute
    app.state.code_proxy = CodeProxy(get_code_manager(app))
    app.mount("/code", app.state.code_proxy)  # VS Code reverse proxy (D77)
    from .web import make_router, spa_dir
    static_dir = spa_dir()
    if static_dir:  # P23/P30: last, so it never shadows /api, /ws or /code
        app.include_router(make_router(static_dir))
    return app


app = create_app()
