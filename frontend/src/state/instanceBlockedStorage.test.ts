// A browser that blocks site data throws on every access to `localStorage`, `typeof` included
// (the getter on window throws SecurityError). The module must still load, or the app renders blank.
import { afterEach, describe, expect, it, vi } from "vitest";
import { mockInstance } from "../mock/server";

const original = Object.getOwnPropertyDescriptor(globalThis, "localStorage");

afterEach(() => {
  if (original) Object.defineProperty(globalThis, "localStorage", original);
  vi.resetModules();
});

describe("instance with blocked site data", () => {
  it("loads, starts empty and keeps the value in memory", async () => {
    Object.defineProperty(globalThis, "localStorage", {
      configurable: true,
      get() {
        throw new DOMException("The operation is insecure.", "SecurityError");
      },
    });
    expect(() => typeof localStorage).toThrow();
    vi.resetModules();
    const m = await import("./instance");
    expect(m.getInstance()).toBeNull();
    const v = mockInstance(false);
    expect(() => m.setInstance(v)).not.toThrow();
    expect(m.getInstance()).toBe(v);
  });
});
