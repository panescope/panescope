import type { SocketLike } from "../api/transport";

/** In-memory WebSocket stand-in for mock mode. The "server" side drives it via the handlers below. */
export class FakeSocket implements SocketLike {
  readyState = 0;
  binaryType: BinaryType = "blob";
  onopen: ((ev: Event) => void) | null = null;
  onmessage: ((ev: MessageEvent) => void) | null = null;
  onclose: ((ev: CloseEvent) => void) | null = null;
  onerror: ((ev: Event) => void) | null = null;
  /** Server side: called with what the client sends. */
  onClientSend: ((data: string | Uint8Array) => void) | null = null;
  /** Server side: called once when the socket closes (either side). */
  onServerClose: (() => void) | null = null;

  open(): void {
    if (this.readyState !== 0) return;
    this.readyState = 1;
    this.onopen?.(new Event("open"));
  }

  /** Server → client. */
  push(data: string | Uint8Array): void {
    if (this.readyState !== 1) return;
    let payload: string | ArrayBuffer;
    if (typeof data === "string") payload = data;
    else {
      const copy = new Uint8Array(data.length);
      copy.set(data);
      payload = copy.buffer;
    }
    this.onmessage?.(new MessageEvent("message", { data: payload }));
  }

  /** Server closes. */
  serverClose(code = 1000, reason = ""): void {
    if (this.readyState >= 2) return;
    this.readyState = 3;
    this.onServerClose?.();
    this.onclose?.(new CloseEvent("close", { code, reason, wasClean: code === 1000 }));
  }

  send(data: string | ArrayBufferLike | ArrayBufferView): void {
    if (this.readyState !== 1) throw new Error("socket not open");
    if (typeof data === "string") this.onClientSend?.(data);
    else if (ArrayBuffer.isView(data)) this.onClientSend?.(new Uint8Array(data.buffer, data.byteOffset, data.byteLength));
    else this.onClientSend?.(new Uint8Array(data as ArrayBuffer));
  }

  close(code = 1000, reason = ""): void {
    if (this.readyState >= 2) return;
    this.readyState = 3;
    this.onServerClose?.();
    setTimeout(() => this.onclose?.(new CloseEvent("close", { code, reason, wasClean: true })), 0);
  }
}
