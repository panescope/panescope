import { useEffect, useRef, useState } from "react";

/** Minimal popover menu: closes on outside click, Esc, or item click. */
export function Menu({
  button,
  label,
  children,
  align = "right",
  buttonClass,
  className = "",
}: {
  button: React.ReactNode;
  label: string;
  children: (close: () => void) => React.ReactNode;
  align?: "left" | "right";
  /** Replaces the square icon button's classes (a button with text). */
  buttonClass?: string;
  /** Added to the box around the button. */
  className?: string;
}) {
  const [open, setOpen] = useState(false);
  const [up, setUp] = useState(false);
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    const onDown = (e: Event) => {
      if (!ref.current?.contains(e.target as Node)) setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    document.addEventListener("pointerdown", onDown, true);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("pointerdown", onDown, true);
      document.removeEventListener("keydown", onKey);
    };
  }, [open]);
  return (
    <div ref={ref} className={"relative " + className} onClick={(e) => e.stopPropagation()}>
      <button
        type="button"
        aria-label={label}
        title={label}
        aria-haspopup="menu"
        aria-expanded={open}
        onClick={(e) => {
          const r = (e.currentTarget as HTMLElement).getBoundingClientRect();
          setUp(window.innerHeight - r.bottom < 320 && r.top > 320);
          setOpen((o) => !o);
        }}
        className={buttonClass ?? "inline-flex h-8 w-8 items-center justify-center rounded-md text-slate-500 hover:bg-slate-100 dark:hover:bg-slate-800"}
      >
        {button}
      </button>
      {open && (
        <div
          role="menu"
          className={
            "absolute z-30 min-w-[13rem] rounded-lg border border-slate-200 bg-white py-1 text-sm shadow-xl dark:border-slate-700 dark:bg-slate-900 " +
            (align === "right" ? "right-0 " : "left-0 ") +
            (up ? "bottom-full mb-1" : "top-full mt-1")
          }
        >
          {children(() => setOpen(false))}
        </div>
      )}
    </div>
  );
}

export function MenuItem({
  onClick,
  children,
  danger,
  icon,
}: {
  onClick: () => void;
  children: React.ReactNode;
  danger?: boolean;
  icon?: React.ReactNode;
}) {
  return (
    <button
      type="button"
      role="menuitem"
      onClick={onClick}
      className={
        "flex w-full items-center gap-2 px-3 py-2 text-left hover:bg-slate-100 dark:hover:bg-slate-800 " +
        (danger ? "text-red-600 dark:text-red-400" : "")
      }
    >
      <span className="inline-flex w-4 justify-center opacity-80">{icon}</span>
      {children}
    </button>
  );
}

export function MenuSep() {
  return <div className="my-1 border-t border-slate-200 dark:border-slate-800" />;
}
