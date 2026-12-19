// The HTML viewer's pure parts (chunk "html"): the scripts-off preview's document, and the URLs of
// the run tab (backend files/html.py). The preview is the file parsed inertly (DOMParser runs no
// script and fetches nothing), stripped of what could load or move anything (scripts, links,
// base, http-equiv metas, frames and plug-ins), every link aimed at a new window (which the frame's
// empty sandbox forbids, so a click goes nowhere), and a CSP of its own put first in the head; the
// frame's empty sandbox runs nothing that is left either way.
import { urlRoot } from "../../../lib/roots";
import { addr } from "../../../api/address";

/** What the preview's frame may load: pictures, fonts and sounds written into the file itself. */
export const PREVIEW_CSP =
  "default-src 'none'; img-src data:; style-src 'unsafe-inline'; font-src data:; media-src data:; form-action 'none'; base-uri 'none'";

const DROP = "script, link, base, meta[http-equiv], iframe, frame, frameset, object, embed, applet, portal, template";

/** The preview frame's document for an HTML file's text. */
export function previewDoc(text: string): string {
  const doc = new DOMParser().parseFromString(text, "text/html");
  for (const e of Array.from(doc.querySelectorAll(DROP))) e.remove();
  for (const a of Array.from(doc.querySelectorAll("a, area"))) {
    a.setAttribute("target", "_blank");
    a.removeAttribute("ping");
  }
  const head = doc.head ?? doc.documentElement.insertBefore(doc.createElement("head"), doc.body);
  const prefetch = doc.createElement("meta");
  prefetch.setAttribute("http-equiv", "x-dns-prefetch-control");
  prefetch.setAttribute("content", "off");
  const csp = doc.createElement("meta");
  csp.setAttribute("http-equiv", "Content-Security-Policy");
  csp.setAttribute("content", PREVIEW_CSP);
  head.prepend(csp, prefetch);
  return (doc.doctype ? "<!doctype html>" : "") + doc.documentElement.outerHTML;
}

const q = (params: Record<string, string>) => {
  const root = urlRoot();
  return "?" + new URLSearchParams(root ? { root, ...params } : params).toString();
};

/** The run tab's address: the file's scripts on, the network open only with `net`. */
export const runHref = (rel: string, net: boolean) => addr("/api/files/html/run") + q({ path: rel, net: net ? "1" : "0" });
export const hostsPath = (rel: string) => addr("/api/files/html/hosts") + q({ path: rel });

/** The line the hosts answer puts first when the file makes peer connections (files/html.py WEBRTC). */
export const WEBRTC = "WebRTC (peer connections)";

export type Hosts = { hosts: string[]; count: number; size: number };

/** The answer of /html/hosts, checked; null when it is not one. */
export function readHosts(b: unknown): Hosts | null {
  if (!b || typeof b !== "object") return null;
  const o = b as Record<string, unknown>;
  if (!Array.isArray(o.hosts) || !o.hosts.every((h) => typeof h === "string") || typeof o.count !== "number" || typeof o.size !== "number") return null;
  return { hosts: (o.hosts as string[]).slice(0, 50), count: o.count, size: o.size };
}

/** The largest HTML file the server runs (files/html.py RUN_MAX). */
export const RUN_MAX = 64 * 1024 * 1024;
