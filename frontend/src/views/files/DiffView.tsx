// "Show diff" in the conflict dialog (D52): @codemirror/merge, lazy. Side by
// side (disk | mine) on wide screens, unified (mine with disk's lines shown as
// deletions) on phones. Read-only: the editor keeps the user's text.
import { useEffect, useRef } from "react";
import { MergeView, unifiedMergeView } from "@codemirror/merge";
import { EditorState } from "@codemirror/state";
import { EditorView, lineNumbers } from "@codemirror/view";
import { editorTheme } from "./cmTheme";

export default function DiffView({ disk, mine, wide, dark }: { disk: string; mine: string; wide: boolean; dark: boolean }) {
  const host = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const ro = [EditorState.readOnly.of(true), EditorView.editable.of(false), lineNumbers(), editorTheme(dark), EditorView.lineWrapping];
    if (wide) {
      const mv = new MergeView({ a: { doc: disk, extensions: ro }, b: { doc: mine, extensions: ro }, parent: host.current!, collapseUnchanged: { margin: 3, minSize: 6 } });
      return () => mv.destroy();
    }
    const v = new EditorView({
      state: EditorState.create({ doc: mine, extensions: [...ro, unifiedMergeView({ original: disk, mergeControls: false, collapseUnchanged: { margin: 3, minSize: 6 } })] }),
      parent: host.current!,
    });
    return () => v.destroy();
  }, [disk, mine, wide, dark]);
  return (
    <div>
      {wide && (
        <div className="grid grid-cols-2 border-b border-slate-200 text-[11px] font-semibold uppercase tracking-wide text-slate-500 dark:border-slate-700">
          <span className="px-2 py-1">On disk now</span>
          <span className="px-2 py-1">Your version</span>
        </div>
      )}
      {!wide && <div className="border-b border-slate-200 px-2 py-1 text-[11px] text-slate-500 dark:border-slate-700">Red lines are on disk only, green lines are yours only.</div>}
      <div ref={host} className="max-h-[55dvh] overflow-auto text-[12px]" />
    </div>
  );
}
