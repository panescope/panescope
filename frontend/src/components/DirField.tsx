import { useEffect, useId, useRef, useState } from "react";
import { api, noAnswerDrive } from "../api/client";

const DEBOUNCE_MS = 150;
const RELEASE_MS = 1000;
const LIST_CLASS =
  "mt-1 max-h-48 overflow-y-auto rounded-md border border-slate-200 bg-white py-1 font-mono text-sm shadow-sm dark:border-slate-700 dark:bg-slate-900";

/**
 * The working-directory field of the new-session dialog. While it is empty it offers ``empty`` (the
 * project paths); otherwise the folders under what is typed, from ``GET /api/sessions/dirs``, which offers
 * only what the create call would accept. Arrows move, Tab or Enter completes (``<folder>/``, so the next
 * level follows), Escape closes the list, a tap completes on the phone.
 */
export function DirField({
  inputId,
  value,
  onChange,
  empty,
}: {
  inputId: string;
  value: string;
  onChange: (v: string) => void;
  empty: string[];
}) {
  const id = useId();
  // drive: the typed folder is on a drive that does not answer (a 503 naming it)
  const [dirs, setDirs] = useState<{ for: string; list: string[]; drive?: string | null }>({ for: "", list: [] });
  const [active, setActive] = useState(-1);
  const [open, setOpen] = useState(false);
  // A press elsewhere (Cancel, Create) closes the list on its way down; the list's room is kept, hidden,
  // until the press's click, so the button under the pointer does not move away before it.
  const [held, setHeld] = useState(false);
  const pressing = useRef(false);
  const seq = useRef(0);
  const typed = value.trim();

  useEffect(() => {
    // A press lasts until the click that follows its release, not until the release: on touch the
    // browser sends pointerup first and only then the mousedown that takes the focus from the field.
    // A release with no click after it (the finger moved away) ends the press after RELEASE_MS.
    let timer: ReturnType<typeof setTimeout> | undefined;
    const end = () => {
      clearTimeout(timer);
      timer = undefined;
      pressing.current = false;
      setHeld(false);
    };
    const down = () => {
      clearTimeout(timer);
      timer = undefined;
      pressing.current = true;
    };
    const up = () => {
      clearTimeout(timer);
      timer = setTimeout(end, RELEASE_MS);
    };
    const click = () => {
      if (!pressing.current) return;
      clearTimeout(timer);
      timer = setTimeout(end, 0); // after the click has reached its target
    };
    window.addEventListener("pointerdown", down, true);
    window.addEventListener("pointerup", up, true);
    window.addEventListener("pointercancel", end, true);
    window.addEventListener("click", click, true);
    return () => {
      clearTimeout(timer);
      window.removeEventListener("pointerdown", down, true);
      window.removeEventListener("pointerup", up, true);
      window.removeEventListener("pointercancel", end, true);
      window.removeEventListener("click", click, true);
    };
  }, []);

  useEffect(() => {
    if (!typed || !open) return;
    const n = ++seq.current;
    const t = setTimeout(() => {
      api.sessionDirs(typed).then(
        (r) => n === seq.current && setDirs({ for: typed, list: Array.isArray(r?.dirs) ? r.dirs : [] }),
        (e) => n === seq.current && setDirs({ for: typed, list: [], drive: noAnswerDrive(e) }),
      );
    }, DEBOUNCE_MS);
    return () => clearTimeout(t);
  }, [typed, open]);

  // An answer for an older text is never shown for the new one.
  const offers = !typed ? empty : dirs.for === typed ? dirs.list : [];
  const shown = open && offers.length > 0;
  const kept = !open && held && offers.length > 0;
  const pick = (p: string) => {
    onChange(typed ? p + "/" : p);
    setActive(-1);
    if (!typed) setOpen(false); // a project path is a whole answer; a folder leads to the next level
  };

  function onKey(e: React.KeyboardEvent<HTMLInputElement>) {
    if (!shown) return;
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      const d = e.key === "ArrowDown" ? 1 : -1;
      const n = offers.length + 1; // the field itself (-1) and each offer
      setActive((a) => ((((a + 1 + d) % n) + n) % n) - 1);
    } else if ((e.key === "Tab" && !e.shiftKey) || (e.key === "Enter" && active >= 0)) {
      e.preventDefault();
      pick(offers[Math.max(active, 0)]!);
    } else if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation(); // the list closes, not the dialog
      setOpen(false);
    }
  }

  return (
    <div>
      <input
        id={inputId}
        className="input w-full font-mono"
        value={value}
        onChange={(e) => {
          onChange(e.target.value);
          setActive(-1);
          setOpen(true);
        }}
        onFocus={() => setOpen(true)}
        onBlur={() => {
          setHeld(pressing.current);
          setOpen(false);
        }}
        onKeyDown={onKey}
        role="combobox"
        aria-expanded={shown}
        aria-controls={`${id}-list`}
        aria-autocomplete="list"
        aria-activedescendant={shown && active >= 0 ? `${id}-o${active}` : undefined}
        autoCapitalize="off"
        autoCorrect="off"
        spellCheck={false}
      />
      {typed && dirs.for === typed && dirs.drive && (
        <p className="mt-1 text-xs text-red-600 dark:text-red-400" role="status">
          The drive {dirs.drive} does not answer: no folder suggestions.
        </p>
      )}
      {kept && <ul aria-hidden="true" data-testid="dir-list-kept" className={LIST_CLASS + " invisible"}>{offers.map((p) => <li key={p} className="truncate px-2 py-1.5">{p}</li>)}</ul>}
      {shown && (
        <ul
          id={`${id}-list`}
          role="listbox"
          className={LIST_CLASS}
        >
          {offers.map((p, i) => (
            <li
              key={p}
              id={`${id}-o${i}`}
              role="option"
              aria-selected={i === active}
              // mousedown, not click: the field keeps its focus, so the list stays for the next level
              onMouseDown={(e) => {
                e.preventDefault();
                pick(p);
              }}
              className={
                "cursor-pointer truncate px-2 py-1.5 " +
                (i === active ? "bg-sky-100 text-sky-900 dark:bg-sky-900/50 dark:text-sky-100" : "hover:bg-slate-100 dark:hover:bg-slate-800")
              }
            >
              {p}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
