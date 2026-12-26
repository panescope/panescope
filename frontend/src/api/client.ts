import { transport } from "./transport";
import type { Health, NamedKey, Preset, Session, Snapshot } from "./types";
import { idNum, serverQuery } from "./types";
import { addr, hubAddr, machineBase, machineOf, pageMachine } from "./address";
import { isHeld, refusalOf, refusalText, type MachineRefusal } from "./machines";

export const SIGN_IN_URL = hubAddr("/oauth2/start?rd=/");

// While the health check says the machine shown is offline, needs an update or does not exist,
// every other GET of that machine is answered here with the hub's words and never sent: the
// views' pollers then ask nothing of the hub until the machine is back (the health check asks).
let held: MachineRefusal | null = null;

/** What the last health check said about the machine shown (null: nothing that lasts). */
export function holdMachine(r: MachineRefusal | null): void {
  held = isHeld(r) ? r : null;
}

function heldError(method: string, path: string): ApiError | null {
  const base = machineBase();
  if (!held || method !== "GET" || !pageMachine() || path === addr("/api/health") || !path.startsWith(base + "/")) return null;
  return new ApiError(refusalText(held), 503, "unreachable", null, null, held);
}

/** Thrown for any non-2xx API answer. kind tells the UI what to show. */
export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
    readonly kind: "auth" | "unreachable" | "http" | "network",
    /** Machine-readable reason from ``{"detail": {"code": …}}`` (e.g. ``tmux_unsupported``, P22). */
    readonly code: string | null = null,
    /** The drive (marked as slow) that did not answer: a 503 ``{"why": "no-answer", "drive": …}``. */
    readonly drive: string | null = null,
    /** The hub's answer about the machine shown (offline, update needed, …), header X-Panescope-Machine. */
    readonly machine: MachineRefusal | null = null,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

export const MACHINE_HEADER = "x-panescope-machine";

/** The hub refused a request to a machine: an ApiError in plain words, else null. */
async function machineError(r: Response, name?: string): Promise<ApiError | null> {
  const state = r.headers.get(MACHINE_HEADER);
  if (!state) return null;
  const body: unknown = await r.clone().json().catch(() => null);
  const m = refusalOf(state, body)!;
  return new ApiError(refusalText(m, undefined, name), r.status, r.status >= 502 ? "unreachable" : "http", null, null, m);
}

/** The drive of a "the drive does not answer" error, else null. */
export const noAnswerDrive = (e: unknown): string | null => (e instanceof ApiError ? e.drive : null);

/** The drive named by an error body ``{"why": "no-answer", "drive": "/mnt/x"}``. */
function driveOf(body: unknown): string | null {
  const b = body as { why?: unknown; drive?: unknown } | null;
  return b && typeof b === "object" && b.why === "no-answer" && typeof b.drive === "string" ? b.drive : null;
}

function detailText(detail: unknown): string | null {
  if (typeof detail === "string") return detail;
  if (detail && typeof detail === "object" && !Array.isArray(detail) && "message" in detail) {
    return String((detail as { message: unknown }).message);
  }
  if (Array.isArray(detail)) {
    // FastAPI 422: [{loc:[...], msg:"..."}]
    return detail
      .map((d) => {
        if (d && typeof d === "object" && "msg" in d) {
          const loc = Array.isArray((d as { loc?: unknown[] }).loc)
            ? (d as { loc: unknown[] }).loc.filter((x) => x !== "body").join(".")
            : "";
          return loc ? `${loc}: ${String((d as { msg: unknown }).msg)}` : String((d as { msg: unknown }).msg);
        }
        return String(d);
      })
      .join("; ");
  }
  return null;
}

/** True if a response is the oauth2-proxy sign-in flow rather than our API. */
export function looksLikeSignIn(r: Pick<Response, "redirected" | "url" | "headers" | "type">): boolean {
  if (r.type === "opaqueredirect") return true;
  if (r.redirected && /\/oauth2\//.test(r.url)) return true;
  const ct = r.headers.get("content-type") ?? "";
  return ct.includes("text/html");
}

async function backendDetail(r: Response): Promise<ApiError | null> {
  if (!(r.headers.get("content-type") ?? "").includes("application/json")) return null;
  try {
    const body = (await r.clone().json()) as { detail?: unknown };
    if (!body || typeof body !== "object" || body.detail === undefined) return null;
    const d = body.detail;
    const code = d && typeof d === "object" && "code" in d ? String((d as { code: unknown }).code) : null;
    return new ApiError(detailText(d) ?? `HTTP ${r.status}`, r.status, "http", code, driveOf(body));
  } catch {
    return null;
  }
}

/** Classify a failed/odd response; returns null if it is a JSON success. `machine`: whose answer it is, when
 * that may not be the machine shown. */
export async function readJson<T>(r: Response, machine?: string): Promise<T> {
  const refused = r.ok ? null : await machineError(r, machine);
  if (refused) throw refused;
  if (r.status === 502 || r.status === 503 || r.status === 504) {
    // A 503 with a JSON detail comes from the backend itself (a feature is off:
    // tmux too old, Netdata down, …); anything else is the proxy: backend or tunnel down.
    const err = r.status === 503 ? await backendDetail(r) : null;
    if (err) throw err;
    throw new ApiError("Backend unreachable (backend or tunnel down)", r.status, "unreachable");
  }
  if (looksLikeSignIn(r)) throw new ApiError("Not signed in", r.status, "auth");
  let body: unknown = null;
  const text = await r.text();
  if (text) {
    try {
      body = JSON.parse(text);
    } catch {
      throw new ApiError(`Unexpected response (HTTP ${r.status})`, r.status, r.ok ? "unreachable" : "http");
    }
  }
  if (!r.ok) {
    const d = body && typeof body === "object" ? detailText((body as { detail?: unknown }).detail) : null;
    const det = body && typeof body === "object" ? (body as { detail?: unknown }).detail : null;
    const code = det && typeof det === "object" && !Array.isArray(det) && "code" in det ? String((det as { code: unknown }).code) : null;
    throw new ApiError(d ?? `HTTP ${r.status}`, r.status, r.status === 401 ? "auth" : "http", code);
  }
  return body as T;
}

async function call<T>(method: string, path: string, body?: unknown): Promise<T> {
  const refused = heldError(method, path);
  if (refused) throw refused;
  let r: Response;
  try {
    r = await transport().fetch(path, {
      method,
      headers: body !== undefined ? { "Content-Type": "application/json" } : undefined,
      body: body !== undefined ? JSON.stringify(body) : undefined,
    });
  } catch (e) {
    throw new ApiError(`Network error: ${(e as Error).message ?? e}`, 0, "network");
  }
  return readJson<T>(r, machineOf(path) ?? undefined);
}

/** GET a JSON API path (used by api/system.ts, api/storage.ts). */
export function getJson<T>(path: string): Promise<T> {
  return call<T>("GET", path);
}

/** POST a JSON body (same origin; the backend checks Origin + JSON, D24). */
export function postJson<T>(path: string, body: unknown): Promise<T> {
  return call<T>("POST", path, body);
}

/** PUT a JSON body (D24 rules as POST). */
export function putJson<T>(path: string, body: unknown): Promise<T> {
  return call<T>("PUT", path, body);
}

// Every id below is the SPA's key (api/types.ts keyOf): "%7" acts on the default server as
// before, "lab/%7" adds ?server=lab.
const srv = (server: string | null | undefined) => (server ? `?server=${encodeURIComponent(server)}` : "");

export const api = {
  health: () => call<Health>("GET", addr("/api/health")),
  /** One server's sessions (null: the default one). */
  sessions: (server: string | null = null) => call<Snapshot>("GET", addr(`/api/sessions${srv(server)}`)),
  capture: (paneId: string, lines = 200) =>
    call<{ pane: string; data: string; width: number; height: number; cursor: { x: number; y: number } }>(
      "GET",
      addr(`/api/panes/${idNum(paneId)}/capture?lines=${lines}${serverQuery(paneId, "&")}`),
    ),
  sendText: (paneId: string, text: string, enter: boolean) =>
    call<{ ok: true }>("POST", addr(`/api/panes/${idNum(paneId)}/keys${serverQuery(paneId)}`), { text, enter }),
  sendKeys: (paneId: string, keys: NamedKey[]) =>
    call<{ ok: true }>("POST", addr(`/api/panes/${idNum(paneId)}/keys${serverQuery(paneId)}`), { keys }),
  /** ``server`` null: the default server (no parameter, as before). */
  newSession: (name: string, cwd: string, preset: Preset, server: string | null = null) =>
    // pane: the new session's first pane ("%7"); absent from older backends
    call<{ session: Session; pane?: string | null }>("POST", addr(`/api/sessions${srv(server)}`), { name, cwd, preset }),
  /** The folders under a typed directory that a new session would accept (``[]`` for anything else). */
  sessionDirs: (path: string) => call<{ dirs: string[] }>("GET", addr(`/api/sessions/dirs?path=${encodeURIComponent(path)}`)),
  renameSession: (sessionId: string, name: string) =>
    call<{ ok: true }>("PATCH", addr(`/api/sessions/${idNum(sessionId)}${serverQuery(sessionId)}`), { name }),
  renameWindow: (windowId: string, name: string) =>
    call<{ ok: true }>("PATCH", addr(`/api/windows/${idNum(windowId)}${serverQuery(windowId)}`), { name }),
  killSession: (sessionId: string) => call<{ ok: true }>("DELETE", addr(`/api/sessions/${idNum(sessionId)}${serverQuery(sessionId)}`)),
  killWindow: (windowId: string) => call<{ ok: true }>("DELETE", addr(`/api/windows/${idNum(windowId)}${serverQuery(windowId)}`)),
  killPane: (paneId: string) => call<{ ok: true }>("DELETE", addr(`/api/panes/${idNum(paneId)}${serverQuery(paneId)}`)),
};

export function errorText(e: unknown): string {
  const drive = noAnswerDrive(e);
  if (drive) return `The drive ${drive} does not answer. Try again later.`;
  if (e instanceof ApiError) {
    const pre =
      e.status === 409 ? "Conflict: " : e.status === 422 ? "Invalid: " : e.status === 403 ? "Forbidden: " : e.status === 404 ? "Not found: " : "";
    return pre + e.message;
  }
  return String((e as Error)?.message ?? e);
}
