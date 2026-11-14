import { useEffect, useState } from "react";
import type { Theme } from "../state/layout";

const mq: MediaQueryList | null =
  typeof window !== "undefined" && window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;

/** Applies the theme to <html class="dark">; follows the system when theme = "system". */
export function useTheme(theme: Theme): boolean {
  const [sysDark, setSysDark] = useState(() => mq?.matches ?? true);
  useEffect(() => {
    if (!mq) return;
    const fn = (e: MediaQueryListEvent) => setSysDark(e.matches);
    mq.addEventListener("change", fn);
    return () => mq.removeEventListener("change", fn);
  }, []);
  const dark = theme === "dark" || (theme === "system" && sysDark);
  useEffect(() => {
    document.documentElement.classList.toggle("dark", dark);
  }, [dark]);
  return dark;
}
