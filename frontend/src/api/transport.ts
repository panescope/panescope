// The one seam between the app and the network. Real mode: fetch + WebSocket,
// same origin, relative URLs (D3). Mock mode (?mock=1): src/mock installs an
// in-browser fake through setTransport() before the app renders.

/** The subset of the WebSocket API the app uses (the mock implements it). */
export interface SocketLike {
  readonly readyState: number;
  binaryType: BinaryType;
  onopen: ((ev: Event) => void) | null;
  onmessage: ((ev: MessageEvent) => void) | null;
  onclose: ((ev: CloseEvent) => void) | null;
  onerror: ((ev: Event) => void) | null;
  send(data: string | ArrayBufferLike | ArrayBufferView): void;
  close(code?: number, reason?: string): void;
}

export interface Transport {
  readonly mock: boolean;
  fetch(path: string, init?: RequestInit): Promise<Response>;
  socket(path: string): SocketLike;
  /** Mock only: an upload without XHR (real mode uses XHR for progress, api/files.ts). */
  upload?(path: string, body: Blob, onProgress: (sent: number, total: number) => void): Promise<Response>;
  /** Mock only: a URL for <img>/<a download> of /api/files/raw|download (real mode: the path itself). */
  fileUrl?(path: string): string;
}

export function wsUrl(path: string, loc: Pick<Location, "protocol" | "host"> = window.location): string {
  const proto = loc.protocol === "https:" ? "wss:" : "ws:";
  return `${proto}//${loc.host}${path}`;
}

const realTransport: Transport = {
  mock: false,
  fetch: (path, init) => window.fetch(path, { credentials: "same-origin", cache: "no-store", ...init }),
  socket: (path) => new WebSocket(wsUrl(path)),
};

let current: Transport = realTransport;

export function setTransport(t: Transport): void {
  current = t;
}

export function transport(): Transport {
  return current;
}

export const WS_OPEN = 1;
