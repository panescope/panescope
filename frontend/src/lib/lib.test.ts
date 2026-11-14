import { b64ToBytes, bytesToB64, concatBytes, strToB64 } from "./base64";
import { formatAge, formatBytes, formatCpu, setHome, tildify } from "./format";
import { prepareCapture } from "./ansi";

const dec = new TextDecoder();

describe("base64", () => {
  it("decodes to bytes incl. non-ASCII and high bytes", () => {
    const bytes = new Uint8Array([0, 1, 127, 128, 200, 255, 0x1b, 0x5b]);
    expect([...b64ToBytes(bytesToB64(bytes))]).toEqual([...bytes]);
    expect(dec.decode(b64ToBytes(strToB64("héllo ✻ \x1b[31m")))).toBe("héllo ✻ \x1b[31m");
    expect(b64ToBytes("").length).toBe(0);
    expect(dec.decode(b64ToBytes("aGk="))).toBe("hi");
  });
  it("handles large inputs", () => {
    const big = new Uint8Array(200_000).map((_, i) => i % 256);
    expect(b64ToBytes(bytesToB64(big))).toEqual(big);
  });
  it("concatenates", () => {
    expect([...concatBytes([new Uint8Array([1]), new Uint8Array([2, 3])])]).toEqual([1, 2, 3]);
  });
});

describe("format", () => {
  it("bytes", () => {
    expect(formatBytes(null)).toBe("—");
    expect(formatBytes(512)).toBe("512 B");
    expect(formatBytes(1536)).toBe("1.5 KiB");
    expect(formatBytes(3.2 * 1024 ** 3)).toBe("3.2 GiB");
    expect(formatBytes(300 * 1024 ** 2)).toBe("300 MiB");
  });
  it("cpu", () => {
    expect(formatCpu(0.01)).toBe("0%");
    expect(formatCpu(3.27)).toBe("3.3%");
    expect(formatCpu(187.4)).toBe("187%");
    expect(formatCpu(null)).toBe("—");
  });
  it("age", () => {
    expect(formatAge(4.9)).toBe("4s");
    expect(formatAge(-3)).toBe("0s");
    expect(formatAge(125)).toBe("2m");
    expect(formatAge(7300)).toBe("2h");
    expect(formatAge(200000)).toBe("2d");
    expect(formatAge(null)).toBe("—");
  });
  it("tildify", () => {
    expect(tildify("/home/alice/Projects/x")).toBe("/home/alice/Projects/x"); // home unknown yet
    setHome("/home/alice");
    expect(tildify("/home/alice/Projects/x")).toBe("~/Projects/x");
    expect(tildify("/srv/x/y", "/srv/x")).toBe("~/y");
    expect(tildify("/home/alice")).toBe("~");
    expect(tildify("/home/alicex")).toBe("/home/alicex");
  });
});

describe("prepareCapture", () => {
  const enc = new TextEncoder();
  it("drops the final newline, makes LF CRLF, positions the cursor", () => {
    const out = dec.decode(prepareCapture(enc.encode("a\nb\n\n"), { x: 2, y: 1 }));
    expect(out).toBe("a\r\nb\r\n\x1b[2;3H");
  });
  it("is idempotent for CRLF data", () => {
    expect(dec.decode(prepareCapture(enc.encode("a\r\nb\r\n")))).toBe("a\r\nb");
  });
});
