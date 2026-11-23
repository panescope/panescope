// The TIFF viewer (lazy chunk "tiff"): the shared canvas viewer with the TIFF worker.
import type { ViewerProps } from "../CannotShow";
import { Raster } from "./Raster";

const worker = () => new Worker(new URL("./tiff.worker.ts", import.meta.url), { type: "module" });

export default function TiffViewer(p: ViewerProps) {
  return <Raster {...p} format="TIFF" worker={worker} />;
}
