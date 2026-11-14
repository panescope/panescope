import { navigate, qget, setNavigationGuard, setQuery, stickyQuery, TAB_OF, viewOf, VIEW_PATH, withQuery } from "./router";
import { parseRange, rangeQuery } from "./views/system/range";

describe("router", () => {
  it("maps paths to views", () => {
    expect(viewOf("/")).toBe("sessions");
    expect(viewOf("/sessions")).toBe("sessions");
    expect(viewOf("/sessions/")).toBe("sessions");
    expect(viewOf("/system")).toBe("system");
    expect(viewOf("/system/")).toBe("system");
    expect(viewOf("/nope")).toBe("sessions");
    expect(viewOf("/systemx")).toBe("sessions");
    expect(viewOf("/storage")).toBe("storage");
    expect(viewOf("/storage/")).toBe("storage");
    expect(viewOf("/storagex")).toBe("sessions");
    expect(VIEW_PATH.storage).toBe("/storage");
  });

  it("maps the Projects and Files views; Files lights the Projects tab (D62)", () => {
    expect(viewOf("/projects")).toBe("projects");
    expect(viewOf("/projects/")).toBe("projects");
    expect(viewOf("/files")).toBe("files");
    expect(viewOf("/files/")).toBe("files");
    expect(viewOf("/filesx")).toBe("sessions");
    expect(viewOf("/projectsx")).toBe("sessions");
    expect(VIEW_PATH.projects).toBe("/projects");
    expect(VIEW_PATH.files).toBe("/files");
    expect(TAB_OF.files).toBe("projects");
    expect(TAB_OF.projects).toBe("projects");
    expect(TAB_OF.storage).toBe("storage");
    expect(stickyQuery("?mock=1&path=a%2Fb&file=a%2Fb%2Fc.py&edit=1")).toBe("?mock=1");
  });

  it("a navigation guard can keep the user on the page (editor leave guard)", () => {
    navigate("/files?path=a&file=a%2Fx.py&edit=1");
    const asked: string[] = [];
    let allow = false;
    setNavigationGuard((url) => {
      asked.push(url);
      return allow;
    });
    navigate("/projects");
    expect(window.location.pathname).toBe("/files");
    allow = true;
    navigate("/projects");
    expect(window.location.pathname).toBe("/projects");
    expect(asked).toEqual(["/projects", "/projects"]);
    setNavigationGuard(null);
    navigate("/", { replace: true });
  });

  it("patches query strings", () => {
    expect(withQuery("", { range: "1h" })).toBe("?range=1h");
    expect(withQuery("?mock=1&range=1h", { range: null, proc: 5 })).toBe("?mock=1&proc=5");
    expect(withQuery("?q=a", { q: "" })).toBe("");
    expect(withQuery("?q=a", { q: "a b&c" })).toBe("?q=a+b%26c");
    expect(qget("?q=a+b%26c", "q")).toBe("a b&c");
    expect(qget("?q=", "q")).toBeNull();
    expect(qget("", "q")).toBeNull();
  });

  it("keeps only sticky params across views", () => {
    expect(stickyQuery("?mock=1&range=1h&proc=3")).toBe("?mock=1");
    expect(stickyQuery("?range=1h")).toBe("");
    expect(stickyQuery("?mock=1&mount=%2Fmnt%2Fsdb&path=%2Fmnt%2Fsdb%2Fx&view=treemap")).toBe("?mock=1");
  });

  it("navigates with the history API and notifies", () => {
    const seen: string[] = [];
    const fn = () => seen.push(window.location.pathname + window.location.search);
    window.addEventListener("panescope:navigate", fn);
    navigate("/system?mock=1");
    setQuery({ range: "6h" });
    expect(window.location.pathname).toBe("/system");
    expect(window.location.search).toBe("?mock=1&range=6h");
    expect(seen).toEqual(["/system?mock=1", "/system?mock=1&range=6h"]);
    navigate("/storage?mock=1&mount=%2F");
    setQuery({ path: "/var/lib", sort: "growth" }, { replace: false });
    expect(viewOf(window.location.pathname)).toBe("storage");
    expect(window.location.search).toBe("?mock=1&mount=%2F&path=%2Fvar%2Flib&sort=growth");
    window.history.back();
    window.removeEventListener("panescope:navigate", fn);
    navigate("/", { replace: true });
  });

  it("round-trips the range through the query string", () => {
    const cases = [
      { preset: "15m" as const, abs: null },
      { preset: "7d" as const, abs: null },
      { preset: "1h" as const, abs: { after: 1794100000, before: 1794103600 } },
    ];
    for (const r of cases) expect(parseRange(withQuery("?mock=1&q=x", rangeQuery(r)))).toEqual(r);
    // The default preset is not written to the URL.
    expect(withQuery("", rangeQuery({ preset: "15m", abs: null }))).toBe("");
  });
});
