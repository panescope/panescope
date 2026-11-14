import { canLogout, identityName, LOGIN_URL, logout, methodText, signInUrl, type WhoAmI } from "./whoami";
import { SIGN_IN_URL } from "./client";
import { setTransport, transport, type Transport } from "./transport";

const g: WhoAmI = { email: "a@b.c", via: "google", mode: "standalone" };
const c: WhoAmI = { email: "cert:laptop", via: "cert", mode: "standalone" };
const pg: WhoAmI = { email: "a@b.c", via: "google", mode: "proxy" };
const pc: WhoAmI = { email: "cert:alice-laptop", via: "cert", mode: "proxy" };

describe("whoami (P37, P43)", () => {
  it("names the device for a certificate, the email otherwise", () => {
    expect(identityName(c)).toBe("laptop");
    expect(identityName(pc)).toBe("alice-laptop");
    expect(identityName(g)).toBe("a@b.c");
  });
  it("says how the browser got in", () => {
    expect(methodText(g)).toBe("Google");
    expect(methodText(c)).toBe("client certificate");
    expect(methodText(pg)).toBe("Google (via the proxy)");
    expect(methodText(pc)).toBe("client certificate (via the proxy)");
    expect(methodText({ email: "a@b.c", via: "google" })).toBe("Google (via the proxy)"); // an older backend
  });
  it("offers logout only for a standalone Google session", () => {
    expect(canLogout(g)).toBe(true);
    for (const w of [c, pg, pc, null]) expect(canLogout(w)).toBe(false);
  });
  it("signs in again where the mode logs in", () => {
    expect(signInUrl(g)).toBe(LOGIN_URL);
    expect(signInUrl(pg)).toBe(SIGN_IN_URL);
    expect(signInUrl(null)).toBe(SIGN_IN_URL);
  });
  it("logout POSTs /auth/logout, then goes to /auth/login; stays on a refusal", async () => {
    const prev = transport();
    const calls: [string, RequestInit | undefined][] = [];
    let status = 200;
    setTransport({ ...prev, fetch: (p: string, i?: RequestInit) => (calls.push([p, i]), Promise.resolve(new Response("{}", { status }))) } as Transport);
    try {
      const went: string[] = [];
      expect(await logout((u) => went.push(u))).toBe(true);
      expect(calls).toEqual([["/auth/logout", { method: "POST" }]]);
      expect(went).toEqual(["/auth/login"]);
      status = 403;
      expect(await logout((u) => went.push(u))).toBe(false);
      expect(went).toEqual(["/auth/login"]);
    } finally {
      setTransport(prev);
    }
  });
});
