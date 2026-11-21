import { describe, expect, it } from "vitest";
import { termKeyFromHash } from "../../state/servers";
import { paneHref } from "../projects/projectsModel";
import { sessionLinks } from "./ui";

describe("sessionLinks: the toast after a new session", () => {
  it("links the Sessions view and the new pane's terminal on the default server", () => {
    expect(sessionLinks("", { pane: "%12", server: null })).toEqual([
      { label: "Open Sessions", href: "/sessions" },
      { label: "Open terminal", href: "/sessions#term-12" },
    ]);
  });
  it("names another server in the terminal's hash, which the Sessions view reads back", () => {
    const [, term] = sessionLinks("", { pane: "%4", server: "lab" });
    expect(term!.href).toBe("/sessions#term-lab/4");
    expect(termKeyFromHash(term!.href.slice(term!.href.indexOf("#")))).toBe("lab/%4");
  });
  it("builds the same link as the Projects view's pane links, sticky query included", () => {
    for (const [search, server] of [["?mock=1", null], ["?mock=1&x=2", "lab"]] as const)
      expect(sessionLinks(search, { pane: "%7", server })[1]!.href).toBe(paneHref(search, "%7", server));
  });
  it("without a pane (an older backend): the Sessions link only", () => {
    expect(sessionLinks("", null)).toEqual([{ label: "Open Sessions", href: "/sessions" }]);
  });
});
