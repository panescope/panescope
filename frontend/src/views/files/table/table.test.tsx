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
  let ranges: (string | null)[];
  let prev: Transport;
  let answer: (path: string) => Response;
  beforeEach(() => {
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
    calls = [];
    prev = transport();
    ranges = [];
    setTransport({ ...prev, fetch: async (p: string, init?: RequestInit) => (calls.push(p), ranges.push((init?.headers as Record<string, string> | undefined)?.Range ?? null), answer(p)) } as Transport);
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
    await act(async () => host.querySelector<HTMLButtonElement>('thead button[title="Sort by n"]')!.click());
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
    expect(ranges[ranges.length - 1]).toBe(`bytes=0-${64 * 1024 * 1024 - 1}`);
  });

  const set = (el: HTMLInputElement | HTMLSelectElement, value: string) =>
    act(async () => {
      const proto = el instanceof HTMLSelectElement ? HTMLSelectElement.prototype : HTMLInputElement.prototype;
      Object.getOwnPropertyDescriptor(proto, "value")!.set!.call(el, value);
      el.dispatchEvent(new Event(el instanceof HTMLSelectElement ? "change" : "input", { bubbles: true }));
    });
  const q = <T extends Element>(sel: string) => host.querySelector<T>(sel)!;
  const count = () => q("[data-table-count]").textContent;
  const PEOPLE = "name,city,score\nAda,Avalon,10\nBo,Brightwater,3\nCy,Avalon,\nDi,Cobalt Bay,7.5\n";

  it("searches all columns, filters a column, and goes to a row within the filtered rows", async () => {
    answer = text(PEOPLE);
    await show("p.csv");
    await set(q('input[aria-label="Search all columns"]'), "BAY");
    await vi.waitFor(() => expect(count()).toBe("1 of 4 rows · 3 columns"));
    expect(cells(0)).toEqual(["Di"]);
    await set(q('input[aria-label="Search all columns"]'), "");
    await vi.waitFor(() => expect(count()).toBe("4 rows · 3 columns"));

    const filtersBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.trim().startsWith("Filters"))!;
    await act(async () => filtersBtn.click());
    await set(q('select[aria-label="Filter column"]'), "2");
    await set(q('select[aria-label="Filter test"]'), "gt");
    await set(q('input[aria-label="Filter value"]'), "5");
    await vi.waitFor(() => expect(cells(0)).toEqual(["Ada", "Di"]));
    expect(count()).toBe("2 of 4 rows · 3 columns");
    expect(filtersBtn.textContent?.trim()).toBe("Filters (1)");

    await set(q('input[aria-label="Go to row"]'), "2");
    await act(async () => q<HTMLFormElement>("form").requestSubmit());
    await vi.waitFor(() => expect(host.textContent).toContain("Row 2 is hidden by the filters or the search."));
    await set(q('input[aria-label="Go to row"]'), "4");
    await act(async () => q<HTMLFormElement>("form").requestSubmit());
    await vi.waitFor(() => expect(q('tr[data-row="4"]').className).toContain("outline"));

    await set(q('select[aria-label="Filter test"]'), "empty");
    await vi.waitFor(() => expect(cells(0)).toEqual(["Cy"]));
    await act(async () => q<HTMLButtonElement>('[aria-label="Remove filter"]').click());
    await vi.waitFor(() => expect(count()).toBe("4 rows · 3 columns"));
  });

  it("shows a column's statistics on demand, over the rows shown", async () => {
    answer = text(PEOPLE);
    await show("p.csv");
    expect(host.querySelector("[data-table-stats]")).toBeNull();
    await act(async () => btn("Statistics of score").click());
    await vi.waitFor(() => expect(q("[data-table-stats]").textContent).toContain("mean 6.8333"));
    const s = q("[data-table-stats]").textContent!;
    for (const part of ["4 rows", "3 filled", "1 empty", "4 distinct", "3 numbers", "min 3", "max 10"]) expect(s).toContain(part);
    await set(q('input[aria-label="Search all columns"]'), "avalon");
    await vi.waitFor(() => expect(q("[data-table-stats]").textContent).toContain("2 rows shown"));
    expect(q("[data-table-stats]").textContent).toContain("mean 10");
    await act(async () => btn("Close statistics").click());
    expect(host.querySelector("[data-table-stats]")).toBeNull();
  });

  it("hides and shows columns", async () => {
    answer = text(PEOPLE);
    await show("p.csv");
    const colsBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.trim().startsWith("Columns"))!;
    await act(async () => colsBtn.click());
    await act(async () => q<HTMLInputElement>('input[aria-label="Show city"]').click());
    expect([...host.querySelectorAll("thead th")].map((th) => th.textContent)).toEqual(["#", "name", "score"]);
    expect(cells(1)).toEqual(["10", "3", "", "7.5"]);
    expect(colsBtn.textContent?.trim()).toBe("Columns (1 hidden)");
    await act(async () => [...host.querySelectorAll("button")].find((b) => b.textContent?.trim() === "Show all")!.click());
    expect(host.querySelectorAll("thead th").length).toBe(4);
  });

  it("selects a cell and copies its whole value", async () => {
    answer = text('a,b\n1,"long\nvalue"\n');
    await show("c.csv");
    const writeText = vi.fn(async () => undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    await act(async () => (host.querySelectorAll("tbody td")[2] as HTMLElement).click());
    expect(q("[data-table-cell]").textContent).toContain("Row 1 · b");
    expect(host.querySelector("style")!.textContent).toContain('tr[data-row="1"] > td[data-c="1"]');
    await act(async () => [...q("[data-table-cell]").querySelectorAll("button")][0]!.click());
    expect(writeText).toHaveBeenCalledWith("long\nvalue");
    await vi.waitFor(() => expect(q("[data-table-cell]").textContent).toContain("Copied"));
    await act(async () => btn("Clear the selection").click());
    expect(host.querySelector("[data-table-cell]")).toBeNull();
  });

  it("shows a very long cell shortened, and copies all of it", async () => {
    const long = "x".repeat(50_000);
    answer = text(`a,b\n1,${long}\n`);
    await show("l.csv");
    const td = host.querySelectorAll("tbody td")[2] as HTMLElement;
    expect(td.textContent).toBe("x".repeat(300) + "…");
    const writeText = vi.fn(async () => undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    await act(async () => td.click());
    await act(async () => [...q("[data-table-cell]").querySelectorAll("button")][0]!.click());
    await vi.waitFor(() => expect(writeText).toHaveBeenCalledWith(long));
  });

  it("offers the download when the table cannot be read", async () => {
    answer = (p) => (p.startsWith("/api/files/text") ? json({ detail: "too large" }, 413) : json({ detail: "boom" }, 500));
    await show("e.csv", entry("e.csv", TEXT_MAX + 5)).catch(() => undefined);
    await vi.waitFor(() => expect(host.textContent).toContain("Cannot read this table"));
    expect(host.querySelector("a[download]")).not.toBeNull();
  });

  it("reads the first 64 MiB of a larger file and says the table is partial", async () => {
    answer = (p) =>
      p.startsWith("/api/files/text") ? json({ detail: "too large" }, 413) : new Response("a,b\n1,2\n3,", { status: 206, headers: { "content-range": "bytes 0-67108863/200000000" } });
    await show("huge.csv", entry("huge.csv", 200_000_000));
    await vi.waitFor(() => expect(count()).toBe("1 row · 2 columns"));
    expect(q("[data-table-partial]").textContent).toBe(
      "Partial table: only the first 64 MiB of 191 MiB are loaded (1 row). Sort, filters, search and statistics cover these rows only; download the file for all of it.",
    );
  });

  it("says a binary or non-UTF-8 file over the editor's limit cannot be shown", async () => {
    answer = (p) => (p.startsWith("/api/files/text") ? json({ detail: "too large" }, 413) : new Response(new Uint8Array([0x61, 0x2c, 0xff, 0x0a])));
    await show("bad.csv", entry("bad.csv", TEXT_MAX + 5)).catch(() => undefined);
    await vi.waitFor(() => expect(host.textContent).toContain("Binary file"));
    expect(host.querySelector('[aria-label="Text"]')).toBeNull();
    expect(host.querySelector("a[download]")).not.toBeNull();
  });
});
