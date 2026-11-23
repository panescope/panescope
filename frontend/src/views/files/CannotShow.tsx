// The viewer's "cannot show" state: what the file is, why it is not shown, in plain
// words, and the download. Shared by the viewer frame and the lazy viewers.
import type { ReactNode } from "react";
import { cannotShowText, type CannotShow } from "./filesModel";

export function Info({ title, text, action, tone }: { title: string; text: string; action?: ReactNode; tone?: "bad" }) {
  return (
    <div className="flex flex-col items-center gap-2 px-4 py-14 text-center" data-viewer-state={tone === "bad" ? "error" : "cannot-show"}>
      <p className={"text-sm font-semibold " + (tone === "bad" ? "text-red-600 dark:text-red-400" : "")}>{title}</p>
      <p className="max-w-sm text-sm text-slate-500 dark:text-slate-400">{text}</p>
      {action}
    </div>
  );
}

export function CannotShowPanel({ c, download }: { c: CannotShow; download: ReactNode }) {
  const { title, text } = cannotShowText(c);
  return <Info title={title} text={text} action={download} />;
}

/** The checkered backdrop behind a picture (shows its transparent parts). */
export const TILES =
  "bg-[length:16px_16px] [background-image:linear-gradient(45deg,rgba(148,163,184,.15)_25%,transparent_25%,transparent_75%,rgba(148,163,184,.15)_75%),linear-gradient(45deg,rgba(148,163,184,.15)_25%,transparent_25%,transparent_75%,rgba(148,163,184,.15)_75%)] [background-position:0_0,8px_8px]";

/** What every lazy viewer gets from the frame. */
export type ViewerProps = {
  rel: string;
  name: string;
  size: number | null;
  /** The frame's download button, for the viewer's own "cannot show" state. */
  download: ReactNode;
  /** Images: fit the pane (true) or the actual size. */
  fit: boolean;
  /** The viewer fell back to "cannot show" (the frame hides its view switches). */
  onFail: () => void;
  /** Where the Word and sheet viewers read the bytes from: by default the file itself (a Range request
   * on /download); a converted copy of an old Office file otherwise. */
  source?: (limit: number, signal: AbortSignal) => Promise<{ bytes: ArrayBuffer; total: number }>;
};
