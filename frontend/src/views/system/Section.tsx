import { useNearViewport, useWidth } from "./data";
import { pointsFor } from "./range";

export const SECTIONS = [
  { id: "overview", label: "Overview" },
  { id: "cpu", label: "CPU & load" },
  { id: "memory", label: "Memory" },
  { id: "swap", label: "Swap" },
  { id: "gpus", label: "GPUs" },
  { id: "disks", label: "Disks" },
  { id: "network", label: "Network" },
  { id: "containers", label: "Containers" },
  { id: "users", label: "Users" },
  { id: "processes", label: "Processes" },
] as const;
export type SectionId = (typeof SECTIONS)[number]["id"];

export const GAP = 12;

/** Columns for a section width: phone 1, tablet 2, laptop up to `max`. */
export function colsFor(width: number, max: number): number {
  if (width >= 1180) return Math.min(3, max);
  if (width >= 640) return Math.min(2, max);
  return 1;
}

export type SectionInfo = { active: boolean; cols: number; points: number; width: number };

/**
 * A titled block of the System view. `children` gets whether it is near the
 * viewport (only then it fetches), its column count, and the `points` for a
 * chart of one column (D34: min(chart width, 600)).
 */
export function Section({
  id,
  title,
  maxCols = 3,
  extra,
  children,
}: {
  id: SectionId;
  title: string;
  maxCols?: number;
  extra?: React.ReactNode;
  children: (s: SectionInfo) => React.ReactNode;
}) {
  const [nearRef, active] = useNearViewport<HTMLElement>("500px 0px");
  const [wRef, width] = useWidth<HTMLDivElement>();
  const cols = colsFor(width, maxCols);
  const colW = cols > 0 ? (width - GAP * (cols - 1)) / cols : width;
  return (
    <section ref={nearRef} id={id} data-section={id} className="scroll-mt-28">
      <div className="mb-2 flex items-center gap-2">
        <h2 className="text-sm font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">{title}</h2>
        <div className="ml-auto flex min-w-0 items-center gap-2">{extra}</div>
      </div>
      <div ref={wRef}>{width > 0 && children({ active, cols, points: pointsFor(colW - 20), width })}</div>
    </section>
  );
}

/** Responsive grid with `cols` equal columns. */
export function Grid({ cols, children, className = "" }: { cols: number; children: React.ReactNode; className?: string }) {
  return (
    <div className={"grid " + className} style={{ gap: GAP, gridTemplateColumns: `repeat(${cols}, minmax(0, 1fr))` }}>
      {children}
    </div>
  );
}
