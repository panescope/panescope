import { hrefAllowed, imageTarget, linkTarget, loadMarkdown, safeHref, safeSrc, sanitize, type Render } from "./markdown";

let render: Render;
beforeAll(async () => {
  render = await loadMarkdown();
});

const r = (src: string, baseDir = "proj/docs") => render(src, { baseDir, search: "" });

/** Parse rendered HTML and return every href/src and the tags used. */
function inspect(html: string) {
  const d = new DOMParser().parseFromString(`<body>${html}</body>`, "text/html");
  const els = [...d.body.querySelectorAll("*")];
  return {
    tags: new Set(els.map((e) => e.tagName.toLowerCase())),
    hrefs: els.filter((e) => e.hasAttribute("href")).map((e) => e.getAttribute("href")!),
    srcs: els.filter((e) => e.hasAttribute("src")).map((e) => e.getAttribute("src")!),
    attrs: els.flatMap((e) => [...e.attributes].map((a) => a.name)),
    text: d.body.textContent ?? "",
    links: [...d.body.querySelectorAll("a")],
  };
}

const noScriptUrls = (html: string) => {
  const i = inspect(html);
  for (const v of [...i.hrefs, ...i.srcs]) expect(v).not.toMatch(/^\s*(javascript|vbscript|data|file):/i);
  expect(i.attrs.filter((a) => a.startsWith("on"))).toEqual([]);
  expect(i.tags.has("script")).toBe(false);
  return i;
};

describe("markdown: link rules (D60)", () => {
  it("allows only http(s)/mailto and scheme-less links in the parser", () => {
    expect(hrefAllowed("https://x.org")).toBe(true);
    expect(hrefAllowed("MAILTO:a@b.c")).toBe(true);
    expect(hrefAllowed("docs/a.md")).toBe(true);
    expect(hrefAllowed("#top")).toBe(true);
    for (const bad of ["javascript:alert(1)", "JaVaScRiPt:alert(1)", " javascript:x", "vbscript:x", "data:text/html,x", "file:///etc/passwd", "ftp://x", "java%09script:x", "\u0001javascript:x"])
      expect(hrefAllowed(bad)).toBe(false);
  });

  it("classifies link targets", () => {
    expect(linkTarget("https://example.org/x", "a")).toEqual({ kind: "external", href: "https://example.org/x" });
    expect(linkTarget("#usage", "a")).toEqual({ kind: "fragment", href: "#usage" });
    expect(linkTarget("../README.md", "proj/docs")).toEqual({ kind: "file", rel: "proj/README.md", dir: false });
    expect(linkTarget("./img/", "proj")).toEqual({ kind: "file", rel: "proj/img", dir: true });
    expect(linkTarget("a%20b.md#x", "p")).toEqual({ kind: "file", rel: "p/a b.md", dir: false });
    expect(linkTarget("../../../etc/passwd", "proj/docs")).toBeNull();
    expect(linkTarget("/etc/passwd", "proj")).toBeNull();
    expect(linkTarget("//evil.example/x", "proj")).toBeNull();
    expect(linkTarget("javascript:alert(1)", "proj")).toBeNull();
  });

  it("classifies image targets", () => {
    expect(imageTarget("img/a.png", "p")).toEqual({ kind: "raw", rel: "p/img/a.png" });
    expect(imageTarget("https://t.example/pixel.gif", "p")).toEqual({ kind: "external", href: "https://t.example/pixel.gif" });
    expect(imageTarget("data:image/png;base64,AAAA", "p")).toBeNull();
    expect(imageTarget("../../x.png", "p")).toBeNull();
    expect(imageTarget("/abs.png", "p")).toBeNull();
  });
});

describe("markdown: rendering", () => {
  it("renders basics", () => {
    const h = r("# Title\n\nSome *em* and `code`.\n\n```py\nprint(1)\n```\n\n| a | b |\n|:-|-:|\n| 1 | 2 |");
    const i = inspect(h);
    for (const t of ["h1", "em", "code", "pre", "table", "th", "td"]) expect(i.tags.has(t)).toBe(true);
    expect(h).toContain('class="language-py"');
    expect(h).toContain('style="text-align:right"');
  });

  it("shows raw HTML as text, never as elements", () => {
    const h = noScriptUrls(r('<script>alert(1)</script>\n\n<img src=x onerror="alert(1)">\n\nhi <b onclick="x()">b</b>'));
    expect(h.tags.has("img")).toBe(false);
    expect(h.tags.has("b")).toBe(false);
    expect(h.text).toContain("<script>alert(1)</script>");
    expect(h.text).toContain('<img src=x onerror="alert(1)">');
  });

  it("turns javascript: links into text (case, entities, whitespace, control chars)", () => {
    const vectors = [
      "[a](javascript:alert(1))",
      "[a](JaVaScRiPt:alert(1))",
      "[a](javascript&#58;alert(1))",
      "[a](javascript&colon;alert(1))",
      "[a](&#106;avascript:alert(1))",
      "[a]( javascript:alert(1) )",
      "[a](<javascript:alert(1)>)",
      "[a](<java\tscript:alert(1)>)",
      "[a](vbscript:msgbox(1))",
      "[a](data:text/html;base64,PHNjcmlwdD4=)",
      "[a](file:///etc/passwd)",
      "<javascript:alert(1)>",
      "[a][x]\n\n[x]: javascript:alert(1)",
      "[a][x]\n\n[x]: <JAVASCRIPT:alert(1)>",
    ];
    for (const v of vectors) {
      const i = noScriptUrls(r(v));
      expect(i.links.length, v).toBe(0);
    }
  });

  it("does not load data: or external images; external images become links", () => {
    const i = noScriptUrls(r("![px](data:image/png;base64,iVBORw0KGgo=)\n\n![track](https://t.example/p.gif)\n\n![bad](../../../../x.png)"));
    expect(i.srcs).toEqual([]);
    expect(i.tags.has("img")).toBe(false);
    expect(i.hrefs).toEqual(["https://t.example/p.gif"]);
    expect(i.links[0]!.getAttribute("rel")).toBe("noopener noreferrer");
    expect(i.text).toContain("image: track");
    expect(i.text).toContain("[image: bad]");
  });

  it("loads relative images through /api/files/raw", () => {
    const i = noScriptUrls(r("![diagram](../img/arch.png)"));
    expect(i.srcs).toEqual(["/api/files/raw?path=proj%2Fimg%2Farch.png"]);
  });

  it("opens external links in a new tab and relative links in the file browser", () => {
    const i = noScriptUrls(r("[site](https://example.org) <https://a.example> www.example.com mail@example.com [up](../README.md) [dir](./sub/) [frag](#x)", "proj/docs"));
    const by = (t: string) => i.links.find((a) => a.textContent === t)!;
    expect(by("site").getAttribute("target")).toBe("_blank");
    expect(by("site").getAttribute("rel")).toBe("noopener noreferrer");
    expect(by("https://a.example").getAttribute("href")).toBe("https://a.example");
    expect(by("www.example.com").getAttribute("href")).toBe("http://www.example.com");
    expect(by("mail@example.com").getAttribute("href")).toBe("mailto:mail@example.com");
    expect(by("up").getAttribute("href")).toBe("/files?path=proj&file=proj%2FREADME.md");
    expect(by("up").getAttribute("data-panescope-nav")).toBe("1");
    expect(by("up").hasAttribute("target")).toBe(false);
    expect(by("dir").getAttribute("href")).toBe("/files?path=proj%2Fdocs%2Fsub");
    expect(by("frag").getAttribute("href")).toBe("#x");
  });

  it("keeps the mock flag in file links", () => {
    expect(render("[x](a.md)", { baseDir: "", search: "?mock=1&path=q" })).toContain('href="/files?mock=1&amp;file=a.md"');
  });

  it("autolinks and reference links follow the same rules", () => {
    const i = noScriptUrls(r("<https://ok.example>\n\n[ref][1]\n\n[1]: https://ref.example 'T'\n\n[bad][2]\n\n[2]: data:text/html,hi"));
    expect(i.hrefs).toEqual(["https://ok.example", "https://ref.example"]);
  });

  it("refuses links that climb out of the root or are absolute", () => {
    const i = inspect(r("[a](../../../../etc/passwd) [b](/etc/passwd) [c](//evil.example)", "p"));
    expect(i.links.length).toBe(0);
    expect(i.text).toContain("a b c");
  });
});

describe("sanitiser (defence in depth)", () => {
  it("drops dangerous elements and attributes", () => {
    const h = sanitize(
      '<p onclick="x()">hi<script>alert(1)</script><img src="x" onerror="alert(1)"><img src="/api/files/raw?path=a.png" onload="x()"></p>' +
        '<a href="javascript:alert(1)">j</a><a href=" JAVASCRIPT:alert(1)">k</a><a href="https://ok.example" target="_self">ok</a>' +
        '<iframe src="https://x"></iframe><svg><script>1</script></svg><style>*{}</style><div><span>kept</span></div><!-- c -->' +
        '<code class="language-js" style="color:red">c</code><td style="background:url(x)">t</td><a href="/files?path=a" data-panescope-nav="1">f</a>',
    );
    const i = inspect(h);
    expect(i.tags.has("script")).toBe(false);
    expect(i.tags.has("iframe")).toBe(false);
    expect(i.tags.has("svg")).toBe(false);
    expect(i.tags.has("style")).toBe(false);
    expect(i.tags.has("div")).toBe(false);
    expect(i.attrs.filter((a) => a.startsWith("on"))).toEqual([]);
    expect(i.srcs).toEqual(["/api/files/raw?path=a.png"]);
    expect(i.hrefs).toEqual(["https://ok.example", "/files?path=a"]);
    expect(i.links.find((a) => a.textContent === "ok")!.getAttribute("target")).toBe("_blank");
    expect(i.links.find((a) => a.textContent === "ok")!.getAttribute("rel")).toBe("noopener noreferrer");
    expect(h).toContain("kept");
    expect(h).toContain('class="language-js"');
    expect(h).not.toContain("color:red");
    expect(h).not.toContain("<!--");
  });

  it("re-checks every href and src", () => {
    expect(safeHref("https://a.example")).toBe(true);
    expect(safeHref("#x")).toBe(true);
    expect(safeHref("/files?path=a")).toBe(true);
    expect(safeHref("/api/files/download?path=a")).toBe(false);
    expect(safeHref("//evil.example")).toBe(false);
    expect(safeHref("javascript:alert(1)")).toBe(false);
    expect(safeHref("data:text/html,x")).toBe(false);
    expect(safeSrc("/api/files/raw?path=a%2Fb.png")).toBe(true);
    expect(safeSrc("/api/files/raw?path=a\"onerror=x")).toBe(false);
    expect(safeSrc("https://t.example/p.gif")).toBe(false);
    expect(safeSrc("data:image/png;base64,AAAA")).toBe(false);
  });
});
