// `npm run size`: D36 budgets over the last `npm run build` (dist/.vite/manifest.json).
import { readFileSync, statSync } from "node:fs";
import { join } from "node:path";
import { checkBudgets, type Manifest } from "../src/lib/sizeBudget";

const dist = join(process.cwd(), "dist");
let manifest: Manifest;
try {
  manifest = JSON.parse(readFileSync(join(dist, ".vite", "manifest.json"), "utf8")) as Manifest;
} catch {
  console.error("dist/.vite/manifest.json not found: run `npm run build` first");
  process.exit(2);
}
const r = checkBudgets(manifest, (f) => statSync(join(dist, f)).size);
for (const l of r.lines) console.log(l);
process.exit(r.ok ? 0 : 1);
