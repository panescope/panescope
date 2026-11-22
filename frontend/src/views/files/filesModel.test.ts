import type { Entry } from "../../api/files";
import {
  absPath,
  baseName,
  crumbsOf,
  fileHref,
  fileKind,
  filesHref,
  isDirLike,
  joinRel,
  languageOf,
  lineEnding,
  nameError,
  parentOf,
  proposeSessionName,
  relError,
  resolveRelative,
  sortEntries,
  visibleEntries,
} from "./filesModel";

const e = (name: string, type: Entry["type"], extra: Partial<Entry> = {}): Entry => ({ name, type, size: type === "dir" ? null : 1, mtime: 0, mode: "rw-r--r--", hidden: name.startsWith("."), ...extra });

describe("filesModel: D48 path rules (client mirror)", () => {
  it("accepts plain relative paths and the root", () => {
    for (const ok of ["", "a", "a/b/c.txt", "with space/ü.md", "a\\b", "...", "..a", "a..", ".hidden/x", "%2e%2e"]) expect(relError(ok), ok).toBeNull();
  });
  it("refuses what the server refuses", () => {
    expect(relError("/etc")).toMatch(/relative/);
    expect(relError("a//b")).toMatch(/empty/);
    expect(relError("a/")).toMatch(/empty/);
    expect(relError("..")).toMatch(/'\.'/);
    expect(relError("a/../b")).toMatch(/'\.'/);
    expect(relError("./a")).toMatch(/'\.'/);
    expect(relError("a/.")).toMatch(/'\.'/);
    expect(relError("a\u0000b")).toMatch(/control/);
    expect(relError("a\nb")).toMatch(/control/);
    expect(relError("a\u007fb")).toMatch(/control/);
    expect(relError("x".repeat(256))).toMatch(/255/);
    expect(relError("x".repeat(255))).toBeNull();
    expect(relError("é".repeat(128))).toMatch(/255/); // 256 bytes in UTF-8
    expect(relError(Array(20).fill("y".repeat(200)).join("/") + "/" + "z".repeat(95))).toMatch(/4096/);
  });
  it("checks new names (D54)", () => {
    expect(nameError("notes.md")).toBeNull();
    expect(nameError("")).toMatch(/required/);
    expect(nameError("a/b")).toMatch(/'\/'/);
    expect(nameError(".")).not.toBeNull();
    expect(nameError("..")).not.toBeNull();
    expect(nameError("a\tb")).toMatch(/control/i);
    expect(nameError(".x.panescope-1a2b3c4d.tmp")).toMatch(/reserved/);
    expect(nameError("x.tmp")).toBeNull();
    expect(nameError("y".repeat(256))).toMatch(/255/);
  });
});

describe("filesModel: paths", () => {
  it("joins and splits", () => {
    expect(joinRel("", "a")).toBe("a");
    expect(joinRel("a/b", "c")).toBe("a/b/c");
    expect(parentOf("a/b/c")).toBe("a/b");
    expect(parentOf("a")).toBe("");
    expect(baseName("a/b/c.md")).toBe("c.md");
    expect(baseName("top")).toBe("top");
    expect(absPath("/home/alice/Projects", "")).toBe("/home/alice/Projects");
    expect(absPath("/home/alice/Projects/", "a/b")).toBe("/home/alice/Projects/a/b");
    expect(absPath("/", "a")).toBe("/a");
  });
  it("resolves relative links lexically, never above the root", () => {
    expect(resolveRelative("p/docs", "../README.md")).toBe("p/README.md");
    expect(resolveRelative("p", "./img/a.png")).toBe("p/img/a.png");
    expect(resolveRelative("", "a//b/./c")).toBe("a/b/c");
    expect(resolveRelative("p", "sub/")).toBe("p/sub");
    expect(resolveRelative("p", "..")).toBe("");
    expect(resolveRelative("p", "../..")).toBeNull();
    expect(resolveRelative("", "../x")).toBeNull();
    expect(resolveRelative("p", "/etc/passwd")).toBeNull();
    expect(resolveRelative("p", "a\u0000b")).toBeNull();
  });
  it("builds breadcrumbs from the root", () => {
    expect(crumbsOf("", "Projects")).toEqual([{ name: "Projects", path: "" }]);
    expect(crumbsOf("a/b", "Projects")).toEqual([
      { name: "Projects", path: "" },
      { name: "a", path: "a" },
      { name: "a/b".split("/")[1]!, path: "a/b" },
    ]);
  });
  it("builds Files URLs that keep the mock flag", () => {
    expect(filesHref("?mock=1&path=x", "a b")).toBe("/files?mock=1&path=a+b");
    expect(filesHref("", "")).toBe("/files");
    expect(filesHref("", "a", "a/x.py", true)).toBe("/files?path=a&file=a%2Fx.py&edit=1");
    expect(fileHref("", "top.md")).toBe("/files?file=top.md");
  });
});

describe("filesModel: D61 session names", () => {
  it("sanitises and caps the folder name", () => {
    expect(proposeSessionName("ml-train", [])).toBe("ml-train");
    expect(proposeSessionName("my project (v2)", [])).toBe("my-project--v2-");
    expect(proposeSessionName("x".repeat(60), [])).toBe("x".repeat(48));
    expect(proposeSessionName("Проект", [])).toBe("------");
    expect(proposeSessionName("", [])).toBe("session");
    expect(proposeSessionName("panescope-ui", [])).toBe("p-panescope-ui");
  });
  it("numbers on collision and stays within 48 chars", () => {
    expect(proposeSessionName("webapp", ["webapp"])).toBe("webapp-2");
    expect(proposeSessionName("webapp", ["webapp", "webapp-2", "webapp-3"])).toBe("webapp-4");
    const long = "y".repeat(48);
    const n = proposeSessionName(long, [long]);
    expect(n).toBe("y".repeat(46) + "-2");
    expect(n.length).toBe(48);
  });
});

describe("filesModel: entries and kinds", () => {
  it("sorts dirs (and links to dirs) first, then by name", () => {
    const list = [e("b.txt", "file"), e("Zeta", "dir"), e("alpha", "dir"), e("link", "symlink", { target_type: "dir" }), e("A.md", "file"), e("dead", "symlink", { target_type: "missing" })];
    expect(sortEntries(list).map((x) => x.name)).toEqual(["alpha", "link", "Zeta", "A.md", "b.txt", "dead"]);
    expect(isDirLike(e("l", "symlink", { target_type: "file" }))).toBe(false);
  });
  it("hides dot files unless asked", () => {
    const list = [e(".git", "dir"), e("src", "dir"), e(".env", "file")];
    expect(visibleEntries(list, false).map((x) => x.name)).toEqual(["src"]);
    expect(visibleEntries(list, true)).toHaveLength(3);
  });
  it("picks a viewer and a language per file", () => {
    expect(fileKind("a.PNG")).toBe("image");
    expect(fileKind("logo.svg")).toBe("image");
    expect(fileKind("README.md")).toBe("markdown");
    expect(fileKind("train.py")).toBe("text");
    expect(fileKind(".png")).toBe("text");
    for (const n of ["clip.mp4", "a.M4V", "x.webm", "IMG_1.MOV"]) expect(fileKind(n)).toBe("video");
    for (const n of ["a.mp3", "a.m4a", "a.aac", "a.WAV", "a.flac", "a.ogg", "a.opus"]) expect(fileKind(n)).toBe("audio");
    expect(fileKind("film.mkv")).toBe("transcode");
    expect(fileKind("old.AVI")).toBe("transcode");
    expect(fileKind("data.csv")).toBe("table");
    expect(fileKind("data.tsv")).toBe("table");
    expect(fileKind("paper.pdf")).toBe("pdf");
    expect(fileKind("cv.docx")).toBe("docx");
    expect(fileKind("cv.doc")).toBe("doc");
    expect(fileKind("t.xlsx")).toBe("sheet");
    expect(fileKind("t.xls")).toBe("xls");
    expect(fileKind("scan.tif")).toBe("tiff");
    expect(fileKind("scan.TIFF")).toBe("tiff");
    expect(fileKind("photo.heic")).toBe("heic");
    expect(fileKind("archive.tar.gz")).toBe("text");
    expect(fileKind("mp4")).toBe("text");
    expect(languageOf("train.py")).toBe("python");
    expect(languageOf("App.tsx")).toBe("tsx");
    expect(languageOf("x.yml")).toBe("yaml");
    expect(languageOf("pyproject.toml")).toBe("toml");
    expect(languageOf("run.sh")).toBe("shell");
    expect(languageOf(".bashrc")).toBe("shell");
    expect(languageOf("Makefile")).toBeNull();
    expect(languageOf("notes.txt")).toBeNull();
  });
  it("detects line endings (D51)", () => {
    expect(lineEnding("a\nb\n")).toBe("lf");
    expect(lineEnding("no newline")).toBe("lf");
    expect(lineEnding("a\r\nb\r\n")).toBe("crlf");
    expect(lineEnding("a\r\nb\n")).toBe("mixed");
    expect(lineEnding("a\rb")).toBe("mixed");
  });
});
