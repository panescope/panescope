import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import "./lib/storageCarryOver"; // first: moves the keys of versions before 0.1 before any module reads storage
import "./index.css";
import { setTransport } from "./api/transport";
import { App } from "./App";

async function boot() {
  const params = new URLSearchParams(window.location.search);
  if (params.has("mock") || import.meta.env.VITE_MOCK === "1") {
    // Separate chunk: never loaded unless asked for.
    const { createMockTransport } = await import("./mock/server");
    setTransport(createMockTransport({ panes: Number(params.get("mock")) > 1 ? Number(params.get("mock")) : 30, degraded: params.get("mock") === "degraded" }));
  }
  createRoot(document.getElementById("root")!).render(
    <StrictMode>
      <App />
    </StrictMode>,
  );
}

void boot();
