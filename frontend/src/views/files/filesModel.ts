// Pure helpers for the file browser (D48, D54, D61, D62): relative path joins,
// client-side mirrors of the server's path and name rules (the server re-checks
// everything), the session name proposal, file kinds and URLs.
import type { Entry } from "../../api/files";
import { rootParam, urlRoot } from "../../lib/roots";
import { stickyQuery, withQuery } from "../../router";

const enc = new TextEncoder();
const bytes = (s: string) => enc.encode(s).length;
// eslint-disable-next-line no-control-regex
const CONTROL = /[\u0000-\u001f\u007f]/;

/** D48: why a relative path would be refused with 422, or null when it is fine. "" = the root. */
export function relError(rel: string): string | null {
  if (rel === "") return null;
  if (CONTROL.test(rel)) return "control characters are not allowed";
  if (rel.startsWith("/")) return "must be relative";
  if (bytes(rel) > 4096) return "path longer than 4096 bytes";
  for (const c of rel.split("/")) {
    if (c === "") return "empty path component";
    if (c === "." || c === "..") return "'.' and '..' are not allowed";
    if (bytes(c) > 255) return "a name is longer than 255 bytes";
  }
  return null;
}

/** D54: why a new file/folder name would be refused, or null. */
export function nameError(name: string): string | null {
  if (name === "") return "Name is required";
  if (name.includes("/")) return "No '/' in a name";
  if (name === "." || name === "..") return "'.' and '..' are not allowed";
  if (CONTROL.test(name)) return "No control characters";
  if (bytes(name) > 255) return "Longer than 255 bytes";
  if (/\.panescope-[^/]*\.tmp$/.test(name)) return "Names ending in .panescope-*.tmp are reserved";
  return null;
}

export function joinRel(dir: string, name: string): string {
  return dir === "" ? name : `${dir}/${name}`;
}

export function parentOf(rel: string): string {
  const i = rel.lastIndexOf("/");
  return i < 0 ? "" : rel.slice(0, i);
}

export function baseName(rel: string): string {
  return rel.slice(rel.lastIndexOf("/") + 1);
}

/** Absolute lexical path of a relative one (D61 cwd): `<root>/<rel>`. */
export function absPath(root: string, rel: string): string {
  const r = root.replace(/\/+$/, "") || "/";
  if (rel === "") return r;
  return r === "/" ? `/${rel}` : `${r}/${rel}`;
}

/**
 * Resolve a link written in a file at `baseDir` (relative to the root) the way a
 * browser would, lexically: "./x", "../x", "a/b/../c". Null when it climbs above
 * the root or the result breaks D48 (the server re-checks it anyway).
 */
export function resolveRelative(baseDir: string, href: string): string | null {
  if (href === "" || href.startsWith("/")) return null;
  const out = baseDir === "" ? [] : baseDir.split("/");
  const parts = href.split("/");
  for (const p of parts) {
    if (p === "" || p === ".") continue; // "a//b", "./x", "dir/"
    if (p === "..") {
      if (!out.length) return null;
      out.pop();
    } else out.push(p);
  }
  const rel = out.join("/");
  return relError(rel) === null ? rel : null;
}

/** Breadcrumbs from the root: [{name: rootLabel, path: ""}, …]. */
export function crumbsOf(rel: string, rootLabel: string): { name: string; path: string }[] {
  const out = [{ name: rootLabel, path: "" }];
  if (rel === "") return out;
  let acc = "";
  for (const c of rel.split("/")) {
    acc = joinRel(acc, c);
    out.push({ name: c, path: acc });
  }
  return out;
}

const SESSION_MAX = 48;

/**
 * D61: a tmux session name from a folder name ([^A-Za-z0-9._-] → "-", ≤ 48 chars),
 * numbered on collision (name, name-2, name-3, …). Never "panescope-*" (reserved, D24).
 */
export function proposeSessionName(folder: string, existing: Iterable<string>): string {
  let base = folder.replace(/[^A-Za-z0-9._-]/g, "-").slice(0, SESSION_MAX);
  if (!base) base = "session";
  if (base.startsWith("panescope-")) base = ("p-" + base).slice(0, SESSION_MAX);
  const taken = new Set(existing);
  if (!taken.has(base)) return base;
  for (let n = 2; ; n++) {
    const suf = `-${n}`;
    const cand = base.slice(0, SESSION_MAX - suf.length) + suf;
    if (!taken.has(cand)) return cand;
  }
}

/** A row that opens like a folder: a directory or a symlink to one. */
export function isDirLike(e: Pick<Entry, "type" | "target_type">): boolean {
  return e.type === "dir" || (e.type === "symlink" && e.target_type === "dir");
}

/** Dirs first, then name (case-insensitive) — the server's order, kept after local changes. */
export function sortEntries<T extends Pick<Entry, "name" | "type" | "target_type">>(entries: T[]): T[] {
  return [...entries].sort((a, b) => {
    const d = Number(isDirLike(b)) - Number(isDirLike(a));
    if (d) return d;
    const x = a.name.toLowerCase();
    const y = b.name.toLowerCase();
    return x < y ? -1 : x > y ? 1 : a.name < b.name ? -1 : a.name > b.name ? 1 : 0;
  });
}

export function visibleEntries<T extends Pick<Entry, "hidden">>(entries: T[], showHidden: boolean): T[] {
  return showHidden ? entries : entries.filter((e) => !e.hidden);
}

const ext = (name: string) => {
  const i = name.lastIndexOf(".");
  return i <= 0 ? "" : name.slice(i + 1).toLowerCase();
};

const IMAGE_EXT = new Set(["png", "jpg", "jpeg", "gif", "webp", "avif", "bmp", "ico", "svg"]);
const MARKDOWN_EXT = new Set(["md", "markdown", "mdown", "mkd"]);

export type FileKind = "image" | "markdown" | "text";

/** How the viewer opens a file: images through /raw (D56), the rest as text (the server decides binary). */
export function fileKind(name: string): FileKind {
  const e = ext(name);
  if (IMAGE_EXT.has(e)) return "image";
  if (MARKDOWN_EXT.has(e)) return "markdown";
  return "text";
}

export type Lang = "python" | "javascript" | "typescript" | "jsx" | "tsx" | "json" | "markdown" | "css" | "html" | "yaml" | "shell" | "toml";

const LANG_EXT: Record<string, Lang> = {
  py: "python", pyi: "python", pyw: "python",
  js: "javascript", mjs: "javascript", cjs: "javascript", jsx: "jsx",
  ts: "typescript", mts: "typescript", cts: "typescript", tsx: "tsx",
  json: "json", jsonc: "json", json5: "json", ipynb: "json", geojson: "json",
  md: "markdown", markdown: "markdown", mdown: "markdown", mkd: "markdown",
  css: "css",
  html: "html", htm: "html", xhtml: "html", vue: "html", svelte: "html",
  yml: "yaml", yaml: "yaml",
  sh: "shell", bash: "shell", zsh: "shell", ksh: "shell", env: "shell",
  toml: "toml",
};
const LANG_NAME: Record<string, Lang> = {
  ".bashrc": "shell", ".bash_profile": "shell", ".profile": "shell", ".zshrc": "shell", ".bash_aliases": "shell", ".envrc": "shell",
  ".env": "shell", "Pipfile": "toml", "poetry.lock": "toml", "Cargo.lock": "toml",
};

/** The CodeMirror language for a file (D62 list), or null for plain text. */
export function languageOf(name: string): Lang | null {
  return LANG_NAME[name] ?? LANG_EXT[ext(name)] ?? null;
}

export type LineEnding = "lf" | "crlf" | "mixed";

/** Which line separator a text uses (D51: CRLF must survive an edit). */
export function lineEnding(text: string): LineEnding {
  const crlf = (text.match(/\r\n/g) ?? []).length;
  const cr = (text.match(/\r/g) ?? []).length;
  const lf = (text.match(/\n/g) ?? []).length;
  if (crlf === 0 && cr === 0) return "lf";
  if (crlf === cr && crlf === lf) return "crlf";
  return "mixed";
}

/** The browser URL of a folder / file in the Files view (mock mode survives). */
export function filesHref(search: string, path: string, file?: string | null, edit?: boolean, root?: string | null): string {
  const r = root === undefined ? urlRoot(search) : rootParam(root);
  return "/files" + withQuery(stickyQuery(search), { root: r, path: path || null, file: file ?? null, edit: edit ? 1 : null });
}

/** The URL of a file in its folder (used by markdown links and "Edit source"). */
export function fileHref(search: string, rel: string, edit = false): string {
  return filesHref(search, parentOf(rel), rel, edit);
}
