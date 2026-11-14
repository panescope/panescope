import { ApiError, looksLikeSignIn, readJson } from "./client";
import { idNum } from "./types";
import { wsUrl } from "./transport";

const res = (status: number, body: string, ct = "application/json") => new Response(body, { status, headers: { "content-type": ct } });

describe("api client", () => {
  it("parses JSON success", async () => {
    expect(await readJson(res(200, '{"ok":true}'))).toEqual({ ok: true });
  });
  it("classifies gateway errors as unreachable even when HTML", async () => {
    await expect(readJson(res(502, "<html>bad gateway</html>", "text/html"))).rejects.toMatchObject({ kind: "unreachable" });
  });
  it("treats a backend 503 with a JSON detail as a feature error, not unreachable (P22)", async () => {
    const body = '{"detail":{"code":"tmux_unsupported","message":"tmux 3.2a; >= 3.8 is required","version":"3.2a"}}';
    await expect(readJson(res(503, body))).rejects.toMatchObject({ kind: "http", status: 503, code: "tmux_unsupported", message: "tmux 3.2a; >= 3.8 is required" });
    await expect(readJson(res(503, '{"detail":"netdata unreachable"}'))).rejects.toMatchObject({ kind: "http", code: null, message: "netdata unreachable" });
    await expect(readJson(res(503, "<html>503</html>", "text/html"))).rejects.toMatchObject({ kind: "unreachable" });
    await expect(readJson(res(503, "{}"))).rejects.toMatchObject({ kind: "unreachable" });
  });
  it("classifies an HTML login page as auth", async () => {
    await expect(readJson(res(200, "<html>sign in</html>", "text/html"))).rejects.toMatchObject({ kind: "auth" });
    expect(looksLikeSignIn({ type: "opaqueredirect", redirected: false, url: "", headers: new Headers() } as Response)).toBe(true);
  });
  it("surfaces FastAPI details", async () => {
    await expect(readJson(res(409, '{"detail":"session x exists"}'))).rejects.toMatchObject({ status: 409, message: "session x exists" });
    const e: ApiError = await readJson<never>(res(422, '{"detail":[{"loc":["body","cwd"],"msg":"must exist"}]}')).catch((x: ApiError) => x);
    expect(e).toBeInstanceOf(ApiError);
    expect(e.message).toBe("cwd: must exist");
    await expect(readJson(res(401, '{"detail":"unauthorized"}'))).rejects.toMatchObject({ kind: "auth" });
  });
  it("ids and ws urls", () => {
    expect(idNum("%7")).toBe("7");
    expect(idNum("$3")).toBe("3");
    expect(idNum("@12")).toBe("12");
    expect(wsUrl("/ws/events", { protocol: "https:", host: "panescope.example.org" })).toBe("wss://panescope.example.org/ws/events");
    expect(wsUrl("/ws/x", { protocol: "http:", host: "127.0.0.1:5173" })).toBe("ws://127.0.0.1:5173/ws/x");
  });
});
