import {
  DndContext, KeyboardSensor, MouseSensor, TouchSensor, closestCenter, useSensor, useSensors, type DragEndEvent,
} from "@dnd-kit/core";
import { SortableContext, rectSortingStrategy, sortableKeyboardCoordinates, verticalListSortingStrategy } from "@dnd-kit/sortable";
import { moveCard, sizeOf, type Layout } from "../state/layout";
import type { Model } from "../state/model";
import { useApp } from "./context";
import { PaneCard } from "./PaneCard";

export function Wall({ ids, model, layout }: { ids: string[]; model: Model; layout: Layout }) {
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

  return (
    <DndContext sensors={sensors} collisionDetection={closestCenter} onDragEnd={onDragEnd}>
      <SortableContext items={ids} strategy={isGrid ? rectSortingStrategy : verticalListSortingStrategy}>
        <div
          className={isGrid ? "grid items-start" : "flex flex-col"}
          style={isGrid ? { gridTemplateColumns: `repeat(${grid.cols}, minmax(0, 1fr))`, gap: grid.gap } : { gap: grid.gap }}
        >
          {ids.map((id) => {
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
    </DndContext>
  );
}
