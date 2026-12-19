import { useCallback, useEffect, useRef, useState } from "react";
import { api, ApiError } from "../api/client";
import type { MachineRefusal } from "../api/machines";

export type HealthState = "unknown" | "ok" | "unreachable" | "auth";
/** machine: the hub's answer when the machine shown is offline, needs an update, … (null otherwise). */
export type HealthInfo = { state: HealthState; host: string | null; error: string | null; checkedAt: number; machine?: MachineRefusal | null };

const OK_MS = 10_000;
const FAIL_MS = 3_000;

/** Polls GET /api/health: every 10 s when fine, every 3 s when failing. */
export function useHealth(): HealthInfo & { recheck: () => void } {
  const [info, setInfo] = useState<HealthInfo>({ state: "unknown", host: null, error: null, checkedAt: 0 });
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const alive = useRef(true);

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
    setInfo((prev) => ({ ...next, host: next.host ?? prev.host }));
    timer.current = setTimeout(check, next.state === "ok" ? OK_MS : FAIL_MS);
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
      document.removeEventListener("visibilitychange", onVis);
    };
  }, [check]);

  const recheck = useCallback(() => void check(), [check]);
  return { ...info, recheck };
}
