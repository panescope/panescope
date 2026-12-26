// The shell (D36): header with tabs, alarms badge, theme toggle, health and
// critical-alarm banners, and the lazily loaded view. Everything heavy (xterm,
// dnd-kit, ECharts) lives in the view chunks.
import { lazy, Suspense, useEffect, useMemo, useState } from "react";
import { ErrorBoundary } from "./components/ErrorBoundary";
import { Activity, FolderGit2, HardDrive, LayoutDashboard, Monitor, Moon, Scale, Sun, TerminalSquare } from "lucide-react";
import { badMachineOf, machineBase, machineOf, page, pageMachine } from "./api/address";
import { isHub, showPicker } from "./api/machines";
import { transport } from "./api/transport";
import { MachineBanner, MachinePicker, NoSuchMachine, useMachines } from "./components/Machines";
import { AlarmBadge, CriticalBanner } from "./components/Alarms";
import { AuthBanner, ExpiryBanner, UnreachableBanner } from "./components/Banners";
import { IdentityMenu } from "./components/Identity";
import { useAlarms } from "./hooks/useAlarms";
import { useHealth } from "./hooks/useHealth";
import { useMediaQuery } from "./hooks/useMediaQuery";
import { useTheme } from "./hooks/useTheme";
import { linkClick, stickyQuery, TAB_OF, usePath, useSearch, viewOf, VIEW_PATH, type View } from "./router";
import { Shell, type ShellCtx } from "./shell";
import { startDecisionsPoll, useDecisionCount } from "./state/decisions";
import { machineName, useInstance, useInstanceLoader } from "./state/instance";
import { NEXT_THEME, setTheme, useThemeChoice } from "./state/theme";

const SessionsView = lazy(() => import("./views/SessionsView"));
const SystemView = lazy(() => import("./views/system/SystemView"));
const StorageView = lazy(() => import("./views/storage/StorageView"));
const ProjectsView = lazy(() => import("./views/projects/ProjectsView"));
const FilesView = lazy(() => import("./views/files/FilesView"));
const DecisionsView = lazy(() => import("./views/decisions/DecisionsView"));
const MachinesView = lazy(() => import("./views/machines/MachinesView"));

const TABS: { view: View; label: string; Icon: typeof Activity }[] = [
  { view: "sessions", label: "Sessions", Icon: TerminalSquare },
  { view: "system", label: "System", Icon: Activity },
  { view: "storage", label: "Storage", Icon: HardDrive },
  { view: "projects", label: "Projects", Icon: FolderGit2 },
  { view: "decisions", label: "Decisions", Icon: Scale },
];

/** On a hub, first: the page of all machines, the hub's own whatever machine is shown. */
const MACHINES_TAB: (typeof TABS)[number] = { view: "machines", label: "Machines", Icon: LayoutDashboard };

const VIEW_LABEL: Record<View, string> = { sessions: "Sessions", system: "System", storage: "Storage", projects: "Projects", files: "Files", decisions: "Decisions", machines: "Machines" };

export function App() {
  // An address under /m/ with a name no machine can have: say so, and load nothing of the hub's.
  const [bad] = useState(() => badMachineOf(window.location.pathname));
  return bad !== null ? <NoMachinePage name={bad} /> : <Console />;
}

function NoMachinePage({ name }: { name: string }) {
  useTheme(useThemeChoice());
  return (
    <div className="min-h-[100dvh]">
      <header className="border-b border-slate-200 px-3 py-2 dark:border-slate-800 sm:px-4">
        <h1 className="text-lg font-bold tracking-tight">Panescope</h1>
      </header>
      <NoSuchMachine name={name} path={VIEW_PATH[viewOf(window.location.pathname.replace(/^\/m(?:\/[^/]*)?/, "") || "/")]} />
    </div>
  );
}

function Console() {
  const path = usePath();
  const search = useSearch();
  const machines = useMachines(true);
  const hub = isHub(machines);
  // Only a hub has the Machines page: elsewhere its address is Sessions, as any unknown one.
  const asked = viewOf(path);
  const view = asked === "machines" && machines && !hub ? "sessions" : asked;
  // Where the picker leads: the same page there; a machine has no Machines page.
  const samePath = view === "machines" ? VIEW_PATH.sessions : VIEW_PATH[view];
  const theme = useThemeChoice();
  const dark = useTheme(theme);
  const health = useHealth();
  useInstanceLoader(health.state === "ok");
  const instance = useInstance();
  // Alarms come from Netdata (D33): no polling when the instance says it is missing (P24).
  const alarms = useAlarms(health.state === "ok" && (!instance || instance.features.netdata.ok));
  const narrow = !useMediaQuery("(min-width: 640px)");
  const [actions, setActions] = useState<HTMLElement | null>(null);
  const [toolbar, setToolbar] = useState<HTMLElement | null>(null);
  const ThemeIcon = theme === "light" ? Sun : theme === "dark" ? Moon : Monitor;
  const mock = transport().mock;
  // The Decisions count: polled every 30 s while the backend answers.
  const healthy = health.state === "ok";
  // On a hub's own pages it counts the open ones of all its machines.
  const everyone = pageMachine() === null && showPicker(machines);
  useEffect(() => (healthy ? startDecisionsPoll(everyone) : undefined), [healthy, everyone]);
  const openDecisions = useDecisionCount().open ?? 0;
  // Back or Forward to another machine's page: load it afresh, so nothing of one machine stays.
  useEffect(() => {
    if (machineOf(path) !== pageMachine() || badMachineOf(path) !== null) window.location.reload();
  }, [path]);

  const ctx: ShellCtx = useMemo(() => ({ dark, health, slots: { actions, toolbar }, machines, narrow }), [dark, health, actions, toolbar, machines, narrow]);
  // Six tabs beside a machine's name need a wide window: on a hub the tabs get a row of their own below that.
  const twoRows = !useMediaQuery("(min-width: 1200px)") && hub;

  return (
    <Shell.Provider value={ctx}>
      {/* overflow-x-clip: nothing may widen the page past the phone's screen; a wider
          layout viewport lets Android Chrome pan the on-screen keyboard over the
          terminal's compose bar. clip (not hidden) keeps the header sticky. */}
      <div className="min-h-[100dvh] overflow-x-clip">
        <header className="sticky top-0 z-30 border-b border-slate-200 bg-white/90 backdrop-blur dark:border-slate-800 dark:bg-slate-950/90">
          <div className={"mx-auto flex max-w-[1920px] items-center gap-2 px-3 py-2 sm:px-4 " + (twoRows ? "flex-wrap" : "")}>
            <div className="flex min-w-0 shrink items-baseline gap-2 overflow-hidden">
              <h1 className={"text-lg font-bold tracking-tight " + (twoRows ? "max-[359px]:hidden" : "")}>Panescope</h1>
              {health.host && <span className="hidden truncate font-mono text-xs text-slate-500 md:inline">{health.host}</span>}
              {mock && <span className="rounded bg-fuchsia-600 px-1.5 text-[10px] font-bold text-white">MOCK</span>}
            </div>
            <MachinePicker machines={machines} path={samePath} roomy={twoRows} />
            <nav
              className={"flex items-center gap-0.5 rounded-lg bg-slate-100 p-0.5 dark:bg-slate-800/70 " + (twoRows ? "order-last w-full justify-between sm:justify-start" : "shrink-0")}
              aria-label="Views"
            >
              {(hub ? [MACHINES_TAB, ...TABS] : TABS).map(({ view: v, label, Icon }) => {
                const away = v === "machines" && pageMachine() !== null; // from a machine's page to the hub's: a full load
                const url = (away ? machineBase(null) + VIEW_PATH[v] : page(VIEW_PATH[v])) + stickyQuery(search);
                const on = v === TAB_OF[view];
                const badge = v === "decisions" && openDecisions > 0 ? openDecisions : 0;
                return (
                  <a
                    key={v}
                    href={url}
                    onClick={away ? undefined : (e) => linkClick(e, url)}
                    aria-current={on ? "page" : undefined}
                    aria-label={badge ? `${label}: ${badge} open` : label}
                    title={badge ? `${label}: ${badge} waiting for you` : label}
                    className={
                      "inline-flex h-8 items-center gap-1.5 rounded-md px-1.5 text-[13px] font-medium sm:px-2.5 sm:text-sm " +
                      (on
                        ? "bg-white text-slate-900 shadow-sm dark:bg-slate-950 dark:text-slate-100"
                        : "text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-100")
                    }
                  >
                    {/* Phones: icon only for the other tabs; below 360 px for the current one too, so six tabs fit at 320 px. */}
                    <Icon size={15} className={on ? "hidden max-[359px]:block sm:block" : "sm:block"} />
                    <span className={on ? "max-[359px]:hidden" : "hidden sm:inline"}>{label}</span>
                    {badge > 0 && (
                      <span className="-ml-0.5 min-w-[1.1rem] rounded-full bg-sky-600 px-1 text-center text-[11px] font-bold leading-[1.1rem] text-white" data-decisions-open={badge}>
                        {badge > 99 ? "99+" : badge}
                      </span>
                    )}
                  </a>
                );
              })}
            </nav>
            <div className="ml-auto flex items-center gap-0.5">
              <div ref={setActions} className="flex items-center gap-0.5" />
              <AlarmBadge alarms={alarms.alarms} error={alarms.error} onChanged={alarms.refresh} />
              <IdentityMenu enabled={health.state === "ok"} />
              <button
                className="icon-btn"
                onClick={() => setTheme(NEXT_THEME[theme])}
                title={`Theme: ${theme} (click to change)`}
                aria-label={`Theme: ${theme}`}
              >
                <ThemeIcon size={18} />
              </button>
            </div>
          </div>
          <div ref={setToolbar} />
        </header>
        {health.state === "auth" && <AuthBanner />}
        {health.state === "unreachable" && health.machine && <MachineBanner refusal={health.machine} path={samePath} onRetry={health.recheck} />}
        {health.state === "unreachable" && !health.machine && <UnreachableBanner name={machineName(instance, true)} error={health.error} onRetry={health.recheck} />}
        <CriticalBanner alarms={alarms.alarms} />
        {healthy && instance?.warnings && <ExpiryBanner warnings={instance.warnings} />}
        <ErrorBoundary label={VIEW_LABEL[view]} resetKey={view}>
          <Suspense fallback={<div className="py-20 text-center text-sm text-slate-500">Loading…</div>}>
            {view === "machines" ? (
              hub ? <MachinesView /> : <div className="py-20 text-center text-sm text-slate-500">Loading…</div>
            ) : view === "decisions" ? (
              <DecisionsView />
            ) : view === "system" ? (
              <SystemView />
            ) : view === "storage" ? (
              <StorageView />
            ) : view === "projects" ? (
              <ProjectsView />
            ) : view === "files" ? (
              <FilesView />
            ) : (
              <SessionsView />
            )}
          </Suspense>
        </ErrorBoundary>
      </div>
    </Shell.Provider>
  );
}
