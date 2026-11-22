// The text view of a CSV or TSV file: each field in its column's colour, the same colours as the
// table. The spans are found over the whole text (the editor holds 2 MiB at most) and drawn for
// the visible lines only. Its own chunk beside the editor: the table chunk stays free of
// CodeMirror. The model is handed in from the table chunk (no import of it here), so it is
// loaded once and stays inside that chunk.
import { RangeSetBuilder, type Extension } from "@codemirror/state";
import { Decoration, EditorView, ViewPlugin, type DecorationSet, type ViewUpdate } from "@codemirror/view";
import type * as Model from "./tableModel";

export type RainbowModel = Pick<typeof Model, "COLUMN_COLOURS" | "detectDelimiter" | "fieldSpans">;

/** `delim` null: found from the text, `fallback` when nothing splits it. */
export function rainbowText({ COLUMN_COLOURS, detectDelimiter, fieldSpans }: RainbowModel, delim: Model.Delim | null, fallback: Model.Delim, dark: boolean): Extension {
  const marks = COLUMN_COLOURS.map((_, i) => Decoration.mark({ class: `cm-tcol${i}` }));
  const theme = EditorView.theme(Object.fromEntries(COLUMN_COLOURS.map((c, i) => [`.cm-tcol${i}`, { color: dark ? c.dark : c.light }])));
  const spansOf = (text: string) => fieldSpans(text, delim ?? detectDelimiter(text, fallback));
  const plugin = ViewPlugin.fromClass(
    class {
      spans: Int32Array;
      decorations: DecorationSet;
      constructor(v: EditorView) {
        this.spans = spansOf(v.state.doc.toString());
        this.decorations = this.build(v);
      }
      update(u: ViewUpdate) {
        if (u.docChanged) this.spans = spansOf(u.state.doc.toString());
        if (u.docChanged || u.viewportChanged) this.decorations = this.build(u.view);
      }
      build(v: EditorView): DecorationSet {
        const b = new RangeSetBuilder<Decoration>();
        const s = this.spans;
        const n = s.length / 3;
        for (const { from, to } of v.visibleRanges) {
          let lo = 0;
          let hi = n;
          while (lo < hi) {
            const m = (lo + hi) >> 1;
            if (s[m * 3 + 1]! <= from) lo = m + 1;
            else hi = m;
          }
          for (let k = lo; k < n && s[k * 3]! < to; k++) {
            const a = Math.max(s[k * 3]!, from);
            const e = Math.min(s[k * 3 + 1]!, to);
            if (e > a) b.add(a, e, marks[s[k * 3 + 2]! % marks.length]!);
          }
        }
        return b.finish();
      }
    },
    { decorations: (p) => p.decorations },
  );
  return [theme, plugin];
}
