import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import type { Entry } from "../../../api/files";
import { setTransport, transport, type Transport } from "../../../api/transport";
import { Shell, type ShellCtx } from "../../../shell";
import { DOCX_MAX } from "../docx/docxModel";
import { makeDocx, para } from "../docx/testDocx";
import { FileViewer } from "../FileViewer";
import { cannotShowText, CONVERT_INPUT_MAX, WORD_MAX } from "../filesModel";
import { makeXlsx } from "../sheet/testBook";
import { VIEWERS } from "../viewers";

// Old Office files in the viewer's frame: the server's converted copy goes to the Word or sheet viewer;
// a server without the sandbox or LibreOffice gets what to install and the download.
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const shell = { dark: false, narrow: false, health: { recheck: () => undefined }, slots: { actions: null, toolbar: null } } as unknown as ShellCtx;
const entry = (name: string, size: number): Entry => ({ name, type: "file", size, mtime: 0, mode: "rw-r--r--", hidden: false });
const json = (status: number, body: unknown) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

describe("old Office files", () => {
  let host: HTMLDivElement;
  let root: Root;
  let calls: string[];
  let prev: Transport;
  let answer: (path: string) => Response;
  beforeEach(() => {
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
    calls = [];
    prev = transport();
    setTransport({ ...prev, fetch: async (p: string) => (calls.push(p), answer(p)) } as Transport);
  });
  afterEach(() => {
    act(() => root.unmount());
    host.remove();
    setTransport(prev);
  });
  const show = async (rel: string, e: Entry | null) => {
    await act(async () => {
      root.render(
        <Shell.Provider value={shell}>
          <FileViewer rel={rel} edit={false} entry={e} onBack={() => undefined} onDirty={() => undefined} onSaved={() => undefined} onDirectory={() => undefined} toast={() => undefined} />
        </Shell.Provider>,
      );
      await import("./convert");
    });
  };
  const state = async () => {
    await vi.waitFor(() => expect(host.querySelector("[data-viewer-state]")).not.toBeNull(), { timeout: 5000 });
    return host.querySelector("[data-viewer-state]")!.textContent ?? "";
  };

  it("has one lazy viewer for .doc and .xls, and the Word limit matches the Word viewer's", () => {
    expect(VIEWERS.doc).toBeDefined();
    expect(VIEWERS.doc).toBe(VIEWERS.xls);
    expect(WORD_MAX).toBe(DOCX_MAX);
  });

  it("shows a .doc's converted copy in the Word viewer's sandboxed frame, read from the convert route only", async () => {
    const z = makeDocx(para("Converted from an old Word file"));
    answer = () => new Response(z.slice(), { status: 200 });
    await show("notes/old report.doc", entry("old report.doc", 9000));
    await vi.waitFor(() => expect(host.querySelector("iframe")).not.toBeNull(), { timeout: 5000 });
    const f = host.querySelector("iframe")!;
    expect(f.getAttribute("sandbox")).toBe("");
    expect(f.getAttribute("srcdoc")).toContain("Converted from an old Word file");
    expect(host.querySelector("[data-converted=docx]")).not.toBeNull();
    expect(calls).toEqual(["/api/files/convert?path=notes%2Fold+report.doc"]);
  });

  it("shows an .xls's converted copy as a sheet", async () => {
    const b = makeXlsx({ sheets: [{ name: "Cities", xml: `<row r="1"><c r="A1" t="inlineStr"><is><t>city</t></is></c><c r="B1" t="inlineStr"><is><t>count</t></is></c></row><row r="2"><c r="A2" t="inlineStr"><is><t>Avalon</t></is></c><c r="B2"><v>3</v></c></row>` }] });
    answer = () => new Response(b.slice(), { status: 200 });
    await show("book.xls", entry("book.xls", 4000));
    await act(async () => {
      await import("../sheet/sheet");
      await import("../table/table");
      await import("../sheet/book");
    });
    await vi.waitFor(() => expect(host.querySelector("tbody tr")).not.toBeNull(), { timeout: 10_000 });
    expect([...host.querySelectorAll('[role="tab"]')].map((t) => t.textContent)).toEqual(["Cities"]);
    expect([...host.querySelectorAll("tbody td")].map((td) => td.textContent)).toContain("Avalon");
    expect(host.querySelector("[data-converted=sheet]")).not.toBeNull();
    expect(calls.every((c) => c.startsWith("/api/files/convert?"))).toBe(true);
  }, 15_000);

  it("without LibreOffice names what to install and offers the download", async () => {
    answer = () => json(503, { detail: "LibreOffice Calc is not installed (it reads .xls files)", why: "missing", missing: "libreoffice" });
    await show("book.xls", entry("book.xls", 4000));
    const text = await state();
    expect(text).toContain("Old Excel files (.xls)");
    expect(text).toContain("its Calc");
    const box = host.querySelector("[data-missing=libreoffice]")!;
    expect(box.textContent).toContain("sudo apt install libreoffice-writer libreoffice-calc");
    expect(box.textContent).toContain("LibreOffice Calc is not installed");
    expect(box.textContent).toContain("LibreOffice Calc not available"); // the part that is missing, not all of it
    expect(host.querySelector("[data-viewer-state] a[download]")).not.toBeNull();
  });

  it("without the sandbox names bubblewrap; nothing is converted", async () => {
    answer = () => json(503, { detail: "bwrap (bubblewrap) not found", why: "missing", missing: "bwrap" });
    await show("a.doc", entry("a.doc", 100));
    await state();
    expect(host.querySelector("[data-missing=bwrap]")!.textContent).toContain("sudo apt install bubblewrap");
    expect(host.querySelector("iframe")).toBeNull();
  });

  it.each([
    ["slow", "longer than 60 seconds"],
    ["broken", "LibreOffice could not convert it"],
    ["busy", "Try again in a minute"],
  ] as const)("a %s conversion says so in plain words, with the download", async (why, words) => {
    answer = () => json(422, { detail: "x", why });
    await show("a.doc", entry("a.doc", 100));
    expect(await state()).toContain(words);
    expect(host.querySelector("[data-viewer-state] a[download]")).not.toBeNull();
  });

  it("a converted copy over the viewer's limit is too large", async () => {
    answer = () => json(422, { detail: "x", why: "output-too-large", limit: 20 * 1048576 });
    await show("a.doc", entry("a.doc", 100));
    expect(await state()).toContain("larger than 20 MiB");
  });

  it("a file over 50 MiB is not sent for conversion", async () => {
    answer = () => new Response("");
    await show("big.doc", entry("big.doc", CONVERT_INPUT_MAX + 1));
    expect(await state()).toContain("Files over 50 MiB");
    expect(calls).toEqual([]);
  });

  it("the texts of every reason", () => {
    for (const what of ["slow", "broken", "busy", "output-too-large"] as const) {
      const t = cannotShowText({ why: "convert", what });
      expect(t.title.length).toBeGreaterThan(3);
      expect(t.text.length).toBeGreaterThan(20);
    }
  });
});
