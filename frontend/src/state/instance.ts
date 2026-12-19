// The instance (P21/P25), shared by the shell and every view. The last good
// answer is kept in localStorage so the "unreachable" banner can still name the
// machine; with nothing stored, texts say "the server".
import { useEffect, useSyncExternalStore } from "react";
import { instanceApi, type Instance } from "../api/instance";
import { setHome } from "../lib/format";
import { scopedKey } from "../api/address";

export const INSTANCE_KEY = "panescope.instance.v1";
const REFRESH_MS = 5 * 60_000;

function stored(): Instance | null {
  try {
    const raw = localStorage.getItem(scopedKey(INSTANCE_KEY));
    const v = raw ? (JSON.parse(raw) as Instance) : null;
    return v && typeof v.name === "string" && v.features ? v : null;
  } catch {
    return null;
  }
}

// stored() holds the only read: with site data blocked, even `typeof localStorage` throws.
let current: Instance | null = stored();
if (current) setHome(current.home);
const listeners = new Set<() => void>();

export function setInstance(v: Instance): void {
  current = v;
  setHome(v.home);
  try {
    localStorage.setItem(scopedKey(INSTANCE_KEY), JSON.stringify(v));
  } catch {
    /* private mode: memory only */
  }
  for (const l of listeners) l();
}

export function getInstance(): Instance | null {
  return current;
}

let inflight: Promise<Instance> | null = null;
/** Fetch (or re-probe with ``recheck``) and publish; errors leave the last value. */
export function refreshInstance(recheck = false): Promise<Instance> {
  if (inflight && !recheck) return inflight;
  const p = instanceApi.get(recheck).then((v) => (setInstance(v), v));
  inflight = p;
  void p.finally(() => {
    if (inflight === p) inflight = null;
  }).catch(() => undefined);
  return p;
}

function subscribe(l: () => void): () => void {
  listeners.add(l);
  return () => listeners.delete(l);
}

export function useInstance(): Instance | null {
  return useSyncExternalStore(subscribe, getInstance, getInstance);
}

/** Shell: load once the backend answers, then every few minutes. */
export function useInstanceLoader(enabled: boolean): void {
  useEffect(() => {
    if (!enabled) return;
    void refreshInstance().catch(() => undefined);
    const t = setInterval(() => void refreshInstance().catch(() => undefined), REFRESH_MS);
    return () => clearInterval(t);
  }, [enabled]);
}

/** The machine's display name for texts ("workstation unreachable"); "the server" when unknown. */
export function machineName(i: Instance | null, capital = false): string {
  if (i?.name) return i.name;
  return capital ? "The server" : "the server";
}
