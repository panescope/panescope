// System view (D34): one page, sticky section chips + global range picker in
// the shell's header toolbar, sections that fetch only near the viewport.
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { MissingDep } from "../../components/MissingDep";
import { useInstance } from "../../state/instance";
import { createPortal } from "react-dom";
import { errorText } from "../../api/client";
import { systemApi, type Catalog } from "../../api/system";
import { setQuery, useSearch, qget } from "../../router";
import { useShell } from "../../shell";
import { ContainersSection, UsersSection } from "./ContainersTable";
import { RangeContext, type RangeCtx } from "./data";
import { HistorySearch } from "./HistorySearch";
import { ProcDetail } from "./ProcDetail";
import { parseRange, rangeQuery, zoomTo, type Range } from "./range";
import { RangePicker } from "./RangePicker";
import { Section, SECTIONS, type SectionId } from "./Section";
import { CpuSection, DisksSection, GpuSection, MemorySection, NetworkSection, Overview } from "./sections";
import { SwapSection } from "./Swap";
import { TopProcesses } from "./TopProcesses";

const CATALOG_MS = 60_000;

function useCatalog(enabled: boolean): { cat: Catalog | null; error: string | null } {
  const [cat, setCat] = useState<Catalog | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    if (!enabled) return; // P24: Netdata known missing → no catalog to fetch
    let stop = false;
    let t: ReturnType<typeof setTimeout>;
    const load = async () => {
      try {
        const c = await systemApi.catalog();
        if (stop) return;
        setCat(c);
        setError(null);
      } catch (e) {
        if (!stop) setError(errorText(e));
      }
      if (!stop) t = setTimeout(load, CATALOG_MS);
    };
    void load();
    return () => {
      stop = true;
      clearTimeout(t);
    };
  }, [enabled]);
  return { cat, error };
}

/** Which section is under the sticky header (for the chip highlight). */
function useCurrentSection(ready: boolean): SectionId {
  const [cur, setCur] = useState<SectionId>("overview");
  useEffect(() => {
    if (!ready || typeof IntersectionObserver === "undefined") return;
    const seen = new Map<string, boolean>();
    const io = new IntersectionObserver(
      (es) => {
        for (const e of es) seen.set((e.target as HTMLElement).dataset.section!, e.isIntersecting);
        const first = SECTIONS.find((s) => seen.get(s.id));
        if (first) setCur(first.id);
      },
      { rootMargin: "-120px 0px -55% 0px" },
    );
    document.querySelectorAll<HTMLElement>("[data-section]").forEach((el) => io.observe(el));
    return () => io.disconnect();
  }, [ready]);
  return cur;
}

function scrollToSection(id: string, smooth = true): void {
  const el = document.getElementById(id);
  if (!el) return;
  el.scrollIntoView({ behavior: smooth ? "smooth" : "auto", block: "start" });
  try {
    window.history.replaceState(window.history.state, "", window.location.pathname + window.location.search + `#${id}`);
  } catch {
    /* ignore */
  }
}

export default function SystemView() {
  const { slots, health } = useShell();
  const search = useSearch();
  const range = useMemo(() => parseRange(search), [search]);
  const procId = qget(search, "proc");
  const inst = useInstance();
  const noNetdata = !!inst && !inst.features.netdata.ok;
  const noGpu = !!inst && !inst.features.gpu.ok;
  const { cat, error } = useCatalog(!noNetdata);
  const cur = useCurrentSection(!!cat);
  const chipsRef = useRef<HTMLDivElement>(null);

  const setRange = useCallback((r: Range) => setQuery(rangeQuery(r), { replace: false }), []);
  const ctx: RangeCtx = useMemo(
    () => ({ range, zoom: (t0: number, t1: number) => setRange(zoomTo(range, t0, t1, Date.now() / 1000)) }),
    [range, setRange],
  );

  useEffect(() => {
    document.title = "System · Panescope";
    return () => {
      document.title = "Panescope";
    };
  }, []);

  // #cpu, #gpus … on load: jump once the catalog has rendered the sections.
  const jumped = useRef(false);
  useEffect(() => {
    if (!cat || jumped.current) return;
    jumped.current = true;
    const id = window.location.hash.slice(1);
    if (SECTIONS.some((s) => s.id === id)) requestAnimationFrame(() => scrollToSection(id, false));
  }, [cat]);

  // Keep the current chip visible in the horizontally scrolling chip row.
  useEffect(() => {
    const el = chipsRef.current?.querySelector<HTMLElement>(`[data-chip="${cur}"]`);
    const row = chipsRef.current;
    if (!el || !row) return;
    const l = el.offsetLeft - row.offsetLeft;
    if (l < row.scrollLeft || l + el.offsetWidth > row.scrollLeft + row.clientWidth) row.scrollTo({ left: l - 24, behavior: "smooth" });
  }, [cur]);

  const toolbar = (
    <div className="mx-auto flex max-w-[1920px] items-center gap-2 px-3 pb-2 sm:px-4">
      <RangePicker range={range} onChange={setRange} />
      <div ref={chipsRef} className="no-scrollbar flex min-w-0 flex-1 items-center gap-1 overflow-x-auto">
        {(cat ? SECTIONS : SECTIONS.filter((s) => s.id === "swap" || s.id === "processes")).map((s) => (
          <a
            key={s.id}
            href={`#${s.id}`}
            data-chip={s.id}
            onClick={(e) => {
              e.preventDefault();
              scrollToSection(s.id);
            }}
            className={
              "shrink-0 rounded-full px-2.5 py-1 text-xs " +
              (cur === s.id
                ? "bg-slate-900 font-medium text-white dark:bg-slate-100 dark:text-slate-900"
                : "text-slate-600 hover:bg-slate-100 dark:text-slate-400 dark:hover:bg-slate-800")
            }
          >
            {s.label}
          </a>
        ))}
      </div>
    </div>
  );

  const unreachable = health.state === "unreachable";
  const processes = (users: string[], gpuCount: number) => (
    <Section id="processes" title="Processes" maxCols={2}>
      {({ active, cols }) => (
        <div className="grid items-start gap-3" style={{ gridTemplateColumns: `repeat(${cols}, minmax(0, 1fr))` }}>
          <TopProcesses active={active} users={users} />
          <HistorySearch active={active} gpuCount={gpuCount} />
        </div>
      )}
    </Section>
  );
  return (
    <RangeContext.Provider value={ctx}>
      {slots.toolbar && createPortal(toolbar, slots.toolbar)}
      <main className={"mx-auto max-w-[1920px] space-y-6 px-3 py-3 sm:px-4 " + (unreachable ? "opacity-40 grayscale" : "")}>
        {!cat && (noNetdata || error) ? (
          <>
            {/* P24: no Netdata → no charts, but processes and history come from psutil. */}
            {noNetdata ? <MissingDep feature="netdata" quiet /> : <div className="py-6 text-center text-sm text-slate-500">Could not load the system catalog: {error}</div>}
            <SwapSection />
            {processes([], inst?.features.gpu.count ?? 0)}
          </>
        ) : !cat ? (
          <div className="py-20 text-center text-sm text-slate-500">Loading…</div>
        ) : (
          <>
            <Overview cat={cat} />
            <CpuSection cat={cat} />
            <MemorySection cat={cat} />
            <SwapSection chart={cat.system.swap} />
            {noGpu && !cat.gpus.length ? <MissingDep feature="gpu" compact /> : <GpuSection cat={cat} />}
            <DisksSection cat={cat} />
            <NetworkSection cat={cat} />
            <ContainersSection cat={cat} />
            <UsersSection cat={cat} />
            {processes(cat.users.map((u) => u.name), cat.gpus.length)}
            <div className="h-[30vh]" aria-hidden />
          </>
        )}
      </main>
      {procId && /^\d+$/.test(procId) && <ProcDetail id={Number(procId)} />}
    </RangeContext.Provider>
  );
}
