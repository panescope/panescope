import { useCallback, useEffect, useRef, useState } from "react";
import { api, ApiError, holdMachine } from "../api/client";
import { isHeld, type MachineRefusal } from "../api/machines";

export type HealthState = "unknown" | "ok" | "unreachable" | "auth";
/** machine: the hub's answer when the machine shown is offline, needs an update, … (null otherwise). */
export type HealthInfo = { state: HealthState; host: string | null; error: string | null; checkedAt: number; machine?: MachineRefusal | null };

const OK_MS = 10_000;
const FAIL_MS = 3_000;
/** The longest wait between checks while the hub says the machine shown is offline or needs an update. */
export const HELD_MAX_MS = 15_000;

/**
 * The wait before the next check: 10 s when fine, 3 s when failing; while the machine shown is
 * refused until it changes (offline, update needed) 3, 6, 12, then every 15 s (`held`: such
 * answers in a row).
 */
export function nextCheckMs(state: HealthState, held: number): number {
  if (state === "ok") return OK_MS;
  if (held > 0) return Math.min(HELD_MAX_MS, FAIL_MS * 2 ** (held - 1));
  return FAIL_MS;
}

/** Polls GET /api/health (the waits: nextCheckMs). */
export function useHealth(): HealthInfo & { recheck: () => void } {
  const [info, setInfo] = useState<HealthInfo>({ state: "unknown", host: null, error: null, checkedAt: 0 });
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const alive = useRef(true);
  const held = useRef(0);

  const check = useCallback(async () => {
    if (timer.current) clearTimeout(timer.current);
    let next: HealthInfo;
    try {
      const h = await api.health();
      next = { state: h.ok ? "ok" : "unreachable", host: h.host ?? null, error: null, checkedAt: Date.now() };
    } catch (e) {
      const ae = e instanceof ApiError ? e : null;
      const state: HealthState = ae?.kind === "auth" || ae?.status === 403 ? "auth" : "unreachable";
      next = { state, host: null, error: ae?.message ?? String(e), checkedAt: Date.now(), machine: ae?.machine ?? null };
    }
    if (!alive.current) return;
    // The views' other requests to the machine shown wait while it is refused (api/client.ts).
    const machine = next.state === "unreachable" && isHeld(next.machine) ? next.machine : null;
    holdMachine(machine);
    held.current = machine ? held.current + 1 : 0;
    setInfo((prev) => ({ ...next, host: next.host ?? prev.host }));
    timer.current = setTimeout(check, nextCheckMs(next.state, held.current));
  }, []);

  useEffect(() => {
    alive.current = true;
    void check();
    const onVis = () => {
      if (document.visibilityState === "visible") void check();
    };
    document.addEventListener("visibilitychange", onVis);
    return () => {
      alive.current = false;
      if (timer.current) clearTimeout(timer.current);
      holdMachine(null);
      document.removeEventListener("visibilitychange", onVis);
    };
  }, [check]);

  const recheck = useCallback(() => void check(), [check]);
  return { ...info, recheck };
}
