import {
  DndContext, KeyboardSensor, MouseSensor, TouchSensor, closestCenter, useSensor, useSensors, type DragEndEvent,
} from "@dnd-kit/core";
import { SortableContext, rectSortingStrategy, sortableKeyboardCoordinates, verticalListSortingStrategy } from "@dnd-kit/sortable";
import { moveCard, sizeOf, type Layout } from "../state/layout";
import type { Model } from "../state/model";
import { useApp } from "./context";
import { PaneCard } from "./PaneCard";
import { DefaultBadge } from "./ServerPicker";

export type WallGroup = { server: string; isDefault: boolean; ids: string[] };

/** The cards; with ``groups`` (All servers) under one heading per tmux server. */
export function Wall({ ids, model, layout, groups }: { ids: string[]; model: Model; layout: Layout; groups?: WallGroup[] }) {
  const { updateLayout, grid } = useApp();
  const sensors = useSensors(
    useSensor(MouseSensor, { activationConstraint: { distance: 4 } }),
    // Long-press on the grip on touch; a plain swipe still scrolls the page.
    useSensor(TouchSensor, { activationConstraint: { delay: 200, tolerance: 8 } }),
    useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates }),
  );
  const onDragEnd = (e: DragEndEvent) => {
    if (!e.over) return;
    const a = String(e.active.id);
    const o = String(e.over.id);
    if (a !== o) updateLayout((l) => moveCard(l, a, o));
  };
  const pinned = new Set(layout.pinned);
  const attachedBySession = new Map(model.sessions.map((s) => [s.id, s.attached]));
  const isGrid = layout.mode === "grid";

  const cards = (list: string[]) => (
    <SortableContext items={list} strategy={isGrid ? rectSortingStrategy : verticalListSortingStrategy}>
      <div
        className={isGrid ? "grid items-start" : "flex flex-col"}
        style={isGrid ? { gridTemplateColumns: `repeat(${grid.cols}, minmax(0, 1fr))`, gap: grid.gap } : { gap: grid.gap }}
      >
        {list.map((id) => {
          const pane = model.panes[id];
          if (!pane) return null;
          const ref = model.refs[id];
          return (
            <PaneCard
              key={id}
              id={id}
              pane={pane}
              paneRef={ref}
              pinned={pinned.has(id)}
              size={sizeOf(layout, id)}
              attached={ref ? attachedBySession.get(ref.sessionId) ?? 0 : 0}
              clockOffset={model.clockOffset}
            />
          );
        })}
      </div>
    </SortableContext>
  );

  return (
    <DndContext sensors={sensors} collisionDetection={closestCenter} onDragEnd={onDragEnd}>
      {groups ? (
        <div className="flex flex-col gap-4">
          {groups.map((g) => (
            <section key={g.server} aria-label={`tmux server ${g.server}`} data-server-group={g.server}>
              <h2 className="mb-2 flex items-center gap-2 text-sm font-semibold text-slate-700 dark:text-slate-300">
                <span className="font-mono">{g.server}</span>
                {g.isDefault && <DefaultBadge />}
                <span className="text-xs font-normal text-slate-500">
                  {g.ids.length} pane{g.ids.length === 1 ? "" : "s"}
                </span>
              </h2>
              {cards(g.ids)}
            </section>
          ))}
        </div>
      ) : (
        cards(ids)
      )}
    </DndContext>
  );
}
