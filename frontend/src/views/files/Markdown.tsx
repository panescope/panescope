// Rendered markdown (D60): markdown-it loads on first use (lazy chunk); the
// output is sanitised in lib/markdown.ts. Relative links open in the Files view
// without a reload; images come from /api/files/raw.
import { useEffect, useRef, useState } from "react";
import { transport } from "../../api/transport";
import { loadMarkdown } from "../../lib/markdown";
import { navigate, stickyQuery, useSearch } from "../../router";
import "./markdown.css";

export function Markdown({ source, baseDir }: { source: string; baseDir: string }) {
  const sticky = stickyQuery(useSearch());
  const [html, setHtml] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const ref = useRef<HTMLDivElement>(null);

  useEffect(() => {
    let stop = false;
    loadMarkdown().then(
      (render) => {
        if (stop) return;
        setHtml(render(source, { baseDir, search: sticky }));
        setErr(null);
      },
      (e) => !stop && setErr(String((e as Error).message ?? e)),
    );
    return () => {
      stop = true;
    };
  }, [source, baseDir, sticky]);

  // Mock mode serves /api/files/raw from memory (no network for <img>).
  useEffect(() => {
    const map = transport().fileUrl;
    if (!map || !ref.current) return;
    for (const img of ref.current.querySelectorAll("img")) {
      const src = img.getAttribute("src");
      if (src) img.src = map(src);
    }
  }, [html]);

  if (err) return <p className="p-3 text-sm text-red-600 dark:text-red-400">Could not render markdown: {err}</p>;
  if (html === null) return <p className="p-3 text-sm text-slate-500">Rendering…</p>;
  return (
    <div
      ref={ref}
      className="md-body"
      onClick={(e) => {
        const a = (e.target as Element).closest?.("a[data-panescope-nav]");
        if (!a || e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
        e.preventDefault();
        navigate(a.getAttribute("href")!);
        window.scrollTo(0, 0);
      }}
      dangerouslySetInnerHTML={{ __html: html }}
    />
  );
}
