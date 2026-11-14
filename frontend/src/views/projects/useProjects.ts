// Data hooks for the Projects view (D63): the list every 30 s and a project's
// detail every 15 s, only while the browser tab is visible.
import { useCallback, useEffect, useRef, useState } from "react";
import { errorText } from "../../api/client";
import { projectsApi, type ProjectDetail, type ProjectsList } from "../../api/projects";
import { useTabVisible } from "../../hooks/useTabVisible";
import { rememberRoots } from "../../lib/roots";

export type Polled<T> = { data: T | null; error: string | null; status: number | null; loading: boolean; refresh: () => void; set: (d: T) => void };

/** Poll `fn` every `ms` while visible; `key` change → reset + fetch now. null key = idle. */
export function usePolled<T>(key: string | null, ms: number, fn: () => Promise<T>): Polled<T> {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [status, setStatus] = useState<number | null>(null);
  const [loading, setLoading] = useState(false);
  const [kick, setKick] = useState(0);
  const visible = useTabVisible();
  const fnRef = useRef(fn);
  fnRef.current = fn;
  const lastKey = useRef<string | null>(null);

  useEffect(() => {
    if (key === null || !visible) return;
    if (lastKey.current !== key) {
      lastKey.current = key;
      setData(null);
      setError(null);
      setStatus(null);
    }
    let stop = false;
    let t: ReturnType<typeof setTimeout> | undefined;
    const load = async () => {
      setLoading(true);
      try {
        const r = await fnRef.current();
        if (stop) return;
        setData(r);
        setError(null);
        setStatus(null);
      } catch (e) {
        if (stop) return;
        setError(errorText(e));
        setStatus((e as { status?: number }).status ?? null);
      } finally {
        if (!stop) setLoading(false);
      }
      if (!stop) t = setTimeout(load, ms);
    };
    void load();
    return () => {
      stop = true;
      clearTimeout(t);
    };
  }, [key, visible, ms, kick]);

  const refresh = useCallback(() => setKick((k) => k + 1), []);
  return { data, error, status, loading, refresh, set: setData };
}

export function useProjectsList(hidden: boolean): Polled<ProjectsList> {
  return usePolled(`list|${hidden}`, 30_000, async () => {
    const r = await projectsApi.list(hidden);
    rememberRoots(r.roots, r.root);
    return r;
  });
}

export function useProjectDetail(rel: string | null, root: string | null = null): Polled<ProjectDetail> {
  return usePolled(rel === null ? null : `detail|${root ?? ""}|${rel}`, 15_000, () => projectsApi.detail(rel!, root));
}
