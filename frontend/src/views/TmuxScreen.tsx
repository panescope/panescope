// P22: the Sessions view on a host without a usable tmux (missing, < 3.8, or
// fixed but the service not restarted yet). Loaded lazily by SessionsView.
import { useEffect } from "react";
import { TerminalSquare } from "lucide-react";
import { MissingDep } from "../components/MissingDep";
import { useInstance } from "../state/instance";

export default function TmuxScreen() {
  const inst = useInstance()!;
  const t = inst.features.tmux;
  useEffect(() => {
    document.title = "Sessions · Panescope";
  }, []);
  return (
    <main className="mx-auto max-w-3xl space-y-3 px-3 py-6 sm:px-4">
      <div className="flex items-center gap-2">
        <TerminalSquare size={22} className="text-slate-500" />
        <h2 className="text-lg font-semibold">Sessions need tmux {t.need} or newer</h2>
      </div>
      <p className="text-sm text-slate-600 dark:text-slate-300">
        {t.ok
          ? `${t.bin} is tmux ${t.version} now, but the panel checked tmux when it started. Restart the panel service to turn sessions and terminals on.`
          : t.version
            ? `${t.bin} is tmux ${t.version}. Older tmux versions can crash the tmux server (and every session in it) when a control-mode client attaches, so the panel does not attach to it at all.`
            : `The panel could not run ${t.bin}.`}
      </p>
      <MissingDep feature="tmux" />
      <p className="text-xs text-slate-500 dark:text-slate-400">Everything else (System, Storage, Projects, Files) works without tmux.</p>
    </main>
  );
}
