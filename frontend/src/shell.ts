// What the shell (App.tsx) gives to the lazily loaded views.
import { createContext, useContext } from "react";
import type { HealthInfo } from "./hooks/useHealth";

export type ShellCtx = {
  /** Effective theme (true = dark), for charts that cannot use Tailwind classes. */
  dark: boolean;
  health: HealthInfo & { recheck: () => void };
  /** Header slots a view may portal into: icon actions in the top row, a toolbar row below it. */
  slots: { actions: HTMLElement | null; toolbar: HTMLElement | null };
  /** True on phone widths (< 640 px): the top row has room for the tabs only. */
  narrow: boolean;
};

export const Shell = createContext<ShellCtx | null>(null);

export function useShell(): ShellCtx {
  const c = useContext(Shell);
  if (!c) throw new Error("Shell context missing");
  return c;
}
