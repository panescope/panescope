import { afterEach, describe, expect, it } from "vitest";
import { filesHref } from "../views/files/filesModel";
import { entryKey, groupByRoot, projectHref } from "../views/projects/projectsModel";
import { _resetRoots, rememberRoots, rootOf, rootParam, urlRoot } from "./roots";

const ROOTS = [
  { name: "Projects", path: "/home/u/Projects" },
  { name: "work", path: "/srv/work" },
];

afterEach(() => _resetRoots());

describe("projects roots (P19)", () => {
  it("leaves the default root out of URLs", () => {
    rememberRoots(ROOTS);
    expect(rootParam("Projects")).toBeNull();
    expect(rootParam("work")).toBe("work");
    expect(rootParam(null)).toBeNull();
    expect(urlRoot("?root=work&p=x")).toBe("work");
    expect(urlRoot("?p=x")).toBeNull();
  });

  it("builds project and files links with the entry's root", () => {
    rememberRoots(ROOTS);
    expect(projectHref("?mock=1", "a", false, "work")).toBe("/projects?mock=1&p=a&root=work");
    expect(projectHref("?mock=1", "a", false, "Projects")).toBe("/projects?mock=1&p=a");
    expect(projectHref("?root=work&p=a", null)).toBe("/projects");          // the list: every root
    expect(projectHref("?root=work&p=a", "b")).toBe("/projects?p=b&root=work"); // keeps the URL's root
    expect(filesHref("?root=work&p=a", "a/src")).toBe("/files?root=work&path=a%2Fsrc");
    expect(filesHref("", "a", null, false, "work")).toBe("/files?root=work&path=a");
    expect(filesHref("?root=work", "a", null, false, "Projects")).toBe("/files?path=a");
  });

  it("finds roots and keys entries", () => {
    rememberRoots(ROOTS);
    expect(rootOf(ROOTS, null)?.path).toBe("/home/u/Projects");
    expect(rootOf(ROOTS, "work")?.path).toBe("/srv/work");
    expect(rootOf(ROOTS, "nope")).toBeNull();
    expect(rootOf(null, "work")).toBeNull();
    expect(entryKey({ root: "Projects", path: "a" })).toBe("a");
    expect(entryKey({ root: "work", path: "a" })).toBe("work:a");
  });

  it("groups entries by root in the roots' order", () => {
    const e = (root: string, path: string) => ({ root, path }) as never;
    const g = groupByRoot(ROOTS, [e("work", "b"), e("Projects", "a"), e("work", "c")]);
    expect(g.map((x) => [x.root.name, x.items.map((i: { path: string }) => i.path)])).toEqual([
      ["Projects", ["a"]],
      ["work", ["b", "c"]],
    ]);
    expect(groupByRoot(ROOTS, [e("Projects", "a")])).toHaveLength(1);
  });
});
