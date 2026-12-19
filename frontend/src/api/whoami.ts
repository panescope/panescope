// GET /api/whoami (D71, P37/P43): who the backend authenticated, how, and in which mode.
// Logout exists only for a built-in Google session (standalone): POST /auth/logout, which the
// backend checks against [server] origin (the browser sends Origin on a same-origin POST).
// Always the hub's own: on a machine's pages the login is still the hub's.
import { hubAddr } from "./address";
import { getJson, SIGN_IN_URL } from "./client";
import { transport } from "./transport";

export type AuthVia = "google" | "cert" | "unknown";
export type AuthMode = "proxy" | "standalone";
export type WhoAmI = { email: string; via: AuthVia; mode?: AuthMode };

export const LOGIN_URL = hubAddr("/auth/login");
export const LOGOUT_URL = hubAddr("/auth/logout");

export const whoamiApi = { get: () => getJson<WhoAmI>(hubAddr("/api/whoami")) };

/** Short display name: the device for a certificate ("cert:laptop" → "laptop"), else the email. */
export function identityName(w: WhoAmI): string {
  return w.via === "cert" && w.email.startsWith("cert:") ? w.email.slice(5) : w.email;
}

/** How the browser got in, for the menu ("Google via the proxy", "client certificate", …). */
export function methodText(w: WhoAmI): string {
  const how = w.via === "cert" ? "client certificate" : w.via === "google" ? "Google" : "unknown method";
  return w.mode === "standalone" ? how : `${how} (via the proxy)`;
}

/** Only a built-in Google session can be ended here; certificates and the proxy's login cannot. */
export function canLogout(w: WhoAmI | null): boolean {
  return !!w && w.mode === "standalone" && w.via === "google";
}

/** Where "Sign in again" goes: the built-in login in standalone, oauth2-proxy otherwise. */
export function signInUrl(w: WhoAmI | null): string {
  return w?.mode === "standalone" ? LOGIN_URL : SIGN_IN_URL;
}

let last: WhoAmI | null = null;
/** The last answer (kept for the auth banner, which shows when /api/whoami no longer answers). */
export function lastWhoAmI(): WhoAmI | null {
  return last;
}
export async function fetchWhoAmI(): Promise<WhoAmI> {
  last = await whoamiApi.get();
  return last;
}

/** End the Google session, then go to the login page. Resolves false when the backend refused. */
export async function logout(go: (url: string) => void = (u) => window.location.assign(u)): Promise<boolean> {
  let ok = false;
  try {
    ok = (await transport().fetch(LOGOUT_URL, { method: "POST" })).ok;
  } catch {
    ok = false;
  }
  if (ok) {
    last = null;
    go(LOGIN_URL);
  }
  return ok;
}
