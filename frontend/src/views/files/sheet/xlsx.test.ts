import { Inflate, strToU8, zipSync } from "fflate";
import { makeXlsx } from "./testBook";
import { NO_VIEW, TableEngine } from "../table/tableModel";
import { CELL_MAX, colIndex, LIMITS, NAME_MAX, SheetError, SHEETS_MAX, unzipEntry, Workbook, zipDirectory } from "./xlsx";

const STYLES = `<numFmts count="1"><numFmt numFmtId="164" formatCode="0.0%"/></numFmts>
<cellXfs count="5"><xf numFmtId="0"/><xf numFmtId="164"/><xf numFmtId="14"/><xf numFmtId="4"/><xf numFmtId="49"/></cellXfs>`;

const why = (f: () => unknown) => {
  try {
    f();
  } catch (e) {
    return e instanceof SheetError ? e.why : `other: ${(e as Error).message}`;
  }
  return "no error";
};

describe("the xlsx reader", () => {
  it("reads every sheet's name, with hidden ones marked", () => {
    const wb = new Workbook(makeXlsx({ sheets: [{ name: "Sales &amp; costs", xml: "" }, { name: "Notes", xml: "", state: "hidden" }] }));
    expect(wb.sheets).toEqual([
      { name: "Sales & costs", hidden: false },
      { name: "Notes", hidden: true },
    ]);
  });

  it("lists at most SHEETS_MAX sheets, each name cut at NAME_MAX characters, and counts them all", () => {
    const sheets = Array.from({ length: SHEETS_MAX + 5 }, (_, i) => ({ name: i === 0 ? "N".repeat(100_000) : i === 1 ? "" : `S${i}`, xml: i === 2 ? '<row r="1"><c r="A1"><v>7</v></c></row>' : "" }));
    const wb = new Workbook(makeXlsx({ sheets }));
    expect(wb.count).toBe(SHEETS_MAX + 5);
    expect(wb.sheets.length).toBe(SHEETS_MAX);
    expect(wb.sheets[0]!.name).toBe("N".repeat(NAME_MAX) + "…");
    expect(wb.sheets[1]!.name).toBe("Sheet 2");
    expect(wb.sheets[SHEETS_MAX - 1]!.name).toBe(`S${SHEETS_MAX - 1}`);
    expect(wb.read(2).rows).toEqual([["7"]]);
    expect(() => wb.read(SHEETS_MAX)).toThrow(SheetError);
  });

  it("gives each cell as the text Excel shows: shared and inline strings, numbers by their format, booleans, errors, cached formula results", () => {
    const xml = `<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c><c r="C1" t="inlineStr"><is><t>inline</t></is></c></row>
<row r="2"><c r="A2" s="1"><v>0.256</v></c><c r="B2" s="2"><v>45000</v></c><c r="C2" s="3"><v>1234.5</v></c><c r="D2"><v>0.30000000000000004</v></c></row>
<row r="3"><c r="A3" t="b"><v>1</v></c><c r="B3" t="e"><v>#DIV/0!</v></c><c r="C3"><f>SUM(A2:C2)</f><v>42</v></c><c r="D3" t="str"><f>A1&amp;"x"</f><v>namex</v></c></row>`;
    const wb = new Workbook(makeXlsx({ sheets: [{ name: "S", xml }], strings: ["<si><t>name</t></si>", '<si><r><t xml:space="preserve">rich </t></r><r><t>text</t></r><rPh><t>ignored</t></rPh></si>'], styles: STYLES }));
    const s = wb.read(0);
    expect(s.rows).toEqual([
      ["name", "rich text", "inline"],
      ["25.6%", "3/15/2023", "1,234.50", "0.3"],
      ["TRUE", "#DIV/0!", "42", "namex"],
    ]);
    expect(s).toMatchObject({ width: 4, cut: false, wide: null });
    // The stored numbers behind the text, where they differ (none for 42: General shows it as stored).
    expect(s.raw).toEqual([undefined, ["0.256", "45000", "1234.5", "0.30000000000000004"], undefined]);
  });

  it("lets the table sort, filter and count a sheet's formatted numbers by their stored values", () => {
    const vals = [1234.5, -8.25, 99999, 0.5, -12345];
    const xml = `<row r="1"><c r="A1" t="inlineStr"><is><t>amount</t></is></c></row>` + vals.map((v, i) => `<row r="${i + 2}"><c r="A${i + 2}" s="3"><v>${v}</v></c></row>`).join("");
    const s = new Workbook(makeXlsx({ sheets: [{ name: "S", xml }], styles: STYLES })).read(0);
    const e = new TableEngine();
    e.loadRows(s.rows, s.cut, s.raw);
    e.configure({ delim: null, header: true, fallback: "," });
    const shown = (view = NO_VIEW) => e.page(0, 100, view).rows.map((r) => r[0]);
    expect(shown()).toEqual(["1,234.50", "-8.25", "99,999.00", "0.50", "-12,345.00"]);
    expect(shown({ ...NO_VIEW, sort: { col: 0, dir: "asc" } })).toEqual(["-12,345.00", "-8.25", "0.50", "1,234.50", "99,999.00"]);
    expect(shown({ ...NO_VIEW, filters: [{ col: 0, op: "gt", value: "1000" }] })).toEqual(["1,234.50", "99,999.00"]);
    expect(shown({ ...NO_VIEW, filters: [{ col: 0, op: "equals", value: "1,234.50" }] })).toEqual(["1,234.50"]);
    expect(e.stats(0)).toMatchObject({ numbers: 5, min: -12345, max: 99999 });
  });

  it("keeps a cell holding HTML as its text", () => {
    const html = "<b>bold</b><img src=x onerror=alert(1)><script>alert(2)</script>";
    const esc = html.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
    const wb = new Workbook(makeXlsx({ sheets: [{ name: "S", xml: `<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="inlineStr"><is><t><![CDATA[${html}]]></t></is></c></row>` }], strings: [`<si><t>${esc}</t></si>`] }));
    expect(wb.read(0).rows).toEqual([[html, html]]);
  });

  it("starts at the first used row and column, keeps gaps as empty cells, reads cells without a reference in order", () => {
    const xml = `<row r="3"><c r="C3"><v>1</v></c><c r="E3"><v>2</v></c></row><row r="5"><c><v>7</v></c><c><v>8</v></c></row><row r="6"><c r="D6" s="0"/></row>`;
    const s = new Workbook(makeXlsx({ sheets: [{ name: "S", xml }] })).read(0);
    // Row 3 → first row; row 4 empty; row 5's cells have no r, so they are A5 and B5: column A is now the first used one.
    expect(s.rows).toEqual([["", "", "1", "", "2"], [], ["7", "8"]]);
    expect(s.width).toBe(5);
  });

  it("uses the 1904 date system when the workbook says so", () => {
    const wb = new Workbook(makeXlsx({ sheets: [{ name: "S", xml: `<row r="1"><c r="A1" s="2"><v>0</v></c></row>` }], styles: STYLES, date1904: true }));
    expect(wb.read(0).rows).toEqual([["1/1/1904"]]);
  });

  it("an empty or chart-like sheet has no rows", () => {
    expect(new Workbook(makeXlsx({})).read(0)).toEqual({ rows: [], raw: [], width: 0, cut: false, wide: null });
  });

  it("stops at the row, column and cell caps and says so", () => {
    const rows = Array.from({ length: 10 }, (_, i) => `<row r="${i + 1}"><c r="A${i + 1}"><v>${i}</v></c><c r="H${i + 1}"><v>${i}</v></c></row>`).join("");
    const bytes = makeXlsx({ sheets: [{ name: "S", xml: rows }] });
    const byRows = new Workbook(bytes, { ...LIMITS, rows: 4 }).read(0);
    expect(byRows.rows.length).toBe(4);
    expect(byRows.cut).toBe(true);
    const byCols = new Workbook(bytes, { ...LIMITS, cols: 3 }).read(0);
    expect(byCols).toMatchObject({ width: 3, wide: 8, cut: false });
    expect(byCols.rows[0]).toEqual(["0", "", ""]);
    const byCells = new Workbook(bytes, { ...LIMITS, cells: 20 }).read(0);
    expect(byCells.cut).toBe(true);
    expect(byCells.rows.length).toBe(3);
  });

  it("refuses a zip whose directory unpacks past the limit, before unpacking anything", () => {
    const bytes = makeXlsx({ sheets: [{ name: "S", xml: `<row r="1"><c r="A1"><v>1</v></c></row>` }] });
    // Say the sheet unpacks to 300 MiB in the central directory only: an unpacked entry would fail
    // its size check ("broken"), so "unpacks-too-large" shows the refusal came first.
    const dir = zipDirectory(bytes);
    const sheet = dir.findIndex((e) => e.name === "xl/worksheets/sheet1.xml");
    let p = new DataView(bytes.buffer, bytes.byteOffset).getUint32(bytes.length - 22 + 16, true);
    for (let k = 0; k < sheet; k++) p += 46 + dir[k]!.name.length + (bytes[p + 30]! | (bytes[p + 31]! << 8)) + (bytes[p + 32]! | (bytes[p + 33]! << 8));
    new DataView(bytes.buffer, bytes.byteOffset).setUint32(p + 24, 300 * 1024 * 1024, true);
    expect(why(() => new Workbook(bytes))).toBe("unpacks-too-large");
    // Exactly at the limit the directory passes, and the sheet, read later, is found not to match it.
    const total = zipDirectory(bytes).reduce((a, e) => a + e.usize, 0);
    expect(total).toBeGreaterThan(200 * 1024 * 1024);
    const wb = new Workbook(bytes, { ...LIMITS, unpacked: total });
    expect(why(() => wb.read(0))).toBe("broken");
  });

  it("refuses an entry that unpacks to more than its directory says", () => {
    const bytes = makeXlsx({ sheets: [{ name: "S", xml: `<row r="1"><c r="A1"><v>${"9".repeat(5000)}</v></c></row>` }] });
    const dir = zipDirectory(bytes);
    const sheet = dir.findIndex((e) => e.name === "xl/worksheets/sheet1.xml");
    let p = new DataView(bytes.buffer, bytes.byteOffset).getUint32(bytes.length - 22 + 16, true);
    for (let k = 0; k < sheet; k++) p += 46 + dir[k]!.name.length + (bytes[p + 30]! | (bytes[p + 31]! << 8)) + (bytes[p + 32]! | (bytes[p + 33]! << 8));
    new DataView(bytes.buffer, bytes.byteOffset).setUint32(p + 24, 100, true);
    const wb = new Workbook(bytes);
    expect(why(() => wb.read(0))).toBe("broken");
  });

  it("calls a file that is no workbook broken", () => {
    expect(why(() => new Workbook(strToU8("just text, not a zip")))).toBe("broken");
    expect(why(() => new Workbook(zipSync({ "a.txt": strToU8("x") })))).toBe("broken");
    const good = makeXlsx({});
    expect(why(() => new Workbook(good.subarray(0, good.length - 40)))).toBe("broken");
    const badXml = makeXlsx({ sheets: [{ name: "S", xml: "<row><c><v>1</c></row>" }] });
    expect(why(() => new Workbook(badXml).read(0))).toBe("broken");
  });

  it("shows the stored number for a format longer than Excel takes, and applies one at that length", () => {
    const styles = (code: string) => `<numFmts><numFmt numFmtId="164" formatCode="${code}"/></numFmts><cellXfs><xf numFmtId="0"/><xf numFmtId="164"/></cellXfs>`;
    const xml = `<row r="1"><c r="A1" s="1"><v>7</v></c><c r="B1" s="1"><v>0.5</v></c></row>`;
    for (const n of [2000, 20000]) expect(new Workbook(makeXlsx({ sheets: [{ name: "S", xml }], styles: styles("0".repeat(n)) })).read(0).rows).toEqual([["7", "0.5"]]);
    const at = new Workbook(makeXlsx({ sheets: [{ name: "S", xml }], styles: styles("0".repeat(255)) })).read(0);
    expect(at.rows[0]![0]).toBe("0".repeat(254) + "7");
    expect(at.raw[0]![0]).toBe("7");
  });

  it("cuts a cell's text at Excel's limit, for shared and inline strings and stored values", () => {
    const big = "B".repeat(300 * 1024);
    const xml = `<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="inlineStr"><is><t>${big}</t></is></c><c r="C1" t="str"><v>${big}</v></c><c t="s"><v>1</v></c></row>`; // the last cell, with no reference, is the next column
    const runs = `<si>${Array.from({ length: 40 }, () => `<r><t>${"r".repeat(1000)}</t></r>`).join("")}</si>`;
    const s = new Workbook(makeXlsx({ sheets: [{ name: "S", xml }], strings: [`<si><t>${big}</t></si>`, runs] })).read(0);
    const want = "B".repeat(CELL_MAX) + "…";
    expect(s.rows[0]!.slice(0, 3)).toEqual([want, want, want]);
    expect(s.rows[0]![3]).toBe("r".repeat(CELL_MAX) + "…");
  });

  it("stops at the character budget and says so", () => {
    const rows = Array.from({ length: 10 }, (_, i) => `<row r="${i + 1}"><c r="A${i + 1}" t="inlineStr"><is><t>${"x".repeat(100)}</t></is></c></row>`).join("");
    const s = new Workbook(makeXlsx({ sheets: [{ name: "S", xml: rows }] }), { ...LIMITS, chars: 450 }).read(0);
    expect(s.cut).toBe(true);
    expect(s.rows.length).toBe(4);
  });

  it("stops unpacking an entry once it runs past its declared size", () => {
    const bytes = zipSync({ "a.bin": new Uint8Array(32 * 1024 * 1024) }, { level: 9 });
    const e = { ...zipDirectory(bytes)[0]!, usize: 100 };
    expect(e.csize).toBeGreaterThan(4 * 4096); // more input steps than the reader should take
    const push = vi.spyOn(Inflate.prototype, "push");
    expect(why(() => unzipEntry(bytes, e))).toBe("broken");
    expect(push.mock.calls.length).toBe(1);
    push.mockRestore();
    // The same entry at its true size unpacks whole.
    expect(unzipEntry(bytes, zipDirectory(bytes)[0]!).length).toBe(32 * 1024 * 1024);
  });

  it("reads column letters", () => {
    expect([colIndex("A1"), colIndex("Z9"), colIndex("AA1"), colIndex("XFD1048576"), colIndex("12")]).toEqual([0, 25, 26, 16383, -1]);
  });
});
