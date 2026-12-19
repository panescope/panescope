// Safe markdown (D60). markdown-it is loaded lazily (its own chunk) with raw HTML
// off (shown as text), linkify on, no typographer. One core rule rewrites every
// link and image after parsing:
//  - links: http(s)/mailto → new tab, rel=noopener noreferrer; "#frag" kept;
//    relative paths resolved against the file's folder (D48 checked client-side)
//    → the panel's file browser; anything else (javascript:, data:, file:, "/x",
//    "//host", climbing above the root) → plain text;
//  - images: relative paths inside the root → /api/files/raw?path=…; http(s)
//    images are not loaded but shown as a link; everything else → text.
// The rendered HTML then passes an allow-list sanitiser (DOMParser, allowed tags
// and attributes only, every href/src re-checked) before it reaches innerHTML.
import type MarkdownIt from "markdown-it";
import type Token from "markdown-it/lib/token.mjs";
import { fileHref, filesHref, resolveRelative } from "../views/files/filesModel";
import { addr, page } from "../api/address";

export type MdContext = {
  /** Folder of the markdown file, relative to the projects root ("" = the root). */
  baseDir: string;
  /** Current query string; sticky params (mock) are carried into file links. */
  search?: string;
};

const EXTERNAL = /^(https?:|mailto:)/i;

/** markdown-it's validateLink: http(s), mailto and scheme-less URLs only. */
export function hrefAllowed(url: string): boolean {
  const s = url.trim();
  if (EXTERNAL.test(s)) return true;
  return !/^[^/?#]*:/.test(s); // any other "scheme:" (javascript:, data:, file:, vbscript:, …)
}

function decode(p: string): string {
  try {
    return decodeURIComponent(p);
  } catch {
    return p;
  }
}

/** Split "a/b.md?x#y" into the path part. */
const pathPart = (href: string) => href.replace(/[?#].*$/, "");

export type LinkTarget = { kind: "external"; href: string } | { kind: "fragment"; href: string } | { kind: "file"; rel: string; dir: boolean } | null;

/** Where a markdown link may go (null → render as text). */
export function linkTarget(href: string, baseDir: string): LinkTarget {
  const s = href.trim();
  if (/^https?:\/\/[^/]/i.test(s) || /^mailto:[^\s]/i.test(s)) return { kind: "external", href: s };
  if (!hrefAllowed(s)) return null;
  if (s.startsWith("#")) return s.length > 1 ? { kind: "fragment", href: s } : null;
  if (s.startsWith("/")) return null; // site-absolute and protocol-relative ("//host")
  const p = pathPart(s);
  if (!p) return null;
  const rel = resolveRelative(baseDir, p.split("/").map(decode).join("/"));
  if (rel === null) return null;
  return { kind: "file", rel, dir: p.endsWith("/") || rel === "" };
}

export type ImageTarget = { kind: "raw"; rel: string } | { kind: "external"; href: string } | null;

/** Where a markdown image may load from (only relative paths inside the root are loaded). */
export function imageTarget(src: string, baseDir: string): ImageTarget {
  const s = src.trim();
  if (/^https?:\/\/[^/]/i.test(s)) return { kind: "external", href: s };
  if (!hrefAllowed(s) || s.startsWith("/") || s.startsWith("#")) return null;
  const p = pathPart(s);
  if (!p || p.endsWith("/")) return null;
  const rel = resolveRelative(baseDir, p.split("/").map(decode).join("/"));
  return rel ? { kind: "raw", rel } : null;
}

/** Images of the machine shown (its prefix on a hub); links go to its own file browser. */
const rawPrefix = () => addr("/api/files/raw?path=");
const filesPrefix = () => page("/files?");
export const rawSrc = (rel: string) => rawPrefix() + encodeURIComponent(rel);

// ------------------------------------------------------------------ sanitiser

const ALLOWED: Record<string, readonly string[]> = {
  a: ["href", "title", "target", "rel", "class", "data-panescope-nav"],
  img: ["src", "alt", "title", "loading"],
  p: [], br: [], hr: [], h1: [], h2: [], h3: [], h4: [], h5: [], h6: [],
  strong: [], em: [], s: [], del: [], code: ["class"], pre: [], blockquote: [],
  ul: [], ol: ["start"], li: [], table: [], thead: [], tbody: [], tr: [], th: ["style"], td: ["style"],
};
/** Removed with everything inside (never unwrapped). */
const DROP = new Set([
  "script", "style", "iframe", "frame", "frameset", "object", "embed", "applet", "svg", "math", "template", "form", "input",
  "button", "textarea", "select", "option", "link", "meta", "base", "noscript", "audio", "video", "source", "track", "title", "head",
]);

/** href values that may survive: external, fragments, and the panel's own file-browser links. */
export function safeHref(v: string): boolean {
  const s = v.trim();
  if (/^(https?:\/\/[^/\s]|mailto:[^\s])/i.test(s)) return true;
  if (/^#[^\s]+$/.test(s)) return true;
  const p = filesPrefix();
  return s.startsWith(p) && /^[^\s]*$/.test(s.slice(p.length));
}

export function safeSrc(v: string): boolean {
  const p = rawPrefix();
  return v.startsWith(p) && /^[A-Za-z0-9%._~!$&'()*+,;=:@/?-]*$/.test(v.slice(p.length));
}

function cleanAttrs(el: Element, tag: string): void {
  const allowed = ALLOWED[tag]!;
  for (const a of [...el.attributes]) {
    const n = a.name.toLowerCase();
    const v = a.value;
    let keep = allowed.includes(n);
    if (keep && n === "href") keep = safeHref(v);
    else if (keep && n === "src") keep = safeSrc(v);
    else if (keep && n === "style") keep = /^text-align:\s*(left|right|center);?$/.test(v);
    else if (keep && n === "class") keep = tag === "code" ? /^language-[\w+#.-]{1,40}$/.test(v) : v === "md-ext-img";
    else if (keep && n === "target") keep = v === "_blank";
    else if (keep && n === "start") keep = /^\d{1,9}$/.test(v);
    else if (keep && n === "loading") keep = v === "lazy";
    else if (keep && n === "data-panescope-nav") keep = v === "1";
    if (!keep) el.removeAttribute(a.name);
  }
  if (tag === "a") {
    const href = el.getAttribute("href") ?? "";
    if (/^(https?|mailto):/i.test(href)) {
      el.setAttribute("target", "_blank");
      el.setAttribute("rel", "noopener noreferrer");
    } else {
      el.removeAttribute("target");
      el.removeAttribute("rel");
      if (!href.startsWith(filesPrefix())) el.removeAttribute("data-panescope-nav");
    }
  }
  if (tag === "img" && !el.hasAttribute("src")) el.remove();
}

function cleanChildren(parent: Node): void {
  for (const node of [...parent.childNodes]) {
    if (node.nodeType === 3) continue; // text
    if (node.nodeType !== 1) {
      node.parentNode?.removeChild(node); // comments, processing instructions
      continue;
    }
    const el = node as Element;
    const tag = el.tagName.toLowerCase();
    if (DROP.has(tag)) {
      el.remove();
      continue;
    }
    cleanChildren(el);
    if (!(tag in ALLOWED)) {
      el.replaceWith(...el.childNodes); // unknown but harmless: keep its (cleaned) content
      continue;
    }
    cleanAttrs(el, tag);
  }
}

/** Allow-list sanitiser: parse (inert document, nothing loads or runs), clean, serialise. */
export function sanitize(html: string): string {
  const doc = new DOMParser().parseFromString(`<!doctype html><html><body>${html}</body></html>`, "text/html");
  cleanChildren(doc.body);
  return doc.body.innerHTML;
}

// ------------------------------------------------------------------ renderer

function rewrite(md: MarkdownIt, tokens: Token[], ctx: MdContext, TokenCls: typeof Token): Token[] {
  const out: Token[] = [];
  const skipClose: boolean[] = []; // per open link: was it dropped?
  for (const t of tokens) {
    if (t.type === "link_open") {
      const target = linkTarget(t.attrGet("href") ?? "", ctx.baseDir);
      if (!target) {
        skipClose.push(true);
        continue;
      }
      skipClose.push(false);
      if (target.kind === "external") {
        t.attrSet("href", target.href);
        t.attrSet("target", "_blank");
        t.attrSet("rel", "noopener noreferrer");
      } else if (target.kind === "file") {
        t.attrSet("href", target.dir ? filesHref(ctx.search ?? "", target.rel) : fileHref(ctx.search ?? "", target.rel));
        t.attrSet("data-panescope-nav", "1");
      }
      out.push(t);
    } else if (t.type === "link_close") {
      if (!skipClose.pop()) out.push(t);
    } else if (t.type === "image") {
      const alt = t.children ? md.renderer.renderInlineAsText(t.children, md.options, {}) : t.content;
      const target = imageTarget(t.attrGet("src") ?? "", ctx.baseDir);
      if (target?.kind === "raw") {
        t.attrSet("src", rawSrc(target.rel));
        t.attrSet("loading", "lazy");
        out.push(t);
      } else if (target?.kind === "external") {
        const open = new TokenCls("link_open", "a", 1);
        open.attrs = [["href", target.href], ["target", "_blank"], ["rel", "noopener noreferrer"], ["class", "md-ext-img"]];
        const text = new TokenCls("text", "", 0);
        text.content = `image: ${alt || target.href}`;
        out.push(open, text, new TokenCls("link_close", "a", -1));
      } else {
        const text = new TokenCls("text", "", 0);
        text.content = alt ? `[image: ${alt}]` : "[image]";
        out.push(text);
      }
    } else out.push(t);
  }
  return out;
}

export type Render = (src: string, ctx: MdContext) => string;

let loading: Promise<Render> | null = null;

/** Load markdown-it once (lazy chunk) and return a safe render function. */
export function loadMarkdown(): Promise<Render> {
  loading ??= import("markdown-it").then((mod) => {
    const MD = mod.default;
    const md = new MD({ html: false, linkify: true, typographer: false, breaks: false });
    md.validateLink = hrefAllowed;
    let cur: MdContext = { baseDir: "" };
    md.core.ruler.push("panescope_links", (state) => {
      for (const blk of state.tokens) if (blk.type === "inline" && blk.children) blk.children = rewrite(md, blk.children, cur, state.Token);
      return true;
    });
    return (src: string, ctx: MdContext) => {
      cur = ctx;
      return sanitize(md.render(src));
    };
  });
  loading.catch(() => {
    loading = null;
  });
  return loading;
}
