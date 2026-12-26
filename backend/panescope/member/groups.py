"""Every route of the app, sorted for requests that arrive over a member's link.

A route is in one of the groups a member may refuse (``[member] refuse``: ``sessions``,
``file-writes``, ``system-actions``, ``code``), or ``ALWAYS`` (served unless the hub is refused
altogether; routes that only read: nothing that writes or acts is here), or ``NEVER`` (not served over the link at all: the hub's own pages, the hub routes,
VS Code under ``/code`` and the working-HTML run tab, whose isolated origin a hub cannot give).

``classify(method, path)`` matches the decoded path against the route templates the app itself
uses and answers the group, or None for a path no route of the table matches (refused too). The
table names each route by ``"METHOD /template"`` (``WS`` for a websocket, ``MOUNT`` for a mount) as
``tests/test_member_groups.py`` walks ``app.routes``: a route that is not in the table fails that
test, so a new route cannot reach a member's link unsorted.
"""
from __future__ import annotations

import re

from starlette.routing import compile_path

from .. import config
from ..config import REFUSE_GROUPS
from ..security import LINK_REFUSED

SESSIONS, FILE_WRITES, SYSTEM_ACTIONS, CODE = REFUSE_GROUPS
ALWAYS = "always"
NEVER = "never"

ROUTES: dict[str, str] = {
    # the instance itself
    "GET /api/health": ALWAYS,
    "GET /api/whoami": ALWAYS,
    "GET /api/instance": ALWAYS,
    "WS /ws/echo": ALWAYS,
    # sessions and terminals: reading them shows what is on the screens, so the whole group
    "GET /api/sessions": SESSIONS,
    "POST /api/sessions": SESSIONS,
    "GET /api/sessions/dirs": SESSIONS,
    "GET /api/panes/{n}/capture": SESSIONS,
    "POST /api/panes/{n}/keys": SESSIONS,
    "PATCH /api/sessions/{n}": SESSIONS,
    "DELETE /api/sessions/{n}": SESSIONS,
    "PATCH /api/windows/{n}": SESSIONS,
    "DELETE /api/windows/{n}": SESSIONS,
    "DELETE /api/panes/{n}": SESSIONS,
    "WS /ws/events": SESSIONS,
    "WS /ws/term/{n}": SESSIONS,
    # system: reading is always on; acting on the machine is a group
    "GET /api/system/catalog": ALWAYS,
    "GET /api/system/data": ALWAYS,
    "GET /api/system/alarms": ALWAYS,
    # the hub's card of this machine; the handler leaves the session count out when ``sessions`` is refused
    "GET /api/system/summary": ALWAYS,
    "POST /api/system/alarms/mute": SYSTEM_ACTIONS,
    "POST /api/system/alarms/unmute": SYSTEM_ACTIONS,
    "POST /api/system/memory/drop-caches": SYSTEM_ACTIONS,
    "GET /api/system/processes": ALWAYS,
    "GET /api/system/swap": ALWAYS,
    "GET /api/system/history/search": ALWAYS,
    "GET /api/system/history/proc/{proc_id}": ALWAYS,
    "GET /api/system/history/runs": ALWAYS,
    "GET /api/system/history/facets": ALWAYS,
    "GET /api/system/recorder": ALWAYS,
    "GET /api/storage/mounts": ALWAYS,
    "GET /api/storage/tree": ALWAYS,
    "GET /api/storage/trend": ALWAYS,
    "GET /api/storage/scans": ALWAYS,
    "POST /api/storage/scan": SYSTEM_ACTIONS,
    "POST /api/storage/scan/cancel": SYSTEM_ACTIONS,
    # files: reading is always on; every write is a group
    "GET /api/files/list": ALWAYS,
    "GET /api/files/stat": ALWAYS,
    "GET /api/files/text": ALWAYS,
    "PUT /api/files/text": FILE_WRITES,
    "GET /api/files/download": ALWAYS,
    "GET /api/files/raw": ALWAYS,
    "GET /api/files/convert": ALWAYS,
    "GET /api/files/pdf": ALWAYS,
    "GET /api/files/pdf/page": ALWAYS,
    "GET /api/files/pdf/open": ALWAYS,
    "GET /api/files/video": ALWAYS,
    "GET /api/files/video/stream": ALWAYS,
    "GET /api/files/html/hosts": NEVER,      # the working-HTML run tab needs this machine's own origin
    "GET /api/files/html/run": NEVER,
    "GET /api/files/html/body": NEVER,
    "POST /api/files/mkdir": FILE_WRITES,
    "POST /api/files/rename": FILE_WRITES,
    "POST /api/files/delete": FILE_WRITES,
    "POST /api/files/upload": FILE_WRITES,
    # projects (the override is the panel's own state, not a file of the user's: still a write)
    "GET /api/projects": ALWAYS,
    "GET /api/projects/detail": ALWAYS,
    "PUT /api/projects/override": SYSTEM_ACTIONS,
    # VS Code: its controls are a group; the editor itself (/code) is never passed through
    "GET /api/code/status": CODE,
    "POST /api/code/stop": CODE,
    "MOUNT /code": NEVER,
    # decisions: reading is always on; posting, withdrawing and answering act on the machine
    "GET /api/decisions": ALWAYS,
    "POST /api/decisions": SYSTEM_ACTIONS,
    "GET /api/decisions/open": ALWAYS,          # before {did}, as in the router
    "GET /api/decisions/{did}": ALWAYS,
    "DELETE /api/decisions/{did}": SYSTEM_ACTIONS,
    "POST /api/decisions/{did}/answer": SYSTEM_ACTIONS,
    "POST /api/decisions/{did}/object": SYSTEM_ACTIONS,
    # a hub's machine list and its machine addresses (the latter on a hub only): never passed on again
    "GET /api/machines": NEVER,
    "GET /api/machines/summary": NEVER,
    "GET /api/machines/decisions": NEVER,
    "POST /api/machines/mute": NEVER,
    "POST /api/machines/unmute": NEVER,
    "GET /m/{name}/api/{rest:path}": NEVER,
    "HEAD /m/{name}/api/{rest:path}": NEVER,
    "POST /m/{name}/api/{rest:path}": NEVER,
    "PUT /m/{name}/api/{rest:path}": NEVER,
    "PATCH /m/{name}/api/{rest:path}": NEVER,
    "DELETE /m/{name}/api/{rest:path}": NEVER,
    "WS /m/{name}/ws/{rest:path}": NEVER,
    # the hub's routes and the pages (a machine's pages are the hub's own SPA)
    "POST /hub/join": NEVER,
    "WS /hub/link": NEVER,
    "GET /": NEVER,
    "HEAD /": NEVER,
    "GET /{path:path}": NEVER,
    "HEAD /{path:path}": NEVER,
}

GROUPS = frozenset(REFUSE_GROUPS)
assert set(ROUTES.values()) <= GROUPS | {ALWAYS, NEVER}


def _compile() -> list[tuple[str, re.Pattern, str]]:
    out = []
    for key, group in ROUTES.items():
        method, template = key.split(" ", 1)
        if method == "MOUNT":
            rx = re.compile(re.escape(template) + r"(?:/.*)?", re.S)
        else:
            rx = compile_path(template)[0]
        out.append((":path}" in template, method, rx, group, key))
    out.sort(key=lambda e: e[0])          # the pages' catch-all last: it never shadows a route
    return [e[1:] for e in out]


_TABLE = _compile()
PAGES = frozenset({"GET /{path:path}", "HEAD /{path:path}", "GET /", "HEAD /"})


def match(method: str, path: str) -> str | None:
    """The ``ROUTES`` key of the route that ``method`` (upper case; ``WS`` for a websocket) on the
    decoded ``path`` reaches, or None. HEAD is judged as GET (the app answers it as GET or not at all)."""
    if method == "HEAD":
        method = "GET"
    for m, rx, _, key in _TABLE:
        if m in (method, "MOUNT") and rx.fullmatch(path):
            return key
    return None


def refused(scope) -> frozenset[str]:
    """The groups this machine refuses over its link: what the link was started with for a request that
    came over it, else the config."""
    got = scope.get(LINK_REFUSED)
    return frozenset(config.value("member.refuse")) if got is None else got


def classify(method: str, path: str) -> str | None:
    """The group of ``method`` on the decoded ``path`` (as ``match``), or None when no route matches."""
    key = match(method, path)
    return ROUTES[key] if key is not None else None
