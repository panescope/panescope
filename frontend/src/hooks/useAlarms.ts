import { useCallback, useEffect, useRef, useState } from "react";
import { fetchAlarms } from "../api/alarms";
import type { Alarms } from "../api/system";

const POLL_MS = 30_000;
const tabVisible = () => document.visibilityState !== "hidden";

/** Polls GET /api/system/alarms every 30 s while the tab is visible (D33). */
export function useAlarms(enabled: boolean): { alarms: Alarms | null; error: string | null; refresh: () => void } {
  const [alarms, setAlarms] = useState<Alarms | null>(null);
  const [error, setError] = useState<string | null>(null);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const alive = useRef(true);

  const poll = useCallback(async () => {
    if (timer.current) clearTimeout(timer.current);
    timer.current = null;
    if (!tabVisible()) return; // resumes on visibilitychange
    try {
      const a = await fetchAlarms();
      if (!alive.current) return;
      setAlarms(a);
      setError(null);
    } catch (e) {
      if (!alive.current) return;
      setError(String((e as Error)?.message ?? e));
    }
    if (alive.current && tabVisible()) timer.current = setTimeout(poll, POLL_MS);
  }, []);

  useEffect(() => {
    alive.current = true;
    if (!enabled) return;
    void poll();
    const onVis = () => {
      if (document.visibilityState === "visible") void poll();
      else if (timer.current) {
        clearTimeout(timer.current);
        timer.current = null;
      }
    };
    document.addEventListener("visibilitychange", onVis);
    return () => {
      alive.current = false;
      if (timer.current) clearTimeout(timer.current);
      document.removeEventListener("visibilitychange", onVis);
    };
  }, [enabled, poll]);

  return { alarms, error, refresh: useCallback(() => void poll(), [poll]) };
}
