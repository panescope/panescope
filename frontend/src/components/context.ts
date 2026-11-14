import { createContext, useContext } from "react";
import type { PaneStreams } from "../state/streams";
import type { ViewportWatcher, VisibleSet } from "../state/viewport";
import type { Layout, Mode } from "../state/layout";
import type { DialogSpec } from "./Dialogs";

export type AppCtx = {
  streams: PaneStreams;
  watcher: ViewportWatcher;
  visible: VisibleSet;
  mode: Mode;
  previewZoom: boolean;
  updateLayout: (fn: (l: Layout) => Layout) => void;
  openTerminal: (paneId: string) => void;
  openDialog: (d: DialogSpec) => void;
  grid: { cols: number; colWidth: number; gap: number };
};

export const Ctx = createContext<AppCtx | null>(null);

export function useApp(): AppCtx {
  const c = useContext(Ctx);
  if (!c) throw new Error("AppCtx missing");
  return c;
}
