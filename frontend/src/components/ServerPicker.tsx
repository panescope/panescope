import { Check, ChevronDown, Server } from "lucide-react";
import type { ServerInfo } from "../api/types";
import { orderServers, pickLabel, type Pick } from "../state/servers";
import { Menu } from "./Menu";

/** The default server's badge, next to its real name (it is not always called "default"). */
export function DefaultBadge() {
  return <span className="rounded bg-slate-200 px-1 text-[10px] font-semibold uppercase leading-4 text-slate-600 dark:bg-slate-700 dark:text-slate-300">default</span>;
}

/**
 * The Sessions view's tmux server picker: the default server first, the others by
 * name, then All. A server that cannot be watched is listed greyed with its reason and
 * cannot be picked. Shown only when the backend finds more than one server.
 */
export function ServerPicker({
  servers,
  pick,
  onPick,
  compact = false,
}: {
  servers: ServerInfo[];
  pick: Pick | null;
  onPick: (p: Pick | null) => void;
  /** A narrow screen: a short label and a narrower button, so the status chips beside it keep their room. */
  compact?: boolean;
}) {
  const ordered = orderServers(servers);
  const def = ordered.find((s) => s.default) ?? null;
  const label = pickLabel(pick, def?.name ?? null);
  const shown = pickLabel(pick, def?.name ?? null, compact);
  const isOn = (s: ServerInfo) => (pick === null ? s.default : pick.kind === "one" && pick.name === s.name);
  const item = "flex w-full items-start gap-2 px-3 py-2 text-left";
  return (
    <Menu
      label={`tmux server: ${label}`}
      align="left"
      buttonClass={(compact ? "max-w-[6.5rem] " : "max-w-[11rem] ") + "inline-flex h-7 shrink-0 items-center gap-1 rounded-md border border-slate-300 px-1.5 text-xs font-medium text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-200 dark:hover:bg-slate-800"}
      button={
        <>
          <Server size={13} className="shrink-0 opacity-70" />
          <span className="truncate font-mono" data-server-pick={pick === null ? "" : pick.kind === "all" ? "*" : pick.name}>
            {shown}
          </span>
          <ChevronDown size={13} className="shrink-0 opacity-70" />
        </>
      }
    >
      {(close) => (
        <div className="max-h-[60vh] overflow-y-auto" role="group" aria-label="tmux servers">
          <div className="px-3 py-1.5 text-xs font-semibold text-slate-500">tmux server</div>
          {ordered.map((s) =>
            s.watchable ? (
              <button
                key={s.name}
                type="button"
                role="menuitemradio"
                aria-checked={isOn(s)}
                className={item + " hover:bg-slate-100 dark:hover:bg-slate-800"}
                onClick={() => {
                  onPick(s.default ? null : { kind: "one", name: s.name });
                  close();
                }}
              >
                <span className="inline-flex w-4 shrink-0 justify-center pt-0.5">{isOn(s) && <Check size={14} />}</span>
                <span className="min-w-0 truncate font-mono">{s.name}</span>
                {s.default && <DefaultBadge />}
              </button>
            ) : (
              <div key={s.name} role="menuitemradio" aria-checked={false} aria-disabled="true" className={item + " cursor-not-allowed opacity-50"} title={s.reason ?? "cannot be watched"}>
                <span className="w-4 shrink-0" />
                <span className="min-w-0">
                  <span className="flex items-center gap-2">
                    <span className="truncate font-mono">{s.name}</span>
                    {s.default && <DefaultBadge />}
                  </span>
                  <span className="block text-xs text-slate-500">{s.reason ?? "cannot be watched"}</span>
                </span>
              </div>
            ),
          )}
          <div className="my-1 border-t border-slate-200 dark:border-slate-800" />
          <button
            type="button"
            role="menuitemradio"
            aria-checked={pick?.kind === "all"}
            className={item + " hover:bg-slate-100 dark:hover:bg-slate-800"}
            onClick={() => {
              onPick({ kind: "all" });
              close();
            }}
          >
            <span className="inline-flex w-4 shrink-0 justify-center pt-0.5">{pick?.kind === "all" && <Check size={14} />}</span>
            All servers
          </button>
        </div>
      )}
    </Menu>
  );
}
