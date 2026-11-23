// The HEIC viewer (lazy chunk "heic"): the shared canvas viewer with the HEIC worker (libheif).
import type { ViewerProps } from "../CannotShow";
import { Raster } from "./Raster";

const worker = () => new Worker(new URL("./heic.worker.ts", import.meta.url), { type: "module" });

export default function HeicViewer(p: ViewerProps) {
  return <Raster {...p} format="HEIC" worker={worker} />;
}
