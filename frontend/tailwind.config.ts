import type { Config } from "tailwindcss";

// System fonts only: no runtime font requests (no CDN).
export default {
  content: ["./index.html", "./src/**/*.{ts,tsx}"],
  darkMode: "class",
  theme: {
    extend: {
      fontFamily: {
        sans: ["ui-sans-serif", "system-ui", "-apple-system", '"Segoe UI"', "Roboto", "Arial", "sans-serif"],
        mono: ["ui-monospace", "SFMono-Regular", '"DejaVu Sans Mono"', "Menlo", "Consolas", '"Liberation Mono"', "monospace"],
      },
      keyframes: {
        "wait-pulse": {
          "0%, 100%": { boxShadow: "0 0 0 0 rgba(245, 158, 11, 0.55)" },
          "50%": { boxShadow: "0 0 0 6px rgba(245, 158, 11, 0)" },
        },
      },
      animation: {
        "wait-pulse": "wait-pulse 1.6s ease-in-out infinite",
      },
    },
  },
  plugins: [],
} satisfies Config;
