// A hub's machines in the shell: the picker in the header, the banner for a machine shown that is
// offline or needs an update, and the notice where a feature is not passed through the hub.
// Nothing here shows on an instance that is not a hub (or a hub with no machine yet).
import { useEffect, useState } from "react";
import { Check, ChevronDown, CloudOff, MonitorSmartphone } from "lucide-react";
import { machineBase, pageMachine } from "../api/address";
import { ApiError } from "../api/client";
import { canOpen, isHeld, isShown, machineHref, machineRows, machinesApi, refusalText, showPicker, statusText, type Machine, type MachineRefusal, type Machines } from "../api/machines";
import { Menu } from "./Menu";

const REFRESH_MS = 30_000;
/** Until the first answer, when the instance cannot be reached. */
const RETRY_MS = 5_000;
const NO_HUB: Machines = { hub: false, machines: [] };

/** The hub's machine list, read now and every 30 s; null until it is known (an instance that refuses or does
 * not have it is no hub). */
export function useMachines(enabled: boolean): Machines | null {
  const [ms, setMs] = useState<Machines | null>(null);
  useEffect(() => {
    if (!enabled) return;
    let stop = false;
    let known = false;
    let t: ReturnType<typeof setTimeout> | undefined;
    const load = () =>
      machinesApi.get().then(
        (v) => {
          if (stop) return;
          setMs(v);
          known = true;
          if (v.hub === true) t = setTimeout(load, REFRESH_MS); // not a hub: asked once
        },
        (e) => {
          if (stop) return;
          if (e instanceof ApiError && (e.kind === "unreachable" || e.kind === "network")) t = setTimeout(load, known ? REFRESH_MS : RETRY_MS);
          else setMs((was) => was ?? NO_HUB); // an older instance, or no full scope: no picker
        },
      );
    void load();
    return () => {
      stop = true;
      clearTimeout(t);
    };
  }, [enabled]);
  return ms;
}

/** The header's machine picker; `path` is the page path (without a machine) to open on the one picked.
 * `roomy`: the tabs have a row of their own, so on a phone too the name has room: what the title and the
 * buttons leave of the first row, and a longer name is cut there. */
export function MachinePicker({ machines, path, roomy = false }: { machines: Machines | null; path: string; roomy?: boolean }) {
  if (!showPicker(machines)) return null;
  const rows = machineRows(machines);
  const shown = rows.find(isShown);
  const label = pageMachine() ?? shown?.name ?? "this hub";
  const item = "flex w-full items-start gap-2 px-3 py-2 text-left";
  return (
    <Menu
      label={`Machine: ${label}`}
      align="left"
      className={roomy ? "min-w-0 flex-1 basis-[4.5rem]" : ""}
      buttonClass={
        "inline-flex h-8 items-center gap-1 rounded-md border border-slate-300 px-1.5 text-xs font-medium text-slate-700 hover:bg-slate-100 sm:max-w-[13rem] dark:border-slate-700 dark:text-slate-200 dark:hover:bg-slate-800 " +
        (roomy ? "max-w-full" : "max-w-[4.5rem] shrink-0")
      }
      button={
        <>
          <MonitorSmartphone size={14} className="hidden shrink-0 opacity-70 sm:block" />
          <span className="truncate font-mono" data-machine-pick={pageMachine() ?? ""}>
            {label}
          </span>
          <ChevronDown size={13} className={"shrink-0 opacity-70 sm:block " + (roomy ? "" : "hidden")} />
        </>
      }
    >
      {() => (
        <div className="max-h-[70vh] overflow-y-auto" role="group" aria-label="Machines">
          <div className="px-3 py-1.5 text-xs font-semibold text-slate-500">Machine</div>
          {rows.map((m) => (
            <MachineRow key={m.self ? "" : m.name} m={m} href={machineHref(m, path)} item={item} />
          ))}
        </div>
      )}
    </Menu>
  );
}

function MachineRow({ m, href, item }: { m: Machine; href: string; item: string }) {
  const on = isShown(m);
  const body = (
    <>
      <span className="inline-flex w-4 shrink-0 justify-center pt-0.5">{on && <Check size={14} />}</span>
      <span className="min-w-0">
        <span className="block truncate font-mono">{m.name}</span>
        <span className={"block text-xs " + (canOpen(m) ? "text-slate-500" : "text-amber-700 dark:text-amber-400")}>{statusText(m)}</span>
      </span>
    </>
  );
  if (!canOpen(m))
    return (
      <div role="menuitemradio" aria-checked={false} aria-disabled="true" className={item + " cursor-not-allowed opacity-60"} data-machine={m.name} data-machine-state={m.online ? "update-needed" : "offline"}>
        {body}
      </div>
    );
  // A full page load: nothing of one machine stays on screen for another (a link, so a second tab works too).
  return (
    <a role="menuitemradio" aria-checked={on} href={href} className={item + " hover:bg-slate-100 dark:hover:bg-slate-800"} data-machine={m.self ? "" : m.name}>
      {body}
    </a>
  );
}

/** The machine shown is offline, needs an update, or cannot be reached through the hub. */
export function MachineBanner({ refusal, path, onRetry }: { refusal: MachineRefusal; path: string; onRetry: () => void }) {
  return (
    <div className="border-b border-amber-300 bg-amber-100 px-4 py-5 text-amber-950 dark:border-amber-800 dark:bg-amber-950 dark:text-amber-100" role="alert" data-machine-banner={refusal.state}>
      <div className="mx-auto flex max-w-3xl flex-col items-center gap-2 text-center">
        <CloudOff size={28} />
        <p className="font-semibold">{refusalText(refusal)}</p>
        <p className="text-sm opacity-90">{retryText(refusal)}</p>
        <div className="flex gap-2">
          <button className="btn h-8 text-sm" onClick={onRetry}>
            Retry now
          </button>
          <a className="btn h-8 text-sm" href={machineBase(null) + path}>
            Back to the hub
          </a>
        </div>
      </div>
    </div>
  );
}

/** What the page does meanwhile (the waits of hooks/useHealth.ts). */
export function retryText(r: MachineRefusal): string {
  return isHeld(r)
    ? "This page checks again at least every 15 seconds and carries on by itself once the machine is back."
    : "This page tries again every few seconds and comes back by itself.";
}

/** A page under /m/ with a name no machine can have: this and nothing of the hub's own pages. */
export function NoSuchMachine({ name, path }: { name: string; path: string }) {
  const shown = name.length > 40 ? `${name.slice(0, 40)}…` : name;
  return (
    <div className="border-b border-amber-300 bg-amber-100 px-4 py-5 text-amber-950 dark:border-amber-800 dark:bg-amber-950 dark:text-amber-100" role="alert" data-machine-banner="unknown">
      <div className="mx-auto flex max-w-3xl flex-col items-center gap-2 text-center">
        <CloudOff size={28} />
        <p className="font-semibold">{shown ? `The hub has no machine called ${shown}.` : "This address names no machine."}</p>
        <p className="text-sm opacity-90">Machine names are lower case letters, digits and dashes.</p>
        <a className="btn h-8 text-sm" href={machineBase(null) + path}>
          Back to the hub
        </a>
      </div>
    </div>
  );
}

/** In place of a feature the hub does not pass through (VS Code, the HTML run tab, "Open original"). */
export function NotPassed({ what, className = "" }: { what: string; className?: string }) {
  return (
    <span className={"text-xs text-slate-500 " + className} title={`${what} is not passed through the hub.`} data-not-passed={what}>
      {what}: open this machine's own panel
    </span>
  );
}
