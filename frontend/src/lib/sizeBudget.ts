// D36 + D46 + D62 bundle budgets, checked over dist/.vite/manifest.json by `npm run size`
// (scripts/size.ts). Pure: the manifest and a file-size lookup go in.

export type ManifestChunk = {
  file: string;
  name?: string;
  src?: string;
  isEntry?: boolean;
  isDynamicEntry?: boolean;
  imports?: string[];
  dynamicImports?: string[];
  css?: string[];
};
export type Manifest = Record<string, ManifestChunk>;

export const BUDGETS = {
  shellEntry: 150_000, // shell entry chunk, raw bytes
  rootTotal: 1_000_000, // all JS fetched for / (P27: 1 MB; was 559 kB under D62)
  echarts: 450_000, // ECharts chunk
  storageOwn: 120_000, // D46: JS /storage fetches beyond the shell, without the shared ECharts chunk
  projectsFilesOwn: 120_000, // D62: Projects + Files chunks beyond the shell (markdown and editor chunks excluded)
  editorCore: 450_000, // D62: the CodeMirror core chunk (languages separate)
  markdown: 120_000, // D62: markdown-it chunk
} as const;

/** Keys of a chunk and everything it imports statically (what the browser fetches with it). */
export function staticClosure(m: Manifest, key: string): Set<string> {
  const out = new Set<string>();
  const walk = (k: string) => {
    if (out.has(k) || !m[k]) return;
    out.add(k);
    for (const i of m[k]!.imports ?? []) walk(i);
  };
  walk(key);
  return out;
}

export function findKey(m: Manifest, pred: (c: ManifestChunk, key: string) => boolean): string | null {
  for (const [k, c] of Object.entries(m)) if (pred(c, k)) return k;
  return null;
}

const isJs = (f: string) => f.endsWith(".js");

export type BudgetReport = {
  ok: boolean;
  lines: string[];
  sizes: {
    shellEntry: number;
    shellTotal: number;
    root: number;
    system: number;
    echarts: number;
    storage: number;
    storageOwn: number;
    projects: number;
    files: number;
    projectsFilesOwn: number;
    editor: number;
    markdown: number;
  };
};

const ZERO = { shellEntry: 0, shellTotal: 0, root: 0, system: 0, echarts: 0, storage: 0, storageOwn: 0, projects: 0, files: 0, projectsFilesOwn: 0, editor: 0, markdown: 0 };

/** Check every D36 budget; `size(file)` returns the raw byte size of a dist file. */
export function checkBudgets(m: Manifest, size: (file: string) => number): BudgetReport {
  const lines: string[] = [];
  let ok = true;
  const fail = (msg: string) => {
    ok = false;
    lines.push(`FAIL ${msg}`);
  };
  const pass = (msg: string) => lines.push(`ok   ${msg}`);
  const kb = (n: number) => `${(n / 1000).toFixed(2)} kB`;

  const entry = findKey(m, (c) => !!c.isEntry);
  const sessions = findKey(m, (c) => c.name === "SessionsView");
  const system = findKey(m, (c) => c.name === "SystemView");
  const storage = findKey(m, (c) => c.name === "StorageView");
  const echarts = findKey(m, (c) => c.name === "echarts");
  const projects = findKey(m, (c) => c.name === "ProjectsView");
  const files = findKey(m, (c) => c.name === "FilesView");
  const editor = findKey(m, (c) => c.name === "codemirror");
  const markdown = findKey(m, (c) => c.name === "markdown");
  const missing = [
    !entry && "the entry",
    !sessions && "SessionsView",
    !system && "SystemView",
    !storage && "StorageView",
    !projects && "ProjectsView",
    !files && "FilesView",
    !editor && "codemirror",
    !markdown && "markdown",
  ].filter(Boolean);
  if (!entry || !sessions || !system || !storage || !projects || !files || !editor || !markdown) {
    fail(`manifest is missing ${missing.join(", ")}`);
    return { ok, lines, sizes: ZERO };
  }
  const total = (keys: Set<string>) => [...keys].map((k) => m[k]!.file).filter(isJs).reduce((a, f) => a + size(f), 0);
  const shell = staticClosure(m, entry);
  const root = new Set([...shell, ...staticClosure(m, sessions)]);
  const sys = new Set([...shell, ...staticClosure(m, system)]);
  // /storage: its static closure plus the chunks it imports lazily (fetched on use).
  const stoKeys = staticClosure(m, storage);
  for (const k of [...stoKeys]) if (!shell.has(k)) for (const d of m[k]!.dynamicImports ?? []) staticClosure(m, d).forEach((x) => stoKeys.add(x));
  const sto = new Set([...shell, ...stoKeys]);
  const stoOwn = new Set([...sto].filter((k) => !shell.has(k) && k !== echarts));

  // /projects and /files (D62): what they fetch before any file is opened = static closures.
  const proj = new Set([...shell, ...staticClosure(m, projects)]);
  const fil = new Set([...shell, ...staticClosure(m, files)]);
  const pfOwn = new Set([...proj, ...fil].filter((k) => !shell.has(k) && k !== editor && k !== markdown));

  const sizes = {
    shellEntry: size(m[entry]!.file),
    shellTotal: total(shell),
    root: total(root),
    system: total(sys),
    echarts: echarts ? size(m[echarts]!.file) : 0,
    storage: total(sto),
    storageOwn: total(stoOwn),
    projects: total(proj),
    files: total(fil),
    projectsFilesOwn: total(pfOwn),
    editor: size(m[editor]!.file),
    markdown: size(m[markdown]!.file),
  };

  (sizes.shellEntry <= BUDGETS.shellEntry ? pass : fail)(`shell entry chunk ${kb(sizes.shellEntry)} ≤ ${kb(BUDGETS.shellEntry)} (${m[entry]!.file}; with its static imports ${kb(sizes.shellTotal)})`);
  (sizes.root <= BUDGETS.rootTotal ? pass : fail)(`JS fetched for / ${kb(sizes.root)} ≤ ${kb(BUDGETS.rootTotal)}`);
  const xterm = [...sys].filter((k) => m[k]!.name === "xterm" || /xterm/i.test(m[k]!.file) || /@xterm\//.test(m[k]!.src ?? ""));
  (xterm.length === 0 ? pass : fail)(`/system fetches no xterm (${kb(sizes.system)} total)${xterm.length ? `: ${xterm.map((k) => m[k]!.file).join(", ")}` : ""}`);
  if (!echarts) fail("no chunk named echarts");
  else (sizes.echarts <= BUDGETS.echarts ? pass : fail)(`ECharts chunk ${kb(sizes.echarts)} ≤ ${kb(BUDGETS.echarts)}`);
  if (echarts && root.has(echarts)) fail("/ fetches the ECharts chunk");
  if (root.has(storage)) fail("/ fetches the Storage chunk");
  const isXterm = (k: string) => m[k]!.name === "xterm" || /xterm/i.test(m[k]!.file) || /@xterm\//.test(m[k]!.src ?? "");
  const bad = [...sto].filter((k) => isXterm(k) || k === system || k === sessions);
  (bad.length === 0 ? pass : fail)(`/storage fetches no xterm, System or Sessions chunk (${kb(sizes.storage)} total${echarts && sto.has(echarts) ? ", incl. ECharts" : ", no ECharts"})${bad.length ? `: ${bad.map((k) => m[k]!.file).join(", ")}` : ""}`);
  (sizes.storageOwn <= BUDGETS.storageOwn ? pass : fail)(`Storage chunks without the shell and ECharts ${kb(sizes.storageOwn)} ≤ ${kb(BUDGETS.storageOwn)} (${[...stoOwn].map((k) => m[k]!.file).join(", ")})`);

  // D62: Projects + Files.
  for (const k of [projects, files, editor, markdown]) if (root.has(k)) fail(`/ fetches the ${m[k]!.name} chunk`);
  const heavy = (k: string) => isXterm(k) || k === echarts || k === editor || k === system || k === sessions;
  for (const [label, keys] of [["/projects", proj], ["/files", fil]] as const) {
    const b = [...keys].filter(heavy);
    (b.length === 0 ? pass : fail)(`${label} fetches no xterm, ECharts, CodeMirror, System or Sessions chunk before a file is opened (${kb(label === "/projects" ? sizes.projects : sizes.files)} total)${b.length ? `: ${b.map((k) => m[k]!.file).join(", ")}` : ""}`);
  }
  (sizes.projectsFilesOwn <= BUDGETS.projectsFilesOwn ? pass : fail)(`Projects + Files chunks without the shell ${kb(sizes.projectsFilesOwn)} ≤ ${kb(BUDGETS.projectsFilesOwn)} (${pfOwn.size} files)`);
  (sizes.editor <= BUDGETS.editorCore ? pass : fail)(`editor core chunk ${kb(sizes.editor)} ≤ ${kb(BUDGETS.editorCore)} (${m[editor]!.file})`);
  (sizes.markdown <= BUDGETS.markdown ? pass : fail)(`markdown chunk ${kb(sizes.markdown)} ≤ ${kb(BUDGETS.markdown)} (${m[markdown]!.file})`);
  return { ok, lines, sizes };
}
