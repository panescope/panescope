// Editor look (D62): the app's terminal font stack (Consolas on Windows), dark
// and light from the Tailwind slate palette, syntax colours readable on both.
import { HighlightStyle, syntaxHighlighting } from "@codemirror/language";
import type { Extension } from "@codemirror/state";
import { EditorView } from "@codemirror/view";
import { tags as t } from "@lezer/highlight";
import { TERM_FONT } from "../../components/termTheme";

function base(dark: boolean): Extension {
  const c = dark
    ? { bg: "#020617", fg: "#e2e8f0", gutter: "#0f172a", gutterFg: "#64748b", line: "#0f172a", sel: "#1e3a5f", cursor: "#e2e8f0", border: "#1e293b", match: "#334155" }
    : { bg: "#ffffff", fg: "#0f172a", gutter: "#f8fafc", gutterFg: "#94a3b8", line: "#f1f5f9", sel: "#bae6fd", cursor: "#0f172a", border: "#e2e8f0", match: "#e2e8f0" };
  return EditorView.theme(
    {
      "&": { color: c.fg, backgroundColor: c.bg, height: "100%", fontSize: "13px" },
      ".cm-scroller": { fontFamily: TERM_FONT, lineHeight: "1.5" },
      ".cm-content": { caretColor: c.cursor, padding: "6px 0" },
      ".cm-cursor, .cm-dropCursor": { borderLeftColor: c.cursor },
      "&.cm-focused .cm-selectionBackground, .cm-selectionBackground, .cm-content ::selection": { backgroundColor: c.sel },
      ".cm-activeLine": { backgroundColor: c.line },
      ".cm-gutters": { backgroundColor: c.gutter, color: c.gutterFg, borderRight: `1px solid ${c.border}` },
      ".cm-activeLineGutter": { backgroundColor: c.line },
      ".cm-selectionMatch": { backgroundColor: c.match },
      "&.cm-focused": { outline: "none" },
      ".cm-panels": { backgroundColor: c.gutter, color: c.fg },
      ".cm-panels.cm-panels-top": { borderBottom: `1px solid ${c.border}` },
      ".cm-panels.cm-panels-bottom": { borderTop: `1px solid ${c.border}` },
      ".cm-textfield": { fontSize: "14px" },
      ".cm-button": { backgroundImage: "none" },
      ".cm-searchMatch": { backgroundColor: dark ? "#854d0e88" : "#fde68a" },
      ".cm-searchMatch.cm-searchMatch-selected": { backgroundColor: dark ? "#a16207" : "#fbbf24" },
      ".cm-matchingBracket": { backgroundColor: c.match, outline: `1px solid ${c.gutterFg}` },
    },
    { dark },
  );
}

const lightHL = HighlightStyle.define([
  { tag: [t.keyword, t.modifier, t.operatorKeyword, t.controlKeyword], color: "#7c3aed" },
  { tag: [t.string, t.special(t.string), t.regexp], color: "#047857" },
  { tag: [t.number, t.bool, t.null, t.atom], color: "#b45309" },
  { tag: [t.comment, t.lineComment, t.blockComment], color: "#64748b", fontStyle: "italic" },
  { tag: [t.function(t.variableName), t.function(t.propertyName)], color: "#0369a1" },
  { tag: [t.definition(t.variableName), t.className, t.typeName], color: "#be123c" },
  { tag: [t.propertyName, t.attributeName], color: "#0e7490" },
  { tag: [t.tagName, t.heading], color: "#1d4ed8", fontWeight: "600" },
  { tag: t.link, color: "#0369a1", textDecoration: "underline" },
  { tag: t.emphasis, fontStyle: "italic" },
  { tag: t.strong, fontWeight: "700" },
  { tag: t.meta, color: "#64748b" },
  { tag: t.invalid, color: "#dc2626" },
]);

const darkHL = HighlightStyle.define([
  { tag: [t.keyword, t.modifier, t.operatorKeyword, t.controlKeyword], color: "#c4b5fd" },
  { tag: [t.string, t.special(t.string), t.regexp], color: "#6ee7b7" },
  { tag: [t.number, t.bool, t.null, t.atom], color: "#fcd34d" },
  { tag: [t.comment, t.lineComment, t.blockComment], color: "#64748b", fontStyle: "italic" },
  { tag: [t.function(t.variableName), t.function(t.propertyName)], color: "#7dd3fc" },
  { tag: [t.definition(t.variableName), t.className, t.typeName], color: "#fda4af" },
  { tag: [t.propertyName, t.attributeName], color: "#67e8f9" },
  { tag: [t.tagName, t.heading], color: "#93c5fd", fontWeight: "600" },
  { tag: t.link, color: "#7dd3fc", textDecoration: "underline" },
  { tag: t.emphasis, fontStyle: "italic" },
  { tag: t.strong, fontWeight: "700" },
  { tag: t.meta, color: "#94a3b8" },
  { tag: t.invalid, color: "#f87171" },
]);

export function editorTheme(dark: boolean): Extension {
  return [base(dark), syntaxHighlighting(dark ? darkHL : lightHL)];
}
