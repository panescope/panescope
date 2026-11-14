// Range context + data hooks for the System view.
import { createContext, useCallback, useContext, useEffect, useLayoutEffect, useRef, useState } from "react";
import { fetchCharts, type ChartData } from "../../api/system";
import { errorText } from "../../api/client";
import { absWindow, apiWindow, isLive, refreshMs, type Range, type Window } from "./range";

export type RangeCtx = {
  range: Range;
  /** Absolute zoom from a chart drag (unix seconds). */
  zoom: (t0: number, t1: number) => void;
};
export const RangeContext = createContext<RangeCtx | null>(null);
export function useRange(): RangeCtx {
  const c = useContext(RangeContext);
  if (!c) throw new Error("RangeContext missing");
  return c;
}

export const tabVisible = () => typeof document === "undefined" || document.visibilityState !== "hidden";

/** True while the element is within `margin` of the viewport (D34/D25: only those fetch). */
export function useNearViewport<T extends HTMLElement>(margin = "400px 0px"): [React.RefObject<T>, boolean] {
  const ref = useRef<T>(null);
  const [near, setNear] = useState(false);
  useEffect(() => {
    const el = ref.current;
    if (!el || typeof IntersectionObserver === "undefined") {
      setNear(true);
      return;
    }
    const io = new IntersectionObserver((es) => setNear(es.some((e) => e.isIntersecting)), { rootMargin: margin });
    io.observe(el);
    return () => io.disconnect();
  }, [margin]);
  return [ref, near];
}

/** Width of an element (ResizeObserver). */
export function useWidth<T extends HTMLElement>(): [React.RefObject<T>, number] {
  const ref = useRef<T>(null);
  const [w, setW] = useState(0);
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    const fn = () => setW(el.clientWidth);
    fn();
    const ro = new ResizeObserver(fn);
    ro.observe(el);
    return () => ro.disconnect();
  }, []);
  return [ref, w];
}

/** Re-render on visibilitychange; returns whether the tab is visible. */
export function useTabVisible(): boolean {
  const [v, setV] = useState(tabVisible);
  useEffect(() => {
    const fn = () => setV(tabVisible());
    document.addEventListener("visibilitychange", fn);
    return () => document.removeEventListener("visibilitychange", fn);
  }, []);
  return v;
}

export type ChartsState = {
  charts: Record<string, ChartData>;
  errors: Record<string, string>;
  loading: boolean;
  error: string | null;
  /** x axis window of the last fetch (unix seconds). */
  win: Window;
};

/**
 * Fetch a batch of charts (one /api/system/data call per ≤ 40 ids) for the
 * global range while `active`; refetch every 5 s in live mode while the tab is
 * visible. Data is kept when the section scrolls away.
 */
export function useCharts(ids: string[], active: boolean, points: number): ChartsState {
  const { range } = useRange();
  const visible = useTabVisible();
  const [st, setSt] = useState<ChartsState>(() => ({
    charts: {},
    errors: {},
    loading: false,
    error: null,
    win: absWindow(range, Date.now() / 1000),
  }));
  const key = ids.join(",");
  const live = isLive(range);
  const seq = useRef(0);
  const rangeKey = `${range.preset}|${range.abs?.after ?? ""}|${range.abs?.before ?? ""}`;
  const lastKey = useRef("");

  const load = useCallback(async () => {
    if (!key) return;
    const my = ++seq.current;
    setSt((s) => ({ ...s, loading: true }));
    const now = Date.now() / 1000;
    try {
      const r = await fetchCharts(key.split(","), { ...apiWindow(range), points });
      if (my !== seq.current) return;
      setSt({ charts: r.charts, errors: r.errors, loading: false, error: null, win: absWindow(range, now) });
    } catch (e) {
      if (my !== seq.current) return;
      setSt((s) => ({ ...s, loading: false, error: errorText(e) }));
    }
  }, [key, rangeKey, points]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (!active || !visible) return;
    const k = `${key}|${rangeKey}|${points}`;
    // A new query (or first activation) fetches now; re-activation of the same live query too.
    if (k !== lastKey.current || live) {
      lastKey.current = k;
      void load();
    }
    if (!live) return;
    const t = setInterval(() => void load(), refreshMs(range, points));
    return () => clearInterval(t);
  }, [active, visible, live, load, key, rangeKey, points]);

  return st;
}
