// Video and audio on /raw: the browser's own player, which asks for ranges as it
// plays and seeks. A video the browser reports an error on goes to the server's
// converter (video/: ffmpeg in a sandbox); a sound it cannot play ends in "cannot
// show". Silence is not guessed at (a video whose sound format the browser lacks
// plays mute).
import { lazy, Suspense, useState } from "react";
import { Music } from "lucide-react";
import { filesApi } from "../../api/files";
import { fileKind } from "./filesModel";
import { CannotShowPanel, type ViewerProps } from "./CannotShow";

const Streamed = lazy(() => import("./video/video"));

export default function MediaViewer(props: ViewerProps) {
  const { rel, name, download, onFail } = props;
  const video = fileKind(name) === "video";
  const [failed, setFailed] = useState(false);
  const fail = () => {
    setFailed(true);
    if (!video) onFail();
  };
  if (failed && video)
    return (
      <Suspense fallback={<p className="p-4 text-sm text-slate-500">Loading player…</p>}>
        <Streamed {...props} />
      </Suspense>
    );
  if (failed) return <CannotShowPanel c={{ why: "media", video }} download={download} />;
  const src = filesApi.rawUrl(rel);
  return video ? (
    <div className="flex h-full items-center justify-center bg-black" data-viewer="video">
      <video src={src} controls playsInline preload="metadata" className="max-h-full max-w-full" onError={fail} />
    </div>
  ) : (
    <div className="flex h-full flex-col items-center justify-center gap-4 px-4" data-viewer="audio">
      <Music size={48} className="text-slate-400" aria-hidden />
      <p className="max-w-full truncate font-mono text-sm text-slate-600 dark:text-slate-300">{name}</p>
      <audio src={src} controls preload="metadata" className="w-full max-w-md" onError={fail} />
    </div>
  );
}
