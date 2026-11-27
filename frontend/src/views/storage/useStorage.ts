// Data hooks for the Storage view: /mounts polling (D41), tree, folder trend,
// and the Netdata 30-day usage per mount (D45, through /api/system/data).
import { useCallback, useEffect, useRef, useState } from "react";
import { errorText } from "../../api/client";
import { storageApi, type Mount, type MountsResponse, type TreeResponse, type TrendPoint } from "../../api/storage";
import { systemApi, type Freshness } from "../../api/system";
import { toPlot } from "../system/chartModel";
import { useTabVisible } from "../system/data";
import { pollMs, type Compare } from "./storageModel";

/** GET /mounts every 2 s while a scan is queued/running, else 60 s; only while the tab is visible. */
export function useMounts(): { data: MountsResponse | null; error: string | null; refresh: () => void; fetchedAt: number } {
  const [data, setData] = useState<MountsResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [fetchedAt, setFetchedAt] = useState(0);
  const [kick, setKick] = useState(0);
  const visible = useTabVisible();
  const delay = pollMs(data?.mounts ?? null);

  useEffect(() => {
    if (!visible) return;
    let stop = false;
    let t: ReturnType<typeof setTimeout> | undefined;
    const load = async () => {
      try {
        const r = await storageApi.mounts();
        if (stop) return;
        setData(r);
        setFetchedAt(Date.now() / 1000);
        setError(null);
      } catch (e) {
        if (!stop) setError(errorText(e));
      }
    };
    // First run (or after becoming visible / a manual refresh): fetch now; then on the interval.
    void load();
    const loop = () => {
      t = setTimeout(async () => {
        await load();
        if (!stop) loop();
      }, delay);
    };
    loop();
    return () => {
      stop = true;
      clearTimeout(t);
    };
  }, [visible, delay, kick]);

  const refresh = useCallback(() => setKick((k) => k + 1), []);
  return { data, error, refresh, fetchedAt };
}

type Loadable<T> = { data: T | null; error: string | null; status: number | null; loading: boolean };

/** One GET keyed by `key` (null = idle); keeps the last data while the next loads. */
function useFetch<T>(key: string | null, fn: () => Promise<T>): Loadable<T> & { reload: () => void } {
  const [st, setSt] = useState<Loadable<T>>({ data: null, error: null, status: null, loading: false });
  const [n, setN] = useState(0);
  const fnRef = useRef(fn);
  fnRef.current = fn;
  useEffect(() => {
    if (key === null) {
      setSt({ data: null, error: null, status: null, loading: false });
      return;
    }
    let stop = false;
    setSt((s) => ({ ...s, loading: true }));
    fnRef.current().then(
      (data) => !stop && setSt({ data, error: null, status: null, loading: false }),
      (e) => !stop && setSt({ data: null, error: errorText(e), status: (e as { status?: number }).status ?? null, loading: false }),
    );
    return () => {
      stop = true;
    };
  }, [key, n]);
  const reload = useCallback(() => setN((x) => x + 1), []);
  return { ...st, reload };
}

/** The tree of the viewed folder, 2 levels (list + treemap). Refetches when a new scan lands. */
export function useTree(mount: string | null, path: string | null, compare: Compare, scanId: number | null) {
  const p = path ?? mount;
  const key = mount && scanId !== null ? `${mount}|${p}|${compare}|${scanId}` : null;
  return useFetch<TreeResponse>(key, () => storageApi.tree({ mount: mount!, path: p!, compare, depth: 2 }));
}

export function useTrend(mount: string | null, path: string | null, scanId: number | null) {
  const p = path ?? mount;
  const key = mount && scanId !== null ? `${mount}|${p}|${scanId}` : null;
  return useFetch<{ path: string; points: TrendPoint[] }>(key, () => storageApi.trend({ mount: mount!, path: p! }));
}

const SPARK_DAYS = 30;
const SPARK_POINTS = 90;
const SPARK_MS = 30 * 60_000;

/** A mount's 30-day usage line, and how old its last value is (Netdata's `updated`/`stale`). */
export type Spark = { values: (number | null)[] } & Freshness;

/** Netdata disk_space.<mount> "used" over 30 days, bytes, keyed by chart id. */
export function useUsageSparks(mounts: Mount[] | null): Record<string, Spark> {
  const ids = (mounts ?? []).map((m) => m.netdata_chart).filter((x): x is string => !!x);
  const key = ids.join(",");
  const [out, setOut] = useState<Record<string, Spark>>({});
  const visible = useTabVisible();
  useEffect(() => {
    if (!key || !visible) return;
    let stop = false;
    let t: ReturnType<typeof setTimeout>;
    const load = async () => {
      try {
        const r = await systemApi.data(key.split(","), { after: -SPARK_DAYS * 86400, before: 0, points: SPARK_POINTS });
        if (stop) return;
        const next: Record<string, Spark> = {};
        for (const [id, cd] of Object.entries(r.charts)) {
          const p = toPlot(cd, { keep: ["used"] });
          if (p.series[0]) next[id] = { values: p.series[0].values, updated: cd.updated, stale: cd.stale };
        }
        setOut(next);
      } catch {
        /* the sparkline just stays empty */
      }
      if (!stop) t = setTimeout(load, SPARK_MS);
    };
    void load();
    return () => {
      stop = true;
      clearTimeout(t);
    };
  }, [key, visible]);
  return out;
}
