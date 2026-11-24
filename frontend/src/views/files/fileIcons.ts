// Which icon and colour a file gets in the listing, from its extension, so its kind shows even when a
// long name is cut short. Independent of fileKind (how a file opens): code, data and archives all open
// as text or download, but they look different here.
import {
  BookOpenText,
  Database,
  File,
  FileArchive,
  FileCode,
  FileCog,
  FileJson,
  FileKey,
  FilePen,
  FileSpreadsheet,
  FileTerminal,
  FileText,
  FileType,
  Film,
  Image,
  Music,
  NotebookText,
  Presentation,
  ScrollText,
  type LucideIcon,
} from "lucide-react";

export type IconGroup =
  | "image" | "video" | "audio" | "pdf" | "word" | "sheet" | "slides" | "markdown" | "text" | "web" | "code"
  | "shell" | "data" | "config" | "notebook" | "archive" | "key" | "font" | "binary" | "other";

const GROUPS: [IconGroup, string[]][] = [
  ["image", ["png", "jpg", "jpeg", "gif", "webp", "avif", "bmp", "ico", "svg", "tif", "tiff", "heic", "heif"]],
  ["video", ["mp4", "m4v", "webm", "mov", "mkv", "avi"]],
  ["audio", ["mp3", "m4a", "aac", "wav", "flac", "ogg", "opus"]],
  ["pdf", ["pdf"]],
  ["word", ["doc", "docx", "odt", "rtf"]],
  ["sheet", ["xls", "xlsx", "ods", "csv", "tsv"]],
  ["slides", ["ppt", "pptx", "odp"]],
  ["markdown", ["md", "markdown", "mdown", "mkd"]],
  ["text", ["txt", "log", "rst", "tex", "bib"]],
  ["web", ["html", "htm", "css", "scss"]],
  ["code", ["py", "js", "mjs", "cjs", "ts", "tsx", "jsx", "c", "h", "cc", "cpp", "hpp", "cu", "cuh", "rs", "go",
    "java", "kt", "rb", "php", "lua", "r", "jl", "m", "swift", "cs", "sql", "vue"]],
  ["shell", ["sh", "bash", "zsh", "fish", "ps1", "bat"]],
  ["data", ["json", "jsonl", "ndjson", "geojson"]],
  ["config", ["yaml", "yml", "toml", "ini", "cfg", "conf", "env", "xml", "lock"]],
  ["notebook", ["ipynb"]],
  ["archive", ["zip", "tar", "gz", "tgz", "xz", "bz2", "zst", "7z", "rar", "whl", "deb"]],
  ["key", ["pem", "crt", "cer", "key", "p12", "pfx", "pub", "asc", "gpg"]],
  ["font", ["ttf", "otf", "woff", "woff2"]],
  ["binary", ["pt", "pth", "ckpt", "safetensors", "onnx", "npy", "npz", "h5", "hdf5", "pkl", "pickle", "parquet",
    "db", "sqlite", "bin", "so", "o", "exe", "iso", "img"]],
];
const BY_EXT: Record<string, IconGroup> = {};
for (const [g, list] of GROUPS) for (const e of list) BY_EXT[e] ??= g;
// Names without a useful extension that still say what they are.
const BY_NAME: Record<string, IconGroup> = {
  makefile: "shell", dockerfile: "config", "docker-compose.yml": "config", ".gitignore": "config",
  ".bashrc": "shell", ".profile": "shell", ".zshrc": "shell", license: "text", readme: "text",
};

export function iconGroup(name: string): IconGroup {
  const lower = name.toLowerCase();
  if (BY_NAME[lower]) return BY_NAME[lower];
  const i = lower.lastIndexOf(".");
  if (i <= 0) return "other";
  return BY_EXT[lower.slice(i + 1)] ?? "other";
}

/** Tailwind 600 on light, 400 on dark: the same contrast as the folder and media icons before. */
export const ICONS: Record<IconGroup, { Icon: LucideIcon; cls: string }> = {
  image: { Icon: Image, cls: "text-violet-600 dark:text-violet-400" },
  video: { Icon: Film, cls: "text-rose-600 dark:text-rose-400" },
  audio: { Icon: Music, cls: "text-amber-600 dark:text-amber-400" },
  pdf: { Icon: BookOpenText, cls: "text-red-600 dark:text-red-400" },
  word: { Icon: FilePen, cls: "text-blue-600 dark:text-blue-400" },
  sheet: { Icon: FileSpreadsheet, cls: "text-green-600 dark:text-green-400" },
  slides: { Icon: Presentation, cls: "text-orange-600 dark:text-orange-400" },
  markdown: { Icon: FileText, cls: "text-emerald-600 dark:text-emerald-400" },
  text: { Icon: ScrollText, cls: "text-slate-500 dark:text-slate-400" },
  web: { Icon: FileCode, cls: "text-orange-600 dark:text-orange-400" },
  code: { Icon: FileCode, cls: "text-indigo-600 dark:text-indigo-400" },
  shell: { Icon: FileTerminal, cls: "text-lime-700 dark:text-lime-400" },
  data: { Icon: FileJson, cls: "text-yellow-700 dark:text-yellow-400" },
  config: { Icon: FileCog, cls: "text-teal-600 dark:text-teal-400" },
  notebook: { Icon: NotebookText, cls: "text-orange-600 dark:text-orange-400" },
  archive: { Icon: FileArchive, cls: "text-yellow-800 dark:text-yellow-500" },
  key: { Icon: FileKey, cls: "text-pink-600 dark:text-pink-400" },
  font: { Icon: FileType, cls: "text-fuchsia-600 dark:text-fuchsia-400" },
  binary: { Icon: Database, cls: "text-cyan-700 dark:text-cyan-400" },
  other: { Icon: File, cls: "text-slate-500 dark:text-slate-400" },
};

/** The hover text: the extension in capitals ("PDF", "TAR.GZ"), or nothing for a name without one. */
export function iconLabel(name: string): string {
  const m = /(?:\.(tar))?\.([a-z0-9]+)$/i.exec(name.startsWith(".") ? name.slice(1) : name);
  if (!m) return "";
  const e = m[2] ?? "";
  return (m[1] ? `${m[1]}.${e}` : e).toUpperCase();
}
