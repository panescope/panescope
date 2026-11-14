import { ChevronRight } from "lucide-react";
import { useEffect, useRef } from "react";

/** Mount root … current folder; scrolls horizontally on phones, the last crumb stays in view. */
export function Breadcrumbs({ crumbs, onGo }: { crumbs: { name: string; path: string }[]; onGo: (path: string) => void }) {
  const row = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const el = row.current;
    if (el) el.scrollLeft = el.scrollWidth;
  }, [crumbs]);
  return (
    <nav ref={row} aria-label="Folder path" className="no-scrollbar flex min-w-0 items-center overflow-x-auto font-mono text-xs">
      {crumbs.map((c, i) => {
        const lastOne = i === crumbs.length - 1;
        return (
          <span key={c.path} className="inline-flex shrink-0 items-center">
            {i > 0 && <ChevronRight size={12} className="mx-0.5 shrink-0 text-slate-400" />}
            {lastOne ? (
              <span className="rounded px-1 py-0.5 font-semibold" aria-current="page">
                {c.name}
              </span>
            ) : (
              <button className="rounded px-1 py-0.5 text-sky-700 hover:bg-sky-50 dark:text-sky-400 dark:hover:bg-sky-950" onClick={() => onGo(c.path)}>
                {c.name}
              </button>
            )}
          </span>
        );
      })}
    </nav>
  );
}
