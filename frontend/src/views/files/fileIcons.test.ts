import { describe, expect, it } from "vitest";
import { ICONS, iconGroup, iconLabel } from "./fileIcons";

describe("file icons", () => {
  it("groups files by extension, case-insensitive", () => {
    expect(iconGroup("report.PDF")).toBe("pdf");
    expect(iconGroup("thesis.docx")).toBe("word");
    expect(iconGroup("results.csv")).toBe("sheet");
    expect(iconGroup("book.xlsx")).toBe("sheet");
    expect(iconGroup("talk.pptx")).toBe("slides");
    expect(iconGroup("train.py")).toBe("code");
    expect(iconGroup("run.sh")).toBe("shell");
    expect(iconGroup("meta.json")).toBe("data");
    expect(iconGroup("config.yaml")).toBe("config");
    expect(iconGroup("eda.ipynb")).toBe("notebook");
    expect(iconGroup("faces.tar.gz")).toBe("archive");
    expect(iconGroup("best.pth")).toBe("binary");
    expect(iconGroup("ca.pem")).toBe("key");
    expect(iconGroup("server.key")).toBe("key");
    expect(iconGroup("clip.mkv")).toBe("video");
    expect(iconGroup("scan.tiff")).toBe("image");
    expect(iconGroup("page.html")).toBe("web");
  });
  it("knows a few names without an extension, and falls back to a plain file", () => {
    expect(iconGroup("Makefile")).toBe("shell");
    expect(iconGroup("Dockerfile")).toBe("config");
    expect(iconGroup(".gitignore")).toBe("config");
    expect(iconGroup(".hidden")).toBe("other");
    expect(iconGroup("notes")).toBe("other");
    expect(iconGroup("weird.qqq")).toBe("other");
  });
  it("labels the extension for the hover text", () => {
    expect(iconLabel("a.pdf")).toBe("PDF");
    expect(iconLabel("faces.tar.gz")).toBe("TAR.GZ");
    expect(iconLabel("v1.2.final.py")).toBe("PY");
    expect(iconLabel("notes")).toBe("");
    expect(iconLabel(".bashrc")).toBe("");
  });
  it("has an icon for every group", () => {
    for (const v of Object.values(ICONS)) expect(v.Icon).toBeTruthy();
    const docs = (["pdf", "word", "markdown", "text"] as const).map((g) => ICONS[g].Icon);
    expect(new Set(docs).size).toBe(4); // told apart by shape, not by colour alone
  });
});
