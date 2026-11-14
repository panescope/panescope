/// <reference types="vitest" />
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import type {} from "./src/test/deny"; // the ProvidedContext keys below

// Tests only: the private deny list for src/*Privacy.test.ts (src/test/deny.ts). Absent in a
// public checkout, where those scans skip; any other read error fails the run.
const DENY_FILE = process.env.PANESCOPE_DENY_FILE || fileURLToPath(new URL("../deploy/secrets/deny-patterns.txt", import.meta.url));
// Exact values a pattern matches that may stand anyway: deny-allow.txt beside the deny file, optional.
const ALLOW_FILE = join(dirname(DENY_FILE), "deny-allow.txt");
function readIfThere(file: string): string | null {
  if (!process.env.VITEST) return null;
  try {
    return readFileSync(file, "utf8");
  } catch (e) {
    if ((e as NodeJS.ErrnoException).code === "ENOENT") return null;
    throw e;
  }
}

// Dev: the browser talks to Vite on 127.0.0.1:5173 (same origin), Vite proxies
// /api and /ws to a dev backend on 127.0.0.1:8768 and injects X-Panescope-Secret,
// playing the reverse proxy's role (D8). The secret is read from the dev server's
// environment here, in the proxy config only — it is never `define`d and never
// reaches the bundle. Start the backend with
//   PANESCOPE_ALLOWED_ORIGIN=http://127.0.0.1:5173
// so the Origin check passes for websockets and mutating REST (D24).
const BACKEND = process.env.PANESCOPE_DEV_BACKEND ?? "http://127.0.0.1:8768";
const SECRET = process.env.PANESCOPE_SECRET ?? "";
const devHeaders: Record<string, string> = SECRET
  ? { "X-Panescope-Secret": SECRET, "X-Auth-Email": "dev@localhost" }
  : {};

export default defineConfig({
  plugins: [react()],
  // Legal comments are kept, but moved to the end of each chunk, where esbuild
  // de-duplicates them: lucide-react repeats the same ISC banner for every icon
  // module (~190 bytes each), so a chunk now carries it once (D62 budget).
  esbuild: { legalComments: "eof" },
  server: {
    host: "127.0.0.1",
    port: 5173,
    strictPort: true,
    proxy: {
      "/api": { target: BACKEND, changeOrigin: false, headers: devHeaders },
      "/ws": { target: BACKEND, changeOrigin: false, ws: true, headers: devHeaders },
    },
  },
  build: {
    outDir: "dist",
    assetsDir: "assets",
    sourcemap: false,
    chunkSizeWarningLimit: 900,
    // .vite/manifest.json: read by `npm run size` (D36 budgets).
    manifest: true,
    rollupOptions: {
      output: {
        // Named vendor chunks: the size check (D36) tells xterm and ECharts apart by
        // name; React is its own long-cached chunk next to the shell entry.
        manualChunks(id) {
          if (id.includes("node_modules/@xterm/xterm/")) return "xterm";
          if (/node_modules\/(react|react-dom|scheduler)\//.test(id)) return "react";
          if (id.includes("node_modules/echarts/") || id.includes("node_modules/zrender/")) return "echarts";
          // D62: the editor core (languages and the merge view stay in their own chunks).
          if (/node_modules\/(@codemirror\/(state|view|commands|language|search)|@lezer\/(common|highlight|lr)|style-mod|w3c-keyname|crelt)\//.test(id)) return "codemirror";
          if (/node_modules\/(markdown-it|linkify-it|mdurl|uc\.micro|entities|punycode\.js)\//.test(id)) return "markdown";
          return undefined;
        },
      },
    },
  },
  test: {
    environment: "jsdom",
    globals: true,
    include: ["src/**/*.test.ts", "src/**/*.test.tsx"],
    provide: { denyFile: DENY_FILE, denyText: readIfThere(DENY_FILE), denyAllowText: readIfThere(ALLOW_FILE) },
  },
});
