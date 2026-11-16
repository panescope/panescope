import type { GitOk, ProjectEntry, ProjectsList } from "../../api/projects";
import {
  aheadBehind,
  branchLabel,
  changeLabel,
  dirtyChips,
  docTabs,
  filterProjects,
  findEntry,
  gitOk,
  overrideChoices,
  paneCounts,
  paneHref,
  projectHref,
  sortProjects,
  summarize,
} from "./projectsModel";

const git = (g: Partial<GitOk> = {}): GitOk => ({
  branch: "main", detached: false, upstream: "origin/main", ahead: 0, behind: 0,
  staged: 0, modified: 0, untracked: 0, conflicted: 0, dirty: false, last_commit: null, ...g,
});
const p = (path: string, extra: Partial<ProjectEntry> = {}): ProjectEntry => ({
  root: "R", path, name: path.split("/").pop()!, kind: "project", guess: "project", override: null, hidden: false, symlink: false,
  mtime: 1000, markers: [], readme: null, claude_md: null, git: null, panes: [], procs: null, containers: [], ...extra,
});

describe("projectsModel", () => {
  it("formats git state", () => {
    expect(gitOk(null)).toBe(false);
    expect(gitOk({ error: "timeout" })).toBe(false);
    expect(gitOk(git())).toBe(true);
    expect(dirtyChips(git({ staged: 1, modified: 3, untracked: 2, conflicted: 1 })).map((c) => c.text)).toEqual(["1C", "1S", "3M", "2U"]);
    expect(dirtyChips(git())).toEqual([]);
    expect(aheadBehind(git({ ahead: 2, behind: 1 }))).toBe("↑2 ↓1");
    expect(aheadBehind(git({ ahead: null, behind: null }))).toBe("");
    expect(branchLabel(git({ detached: true, branch: null, last_commit: { sha: "abcdef1234", ts: 1, author: "a", subject: "s" } }))).toBe("detached @abcdef1");
    expect(branchLabel(git({ branch: null }))).toBe("—");
  });

  it("sorts by name or recent activity, children too", () => {
    const list = [
      p("b", { mtime: 10 }),
      p("A", { mtime: 5, git: git({ last_commit: { sha: "x", ts: 50, author: "", subject: "" } }) }),
      p("Teaching", { kind: "collection", mtime: 1, children: [p("Teaching/z", { mtime: 3 }), p("Teaching/y", { mtime: 100 })] }),
    ];
    expect(sortProjects(list, "name").map((e) => e.name)).toEqual(["A", "b", "Teaching"]);
    expect(sortProjects(list, "name")[2]!.children!.map((e) => e.name)).toEqual(["y", "z"]);
    expect(sortProjects(list, "recent").map((e) => e.name)).toEqual(["Teaching", "A", "b"]);
  });

  it("filters, keeping a collection for matching children", () => {
    const list = [p("cv-train"), p("Teaching", { kind: "collection", children: [p("Teaching/ml101"), p("Teaching/cv-basics")] })];
    expect(filterProjects(list, "cv").map((e) => e.path)).toEqual(["cv-train", "Teaching"]);
    expect(filterProjects(list, "cv")[1]!.children!.map((e) => e.path)).toEqual(["Teaching/cv-basics"]);
    expect(filterProjects(list, "teaching")[0]!.children).toHaveLength(2);
    expect(filterProjects(list, "  ")).toBe(list);
  });

  it("finds entries and summarises", () => {
    const list: ProjectsList = {
      ts: 0, root: "/r", roots: [{ name: "R", path: "/r" }],
      entries: [
        p("a", { git: git({ dirty: true }), panes: [{ id: "%1", target: "s:1.1", kind: "shell", status: "idle", cwd: "/r/a" }] }),
        p("C", { kind: "collection", children: [p("C/x")] }),
      ],
    };
    expect(findEntry(list, "C/x")?.name).toBe("x");
    expect(findEntry(list, "nope")).toBeNull();
    expect(summarize(list.entries)).toEqual({ projects: 2, dirty: 1, panes: 1, collections: 1 });
  });

  it("offers the D57 override choices per level", () => {
    expect(overrideChoices(p("a", { guess: "folder" }), false).map((c) => c.kind)).toEqual(["project", "collection", "hidden", "auto"]);
    expect(overrideChoices(p("C/x"), true).map((c) => c.kind)).toEqual(["project", "hidden", "auto"]);
    const cur = overrideChoices(p("a", { override: "hidden", guess: "folder" }), false);
    expect(cur.filter((c) => c.current).map((c) => c.kind)).toEqual(["hidden"]);
    expect(cur.find((c) => c.kind === "auto")!.label).toBe("Automatic (folder)");
    expect(overrideChoices(p("a"), false).find((c) => c.current)!.kind).toBe("auto");
  });

  it("builds links", () => {
    expect(paneHref("?mock=1&p=x", "%12")).toBe("/sessions?mock=1#term-12");
    expect(paneHref("", "%3")).toBe("/sessions#term-3");
    expect(paneHref("?mock=1", "%0", "lab")).toBe("/sessions?mock=1#term-lab/0"); // a pane on another tmux server
    expect(projectHref("?mock=1", "Teaching/ml101")).toBe("/projects?mock=1&p=Teaching%2Fml101");
    expect(projectHref("", null, true)).toBe("/projects?hidden=1");
  });

  it("counts panes, doc tabs and change labels", () => {
    const pl = (status: string) => ({ id: "%1", target: "", kind: "shell", status, cwd: "" });
    expect(paneCounts([pl("idle"), pl("waiting"), pl("idle"), pl("weird")])).toEqual([
      { status: "waiting", n: 1 },
      { status: "idle", n: 2 },
      { status: "weird", n: 1 },
    ]);
    expect(docTabs({ readme: "a/README.md", claude_md: "a/CLAUDE.md" }).map((t) => t.label)).toEqual(["README.md", "CLAUDE.md"]);
    expect(docTabs({ readme: null, claude_md: null })).toEqual([]);
    expect(changeLabel("??").text).toBe("new");
    expect(changeLabel(".M").text).toBe("modified");
    expect(changeLabel("A.").text).toBe("added");
    expect(changeLabel("UU").text).toBe("conflict");
    expect(changeLabel("D.").text).toBe("deleted");
  });
});
