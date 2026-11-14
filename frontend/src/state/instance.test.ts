import { describe, expect, it } from "vitest";
import { tildify } from "../lib/format";
import { mockInstance } from "../mock/server";
import { vscodeUnavailable } from "../views/projects/parts";
import { getInstance, INSTANCE_KEY, machineName, setInstance } from "./instance";

describe("instance (P21/P25)", () => {
  it("names the machine, or says 'the server'", () => {
    expect(machineName(null)).toBe("the server");
    expect(machineName(null, true)).toBe("The server");
    expect(machineName(mockInstance(false))).toBe("workstation");
  });

  it("publishes, persists and sets the home for tildify", () => {
    const v = mockInstance(false);
    setInstance(v);
    expect(getInstance()).toBe(v);
    expect(JSON.parse(localStorage.getItem(INSTANCE_KEY)!).name).toBe("workstation");
    expect(tildify(`${v.home}/Projects/x`)).toBe("~/Projects/x");
  });

  it("explains why VS Code cannot open", () => {
    expect(vscodeUnavailable(null)).toBeNull();
    expect(vscodeUnavailable(mockInstance(false))).toBeNull();
    expect(vscodeUnavailable(mockInstance(true))).toMatch(/not installed/);
    const off = mockInstance(false);
    off.features.vscode = { ok: false, enabled: false };
    expect(vscodeUnavailable(off)).toBe("turned off in panescope.toml");
  });
});
