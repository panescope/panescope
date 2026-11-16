import { act, useEffect, useState } from "react";
import { createRoot, type Root } from "react-dom/client";
import { api } from "../api/client";
import type { Instance } from "../api/instance";
import { setInstance } from "../state/instance";
import { expandHome, NewSessionDialog } from "./Dialogs";

// P9: the new-session dialog takes the home from the instance, so a
// user who is not the developer can create a session.
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const ok = { ok: true, detail: null };
const alice: Instance = {
  name: "workstation", hostname: "demo", user: "alice", home: "/home/alice", version: "test",
  roots: [{ name: "Projects", path: "/home/alice/Projects" }],
  features: {
    tmux: { ...ok, version: "3.8", need: "3.8", bin: "tmux", active: true },
    netdata: ok, gpu: ok, docker: ok, vscode: ok, git: ok,
  },
  checked: 0,
};

function type(input: HTMLInputElement, value: string) {
  const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!;
  set.call(input, value);
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

describe("expandHome", () => {
  it("uses the given home", () => {
    expect(expandHome("~", "/home/alice")).toBe("/home/alice");
    expect(expandHome(" ~/Projects/webapp/ ", "/home/alice/")).toBe("/home/alice/Projects/webapp/");
    expect(expandHome("/srv/x/", "/home/alice")).toBe("/srv/x");
    expect(expandHome("~/x", "/")).toBe("/x");
  });
  it("leaves ~ to the backend while the home is unknown", () => {
    expect(expandHome("~/Projects/webapp", null)).toBe("~/Projects/webapp");
    expect(expandHome("~", null)).toBe("~");
  });
});

describe("NewSessionDialog with home /home/alice", () => {
  let host: HTMLDivElement;
  let root: Root;
  beforeEach(() => {
    setInstance(alice);
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
  });
  afterEach(() => {
    act(() => root.unmount());
    host.remove();
    vi.restoreAllMocks();
  });

  it("posts the cwd under the instance's home and names it in the hint", async () => {
    const post = vi.spyOn(api, "newSession").mockResolvedValue({ session: {} as never });
    const created = vi.fn();
    act(() => {
      root.render(
        <NewSessionDialog projectPaths={["/home/alice/Projects/webapp", "/srv/shared"]} existingNames={[]} onClose={() => {}} onCreated={created} />,
      );
    });
    const [name, cwd] = Array.from(host.ownerDocument.querySelectorAll<HTMLInputElement>("input")) as [HTMLInputElement, HTMLInputElement];
    expect(cwd.value).toBe("~/Projects/");
    expect(document.body.textContent).toContain("Must exist under /home/alice.");
    const options = Array.from(document.querySelectorAll("#panescope-project-dirs option")).map((o) => o.getAttribute("value"));
    expect(options).toEqual(["~/Projects/webapp", "/srv/shared"]);

    act(() => {
      type(name, "exp-42");
      type(cwd, "~/Projects/webapp");
    });
    await act(async () => {
      document.querySelector<HTMLFormElement>("form")!.requestSubmit();
    });
    expect(post).toHaveBeenCalledWith("exp-42", "/home/alice/Projects/webapp", "shell", null); // the default server: no parameter
    expect(created).toHaveBeenCalledWith("exp-42");
  });

  it("under All asks for the server, the default first, and checks the name on that server", async () => {
    const post = vi.spyOn(api, "newSession").mockResolvedValue({ session: {} as never });
    const servers = [
      { name: "work", default: true, version: "3.8", watchable: true, reason: null },
      { name: "lab", default: false, version: "3.8", watchable: true, reason: null },
    ];
    act(() => {
      root.render(
        <NewSessionDialog projectPaths={[]} existingNames={["main"]} namesByServer={{ work: ["main"], lab: ["exp"] }} servers={servers} onClose={() => {}} />,
      );
    });
    const select = document.querySelector<HTMLSelectElement>("select")!;
    expect(Array.from(select.options).map((o) => o.textContent)).toEqual(["work (default)", "lab"]);
    expect(select.value).toBe("work");
    const name = document.querySelectorAll<HTMLInputElement>("input")[0]!;
    act(() => type(name, "exp"));
    expect(document.body.textContent).not.toContain("A session with this name exists"); // "exp" lives on lab
    act(() => {
      select.value = "lab";
      select.dispatchEvent(new Event("change", { bubbles: true }));
    });
    expect(document.body.textContent).toContain("A session with this name exists");
    act(() => type(name, "exp-2"));
    await act(async () => {
      document.querySelector<HTMLFormElement>("form")!.requestSubmit();
    });
    expect(post).toHaveBeenCalledWith("exp-2", "/home/alice/Projects/", "shell", "lab");
  });

  it("on a picked server other than the default posts to it and says so in the title", async () => {
    const post = vi.spyOn(api, "newSession").mockResolvedValue({ session: {} as never });
    act(() => {
      root.render(<NewSessionDialog projectPaths={[]} existingNames={[]} server="lab" onClose={() => {}} />);
    });
    expect(document.body.textContent).toContain("New tmux session on lab");
    act(() => type(document.querySelectorAll<HTMLInputElement>("input")[0]!, "x1"));
    await act(async () => {
      document.querySelector<HTMLFormElement>("form")!.requestSubmit();
    });
    expect(post).toHaveBeenCalledWith("x1", "/home/alice/Projects/", "shell", "lab");
  });
});

// A bug report: typing the path, focus jumped away about every 2 s. The parent
// (SessionsView) re-renders on each snapshot with a fresh onClose arrow and a fresh projectPaths
// array; Modal's focus effect depended on onClose, so each re-render refocused the first input.
describe("NewSessionDialog under periodic parent re-renders", () => {
  let host: HTMLDivElement;
  let root: Root;
  beforeEach(() => {
    vi.useFakeTimers();
    setInstance(alice);
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
  });
  afterEach(() => {
    act(() => root.unmount());
    host.remove();
    vi.useRealTimers();
  });

  function Parent() {
    const [tick, setTick] = useState(0);
    useEffect(() => {
      const t = setInterval(() => setTick((n) => n + 1), 2000);
      return () => clearInterval(t);
    }, []);
    const panes = tick % 2 ? ["/home/alice/Projects/webapp", "/srv/shared"] : ["/srv/shared", "/home/alice/Projects/webapp"];
    return <NewSessionDialog projectPaths={panes.map((x) => x)} existingNames={[`s${tick}`]} onClose={() => {}} />;
  }

  it("keeps focus, text and caret in the path field across updates, without a remount", () => {
    act(() => root.render(<Parent />));
    const name = document.querySelectorAll<HTMLInputElement>("input")[0]!;
    const cwd = document.querySelectorAll<HTMLInputElement>("input")[1]!;
    expect(document.activeElement).toBe(name); // the first field gets focus on open
    cwd.focus();
    const path = "~/Projects/some/long/path/to/a/project";
    let typed = "";
    for (const ch of path) {
      typed += ch;
      act(() => type(cwd, typed));
      cwd.setSelectionRange(typed.length, typed.length);
      act(() => vi.advanceTimersByTime(700));
      expect(document.activeElement).toBe(cwd);
    }
    expect(document.querySelectorAll<HTMLInputElement>("input")[1]).toBe(cwd); // same node: no remount
    expect(cwd.value).toBe(path);
    expect(cwd.selectionStart).toBe(path.length);
  });
});
