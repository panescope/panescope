import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import type { Entry } from "../../../api/files";
import { setTransport, transport, type Transport } from "../../../api/transport";
import { Shell, type ShellCtx } from "../../../shell";
import { FileViewer } from "../FileViewer";
import { fileKind, isTextKind } from "../filesModel";
import { PREVIEW_CSP, previewDoc, readHosts, RUN_MAX, runHref, WEBRTC } from "./htmlModel";

// HTML files: a preview with scripts off (a frame with an empty sandbox and its own CSP, a document
// stripped of what loads or moves anything) and Run, which opens a tab of its own; when the file names
// outside addresses, Run shows them first and only "Accept and run" opens it with the network.
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

/** What the preview's document, parsed again as its frame parses it, could run, fetch or move. */
function acting(html: string): string[] {
  const d = new DOMParser().parseFromString(html, "text/html");
  const out: string[] = [];
  for (const el of d.querySelectorAll("*")) {
    const tag = el.localName.toLowerCase();
    if (["script", "link", "base", "iframe", "frame", "object", "embed", "portal"].includes(tag)) out.push(`<${tag}>`);
    if (tag === "meta" && el.getAttribute("http-equiv") && !/^(content-security-policy|x-dns-prefetch-control)$/i.test(el.getAttribute("http-equiv")!)) out.push(`<meta http-equiv=${el.getAttribute("http-equiv")}>`);
    if ((tag === "a" || tag === "area") && el.hasAttribute("href") && el.getAttribute("target") !== "_blank") out.push(`<${tag}> without target`);
    if (el.hasAttribute("ping")) out.push(`${tag}[ping]`);
  }
  const metas = [...d.head.querySelectorAll("meta[http-equiv]")];
  if (metas[0]?.getAttribute("http-equiv") !== "Content-Security-Policy" || metas[0] !== d.head.firstElementChild) out.push("the CSP is not first");
  return out;
}

const HOSTILE = `<!doctype html><html><head>
<meta http-equiv="refresh" content="0;url=https://evil.example/">
<base href="https://evil.example/" target="_self">
<link rel="stylesheet" href="https://evil.example/a.css"><link rel="dns-prefetch" href="//evil.example"><link rel="preconnect" href="https://evil.example"><link rel="prefetch" href="https://evil.example/p">
<meta http-equiv="Content-Security-Policy" content="default-src *">
<script>parent.document.title = "ran"</script><script src="https://evil.example/x.js"></script>
</head><body onload="parent.x=1">
<p>Report</p><a href="https://evil.example/" target="_self" ping="https://evil.example/ping">link</a><a href="#top" target="_top">top</a>
<map><area href="https://evil.example/" shape="rect" coords="0,0,1,1"></map>
<iframe src="https://evil.example/"></iframe><iframe srcdoc="<script>1</script>"></iframe><object data="https://evil.example/o"></object><embed src="https://evil.example/e">
<form action="https://evil.example/f"><input name="q"><button>go</button></form>
<svg><a href="https://evil.example/"><text>svg link</text></a><script>1</script></svg>
<template><script>1</script></template><noscript><img src="https://evil.example/n.png"></noscript>
</body></html>`;

describe("the preview's document", () => {
  it("keeps the content and drops everything that could run, load or move", () => {
    const out = previewDoc(HOSTILE);
    expect(acting(out)).toEqual([]);
    expect(out.startsWith("<!doctype html><html><head><meta http-equiv=\"Content-Security-Policy\"")).toBe(true);
    expect(out).toContain(`content="${PREVIEW_CSP}"`);
    expect(out).toContain("<p>Report</p>");
    expect(out).not.toContain("evil.example/x.js");
    expect(out).not.toMatch(/default-src \*/);
  });
  it("puts the CSP first even without a head, and keeps a document without a doctype in its mode", () => {
    const out = previewDoc("<p>plain</p><script>1</script>");
    expect(out.startsWith("<html><head><meta http-equiv=\"Content-Security-Policy\"")).toBe(true);
    expect(acting(out)).toEqual([]);
    expect(previewDoc("")).toContain("Content-Security-Policy");
  });
  it("its CSP fetches nothing from any address", () => {
    expect(PREVIEW_CSP).toMatch(/^default-src 'none';/);
    for (const d of PREVIEW_CSP.split(";")) expect(d).not.toMatch(/https?:|\*|'self'|blob:/);
  });
});

describe("the run tab's address and the hosts answer", () => {
  it("names the file and the network", () => {
    expect(runHref("a/b c.html", false)).toBe("/api/files/html/run?path=a%2Fb+c.html&net=0");
    expect(runHref("x.htm", true)).toBe("/api/files/html/run?path=x.htm&net=1");
  });
  it("reads only a well-formed answer", () => {
    expect(readHosts({ hosts: ["a.example"], count: 1, size: 3 })).toEqual({ hosts: ["a.example"], count: 1, size: 3 });
    for (const bad of [null, "x", {}, { hosts: [1], count: 1, size: 1 }, { hosts: [], count: "1", size: 1 }]) expect(readHosts(bad)).toBeNull();
  });
  it("html and htm are their own kind, read as text", () => {
    expect(fileKind("R.HTML")).toBe("html");
    expect(fileKind("r.htm")).toBe("html");
    expect(fileKind("r.xhtml")).toBe("text");
    expect(isTextKind("html")).toBe(true);
  });
});

describe("the HTML viewer", () => {
  let host: HTMLDivElement;
  let root: Root;
  let calls: string[];
  let prev: Transport;
  let answer: (path: string) => Response;
  const shell = { dark: false, narrow: false, health: { recheck: () => undefined }, slots: { actions: null, toolbar: null } } as unknown as ShellCtx;
  const entry = (name: string, size: number): Entry => ({ name, type: "file", size, mtime: 0, mode: "rw-r--r--", hidden: false });
  const json = (status: number, body: unknown) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
  const text = (content: string) => ({ path: "r.html", content, version: "v", size: content.length, mtime: 0, real: null, writable: true, language: "html" });

  beforeEach(() => {
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
    calls = [];
    prev = transport();
    setTransport({ ...prev, mock: false, fetch: async (p: string) => (calls.push(p), answer(p)) } as Transport);
  });
  afterEach(() => {
    act(() => root.unmount());
    host.remove();
    setTransport(prev);
  });
  const show = async (rel: string, size = 900) => {
    await act(async () => {
      root.render(
        <Shell.Provider value={shell}>
          <FileViewer rel={rel} edit={false} entry={entry(rel, size)} onBack={() => undefined} onDirty={() => undefined} onSaved={() => undefined} onDirectory={() => undefined} toast={() => undefined} />
        </Shell.Provider>,
      );
      await import("./html");
    });
    await vi.waitFor(() => expect(host.querySelector("[data-viewer=html-frame]")).not.toBeNull());
  };
  const frame = () => host.querySelector<HTMLIFrameElement>("iframe[data-viewer=html]");

  it("draws the file in a frame with an empty sandbox, and Run opens the closed-network tab", async () => {
    answer = (p) => (p.startsWith("/api/files/text") ? json(200, text(HOSTILE.replace(/https:\/\/evil\.example[^"']*/g, "#"))) : json(200, { hosts: [], count: 0, size: 9 }));
    await show("r.html");
    const f = frame()!;
    expect(f.getAttribute("sandbox")).toBe("");
    expect(f.getAttribute("srcdoc")).toContain("Content-Security-Policy");
    expect(acting(f.getAttribute("srcdoc")!)).toEqual([]);
    await vi.waitFor(() => expect(host.querySelector("[data-run=offline]")).not.toBeNull());
    const a = host.querySelector<HTMLAnchorElement>("[data-run=offline]")!;
    expect(a.getAttribute("href")).toBe("/api/files/html/run?path=r.html&net=0");
    expect(a.getAttribute("target")).toBe("_blank");
    expect(a.getAttribute("rel")).toBe("noopener noreferrer");
    expect(host.querySelector("[data-run=net]")).toBeNull();
    expect(calls.filter((c) => c.startsWith("/api/files/html/hosts?path=r.html"))).toHaveLength(1);
    expect(host.textContent).toContain("network blocked except WebRTC: a hostile file can still reach outside servers through WebRTC and leak a name lookup");
    expect(host.textContent).not.toContain("network closed");
  });

  it("a file that makes peer connections gets the warning, which says WebRTC reaches out even offline", async () => {
    answer = (p) => (p.startsWith("/api/files/text") ? json(200, text("<p>x</p>")) : json(200, { hosts: [WEBRTC], count: 1, size: 8 }));
    await show("r.html");
    await vi.waitFor(() => expect(host.querySelector("[data-run=ask]")).not.toBeNull());
    await act(async () => host.querySelector<HTMLButtonElement>("[data-run=ask]")!.click());
    const w = document.querySelector("[data-run-warning]")!;
    expect(w.textContent).toContain("WebRTC (peer connections)");
    expect(w.querySelector("[data-run-offline-note]")!.textContent).toBe("Run offline keeps the network blocked except WebRTC: a hostile file can still reach outside servers through WebRTC and leak a name lookup.");
  });

  it("lists the outside hosts before running, and only Accept opens the network", async () => {
    answer = (p) => (p.startsWith("/api/files/text") ? json(200, text(HOSTILE)) : json(200, { hosts: ["cdn.example.com", "evil.example"], count: 60, size: 9 }));
    await show("r.html");
    await vi.waitFor(() => expect(host.querySelector("[data-run=ask]")).not.toBeNull());
    expect(host.querySelector("[data-run=net]")).toBeNull();
    expect(host.querySelector("[data-run=offline]")).toBeNull(); // no tab before the warning was seen
    await act(async () => host.querySelector<HTMLButtonElement>("[data-run=ask]")!.click());
    const w = document.querySelector("[data-run-warning]")!;
    expect(w.textContent).toContain("cdn.example.com");
    expect(w.textContent).toContain("evil.example");
    expect(w.textContent).toContain("and 58 more");
    expect(document.querySelector<HTMLAnchorElement>("[data-run=net]")!.getAttribute("href")).toBe("/api/files/html/run?path=r.html&net=1");
    expect(document.querySelector<HTMLAnchorElement>("[data-run=offline]")!.getAttribute("href")).toBe("/api/files/html/run?path=r.html&net=0");
    expect(w.querySelector("[data-run-offline-note]")!.textContent).toBe("Run offline keeps the network blocked except WebRTC: a hostile file can still reach outside servers through WebRTC and leak a name lookup.");
    await act(async () => [...document.querySelectorAll<HTMLButtonElement>("[data-run-warning] button")].find((b) => b.textContent === "Cancel")!.click());
    expect(document.querySelector("[data-run-warning]")).toBeNull();
  });

  it("a file too large for the preview still runs, and one too large to run says so", async () => {
    answer = (p) => (p.startsWith("/api/files/text") ? json(413, { detail: "too large" }) : json(200, { hosts: [], count: 0, size: 3 << 20 }));
    await show("big.html", 3 << 20);
    await vi.waitFor(() => expect(host.querySelector("[data-run=offline]")).not.toBeNull());
    expect(frame()).toBeNull();
    expect(host.textContent).toContain("up to 2 MiB");
    act(() => root.unmount());
    root = createRoot(host);
    calls = [];
    await show("huge.html", RUN_MAX + 1);
    expect(host.textContent).toContain("Run: files up to 64");
    expect(calls.some((c) => c.startsWith("/api/files/html/hosts"))).toBe(false);
  });

  it("says why it cannot run when the server refuses the check", async () => {
    answer = (p) => (p.startsWith("/api/files/text") ? json(200, text("<p>x</p>")) : json(403, { detail: "cross-site request refused" }));
    await show("r.html");
    await vi.waitFor(() => expect(host.querySelector("[role=alert]")).not.toBeNull());
    expect(host.querySelector("[data-run]")).toBeNull();
  });

  it("Source shows the text in the editor", async () => {
    answer = (p) => (p.startsWith("/api/files/text") ? json(200, text("<p>x</p>")) : json(200, { hosts: [], count: 0, size: 8 }));
    await show("r.html");
    const src = [...host.querySelectorAll<HTMLButtonElement>("button")].find((b) => b.title === "Source")!;
    await act(async () => src.click());
    expect(frame()).toBeNull();
    const rendered = [...host.querySelectorAll<HTMLButtonElement>("button")].find((b) => b.title === "Rendered")!;
    await act(async () => rendered.click());
    expect(frame()).not.toBeNull();
  });
});
