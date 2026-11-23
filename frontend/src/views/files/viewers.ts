// The viewers by file kind, each its own lazy chunk: a viewer's code is fetched only
// when a file of its kind is opened. A kind with no entry here and no text view
// ends in the "cannot show" state with the download.
import { lazy, type ComponentType, type LazyExoticComponent } from "react";
import type { ViewerProps } from "./CannotShow";
import type { FileKind } from "./filesModel";

const media = lazy(() => import("./MediaViewer"));
const convert = lazy(() => import("./convert/convert"));

export const VIEWERS: Partial<Record<FileKind, LazyExoticComponent<ComponentType<ViewerProps>>>> = {
  image: lazy(() => import("./ImageViewer")),
  video: media,
  audio: media,
  sheet: lazy(() => import("./sheet/sheet")),
  docx: lazy(() => import("./docx/docx")),
  // decoded in a worker and drawn on a canvas (raster/)
  tiff: lazy(() => import("./raster/tiff")),
  heic: lazy(() => import("./raster/heic")),
  // drawn page by page on the server; the page gets pictures only (pdf/)
  pdf: lazy(() => import("./pdf/pdf")),
  // old Office files, converted on the server and shown in the Word or sheet viewer (convert/)
  doc: convert,
  xls: convert,
  // videos no browser plays (mkv, avi), converted on the server as they play (video/)
  transcode: lazy(() => import("./video/video")),
};
