import { useEffect, useId, useRef, useState } from "react";
import { api } from "../api/client";

const DEBOUNCE_MS = 150;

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
  const [dirs, setDirs] = useState<{ for: string; list: string[] }>({ for: "", list: [] });
  const [active, setActive] = useState(-1);
  const [open, setOpen] = useState(false);
  const seq = useRef(0);
  const typed = value.trim();

  useEffect(() => {
    if (!typed || !open) return;
    const n = ++seq.current;
    const t = setTimeout(() => {
      api.sessionDirs(typed).then(
        (r) => n === seq.current && setDirs({ for: typed, list: Array.isArray(r?.dirs) ? r.dirs : [] }),
        () => n === seq.current && setDirs({ for: typed, list: [] }),
      );
    }, DEBOUNCE_MS);
    return () => clearTimeout(t);
  }, [typed, open]);

  // An answer for an older text is never shown for the new one.
  const offers = !typed ? empty : dirs.for === typed ? dirs.list : [];
  const shown = open && offers.length > 0;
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
        onBlur={() => setOpen(false)}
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
      {shown && (
        <ul
          id={`${id}-list`}
          role="listbox"
          className="mt-1 max-h-48 overflow-y-auto rounded-md border border-slate-200 bg-white py-1 font-mono text-sm shadow-sm dark:border-slate-700 dark:bg-slate-900"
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
