// `npm run size`: D36 budgets over the last `npm run build` (dist/.vite/manifest.json), and the file
// viewers' chunks and workers (workers are not in the manifest: found by name in dist/assets).
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";
import { checkBudgets, checkViewerBudgets, type Manifest } from "../src/lib/sizeBudget";

const dist = join(process.cwd(), "dist");
let manifest: Manifest;
try {
  manifest = JSON.parse(readFileSync(join(dist, ".vite", "manifest.json"), "utf8")) as Manifest;
} catch {
  console.error("dist/.vite/manifest.json not found: run `npm run build` first");
  process.exit(2);
}
const size = (f: string) => statSync(join(dist, f)).size;
const r = checkBudgets(manifest, size);
const v = checkViewerBudgets(manifest, size, readdirSync(join(dist, "assets")).map((f) => `assets/${f}`));
for (const l of [...r.lines, ...v.lines]) console.log(l);
process.exit(r.ok && v.ok ? 0 : 1);
