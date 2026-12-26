// Sessions view: the cockpit (wall, layouts, full terminal, dialogs,
// filters, favicon dot), moved out of App.tsx unchanged in behaviour (D36).
// Health and the unreachable/auth banners come from the shell; the Sessions
// header controls are portaled into the shell's header slots.
import { lazy, Suspense, useCallback, useEffect, useLayoutEffect, useMemo, useReducer, useRef, useState } from "react";
import { useInstance } from "../state/instance";
import { createPortal } from "react-dom";
import { Plus, TerminalSquare, X } from "lucide-react";
import "@xterm/xterm/css/xterm.css";
import { api, ApiError } from "../api/client";
import { pageMachine } from "../api/address";
import { isHeld, refusalText } from "../api/machines";
import { type Pane, type ServerInfo, type Snapshot } from "../api/types";
import { useLayout } from "../hooks/useLayout";
import { prepareCapture } from "../lib/ansi";
import { useShell } from "../shell";
import { EventsConnection, type SocketState } from "../state/connection";
import { previewZoom, visibleOrder } from "../state/layout";
import { emptyModel, modelReducer, routeEvent, statusCounts, type KeyState } from "../state/model";
import { firstPick, groupByServer, inPick, orderServers, pickFor, pickNames, resolvePick, savePick, termHash, termKeyFromHash, type Pick } from "../state/servers";
import { PaneStreams } from "../state/streams";
import { ViewportWatcher, VisibleSet } from "../state/viewport";
import { DegradedBar } from "../components/Banners";
import { Ctx, type AppCtx } from "../components/context";
import { KillDialog, NewSessionDialog, RenameDialog, type DialogSpec } from "../components/Dialogs";
import { SessionsActions, SessionsFilters } from "../components/Header";
import { ServerPicker } from "../components/ServerPicker";
import { Wall } from "../components/Wall";

// The full terminal (and xterm's fit addon) loads on first open: it is not needed
// to show the wall, and keeps the first load of / inside the D36 budget.
// Only on a host without a usable tmux: keep it (and the install hints) out of the Sessions chunk.
const TmuxScreen = lazy(() => import("./TmuxScreen"));
const FullTerminal = lazy(() => import("../components/FullTerminal").then((m) => ({ default: m.FullTerminal })));

const GAP = 12;
const MIN_CARD = 360;
const enc = new TextEncoder();

export function faviconSvg(waiting: number): string {
  const dot = waiting ? "%3Ccircle cx='25' cy='7' r='6.5' fill='%23f59e0b' stroke='%230d1117' stroke-width='2'/%3E" : "";
  return (
    "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='7' fill='%230d1117'/%3E" +
    "%3Crect x='5' y='6' width='10' height='9' rx='2' fill='%2338bdf8'/%3E%3Crect x='17' y='6' width='10' height='9' rx='2' fill='%2334d399'/%3E" +
    "%3Crect x='5' y='17' width='22' height='9' rx='2' fill='%2394a3b8'/%3E" +
    dot +
    "%3C/svg%3E"
  );
}

function termFromHash(): string | null {
  return termKeyFromHash(window.location.hash);
}

/**
 * GET /api/sessions while the events socket is down, for every picked server (All: every
 * watchable one the last list named). Another server that fails is left out; the default must answer.
 */
async function fetchSessions(pick: Pick | null, servers: ServerInfo[]): Promise<Snapshot> {
  if (!pick) return api.sessions();
  if (pick.kind === "one") {
    const name = pick.name;
    // A server that is gone answers 404: the default's answer brings the list, and the view falls back.
    return api.sessions(name).catch((e) => {
      if (e instanceof ApiError && e.status === 404) return api.sessions().then((d) => ({ ...d, sessions: [] }));
      throw e;
    });
  }
  const others = servers.filter((s) => s.watchable && !s.default).map((s) => s.name);
  const [first, ...rest] = await Promise.all([api.sessions(), ...others.map((n) => api.sessions(n).catch(() => null))]);
  const snap = first as Snapshot;
  return { ...snap, sessions: [...snap.sessions, ...rest.flatMap((r) => r?.sessions ?? [])] };
}

/** The machine shown does not open its sessions to the hub (its own answer, not the hub's about it). */
export const sessionsRefused = (e: unknown): boolean => pageMachine() !== null && e instanceof ApiError && e.status === 403 && !e.machine;

/** P22: without a usable tmux (missing, < 3.8, or fixed but not restarted) no
 * control-mode client may attach, so the wall is not even mounted. */
export default function SessionsView() {
  const inst = useInstance();
  if (inst && !inst.features.tmux.active) {
    return (
      <Suspense fallback={null}>
        <TmuxScreen />
      </Suspense>
    );
  }
  return <SessionsWall />;
}

function SessionsWall() {
  const [model, dispatch] = useReducer(modelReducer, emptyModel);
  const streams = useMemo(() => new PaneStreams(), []);
  const watcher = useMemo(() => new ViewportWatcher("300px 0px"), []);
  const visible = useMemo(() => new VisibleSet(), []);
  const [sock, setSock] = useState<SocketState>("closed");
  const [sessionsApi, setSessionsApi] = useState<"ok" | "missing" | "refused" | "error">("ok");
  const keys = useMemo<KeyState>(() => ({ defaultName: null }), []);
  const conn = useMemo(() => new EventsConnection((m) => routeEvent(m, dispatch, streams, keys), setSock, streams), [streams, keys]);
  const { health, slots, narrow } = useShell();
  // The tmux server pick: kept in this browser; null is the default server.
  const first = useMemo(() => firstPick(window.location.hash), []);
  const [pick, setPick] = useState<Pick | null>(first.pick);
  // The default server was picked before its name was known: saved when the first list names it.
  const unsavedDefault = useRef(first.unsaved);
  const [pickNote, setPickNote] = useState<string | null>(null);
  const inScope = useCallback((id: string) => inPick(id, pick), [pick]);
  const [layout, updateLayout] = useLayout(model.paneIds, model.loaded, inScope);
  const [termId, setTermId] = useState<string | null>(() => termFromHash());
  const lastTermPane = useRef<Pane | null>(null);
  const [dialog, setDialog] = useState<DialogSpec | null>(null);
  const defaultName = model.defaultServer;

  const choosePick = useCallback(
    (p: Pick | null) => {
      setPick(p);
      setPickNote(null);
      unsavedDefault.current = false;
      if (p) savePick(p);
      else if (defaultName) savePick({ kind: "one", name: defaultName });
      else unsavedDefault.current = true;
    },
    [defaultName],
  );

  // The socket and the model follow the pick (before the socket starts, so it names them on connect).
  useEffect(() => {
    conn.setServers(pickNames(pick), (k) => inPick(k, pick));
    dispatch({ type: "pick", servers: pick === null ? (defaultName ? [defaultName] : null) : pick.kind === "all" ? null : [pick.name] });
  }, [conn, pick, defaultName]);

  // A picked server that is gone or cannot be watched: back to the default, with a note.
  useEffect(() => {
    const r = resolvePick(pick, model.servers);
    if (r.note) {
      choosePick(null);
      setPickNote(r.note);
    } else if (r.pick !== pick && r.pick === null) setPick(null);
  }, [model.servers, pick, choosePick]);

  // A terminal link to a pane of another server (Projects, processes) switches the pick to it.
  useEffect(() => {
    if (termId && !inPick(termId, pick) && pick?.kind !== "all") choosePick(pickFor(termId));
    // only when the terminal changes: picking another server afterwards keeps the pick
  }, [termId]);

  // The default server picked before its name was known (a first link, or a link while loading): save it now.
  useEffect(() => {
    if (!unsavedDefault.current || !defaultName) return;
    unsavedDefault.current = false;
    if (pick === null) savePick({ kind: "one", name: defaultName });
  }, [defaultName, pick]);

  // Events socket lifecycle + subscriptions follow visible cards.
  useEffect(() => {
    visible.onChange = (ids) => conn.setSubscriptions(ids);
    conn.start();
    return () => {
      visible.onChange = null;
      conn.stop();
    };
  }, [conn, visible]);

  // Replay buffer overflow → re-capture over REST as the new base screen.
  useEffect(() => {
    streams.onOverflow = (pane) => {
      api
        .capture(pane, 200)
        .then((c) => streams.reset(pane, prepareCapture(enc.encode(c.data), c.cursor), c.width, c.height))
        .catch(() => undefined);
    };
  }, [streams]);

  // Health came back → reconnect immediately instead of waiting for backoff.
  useEffect(() => {
    if (health.state === "ok") conn.reconnectNow();
  }, [health.state, health.checkedAt, conn]);

  const pickRef = useRef(pick);
  pickRef.current = pick;
  const serversRef = useRef(model.servers);
  serversRef.current = model.servers;
  // Fallback: poll GET /api/sessions while the events socket is not open.
  const refused = useRef(false); // the socket rests: it would only be refused too, again and again
  useEffect(() => {
    const wake = () => {
      if (refused.current) conn.start();
      refused.current = false;
    };
    if (health.state !== "ok") wake(); // the machine may come back with other settings
    if (sock === "open" || health.state !== "ok") return;
    let stop = false;
    let t: ReturnType<typeof setTimeout>;
    const poll = async () => {
      try {
        const snap = await fetchSessions(pickRef.current, serversRef.current);
        if (stop) return;
        dispatch({ type: "snapshot", snap });
        setSessionsApi("ok");
        wake();
      } catch (e) {
        if (stop) return;
        const no = sessionsRefused(e);
        setSessionsApi(no ? "refused" : e instanceof ApiError && e.status === 404 ? "missing" : "error");
        if (no) {
          refused.current = true;
          conn.stop();
        }
      }
      if (!stop) t = setTimeout(poll, refused.current ? 30_000 : 5000);
    };
    t = setTimeout(poll, refused.current ? 30_000 : model.loaded ? 2000 : 300);
    return () => {
      stop = true;
      clearTimeout(t);
    };
  }, [sock, health.state, conn]);
  useEffect(() => {
    if (sock === "open") setSessionsApi("ok");
  }, [sock]);
  // Events socket dropped → check health right away so the unreachable banner shows
  // within a second or two instead of at the next 10 s health poll.
  const prevSock = useRef(sock);
  const recheck = health.recheck;
  useEffect(() => {
    if (prevSock.current === "open" && sock === "closed") recheck();
    prevSock.current = sock;
  }, [sock, recheck]);

  // Grid columns from the container width.
  const mainRef = useRef<HTMLDivElement>(null);
  const [mainW, setMainW] = useState(0);
  useLayoutEffect(() => {
    const el = mainRef.current;
    if (!el) return;
    const fn = () => setMainW(el.clientWidth);
    fn();
    const ro = new ResizeObserver(fn);
    ro.observe(el);
    return () => ro.disconnect();
  }, []);
  const cols = Math.max(1, Math.floor((mainW + GAP) / (MIN_CARD + GAP)));
  const colWidth = cols > 0 ? (mainW - GAP * (cols - 1)) / cols : mainW;

  // Terminal open/close with history so the phone's back button closes it.
  const openTerminal = useCallback((paneId: string) => {
    try {
      window.history.pushState({ panescopeTerm: paneId }, "", termHash(paneId));
    } catch {
      /* ignore */
    }
    setTermId(paneId);
  }, []);
  // Status-bar window switch: same history entry (back still closes the terminal).
  const switchTerminal = useCallback((paneId: string) => {
    try {
      window.history.replaceState({ panescopeTerm: paneId }, "", termHash(paneId));
    } catch {
      /* ignore */
    }
    setTermId(paneId);
  }, []);
  const closeTerminal = useCallback(() => {
    const st = window.history.state as { panescopeTerm?: string } | null;
    if (st?.panescopeTerm) window.history.back();
    else {
      setTermId(null);
      try {
        window.history.replaceState(null, "", window.location.pathname + window.location.search);
      } catch {
        /* ignore */
      }
    }
  }, []);
  useEffect(() => {
    const onPop = () => setTermId((window.history.state as { panescopeTerm?: string } | null)?.panescopeTerm ?? termFromHash());
    window.addEventListener("popstate", onPop);
    return () => window.removeEventListener("popstate", onPop);
  }, []);
  useEffect(() => {
    document.body.style.overflow = termId ? "hidden" : "";
  }, [termId]);
  // Leaving the view (tab switch): undo page-level side effects.
  useEffect(
    () => () => {
      document.body.style.overflow = "";
      document.title = "Panescope";
      const link = document.getElementById("favicon") as HTMLLinkElement | null;
      if (link) link.href = faviconSvg(0);
    },
    [],
  );

  const counts = useMemo(() => statusCounts(model), [model]);
  const waiting = counts.waiting ?? 0;
  useEffect(() => {
    document.title = waiting ? `(${waiting}) waiting · Panescope` : "Panescope";
    const link = document.getElementById("favicon") as HTMLLinkElement | null;
    if (link) link.href = faviconSvg(waiting);
  }, [waiting]);

  const ids = useMemo(
    () =>
      visibleOrder(
        layout,
        model.paneIds,
        (id) => model.panes[id]?.status,
        (id) => model.panes[id]?.session,
      ),
    [layout, model],
  );
  const groups = useMemo(
    () => (pick?.kind === "all" ? groupByServer(ids, (id) => model.panes[id]?.server ?? defaultName ?? "", model.servers) : undefined),
    [pick, ids, model.panes, model.servers, defaultName],
  );
  const hidden = useMemo(
    () => layout.hidden.filter((id) => model.panes[id]).map((id) => ({ id, label: model.panes[id]!.target })),
    [layout.hidden, model.panes],
  );

  const ctx: AppCtx = useMemo(
    () => ({
      streams,
      watcher,
      visible,
      updateLayout,
      openTerminal,
      openDialog: setDialog,
      mode: layout.mode,
      previewZoom: previewZoom(layout.preview, mainW ? window.innerWidth : 0),
      grid: { cols: layout.mode === "grid" ? cols : 1, colWidth, gap: GAP },
    }),
    [streams, watcher, visible, updateLayout, openTerminal, layout.mode, layout.preview, mainW, cols, colWidth],
  );

  const termPane = termId ? model.panes[termId] ?? (lastTermPane.current?.id === termId ? lastTermPane.current : null) : null;
  if (termPane) lastTermPane.current = termPane;

  const unreachable = health.state === "unreachable";
  // The hub refuses the machine shown (offline, update needed): every action here could only be refused.
  const refusedWhy = unreachable && isHeld(health.machine) ? refusalText(health.machine) : null;
  const closedWhy = sessionsApi === "refused" ? `${pageMachine()} does not open its sessions and terminals to the hub.` : null;
  const degraded =
    !unreachable && health.state === "ok" && model.loaded
      ? sock !== "open"
        ? "Live updates disconnected — reconnecting; refreshing every 5 s"
        : model.control === "polling"
          ? "Live updates degraded (polling)"
          : null
      : null;

  // New session: on the picked server; under All the dialog asks which (the default first).
  const newServers = useMemo(() => orderServers(model.servers).filter((s) => s.watchable), [model.servers]);
  const namesByServer = useMemo(() => {
    const out: Record<string, string[]> = {};
    for (const s of model.sessions) (out[s.server ?? ""] ??= []).push(s.name);
    return out;
  }, [model.sessions]);
  const onServer = pick?.kind === "one" ? pick.name : null;
  const sessionNames = useMemo(() => [...new Set(model.sessions.map((s) => s.name))], [model.sessions]);

  const actions = (
    <SessionsActions layout={layout} hidden={hidden} updateLayout={updateLayout} onNewSession={() => setDialog({ kind: "new" })} refused={refusedWhy ?? closedWhy} />
  );

  return (
    <Ctx.Provider value={ctx}>
      <div>
        {slots.actions && !narrow && createPortal(actions, slots.actions)}
        {slots.toolbar &&
          createPortal(
            <div className="mx-auto flex max-w-[1920px] items-center gap-1 px-3 pb-1 sm:px-4">
              {model.servers.length > 1 && <ServerPicker servers={model.servers} pick={pick} onPick={choosePick} compact={narrow} />}
              <SessionsFilters
                counts={counts}
                total={model.paneIds.length}
                layout={layout}
                sessions={sessionNames}
                updateLayout={updateLayout}
              />
              {narrow && actions}
            </div>,
            slots.toolbar,
          )}
        {degraded && <DegradedBar text={degraded} />}
        {pickNote && (
          <div className="mx-auto flex max-w-[1920px] items-center gap-2 px-3 pt-2 text-sm text-amber-800 dark:text-amber-300 sm:px-4" role="status">
            <span className="min-w-0 flex-1 break-words">{pickNote}</span>
            <button className="icon-btn h-7 w-7" onClick={() => setPickNote(null)} aria-label="Dismiss" title="Dismiss">
              <X size={14} />
            </button>
          </div>
        )}
        <main
          ref={mainRef}
          className={"mx-auto max-w-[1920px] px-3 py-3 sm:px-4 " + (unreachable ? "opacity-40 grayscale" : "") + (refusedWhy ? " pointer-events-none select-none" : "")}
          aria-disabled={refusedWhy ? true : undefined}
        >
          {closedWhy ? (
            <div className="py-20 text-center text-sm text-slate-500" data-sessions-refused>
              <p className="font-medium text-slate-700 dark:text-slate-300">{closedWhy}</p>
              <p className="mt-1">That is its own setting. Open that machine's own panel to see them.</p>
            </div>
          ) : !model.loaded ? (
            <div className="py-20 text-center text-sm text-slate-500">
              {sessionsApi === "missing"
                ? "The backend has no sessions API yet (GET /api/sessions → 404)."
                : unreachable || health.state === "auth"
                  ? ""
                  : "Loading sessions…"}
            </div>
          ) : model.paneIds.length === 0 ? (
            <div className="flex flex-col items-center gap-3 py-20 text-center text-slate-500">
              <TerminalSquare size={40} />
              <p>{onServer ? `No tmux panes on ${onServer}.` : "No tmux panes."}</p>
              <button className="btn-primary" onClick={() => setDialog({ kind: "new" })} disabled={!!refusedWhy} title={refusedWhy ?? undefined}>
                <Plus size={16} /> New session
              </button>
            </div>
          ) : ids.length === 0 ? (
            <div className="py-20 text-center text-sm text-slate-500">
              No panes match the filters.{" "}
              <button className="text-sky-600 underline" onClick={() => updateLayout((l) => ({ ...l, statusFilter: [], sessionFilter: null, hidden: [] }))}>
                Show everything
              </button>
            </div>
          ) : (
            <Wall ids={ids} model={model} layout={layout} groups={groups} />
          )}
        </main>
      </div>
      {termPane && (
        <Suspense fallback={<div className="fixed inset-0 z-40 bg-black/60" />}>
        <FullTerminal
          key={termPane.id}
          pane={termPane}
          paneGeo={{ cols: termPane.width, rows: termPane.height }}
          mode={layout.termMode}
          panFont={layout.termFont}
          onMode={(m) => updateLayout((l) => ({ ...l, termMode: m }))}
          onPanFont={(f) => updateLayout((l) => ({ ...l, termFont: f }))}
          onClose={closeTerminal}
          session={model.sessions.find((s) => s.id === model.refs[termPane.id]?.sessionId) ?? null}
          host={health.host}
          onOpenPane={switchTerminal}
        />
        </Suspense>
      )}
      {dialog?.kind === "new" && (
        <NewSessionDialog
          initialCwd={dialog.cwd}
          projectPaths={Object.values(model.panes).flatMap((p) => (p.project ? [p.project.path] : []))}
          existingNames={namesByServer[onServer ?? defaultName ?? ""] ?? (onServer ? [] : sessionNames)}
          namesByServer={namesByServer}
          server={onServer}
          servers={pick?.kind === "all" && newServers.length > 1 ? newServers : undefined}
          onClose={() => setDialog(null)}
        />
      )}
      {dialog?.kind === "rename" && <RenameDialog spec={dialog} onClose={() => setDialog(null)} />}
      {dialog?.kind === "kill" && <KillDialog spec={dialog} onClose={() => setDialog(null)} />}
    </Ctx.Provider>
  );
}
