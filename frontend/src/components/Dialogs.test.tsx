import { act, useEffect, useState } from "react";
import { createRoot, type Root } from "react-dom/client";
import { api, ApiError } from "../api/client";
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
    // a trailing slash goes in every form (a completed folder ends in one; "<root>/proj/" is refused, D61)
    expect(expandHome(" ~/Projects/webapp/ ", "/home/alice/")).toBe("/home/alice/Projects/webapp");
    expect(expandHome("~/", "/home/alice")).toBe("/home/alice");
    expect(expandHome("/srv/x/", "/home/alice")).toBe("/srv/x");
    expect(expandHome("/", "/home/alice")).toBe("/");
    expect(expandHome("~/x", "/")).toBe("/x");
    expect(expandHome("~/x/", null)).toBe("~/x");
  });
  it("leaves ~ to the backend while the home is unknown", () => {
    expect(expandHome("~/Projects/webapp", null)).toBe("~/Projects/webapp");
    expect(expandHome("~", null)).toBe("~");
  });
});

const offers = () => Array.from(document.querySelectorAll('[role="option"]')).map((o) => o.textContent);

describe("NewSessionDialog with home /home/alice", () => {
  let host: HTMLDivElement;
  let root: Root;
  beforeEach(() => {
    vi.spyOn(api, "sessionDirs").mockResolvedValue({ dirs: [] });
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
    const post = vi.spyOn(api, "newSession").mockResolvedValue({ session: {} as never, pane: "%9" });
    const created = vi.fn();
    act(() => {
      root.render(
        <NewSessionDialog projectPaths={["/home/alice/Projects/webapp", "/srv/shared"]} existingNames={[]} onClose={() => {}} onCreated={created} />,
      );
    });
    const [name, cwd] = Array.from(host.ownerDocument.querySelectorAll<HTMLInputElement>("input")) as [HTMLInputElement, HTMLInputElement];
    expect(cwd.value).toBe("~/Projects/");
    expect(document.body.textContent).toContain("Must exist under /home/alice.");
    // an empty field offers the project paths, as the old datalist did
    act(() => cwd.focus());
    act(() => type(cwd, ""));
    expect(offers()).toEqual(["~/Projects/webapp", "/srv/shared"]);

    act(() => {
      type(name, "exp-42");
      type(cwd, "~/Projects/webapp");
    });
    await act(async () => {
      document.querySelector<HTMLFormElement>("form")!.requestSubmit();
    });
    expect(post).toHaveBeenCalledWith("exp-42", "/home/alice/Projects/webapp", "shell", null); // the default server: no parameter
    expect(created).toHaveBeenCalledWith("exp-42", { pane: "%9", server: null }); // the new pane, for the toast's link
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
    expect(post).toHaveBeenCalledWith("exp-2", "/home/alice/Projects", "shell", "lab");
  });

  it("on a picked server other than the default posts to it and says so in the title", async () => {
    const post = vi.spyOn(api, "newSession").mockResolvedValue({ session: {} as never, pane: "%3" });
    const created = vi.fn();
    act(() => {
      root.render(<NewSessionDialog projectPaths={[]} existingNames={[]} server="lab" onClose={() => {}} onCreated={created} />);
    });
    expect(document.body.textContent).toContain("New tmux session on lab");
    act(() => type(document.querySelectorAll<HTMLInputElement>("input")[0]!, "x1"));
    await act(async () => {
      document.querySelector<HTMLFormElement>("form")!.requestSubmit();
    });
    expect(post).toHaveBeenCalledWith("x1", "/home/alice/Projects", "shell", "lab");
    expect(created).toHaveBeenCalledWith("x1", { pane: "%3", server: "lab" });
  });

  it("an older backend without the pane: created, with no pane to open", async () => {
    vi.spyOn(api, "newSession").mockResolvedValue({ session: {} as never });
    const created = vi.fn();
    act(() => {
      root.render(<NewSessionDialog projectPaths={[]} existingNames={[]} onClose={() => {}} onCreated={created} />);
    });
    act(() => type(document.querySelectorAll<HTMLInputElement>("input")[0]!, "x2"));
    await act(async () => {
      document.querySelector<HTMLFormElement>("form")!.requestSubmit();
    });
    expect(created).toHaveBeenCalledWith("x2", null);
  });
});

describe("NewSessionDialog: the folders under what is typed", () => {
  let host: HTMLDivElement;
  let root: Root;
  const wait = () => act(async () => void (await new Promise((r) => setTimeout(r, 200))));
  const key = (el: HTMLElement, k: string, shiftKey = false) =>
    act(() => void el.dispatchEvent(new KeyboardEvent("keydown", { key: k, shiftKey, bubbles: true, cancelable: true })));
  let dirs: ReturnType<typeof vi.fn>;
  let closed: ReturnType<typeof vi.fn>;
  let cwd: HTMLInputElement;

  beforeEach(async () => {
    setInstance(alice);
    const tree: Record<string, string[]> = {
      "~/Projects/": ["~/Projects/api", "~/Projects/webapp"],
      "~/Projects/w": ["~/Projects/webapp"],
      "~/Projects/webapp/": ["~/Projects/webapp/src"],
    };
    dirs = vi.fn(async (p: string) => ({ dirs: tree[p] ?? [] }));
    vi.spyOn(api, "sessionDirs").mockImplementation(dirs as never);
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
    closed = vi.fn();
    act(() => root.render(<NewSessionDialog projectPaths={["/srv/shared"]} existingNames={[]} onClose={closed as never} />));
    cwd = document.querySelectorAll<HTMLInputElement>("input")[1]!;
    act(() => cwd.focus());
    await wait();
  });
  afterEach(() => {
    act(() => root.unmount());
    host.remove();
    vi.restoreAllMocks();
  });

  it("offers what the route answers for the text, and only that", async () => {
    expect(dirs).toHaveBeenLastCalledWith("~/Projects/");
    expect(offers()).toEqual(["~/Projects/api", "~/Projects/webapp"]);
    expect(cwd.getAttribute("aria-expanded")).toBe("true");
    act(() => type(cwd, "~/Projects/w"));
    expect(offers()).toEqual([]); // the answer for the old text is not shown for the new one
    await wait();
    expect(offers()).toEqual(["~/Projects/webapp"]);
    act(() => type(cwd, "/etc/"));
    await wait();
    expect(dirs).toHaveBeenLastCalledWith("/etc/");
    expect(offers()).toEqual([]);
    expect(cwd.getAttribute("aria-expanded")).toBe("false");
  });

  it("Tab completes the first, arrows and Enter the chosen one, and the next level follows", async () => {
    key(cwd, "Tab");
    expect(cwd.value).toBe("~/Projects/api/");
    act(() => type(cwd, "~/Projects/"));
    await wait();
    key(cwd, "ArrowDown");
    key(cwd, "ArrowDown");
    expect(cwd.getAttribute("aria-activedescendant")).toBe(document.querySelectorAll('[role="option"]')[1]!.id);
    key(cwd, "Enter");
    expect(cwd.value).toBe("~/Projects/webapp/");
    await wait();
    expect(offers()).toEqual(["~/Projects/webapp/src"]);
    key(cwd, "ArrowUp"); // from the field up wraps to the last
    expect(document.querySelector('[aria-selected="true"]')!.textContent).toBe("~/Projects/webapp/src");
  });

  it("a tap completes; Escape closes the list and not the dialog; Enter without a choice submits", async () => {
    const post = vi.spyOn(api, "newSession").mockResolvedValue({ session: {} as never });
    const opt = document.querySelectorAll<HTMLElement>('[role="option"]')[1]!;
    act(() => void opt.dispatchEvent(new MouseEvent("mousedown", { bubbles: true, cancelable: true })));
    expect(cwd.value).toBe("~/Projects/webapp/");
    expect(document.activeElement).toBe(cwd);
    await wait();
    key(cwd, "Escape");
    expect(offers()).toEqual([]);
    expect(closed).not.toHaveBeenCalled();
    act(() => type(document.querySelectorAll<HTMLInputElement>("input")[0]!, "exp-1"));
    await act(async () => {
      document.querySelector<HTMLFormElement>("form")!.requestSubmit();
    });
    expect(post).toHaveBeenCalledWith("exp-1", "/home/alice/Projects/webapp", "shell", null);
  });

  const cancelButton = () => Array.from(document.querySelectorAll("button")).find((b) => b.textContent === "Cancel")!;
  const kept = () => document.querySelector('[data-testid="dir-list-kept"]');
  const fire = (el: HTMLElement, t: string) => act(() => void el.dispatchEvent(new Event(t, { bubbles: true })));
  const tick = (ms: number) => act(async () => void (await new Promise((r) => setTimeout(r, ms))));

  it("a mouse press on Cancel or Create closes the list but keeps its room until its click", async () => {
    // Without the kept room the buttons move up a row between the press and the release, and the
    // first click misses. Mouse order: pointerdown, mousedown (the field's blur), pointerup, click.
    expect(offers()).toHaveLength(2);
    const cancel = cancelButton();
    fire(cancel, "pointerdown");
    act(() => cancel.focus()); // the field's blur, as on mousedown
    expect(offers()).toEqual([]);
    expect(cwd.getAttribute("aria-expanded")).toBe("false");
    expect(kept()).not.toBeNull();
    expect(kept()!.className).toMatch(/\binvisible\b/);
    expect(kept()!.getAttribute("aria-hidden")).toBe("true");
    expect(kept()!.children).toHaveLength(2);
    fire(cancel, "pointerup");
    await tick(10);
    expect(kept()).not.toBeNull(); // the click has not come yet
    fire(cancel, "click");
    expect(closed).toHaveBeenCalledTimes(1);
    await tick(10);
    expect(kept()).toBeNull();
  });

  it("a tap keeps the room although the field's blur comes after the release", async () => {
    // Touch order, as Chromium sends it: pointerdown, pointerup, touchend, then the compatibility
    // mousedown (the field's blur), mouseup and click.
    expect(offers()).toHaveLength(2);
    const cancel = cancelButton();
    fire(cancel, "pointerdown");
    fire(cancel, "pointerup");
    await tick(10); // the browser's tasks between the touch and the mouse events
    act(() => cancel.focus());
    expect(offers()).toEqual([]);
    expect(kept()).not.toBeNull();
    expect(kept()!.children).toHaveLength(2);
    await tick(10);
    expect(kept()).not.toBeNull();
    fire(cancel, "click");
    expect(closed).toHaveBeenCalledTimes(1);
    await tick(10);
    expect(kept()).toBeNull();
  });

  it("a release with no click after it gives the room back after a second", async () => {
    const cancel = cancelButton();
    fire(cancel, "pointerdown");
    act(() => cancel.focus());
    fire(cancel, "pointerup");
    await tick(500);
    expect(kept()).not.toBeNull();
    await tick(700);
    expect(kept()).toBeNull();
  });

  it("a cancelled press (a scroll) gives the room back at once", async () => {
    const cancel = cancelButton();
    fire(cancel, "pointerdown");
    act(() => cancel.focus());
    expect(kept()).not.toBeNull();
    fire(cancel, "pointercancel");
    expect(kept()).toBeNull();
  });

  it("leaving the field without a press (Tab, Escape) keeps no room", async () => {
    act(() => document.querySelectorAll<HTMLInputElement>("input")[0]!.focus());
    expect(offers()).toEqual([]);
    expect(document.querySelector('[data-testid="dir-list-kept"]')).toBeNull();
  });

  it("a failed call offers nothing", async () => {
    dirs.mockRejectedValue(new Error("offline"));
    act(() => type(cwd, "~/Projects/webapp/"));
    await wait();
    expect(offers()).toEqual([]);
    expect(document.body.textContent).not.toContain("does not answer");
  });

  it("a folder on a drive that does not answer: no offers, and the field says why", async () => {
    dirs.mockRejectedValue(new ApiError("the drive does not answer", 503, "http", null, "/mnt/nas"));
    act(() => type(cwd, "/mnt/nas/lab/"));
    await wait();
    expect(offers()).toEqual([]);
    expect(document.body.textContent).toContain("The drive /mnt/nas does not answer: no folder suggestions.");
    dirs.mockResolvedValue({ dirs: [] });
    act(() => type(cwd, "~/Projects/"));
    expect(document.body.textContent).not.toContain("does not answer"); // the line belongs to the old text
  });

  it("creating a session there names the drive", async () => {
    vi.spyOn(api, "newSession").mockRejectedValue(new ApiError("the drive does not answer", 503, "http", null, "/mnt/nas"));
    act(() => {
      type(document.querySelectorAll<HTMLInputElement>("input")[0]!, "exp-2");
      type(cwd, "/mnt/nas/lab");
    });
    await act(async () => {
      document.querySelector<HTMLFormElement>("form")!.requestSubmit();
    });
    expect(document.querySelector('[role="alert"]')!.textContent).toContain("The drive /mnt/nas does not answer. Try again later.");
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
    vi.spyOn(api, "sessionDirs").mockResolvedValue({ dirs: [] });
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
