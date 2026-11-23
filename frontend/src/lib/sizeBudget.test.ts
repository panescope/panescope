import { checkBudgets, checkViewerBudgets, staticClosure, type Manifest } from "./sizeBudget";

const manifest = (extra: Manifest = {}): Manifest => ({
  "index.html": {
    file: "assets/index.js",
    isEntry: true,
    imports: ["_react.js"],
    dynamicImports: ["_Sessions.js", "src/views/system/SystemView.tsx", "src/views/storage/StorageView.tsx", "src/views/projects/ProjectsView.tsx", "src/views/files/FilesView.tsx"],
  },
  "_react.js": { file: "assets/react.js", name: "react" },
  "_Sessions.js": { file: "assets/SessionsView.js", name: "SessionsView", imports: ["index.html", "_react.js", "_xterm.js"], dynamicImports: ["src/components/FullTerminal.tsx"] },
  "src/components/FullTerminal.tsx": { file: "assets/FullTerminal.js", name: "FullTerminal", imports: ["_xterm.js"] },
  "_xterm.js": { file: "assets/xterm.js", name: "xterm", css: ["assets/xterm.css"] },
  "src/views/system/SystemView.tsx": { file: "assets/SystemView.js", name: "SystemView", imports: ["index.html", "_react.js", "_echarts.js"] },
  "_echarts.js": { file: "assets/echarts.js", name: "echarts" },
  "src/views/storage/StorageView.tsx": { file: "assets/StorageView.js", name: "StorageView", imports: ["index.html", "_react.js", "_Sparkline.js"] },
  "_Sparkline.js": { file: "assets/Sparkline.js", name: "Sparkline", imports: ["index.html"] },
  "src/views/projects/ProjectsView.tsx": { file: "assets/ProjectsView.js", name: "ProjectsView", imports: ["index.html", "_react.js", "_shared.js"] },
  "src/views/files/FilesView.tsx": { file: "assets/FilesView.js", name: "FilesView", imports: ["index.html", "_react.js", "_shared.js"], dynamicImports: ["src/views/files/Editor.tsx"] },
  "_shared.js": { file: "assets/useProjects.js", name: "useProjects", imports: ["index.html", "_react.js"], dynamicImports: ["_markdown.js"] },
  "src/views/files/Editor.tsx": { file: "assets/Editor.js", name: "Editor", imports: ["_codemirror.js"] },
  "_codemirror.js": { file: "assets/codemirror.js", name: "codemirror" },
  "_markdown.js": { file: "assets/markdown.js", name: "markdown" },
  ...extra,
});
const sizes: Record<string, number> = {
  "assets/index.js": 20_000,
  "assets/react.js": 140_000,
  "assets/SessionsView.js": 100_000,
  "assets/FullTerminal.js": 25_000,
  "assets/xterm.js": 290_000,
  "assets/SystemView.js": 60_000,
  "assets/echarts.js": 440_000,
  "assets/StorageView.js": 40_000,
  "assets/Sparkline.js": 13_000,
  "assets/ProjectsView.js": 30_000,
  "assets/FilesView.js": 35_000,
  "assets/useProjects.js": 20_000,
  "assets/Editor.js": 5_000,
  "assets/codemirror.js": 370_000,
  "assets/markdown.js": 105_000,
};
const size = (f: string) => sizes[f] ?? 0;

describe("size budget", () => {
  it("follows static imports only", () => {
    expect([...staticClosure(manifest(), "_Sessions.js")].sort()).toEqual(["_Sessions.js", "_react.js", "_xterm.js", "index.html"]);
  });
  it("passes a split build", () => {
    const r = checkBudgets(manifest(), size);
    expect(r.ok).toBe(true);
    expect(r.sizes).toEqual({
      shellEntry: 20_000,
      shellTotal: 160_000,
      root: 550_000,
      system: 660_000,
      echarts: 440_000,
      storage: 213_000,
      storageOwn: 53_000,
      projects: 210_000,
      files: 215_000,
      projectsFilesOwn: 85_000,
      editor: 370_000,
      markdown: 105_000,
    });
  });
  it("fails when /system would fetch xterm", () => {
    const m = manifest();
    m["src/views/system/SystemView.tsx"]!.imports!.push("_xterm.js");
    const r = checkBudgets(m, size);
    expect(r.ok).toBe(false);
    expect(r.lines.some((l) => l.startsWith("FAIL /system fetches no xterm"))).toBe(true);
  });
  it("fails over budget and on a missing view", () => {
    expect(checkBudgets(manifest(), (f) => (f === "assets/echarts.js" ? 460_000 : size(f))).ok).toBe(false);
    expect(checkBudgets(manifest(), (f) => (f === "assets/index.js" ? 151_000 : size(f))).ok).toBe(false);
    expect(checkBudgets(manifest(), (f) => (f === "assets/SessionsView.js" ? 551_000 : size(f))).ok).toBe(false); // / = 1001 kB > 1 MB (P27)
    const m = manifest();
    delete m["_Sessions.js"];
    expect(checkBudgets(m, size).ok).toBe(false);
  });

  it("checks the /storage budgets (D46)", () => {
    // A lazily imported treemap chunk counts towards Storage; the shared ECharts chunk does not.
    const lazy = manifest({ "src/views/storage/Treemap.tsx": { file: "assets/Treemap.js", name: "Treemap", imports: ["_echarts.js"] } });
    lazy["src/views/storage/StorageView.tsx"]!.dynamicImports = ["src/views/storage/Treemap.tsx"];
    const sz = (f: string) => (f === "assets/Treemap.js" ? 60_000 : size(f));
    const r = checkBudgets(lazy, sz);
    expect(r.ok).toBe(true);
    expect(r.sizes.storageOwn).toBe(113_000);
    expect(r.sizes.storage).toBe(213_000 + 60_000 + 440_000);
    expect(checkBudgets(lazy, (f) => (f === "assets/Treemap.js" ? 70_000 : size(f))).ok).toBe(false);
  });
  it("fails when /storage would fetch xterm or the System view, or / the Storage chunk", () => {
    const a = manifest();
    a["src/views/storage/StorageView.tsx"]!.imports!.push("_xterm.js");
    expect(checkBudgets(a, size).lines.some((l) => l.startsWith("FAIL /storage fetches no xterm"))).toBe(true);
    const b = manifest();
    b["src/views/storage/StorageView.tsx"]!.imports!.push("src/views/system/SystemView.tsx");
    expect(checkBudgets(b, size).ok).toBe(false);
    const c = manifest();
    c["index.html"]!.imports!.push("src/views/storage/StorageView.tsx");
    expect(checkBudgets(c, size).lines).toContain("FAIL / fetches the Storage chunk");
    const d = manifest();
    delete d["src/views/storage/StorageView.tsx"];
    expect(checkBudgets(d, size).ok).toBe(false);
  });

  it("checks the /projects and /files budgets (D62)", () => {
    // Over budget: own chunks, editor core, markdown.
    expect(checkBudgets(manifest(), (f) => (f === "assets/FilesView.js" ? 71_000 : size(f))).lines.some((l) => l.startsWith("FAIL Projects + Files chunks"))).toBe(true);
    expect(checkBudgets(manifest(), (f) => (f === "assets/codemirror.js" ? 451_000 : size(f))).lines.some((l) => l.startsWith("FAIL editor core"))).toBe(true);
    expect(checkBudgets(manifest(), (f) => (f === "assets/markdown.js" ? 121_000 : size(f))).lines.some((l) => l.startsWith("FAIL markdown chunk"))).toBe(true);
    // The lazily imported markdown and editor chunks do not count as "own" chunks.
    expect(checkBudgets(manifest(), size).sizes.projectsFilesOwn).toBe(85_000);
  });
  it("fails when /files or /projects would fetch CodeMirror, xterm or ECharts up front", () => {
    const a = manifest();
    a["src/views/files/FilesView.tsx"]!.imports!.push("_codemirror.js");
    expect(checkBudgets(a, size).lines.some((l) => l.startsWith("FAIL /files fetches no xterm, ECharts, CodeMirror"))).toBe(true);
    const b = manifest();
    b["_shared.js"]!.imports!.push("_xterm.js");
    const rb = checkBudgets(b, size);
    expect(rb.lines.some((l) => l.startsWith("FAIL /projects"))).toBe(true);
    expect(rb.lines.some((l) => l.startsWith("FAIL /files"))).toBe(true);
    const c = manifest();
    c["src/views/projects/ProjectsView.tsx"]!.imports!.push("_echarts.js");
    expect(checkBudgets(c, size).lines.some((l) => l.startsWith("FAIL /projects"))).toBe(true);
    const d = manifest();
    d["index.html"]!.imports!.push("src/views/files/FilesView.tsx");
    expect(checkBudgets(d, size).lines).toContain("FAIL / fetches the FilesView chunk");
    const e = manifest();
    delete e["_markdown.js"];
    expect(checkBudgets(e, size).lines[0]).toMatch(/FAIL manifest is missing markdown/);
  });
});

describe("viewer budgets", () => {
  const viewers = ["video", "pdf", "convert", "docx", "sheet", "table", "tiff", "heic", "html"];
  const withViewers = (): Manifest => {
    const m = manifest();
    for (const v of viewers) m[`src/views/files/${v}.tsx`] = { file: `assets/${v}-abc.js`, name: v, isDynamicEntry: true, imports: ["index.html", "_react.js", "_shared.js", "_extra.js"] };
    m["_extra.js"] = { file: "assets/extra-abc.js", name: "extra" };
    m["src/views/files/FilesView.tsx"]!.dynamicImports!.push(...viewers.map((v) => `src/views/files/${v}.tsx`));
    return m;
  };
  const assets = ["assets/docx.worker-A1.js", "assets/sheet.worker-B2.js", "assets/table.worker-C3.js", "assets/tiff.worker-D4.js", "assets/heic.worker-E5.js", "assets/libheif-F6.wasm", "assets/index.css"];
  const vsize = (f: string) => (f.endsWith("-abc.js") ? 2_000 : f.includes(".worker-") ? 5_000 : f.endsWith(".wasm") ? 1_000_000 : size(f));

  it("passes, counting only what /files does not already fetch", () => {
    const r = checkViewerBudgets(withViewers(), vsize, assets);
    expect(r.ok).toBe(true);
    expect(r.lines).toContain("ok   video viewer 4.00 kB ≤ 25.00 kB (2 files beyond /files)");
    expect(r.lines.some((l) => l.startsWith("ok   libheif.wasm 1000.00 kB"))).toBe(true);
    expect(r.lines).toHaveLength(15);
  });
  it("fails over budget, on a missing or doubled name, and on a missing or doubled worker", () => {
    expect(checkViewerBudgets(withViewers(), (f) => (f === "assets/video-abc.js" ? 24_000 : vsize(f)), assets).lines).toContain("FAIL video viewer 26.00 kB ≤ 25.00 kB (2 files beyond /files)");
    expect(checkViewerBudgets(withViewers(), (f) => (f === "assets/tiff.worker-D4.js" ? 156_000 : vsize(f)), assets).ok).toBe(false);
    const a = withViewers();
    delete a["src/views/files/pdf.tsx"];
    expect(checkViewerBudgets(a, vsize, assets).lines).toContain('FAIL viewer chunk "pdf": no chunk carries the name');
    const b = withViewers();
    b["_other.js"] = { file: "assets/video-def.js", name: "video" };
    expect(checkViewerBudgets(b, vsize, assets).lines).toContain('FAIL viewer chunk "video": 2 chunks carry the name');
    expect(checkViewerBudgets(withViewers(), vsize, assets.filter((f) => !f.endsWith(".wasm"))).lines).toContain("FAIL libheif.wasm: no file matches in dist/assets");
    expect(checkViewerBudgets(withViewers(), vsize, [...assets, "assets/table.worker-Z9.js"]).ok).toBe(false);
  });
  it("fails when /files would fetch a viewer before a file is opened", () => {
    const m = withViewers();
    m["src/views/files/FilesView.tsx"]!.imports!.push("src/views/files/sheet.tsx");
    expect(checkViewerBudgets(m, vsize, assets).lines).toContain("FAIL /, /projects or /files fetches the sheet viewer before a file is opened");
  });
  it("fails when / (the Sessions view and its static imports) would fetch a viewer", () => {
    const m = withViewers();
    m["_Sessions.js"]!.imports!.push("_bridge.js");
    m["_bridge.js"] = { file: "assets/bridge.js", imports: ["src/views/files/html.tsx"] };
    expect(checkViewerBudgets(m, vsize, assets).lines).toContain("FAIL /, /projects or /files fetches the html viewer before a file is opened");
    const n = withViewers();
    delete n["_Sessions.js"];
    expect(checkViewerBudgets(n, vsize, assets).lines[0]).toMatch(/FAIL manifest is missing .*SessionsView/);
  });
});
