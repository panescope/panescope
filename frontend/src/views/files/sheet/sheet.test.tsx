import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { strToU8 } from "fflate";
import type { Entry } from "../../../api/files";
import { setTransport, transport, type Transport } from "../../../api/transport";
import { Shell, type ShellCtx } from "../../../shell";
import { FileViewer } from "../FileViewer";
import { SHEET_MAX } from "../filesModel";
import { makeXlsx } from "./testBook";

// The Excel viewer in the viewer's frame (jsdom has no Worker: the reader runs on the page's thread here).
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const shell = { dark: false, narrow: false, health: { recheck: () => undefined }, slots: { actions: null, toolbar: null } } as unknown as ShellCtx;
const entry = (name: string, size: number): Entry => ({ name, type: "file", size, mtime: 0, mode: "rw-r--r--", hidden: false });
const bytesAnswer = (b: Uint8Array, total = b.length) => new Response(b.slice(), { status: 206, headers: { "content-range": `bytes 0-${b.length - 1}/${total}` } });
const HTML = '<img src=x onerror="window.__hit=1"><b>bold</b>';

const book = () =>
  makeXlsx({
    sheets: [
      { name: "People", xml: `<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c></row><row r="2"><c r="A2" t="s"><v>2</v></c><c r="B2"><v>30</v></c></row><row r="3"><c r="A3" t="s"><v>3</v></c><c r="B3"><v>4</v></c></row>` },
      { name: "Totals", xml: `<row r="1"><c r="A1" t="inlineStr"><is><t>sum</t></is></c></row><row r="2"><c r="A2"><v>34</v></c></row>` },
    ],
    strings: ["<si><t>name</t></si>", "<si><t>age</t></si>", "<si><t>Ann</t></si>", `<si><t>${HTML.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")}</t></si>`],
  });

describe("the sheet viewer", () => {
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
  const show = async (rel: string, e: Entry | null = null) => {
    await act(async () => {
      root.render(
        <Shell.Provider value={shell}>
          <FileViewer rel={rel} edit={false} entry={e} onBack={() => undefined} onDirty={() => undefined} onSaved={() => undefined} onDirectory={() => undefined} toast={() => undefined} />
        </Shell.Provider>,
      );
      await import("./sheet");
      await import("../table/table");
      await import("./book");
    });
  };
  const cells = () => [...host.querySelectorAll("tbody tr")].map((tr) => [...tr.children].slice(1).map((td) => td.textContent));
  const state = async () => {
    await vi.waitFor(() => expect(host.querySelector("[data-viewer-state]")).not.toBeNull());
    return host.querySelector("[data-viewer-state]")!.textContent;
  };

  it("shows a workbook as a table, a tab per sheet, a cell holding HTML as its text", async () => {
    answer = () => bytesAnswer(book());
    await show("w.xlsx", entry("w.xlsx", 2000));
    await vi.waitFor(() => expect(host.querySelector("tbody tr")).not.toBeNull());
    const tabs = [...host.querySelectorAll('[role="tab"]')];
    expect(tabs.map((t) => t.textContent)).toEqual(["People", "Totals"]);
    expect(tabs[0]!.getAttribute("aria-selected")).toBe("true");
    expect([...host.querySelectorAll("thead th")].map((th) => th.textContent)).toEqual(["#", "name", "age"]);
    expect(cells()).toEqual([["Ann", "30"], [HTML, "4"]]);
    expect(host.querySelector("tbody img, tbody b")).toBeNull();
    expect((window as { __hit?: number }).__hit).toBeUndefined();
    expect(host.querySelector('[aria-label="Delimiter"]')).toBeNull();
    expect(calls.filter((c) => c.startsWith("/api/files/download")).length).toBe(1);
    await act(async () => (tabs[1] as HTMLButtonElement).click());
    await vi.waitFor(() => expect([...host.querySelectorAll("thead th")].map((th) => th.textContent)).toEqual(["#", "sum"]));
    expect(cells()).toEqual([["34"]]);
    expect(calls.filter((c) => c.startsWith("/api/files/download")).length).toBe(1); // the workbook is read once
  });

  it("a wide sheet gets fewer rows a page; a workbook of many sheets lists the first ones, names cut short", async () => {
    const row = (r: number) => `<row r="${r}">${Array.from({ length: 300 }, (_, c) => `<c><v>${r * 1000 + c}</v></c>`).join("")}</row>`;
    const sheets = Array.from({ length: 1003 }, (_, i) => ({ name: i ? `S${i}` : "W".repeat(500), xml: i ? "" : Array.from({ length: 50 }, (_, r) => row(r + 1)).join("") }));
    const b = makeXlsx({ sheets });
    answer = () => bytesAnswer(b);
    await show("wide.xlsx", entry("wide.xlsx", b.length));
    await vi.waitFor(() => expect(host.querySelector("tbody tr")).not.toBeNull(), { timeout: 5000 });
    const tabs = [...host.querySelectorAll('[role="tab"]')];
    expect(tabs.length).toBe(1000);
    expect(tabs[0]!.textContent).toBe("W".repeat(31) + "…");
    expect(host.querySelector("[data-sheets-more]")!.textContent).toBe("the first 1,000 of 1,003 sheets");
    // 200 columns are held (of 300), 4 000 cells a page: 20 rows.
    expect(host.querySelector("[data-viewer=table]")!.getAttribute("data-cols")).toBe("200");
    expect(host.querySelectorAll("tbody tr").length).toBe(20);
    expect(host.querySelector("[data-table-per]")!.textContent).toBe("20 rows a page at this width");
    expect(host.querySelector("[data-table-range]")!.textContent).toBe("1–20 of 49");
    await act(async () => (host.querySelector('[aria-label="Next page"]') as HTMLButtonElement).click());
    await vi.waitFor(() => expect(host.querySelector("[data-table-range]")!.textContent).toBe("21–40 of 49"));
    expect(host.querySelector("tbody tr")!.getAttribute("data-row")).toBe("21");
  });

  it("a file over 20 MiB, by its listed size or by what the server says, ends in cannot show", async () => {
    answer = () => bytesAnswer(book());
    await show("big.xlsx", entry("big.xlsx", SHEET_MAX + 1));
    expect(await state()).toContain("Too large to show");
    expect(calls).toEqual([]);
    expect(host.querySelector("[data-viewer-state] a[download]")).not.toBeNull();
    answer = () => bytesAnswer(book(), SHEET_MAX + 5);
    await show("other.xlsx", null);
    await vi.waitFor(async () => expect(await state()).toContain("Files over 20 MiB"));
  });

  it("an empty file ends in cannot show, by its listed size or by the server's 416", async () => {
    answer = () => new Response("", { status: 416 });
    await show("zero.xlsx", entry("zero.xlsx", 0));
    expect(await state()).toContain("Cannot show this file");
    expect(calls).toEqual([]);
    await show("unlisted.xlsx", null);
    await vi.waitFor(async () => expect(await state()).toContain("Cannot show this file"));
    expect(host.textContent).not.toContain("416");
    expect(host.querySelector("[data-viewer-state] a[download]")).not.toBeNull();
  });

  it("a broken file and one that unpacks past 200 MiB end in cannot show, with the download", async () => {
    answer = () => bytesAnswer(strToU8("PK not really a zip"));
    await show("bad.xlsx", entry("bad.xlsx", 19));
    expect(await state()).toContain("Cannot show this file");
    expect(host.querySelector("[data-viewer-state] a[download]")).not.toBeNull();

    const b = book();
    // Every directory entry claims 50 MiB unpacked.
    const dv = new DataView(b.buffer, b.byteOffset);
    for (let p = dv.getUint32(b.length - 22 + 16, true); dv.getUint32(p, true) === 0x02014b50; p += 46 + dv.getUint16(p + 28, true) + dv.getUint16(p + 30, true) + dv.getUint16(p + 32, true)) dv.setUint32(p + 24, 50 * 1024 * 1024, true);
    answer = () => bytesAnswer(b);
    await show("bomb.xlsx", entry("bomb.xlsx", b.length));
    await vi.waitFor(async () => expect(await state()).toContain("unpacks to more than 200 MiB"));
  });
});
