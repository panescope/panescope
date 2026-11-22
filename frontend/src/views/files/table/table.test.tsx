import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import type { Entry } from "../../../api/files";
import { setTransport, transport, type Transport } from "../../../api/transport";
import { Shell, type ShellCtx } from "../../../shell";
import { FileViewer } from "../FileViewer";
import { TEXT_MAX } from "../filesModel";

// The CSV / TSV table in the viewer's frame (the engine runs on the page's thread here: jsdom has no Worker).
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const shell = { dark: false, narrow: false, health: { recheck: () => undefined }, slots: { actions: null, toolbar: null } } as unknown as ShellCtx;
const entry = (name: string, size: number): Entry => ({ name, type: "file", size, mtime: 0, mode: "rw-r--r--", hidden: false });
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

describe("the table view", () => {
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
    localStorage.clear();
  });
  const show = async (rel: string, e: Entry | null = null) => {
    await act(async () => {
      root.render(
        <Shell.Provider value={shell}>
          <FileViewer rel={rel} edit={false} entry={e} onBack={() => undefined} onDirty={() => undefined} onSaved={() => undefined} onDirectory={() => undefined} toast={() => undefined} />
        </Shell.Provider>,
      );
      await import("./table");
    });
    await vi.waitFor(() => expect(host.querySelector("[data-viewer=table]")).not.toBeNull());
  };
  const text = (content: string) => () => json({ path: "x", content, version: "v1", size: content.length, mtime: 0, real: null, writable: true, language: null });
  const cells = (col: number) => [...host.querySelectorAll("tbody tr")].map((tr) => tr.children[col + 1]!.textContent);
  const btn = (label: string) => host.querySelector<HTMLButtonElement>(`[aria-label="${label}"]`)!;

  it("shows a CSV as a coloured table with a header, a row count and sort by column", async () => {
    answer = text('name;n\nb;10\na;2\n"c\nd";-1\n');
    await show("d.csv");
    const t = host.querySelector("[data-viewer=table]")!;
    expect(t.getAttribute("data-delim")).toBe(";");
    expect(host.querySelector("[data-table-count]")!.textContent).toBe("3 rows · 2 columns");
    expect([...host.querySelectorAll("thead th")].map((th) => th.textContent)).toEqual(["#", "name", "n"]);
    expect(cells(1)).toEqual(["10", "2", "-1"]);
    expect(cells(0)[2]).toBe("c ↵ d");
    const colour = (i: number) => (host.querySelectorAll("tbody tr")[0]!.children[i + 1] as HTMLElement).style.color;
    expect(colour(0)).not.toBe(colour(1));
    await act(async () => host.querySelectorAll<HTMLButtonElement>("thead button")[1]!.click());
    await vi.waitFor(() => expect(cells(1)).toEqual(["-1", "2", "10"]));
    expect(host.querySelectorAll("thead th")[2]!.getAttribute("aria-sort")).toBe("ascending");
    expect([...host.querySelectorAll("tbody tr")].map((tr) => tr.getAttribute("data-row"))).toEqual(["3", "2", "1"]);
    expect(calls).toEqual(["/api/files/text?path=d.csv"]);
  });

  it("changes the delimiter and the header by hand", async () => {
    answer = text("a,b;c\n1,2;3\n");
    await show("d.csv");
    expect(host.querySelector("[data-viewer=table]")!.getAttribute("data-delim")).toBe(",");
    const sel = host.querySelector<HTMLSelectElement>('select[aria-label="Delimiter"]')!;
    await act(async () => {
      sel.value = ";";
      sel.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await vi.waitFor(() => expect(host.querySelector("[data-viewer=table]")!.getAttribute("data-delim")).toBe(";"));
    expect([...host.querySelectorAll("thead th")].map((th) => th.textContent)).toEqual(["#", "a,b", "c"]);
    await act(async () => host.querySelector<HTMLInputElement>('input[type="checkbox"]')!.click());
    await vi.waitFor(() => expect(host.querySelector("[data-table-count]")!.textContent).toBe("2 rows · 2 columns"));
    expect([...host.querySelectorAll("thead th")].map((th) => th.textContent)).toEqual(["#", "Column 1", "Column 2"]);
  });

  it("pages, remembers the page size, and goes to a row", async () => {
    answer = text("n\n" + Array.from({ length: 250 }, (_, i) => i + 1).join("\n") + "\n");
    await show("d.csv");
    expect(host.querySelectorAll("tbody tr").length).toBe(100);
    expect(host.querySelector("[data-table-range]")!.textContent).toBe("1–100 of 250");
    await act(async () => btn("Next page").click());
    await vi.waitFor(() => expect(host.querySelector("[data-table-range]")!.textContent).toBe("101–200 of 250"));
    const input = host.querySelector<HTMLInputElement>('input[aria-label="Go to row"]')!;
    const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!;
    await act(async () => {
      set.call(input, "240");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => host.querySelector("form")!.requestSubmit());
    await vi.waitFor(() => expect(host.querySelector("[data-table-range]")!.textContent).toBe("201–250 of 250"));
    expect(host.querySelector('tr[data-row="240"]')!.className).toContain("outline");
    const size = host.querySelector<HTMLSelectElement>('select[aria-label="Rows per page"]')!;
    await act(async () => {
      size.value = "500";
      size.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await vi.waitFor(() => expect(host.querySelectorAll("tbody tr").length).toBe(250));
    expect(localStorage.getItem("panescope.files.tablepage")).toBe("500");
  });

  it("says so for an empty file", async () => {
    answer = text("");
    await show("e.tsv");
    expect(host.textContent).toContain("This file has no rows.");
  });

  it("switches to the text view, and greys it with the reason for a file over the editor's limit", async () => {
    answer = text("a,b\n1,2\n");
    await show("d.csv");
    expect(btn("Text").disabled).toBe(false);
    await act(async () => btn("Text").click());
    expect(host.querySelector("[data-viewer=table]")).toBeNull();
    expect(btn("Text").getAttribute("aria-pressed")).toBe("true");

    const big = TEXT_MAX + 5;
    calls = [];
    answer = (p) => (p.startsWith("/api/files/text") ? json({ detail: "too large" }, 413) : new Response("x\ty\n1\t2\n"));
    await show("big.tsv", entry("big.tsv", big));
    expect(calls).toEqual(["/api/files/text?path=big.tsv", "/api/files/download?path=big.tsv"]);
    await vi.waitFor(() => expect(host.querySelector("[data-table-count]")!.textContent).toBe("1 row · 2 columns"));
    expect(btn("Text").disabled).toBe(true);
    expect(btn("Text").title).toBe("Text view: files up to 2.0 MiB only (this one is 2.0 MiB).");
    expect(host.querySelector("[data-viewer=table]")!.textContent).toContain("Text view: files up to");
  });
});
