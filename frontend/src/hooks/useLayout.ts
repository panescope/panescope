import { useCallback, useEffect, useRef, useState } from "react";
import { loadLayout, reconcile, saveLayout, type Layout } from "../state/layout";
import { useThemeChoice } from "../state/theme";

/** Layout state persisted to localStorage (debounced), reconciled with live pane ids. */
export function useLayout(paneIds: string[], loaded: boolean, inScope?: (id: string) => boolean) {
  const [layout, setLayout] = useState<Layout>(() => loadLayout());
  const saveTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const first = useRef(true);

  useEffect(() => {
    if (first.current) {
      first.current = false;
      return;
    }
    if (saveTimer.current) clearTimeout(saveTimer.current);
    saveTimer.current = setTimeout(() => saveLayout(layout), 250);
  }, [layout]);

  useEffect(() => {
    if (!loaded) return;
    setLayout((l) => reconcile(l, paneIds, inScope));
  }, [paneIds, loaded]);

  // The theme is owned by the shell (state/theme.ts); keep the persisted copy in step.
  const theme = useThemeChoice();
  useEffect(() => {
    setLayout((l) => (l.theme === theme ? l : { ...l, theme }));
  }, [theme]);

  const update = useCallback((fn: (l: Layout) => Layout) => setLayout(fn), []);
  return [layout, update] as const;
}
