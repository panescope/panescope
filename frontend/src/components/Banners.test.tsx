import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import type { InstanceWarning } from "../api/instance";
import { ExpiryBanner } from "./Banners";

// P58: the expiry banner shows each warning's text and its command; nothing when empty.
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const WARNINGS: InstanceWarning[] = [
  { id: "server_cert", text: "Server certificate ends 2026-12-01 (in 18 days): after that browsers refuse the panel.", cmd: "panescope cert server && systemctl --user restart panescope" },
  { id: "device:0A1B", text: "Device certificate phone ended 2026-11-01: it is refused.", cmd: "mv ~/.config/panescope/ca/devices/phone ~/.config/panescope/ca/devices/phone.0A1B && panescope cert new phone" },
  { id: "devices", text: "The device list is unreadable.", cmd: null },
];

describe("ExpiryBanner", () => {
  let host: HTMLDivElement;
  let root: Root;
  beforeEach(() => {
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
  });
  afterEach(() => {
    act(() => root.unmount());
    host.remove();
  });

  it("lists every warning with its command", () => {
    act(() => root.render(<ExpiryBanner warnings={WARNINGS} />));
    const banner = host.querySelector("[data-expiry-warnings]")!;
    expect(banner.getAttribute("role")).toBe("status");
    expect(banner.getAttribute("data-expiry-warnings")).toBe("3");
    const items = banner.querySelectorAll("li");
    expect(items).toHaveLength(3);
    expect(items[0]!.textContent).toContain("Server certificate ends 2026-12-01 (in 18 days)");
    expect(items[0]!.querySelector("code")!.textContent).toBe("panescope cert server && systemctl --user restart panescope");
    expect(items[1]!.querySelector("code")!.textContent).toContain("panescope cert new phone");
    expect(items[2]!.querySelector("code")).toBeNull();
  });

  it("renders nothing for an empty list", () => {
    act(() => root.render(<ExpiryBanner warnings={[]} />));
    expect(host.innerHTML).toBe("");
  });
});
