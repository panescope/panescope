// The text editor (D62), lazy: CodeMirror 6 core here, languages per file type
// (languages.ts). Read-only view and edit mode share it. Save = button or
// Ctrl/Cmd-S; the dirty flag compares with the last loaded/saved text. Line
// endings: a CRLF file keeps CRLF (D51) through the lineSeparator facet.
import { forwardRef, useEffect, useImperativeHandle, useRef } from "react";
import { defaultKeymap, history, historyKeymap, indentWithTab } from "@codemirror/commands";
import { bracketMatching, indentOnInput } from "@codemirror/language";
import { highlightSelectionMatches, search, searchKeymap } from "@codemirror/search";
import { Compartment, EditorState, type Extension, type Text } from "@codemirror/state";
import { drawSelection, EditorView, highlightActiveLine, highlightActiveLineGutter, highlightSpecialChars, keymap, lineNumbers } from "@codemirror/view";
import { editorTheme } from "./cmTheme";
import type { Lang, LineEnding } from "./filesModel";
import { loadLanguage } from "./languages";

export type EditorHandle = {
  getText: () => string;
  /** Replace the text; `baseline` makes it the new clean state (reload, after save). */
  setText: (text: string, baseline: boolean) => void;
  /** `text` was saved: it becomes the clean state (edits typed during the save stay dirty). */
  markSaved: (text: string) => void;
  focus: () => void;
};

type Props = {
  doc: string;
  lang: Lang | null;
  eol: LineEnding;
  readOnly: boolean;
  wrap: boolean;
  dark: boolean;
  onDirty?: (dirty: boolean) => void;
  onSave?: () => void;
  /** More extensions from the frame (a CSV's column colours), swapped in place. */
  extra?: Extension;
};

const Editor = forwardRef<EditorHandle, Props>(function Editor({ doc, lang, eol, readOnly, wrap, dark, onDirty, onSave, extra }, ref) {
  const host = useRef<HTMLDivElement>(null);
  const view = useRef<EditorView | null>(null);
  const baseline = useRef<Text | null>(null);
  const dirty = useRef(false);
  const cb = useRef({ onDirty, onSave });
  cb.current = { onDirty, onSave };
  const parts = useRef({ ro: new Compartment(), wrap: new Compartment(), theme: new Compartment(), lang: new Compartment(), extra: new Compartment() });

  const setDirty = (d: boolean) => {
    if (d === dirty.current) return;
    dirty.current = d;
    cb.current.onDirty?.(d);
  };

  // Create once per mount (the parent remounts per file).
  useEffect(() => {
    const p = parts.current;
    const exts: Extension[] = [
      lineNumbers(),
      highlightActiveLineGutter(),
      highlightSpecialChars(),
      history(),
      drawSelection(),
      indentOnInput(),
      bracketMatching(),
      highlightActiveLine(),
      highlightSelectionMatches(),
      search({ top: true }),
      keymap.of([
        { key: "Mod-s", preventDefault: true, run: () => (cb.current.onSave?.(), true) },
        ...defaultKeymap,
        ...historyKeymap,
        ...searchKeymap,
        indentWithTab,
      ]),
      p.ro.of([EditorState.readOnly.of(readOnly), EditorView.editable.of(!readOnly)]),
      p.wrap.of(wrap ? EditorView.lineWrapping : []),
      p.theme.of(editorTheme(dark)),
      p.lang.of([]),
      p.extra.of(extra ?? []),
      EditorView.contentAttributes.of({ autocapitalize: "off", autocorrect: "off", spellcheck: "false" }),
      EditorView.updateListener.of((u) => {
        if (u.docChanged && baseline.current) setDirty(!u.state.doc.eq(baseline.current));
      }),
    ];
    if (eol === "crlf") exts.push(EditorState.lineSeparator.of("\r\n"));
    const state = EditorState.create({ doc, extensions: exts });
    baseline.current = state.doc;
    const v = new EditorView({ state, parent: host.current! });
    view.current = v;
    return () => {
      v.destroy();
      view.current = null;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    view.current?.dispatch({ effects: parts.current.ro.reconfigure([EditorState.readOnly.of(readOnly), EditorView.editable.of(!readOnly)]) });
  }, [readOnly]);
  useEffect(() => {
    view.current?.dispatch({ effects: parts.current.wrap.reconfigure(wrap ? EditorView.lineWrapping : []) });
  }, [wrap]);
  useEffect(() => {
    view.current?.dispatch({ effects: parts.current.theme.reconfigure(editorTheme(dark)) });
  }, [dark]);
  useEffect(() => {
    view.current?.dispatch({ effects: parts.current.extra.reconfigure(extra ?? []) });
  }, [extra]);
  useEffect(() => {
    if (!lang) return;
    let stop = false;
    loadLanguage(lang).then(
      (ext) => !stop && view.current?.dispatch({ effects: parts.current.lang.reconfigure(ext) }),
      () => undefined, // plain text if a language chunk fails to load
    );
    return () => {
      stop = true;
    };
  }, [lang]);

  useImperativeHandle(
    ref,
    () => ({
      // sliceDoc joins lines with the state's line break: CRLF stays CRLF (D51).
      getText: () => view.current?.state.sliceDoc() ?? "",
      setText: (text, asBaseline) => {
        const v = view.current;
        if (!v) return;
        v.dispatch({ changes: { from: 0, to: v.state.doc.length, insert: text } });
        if (asBaseline) {
          baseline.current = v.state.doc;
          setDirty(false);
        }
      },
      markSaved: (text) => {
        const v = view.current;
        if (!v) return;
        baseline.current = v.state.toText(text);
        setDirty(!v.state.doc.eq(baseline.current));
      },
      focus: () => view.current?.focus(),
    }),
    [],
  );

  return <div ref={host} className="h-full min-h-0 overflow-hidden [&_.cm-editor]:h-full" />;
});

export default Editor;
