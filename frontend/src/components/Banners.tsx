import { CalendarClock, CloudOff, LogIn, RotateCw, Wifi } from "lucide-react";
import type { InstanceWarning } from "../api/instance";
import { lastWhoAmI, signInUrl } from "../api/whoami";

export function UnreachableBanner({ name, error, onRetry }: { name: string; error: string | null; onRetry: () => void }) {
  return (
    <div className="border-b border-red-300 bg-red-600 px-4 py-6 text-white dark:border-red-900 dark:bg-red-900" role="alert">
      <div className="mx-auto flex max-w-3xl flex-col items-center gap-2 text-center">
        <CloudOff size={32} />
        <h2 className="text-xl font-bold">{name} unreachable</h2>
        <p className="text-sm opacity-90">
          The page loaded, but the backend (or the proxy or tunnel in front of it) does not answer. Retrying every few seconds.
        </p>
        {error && <p className="font-mono text-xs opacity-75">{error}</p>}
        <button className="mt-1 inline-flex items-center gap-1.5 rounded-md bg-white/15 px-3 py-1.5 text-sm font-medium hover:bg-white/25" onClick={onRetry}>
          <RotateCw size={14} /> Retry now
        </button>
      </div>
    </div>
  );
}

export function AuthBanner() {
  return (
    <div className="border-b border-amber-300 bg-amber-100 px-4 py-6 text-amber-950 dark:border-amber-800 dark:bg-amber-950 dark:text-amber-100" role="alert">
      <div className="mx-auto flex max-w-3xl flex-col items-center gap-2 text-center">
        <LogIn size={28} />
        <h2 className="text-lg font-bold">Your session expired</h2>
        <a href={signInUrl(lastWhoAmI())} className="btn-primary">
          Sign in again
        </a>
      </div>
    </div>
  );
}

export function DegradedBar({ text }: { text: string }) {
  return (
    <div className="flex items-center justify-center gap-1.5 border-b border-amber-200 bg-amber-50 px-3 py-1 text-xs text-amber-900 dark:border-amber-900/60 dark:bg-amber-950/40 dark:text-amber-200">
      <Wifi size={12} /> {text}
    </div>
  );
}

/** P58: a certificate (server, CRL, device) that ends within 30 days, with the command
 * that renews it. Shown while the backend answers; nothing when the list is empty. */
export function ExpiryBanner({ warnings }: { warnings: InstanceWarning[] }) {
  if (!warnings.length) return null;
  return (
    <div
      className="border-b border-amber-300 bg-amber-50 px-3 py-2 text-sm text-amber-950 dark:border-amber-900/70 dark:bg-amber-950/50 dark:text-amber-100"
      role="status"
      data-expiry-warnings={warnings.length}
    >
      <ul className="mx-auto flex max-w-5xl flex-col gap-1.5">
        {warnings.map((w) => (
          <li key={w.id} className="flex min-w-0 items-start gap-2">
            <CalendarClock size={16} className="mt-0.5 shrink-0" aria-hidden />
            <div className="min-w-0">
              <span className="min-w-0 [overflow-wrap:anywhere]">{w.text}</span>
              {w.cmd && (
                <code className="mt-0.5 block select-all overflow-x-auto whitespace-pre rounded bg-amber-100 px-1.5 py-0.5 font-mono text-xs dark:bg-amber-900/40">
                  {w.cmd}
                </code>
              )}
            </div>
          </li>
        ))}
      </ul>
    </div>
  );
}
