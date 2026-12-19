// Pure helpers for the file browser (D48, D54, D61, D62): relative path joins,
// client-side mirrors of the server's path and name rules (the server re-checks
// everything), the session name proposal, file kinds and URLs.
import type { Entry } from "../../api/files";
import { formatBytes } from "../../lib/format";
import { rootParam, urlRoot } from "../../lib/roots";
import { stickyQuery, withQuery } from "../../router";
import { page } from "../../api/address";
import type { Fail } from "./raster/rasterModel";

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

export type FileKind =
  | "image" // drawn by the browser through /raw (D56)
  | "video" // <video> on /raw, ranges
  | "audio" // <audio> on /raw, ranges
  | "markdown"
  | "html" // drawn with scripts off (html/); Run opens it in a tab of its own; Source is the editor
  | "table" // CSV / TSV: the table (read as text when it fits the editor), or the text view
  | "text" // anything else: the server decides text or binary
  | "pdf"
  | "docx"
  | "sheet" // .xlsx
  | "doc" // old Word, needs a converter
  | "xls" // old Excel, needs a converter
  | "tiff"
  | "heic"
  | "transcode"; // a video no browser plays (mkv, avi)

const KIND_EXT: Record<string, FileKind> = {};
for (const [k, list] of [
  ["image", ["png", "jpg", "jpeg", "gif", "webp", "avif", "bmp", "ico", "svg"]],
  ["video", ["mp4", "m4v", "webm", "mov"]],
  ["audio", ["mp3", "m4a", "aac", "wav", "flac", "ogg", "opus"]],
  ["markdown", ["md", "markdown", "mdown", "mkd"]],
  ["html", ["html", "htm"]],
  ["table", ["csv", "tsv"]],
  ["pdf", ["pdf"]],
  ["docx", ["docx"]],
  ["sheet", ["xlsx"]],
  ["doc", ["doc"]],
  ["xls", ["xls"]],
  ["tiff", ["tif", "tiff"]],
  ["heic", ["heic", "heif"]],
  ["transcode", ["mkv", "avi"]],
] as [FileKind, string[]][])
  for (const e of list) KIND_EXT[e] = k;

/** How the viewer opens a file, from its extension (case-insensitive); unknown → text. */
export function fileKind(name: string): FileKind {
  return KIND_EXT[ext(name)] ?? "text";
}

/** Kinds read through /api/files/text and shown in the editor or as markdown. */
export function isTextKind(k: FileKind): boolean {
  return k === "text" || k === "markdown" || k === "table" || k === "html";
}

/** The largest image /raw serves (D56). */
export const RAW_IMAGE_MAX = 20 * 1024 * 1024;
/** The editor's default limit (D51; a server may set another, then its 413 still says "too large"). */
export const TEXT_MAX = 2 * 1024 * 1024;
/** The largest CSV or TSV the table reads whole. */
export const TABLE_MAX = 64 * 1024 * 1024;
/** The largest Excel workbook the sheet viewer reads, and the most its zip may unpack to. */
export const SHEET_MAX = 20 * 1024 * 1024;
export const UNPACK_MAX = 200 * 1024 * 1024;

export type CannotShow =
  | { why: "kind"; name: string } // no viewer for this kind (yet)
  | { why: "too-large"; limit: number; size: number | null }
  | { why: "unpacks-too-large"; limit: number } // a zip (xlsx, docx) whose directory adds up past the limit
  | { why: "broken-file" } // a viewer could not read the file
  | { why: "stopped"; slow: boolean } // the page ended a viewer's worker: too slow, or its answer too large
  | { why: "page-too-large"; what?: string } // a document whose converted page would pass the viewer's limits (what: which one, in words)
  | { why: "binary" }
  | { why: "broken-image" }
  | { why: "media"; video: boolean } // the browser reported an error on a video or a sound
  | { why: "picture"; fail: Fail; format: "TIFF" | "HEIC" } // the TIFF or HEIC decoder stopped
  | { why: "convert"; what: "slow" | "broken" | "busy" | "output-too-large"; limit?: number }; // an old Office file's conversion on the server

/** The plain-words title and text of the "cannot show" state (the page always offers the download). */
export function cannotShowText(c: CannotShow): { title: string; text: string } {
  switch (c.why) {
    case "kind": {
      const e = ext(c.name);
      const what = e ? `.${e} files` : "this kind of file";
      return fileKind(c.name) === "transcode"
        ? { title: "Cannot play this video", text: `Browsers do not play ${what}. Download it to watch it on your device.` }
        : { title: "No preview for this file", text: `The panel cannot show ${what} yet. Download it to open it on your device.` };
    }
    case "too-large":
      return { title: "Too large to show", text: `Files over ${c.limit % 1048576 ? formatBytes(c.limit) : `${c.limit / 1048576} MiB`} open as downloads only${c.size != null ? ` (this one is ${formatBytes(c.size)})` : ""}.` };
    case "unpacks-too-large":
      return { title: "Too large to show", text: `This file unpacks to more than ${c.limit / 1048576} MiB, so it opens as a download only.` };
    case "broken-file":
      return { title: "Cannot show this file", text: "The panel could not read it: the file may be broken, or not what its name says. Download it to open it on your device." };
    case "stopped":
      return {
        title: "Cannot show this file",
        text: c.slow
          ? "Reading it took longer than 30 seconds, so the panel stopped. Download it to open it on your device."
          : "It holds more than the panel can show at once, so the panel stopped reading it. Download it to open it on your device.",
      };
    case "page-too-large":
      return { title: "Too large to show", text: `This document holds ${c.what ?? "more than the panel shows on one page"}. Download it to open it on your device.` };
    case "binary":
      return { title: "Binary file", text: "This file is not text, and the panel has no viewer for its kind. It can be downloaded." };
    case "broken-image":
      return { title: "Cannot show this image", text: "The browser could not draw it: the file may be broken, or in a format the browser does not read." };
    case "media":
      return {
        title: c.video ? "Cannot play this video" : "Cannot play this sound",
        text: "The browser could not play it: the file may be broken, or use a format or codec this browser does not read. Download it to open it on your device.",
      };
    case "picture": {
      const f = c.fail;
      const then = " Download it to open it on your device.";
      if (f.why === "pixels")
        return { title: "Too large to show", text: `This image is ${f.w.toLocaleString("en-US")} × ${f.h.toLocaleString("en-US")} pixels; the panel draws images up to 50 megapixels.${then}` };
      if (f.why === "pages") return { title: "Too many pages", text: `This file has more than 1,000 pages; the panel shows files up to 1,000 pages.${then}` };
      if (f.why === "slow") return { title: "Cannot show this image", text: `Reading it took longer than 30 seconds, so the panel stopped.${then}` };
      if (f.why === "format") return { title: "Cannot show this image", text: `It uses a kind of ${c.format} the panel does not read (a camera's raw format, BigTIFF or an unusual compression).${then}` };
      return { title: "Cannot show this image", text: `The panel could not read it as a ${c.format} image: the file may be broken.${then}` };
    }
    case "convert": {
      const then = " Download it to open it on your device.";
      if (c.what === "slow") return { title: "Cannot show this file", text: `Converting it took longer than 60 seconds, so the panel stopped.${then}` };
      if (c.what === "busy") return { title: "Busy converting", text: "The server is converting other files. Try again in a minute, or download this one." };
      if (c.what === "output-too-large")
        return { title: "Too large to show", text: `Its converted copy is larger than ${(c.limit ?? 20 * 1048576) / 1048576} MiB, so it opens as a download only.` };
      return { title: "Cannot show this file", text: `LibreOffice could not convert it: the file may be broken, or not what its name says.${then}` };
    }
  }
}

/** The old Office kinds the server converts, the format each becomes, and the program part that reads it. */
export const CONVERTED: Partial<Record<FileKind, { to: "docx" | "sheet"; what: string; part: string }>> = {
  doc: { to: "docx", what: "Old Word files (.doc)", part: "Writer" },
  xls: { to: "sheet", what: "Old Excel files (.xls)", part: "Calc" },
};
/** The largest old Office file the server converts. */
export const CONVERT_INPUT_MAX = 50 * 1024 * 1024;
/** The Word viewer's limit (DOCX_MAX in docx/docxModel.ts, kept here so the converter's chunk stays small). */
export const WORD_MAX = 20 * 1024 * 1024;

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
  return page("/files") + withQuery(stickyQuery(search), { root: r, path: path || null, file: file ?? null, edit: edit ? 1 : null });
}

/** The URL of a file in its folder (used by markdown links and "Edit source"). */
export function fileHref(search: string, rel: string, edit = false): string {
  return filesHref(search, parentOf(rel), rel, edit);
}
