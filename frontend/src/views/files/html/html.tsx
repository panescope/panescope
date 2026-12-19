// The HTML viewer, its own lazy chunk "html". The file is shown with scripts off: a frame built from
// a string (htmlModel.ts previewDoc) with an empty sandbox and its own CSP, nothing fetched. Run opens
// it in a tab of its own (GET /api/files/html/run, backend files/html.py): its scripts run there in
// an opaque origin that the panel's API refuses, with the network blocked except WebRTC (no CSP closes
// WebRTC, and Chrome resolves a frame's address before frame-src blocks it, so a hostile file can still
// reach outside servers through WebRTC and leak a name lookup). When the file names
// outside addresses, Run first shows them, and only "Accept and run" opens the tab with the network
// allowed. A script that never ends stalls that tab, not this one.
import { useEffect, useMemo, useState, type ReactNode } from "react";
import { Globe, Play, ShieldAlert } from "lucide-react";
import { fileErrorText } from "../../../api/files";
import { readJson } from "../../../api/client";
import { transport } from "../../../api/transport";
import { Modal } from "../../../components/Modal";
import { NotPassed } from "../../../components/Machines";
import { pageMachine } from "../../../api/address";
import { formatBytes } from "../../../lib/format";
import { Info } from "../CannotShow";
import { hostsPath, previewDoc, readHosts, RUN_MAX, runHref, type Hosts } from "./htmlModel";

type Props = {
  rel: string;
  name: string;
  /** The file's text; null when the text route refused it (`why`: too large, or not UTF-8 text). */
  text: string | null;
  why: "too-large" | "binary" | null;
  size: number | null;
  download: ReactNode;
};

type Check = { s: "checking" } | { s: "ready"; h: Hosts } | { s: "error"; text: string };

const LINK = "btn h-8 shrink-0 px-2 text-xs";

export default function HtmlViewer({ rel, name, text, why, size, download }: Props) {
  const [check, setCheck] = useState<Check>({ s: "checking" });
  const [warn, setWarn] = useState(false);
  const mock = transport().mock;
  const tooLarge = size != null && size > RUN_MAX;
  const remote = pageMachine() !== null; // Run needs its own isolated origin: not passed through a hub

  useEffect(() => {
    if (mock || tooLarge || remote) return;
    let stop = false;
    setCheck({ s: "checking" });
    transport()
      .fetch(hostsPath(rel))
      .then((r) => readJson<unknown>(r))
      .then(
        (b) => {
          const h = readHosts(b);
          if (!stop) setCheck(h ? { s: "ready", h } : { s: "error", text: "The server's answer was not readable." });
        },
        (e) => !stop && setCheck({ s: "error", text: fileErrorText(e) }),
      );
    return () => {
      stop = true;
    };
  }, [rel, mock, tooLarge, remote]);

  const doc = useMemo(() => (text == null ? null : previewDoc(text)), [text]);
  const hosts = check.s === "ready" ? check.h : null;
  const open = (net: boolean, label: string, primary = false) => (
    <a className={(primary ? "btn-primary " : "btn ") + "h-8 shrink-0 px-2 text-xs"} href={runHref(rel, net)} target="_blank" rel="noopener noreferrer" onClick={() => setWarn(false)} data-run={net ? "net" : "offline"}>
      {net ? <Globe size={14} /> : <Play size={14} />} {label}
    </a>
  );

  const run = mock ? null : remote ? (
    <NotPassed what="Run" />
  ) : tooLarge ? (
    <span className="text-xs text-slate-500">Run: files up to {formatBytes(RUN_MAX)}</span>
  ) : check.s === "checking" ? (
    <button className={LINK} disabled>
      <Play size={14} /> Run
    </button>
  ) : check.s === "error" ? (
    <span className="text-xs text-red-600 dark:text-red-400" role="alert">Cannot run: {check.text}</span>
  ) : hosts && hosts.count > 0 ? (
    <button className={LINK} onClick={() => setWarn(true)} data-run="ask">
      <Play size={14} /> Run…
    </button>
  ) : (
    open(false, "Run")
  );

  return (
    <div className="flex h-full min-h-0 flex-col" data-viewer="html-frame">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 border-b border-slate-200 px-3 py-1.5 text-xs text-slate-600 dark:border-slate-800 dark:text-slate-300">
        <span className="min-w-0 flex-1">
          Scripts are off here.{run && " Run opens it in a tab of its own with its scripts on and the network blocked except WebRTC: a hostile file can still reach outside servers through WebRTC and leak a name lookup."}
        </span>
        {run}
      </div>
      {doc != null ? (
        <iframe data-viewer="html" title={name} sandbox="" referrerPolicy="no-referrer" srcDoc={doc} className="block min-h-0 w-full flex-1 border-0 bg-white" />
      ) : (
        <Info
          title="No preview for this file"
          text={why === "too-large" ? `The preview shows HTML files up to 2 MiB${size != null ? ` (this one is ${formatBytes(size)})` : ""}.` : "It is not UTF-8 text, so the preview cannot read it."}
          action={download}
        />
      )}
      {warn && hosts && (
        <Modal title="This file names outside addresses" onClose={() => setWarn(false)}>
          <div className="flex flex-col gap-3 text-sm" data-run-warning>
            <p className="flex gap-2 text-amber-800 dark:text-amber-300">
              <ShieldAlert size={18} className="mt-0.5 shrink-0" />
              <span>
                With the network open, its scripts can reach these and any other https address, and send out anything the page holds. They still cannot use the panel or read other files.
              </span>
            </p>
            <p className="text-xs text-slate-600 dark:text-slate-300" data-run-offline-note>
              Run offline keeps the network blocked except WebRTC: a hostile file can still reach outside servers through WebRTC and leak a name lookup.
            </p>
            <ul className="max-h-48 overflow-y-auto rounded border border-slate-200 px-3 py-1.5 font-mono text-xs dark:border-slate-700">
              {hosts.hosts.map((h) => (
                <li key={h} className="break-all">
                  {h}
                </li>
              ))}
              {hosts.count > hosts.hosts.length && <li className="font-sans text-slate-500">and {hosts.count - hosts.hosts.length} more</li>}
            </ul>
            <div className="flex flex-wrap justify-end gap-2">
              <button className={LINK} onClick={() => setWarn(false)} data-autofocus>
                Cancel
              </button>
              {open(false, "Run offline")}
              {open(true, "Accept and run", true)}
            </div>
          </div>
        </Modal>
      )}
    </div>
  );
}
