// Images the browser draws, through /raw (D56): fit to the pane or the actual size
// (scrolls both ways, never cut off at the top or left).
import { useState } from "react";
import { filesApi } from "../../api/files";
import { CannotShowPanel, type ViewerProps } from "./CannotShow";

const TILES =
  "bg-[length:16px_16px] [background-image:linear-gradient(45deg,rgba(148,163,184,.15)_25%,transparent_25%,transparent_75%,rgba(148,163,184,.15)_75%),linear-gradient(45deg,rgba(148,163,184,.15)_25%,transparent_25%,transparent_75%,rgba(148,163,184,.15)_75%)] [background-position:0_0,8px_8px]";

export default function ImageViewer({ rel, name, download, fit, onFail }: ViewerProps) {
  const [failed, setFailed] = useState(false);
  if (failed) return <CannotShowPanel c={{ why: "broken-image" }} download={download} />;
  return (
    <div className={(fit ? "flex h-full items-center justify-center " : "flex min-h-full min-w-full w-max ") + "p-3 " + TILES} data-viewer="image" data-fit={fit ? "fit" : "actual"}>
      <img
        src={filesApi.rawUrl(rel)}
        alt={name}
        className={fit ? "max-h-full max-w-full object-contain" : "m-auto max-w-none"}
        onError={() => {
          setFailed(true);
          onFail();
        }}
      />
    </div>
  );
}
