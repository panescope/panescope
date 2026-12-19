"""Every route of the app, sorted for requests that arrive over a member's link.

A route is in one of the groups a member may refuse (``[member] refuse``: ``sessions``,
``file-writes``, ``system-actions``, ``code``), or ``ALWAYS`` (served unless the hub is refused
altogether), or ``NEVER`` (not served over the link at all: the hub's own pages, the hub routes,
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

from ..config import REFUSE_GROUPS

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
    # projects (the override is the panel's own state, not a file of the user's)
    "GET /api/projects": ALWAYS,
    "GET /api/projects/detail": ALWAYS,
    "PUT /api/projects/override": ALWAYS,
    # VS Code: its controls are a group; the editor itself (/code) is never passed through
    "GET /api/code/status": CODE,
    "POST /api/code/stop": CODE,
    "MOUNT /code": NEVER,
    # decisions
    "GET /api/decisions": ALWAYS,
    "POST /api/decisions": ALWAYS,
    "GET /api/decisions/{did}": ALWAYS,
    "DELETE /api/decisions/{did}": ALWAYS,
    "POST /api/decisions/{did}/answer": ALWAYS,
    "POST /api/decisions/{did}/object": ALWAYS,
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
        out.append((":path}" in template, method, rx, group))
    out.sort(key=lambda e: e[0])          # the pages' catch-all last: it never shadows a route
    return [e[1:] for e in out]


_TABLE = _compile()


def classify(method: str, path: str) -> str | None:
    """The group of ``method`` (upper case; ``WS`` for a websocket) on the decoded ``path``, or
    None when no route matches. HEAD is judged as GET (the app answers it as GET or not at all)."""
    if method == "HEAD":
        method = "GET"
    for m, rx, group in _TABLE:
        if m in (method, "MOUNT") and rx.fullmatch(path):
            return group
    return None
