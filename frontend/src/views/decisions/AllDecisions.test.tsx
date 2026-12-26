// A hub's Decisions page: everyone's open entries, each with the machine that stores it. The same id on two
// machines is two entries, and an answer goes to the one it was given to.
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { resetPageMachine } from "../../api/address";
import type { Decision } from "../../api/decisions";
import type { Machines } from "../../api/machines";
import type { AllDecisions, DecisionsRow, OpenEntry, OpenFlag, OpenQuestion, RowState } from "../../api/overview";
import { setTransport, transport, type Transport } from "../../api/transport";
import { navigate } from "../../router";
import { Shell, type ShellCtx } from "../../shell";
import { countAll, freshAll, mergeAll, refreshDecisions, startDecisionsPoll } from "../../state/decisions";
import DecisionsView from "./DecisionsView";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const EVIL = '<img src=x onerror="alert(1)"><a href="javascript:alert(1)">x</a>';
const ID = "20261225-120000-abcdef";
const NOW = Math.floor(Date.now() / 1000);

const mrow = (name: string, state: RowState = "ok", over: Partial<DecisionsRow> = {}): DecisionsRow => ({
  name, self: false, state, last_seen: NOW - 7200, version: "0.2.0", hub_version: "0.2.0", age: 1, answerable: state === "ok" ? true : null, more: 0, ...over,
});
const base = (on: string, id: string, self: boolean) => ({
  key: `${self ? "" : `/m/${on}`}/${id}`, stored_on: on, self, posted_by: null, answerable: true, id, created: "2026-12-25T12:00:00+00:00",
  asked_by: { phase: "phase", step: "step" }, folder: null,
});
const ask = (on: string, id = ID, over: Partial<OpenQuestion> = {}): OpenQuestion => ({ ...base(on, id, over.self ?? false), kind: "decision", question: `Which on ${on}?`, ...over });
const flag = (on: string, id = ID, over: Partial<OpenFlag> = {}): OpenFlag => ({
  ...base(on, id, false), kind: "flag", chosen: `Chosen on ${on}`, why: "because", sha256: "f".repeat(64), expires: "2099-01-01T00:00:00+00:00", ...over,
});
const full = (over: Partial<Decision> = {}): Decision => ({
  id: ID, created: "2026-12-25T12:00:00+00:00", asked_by: { phase: "phase", step: "step" }, question: "Which?", context: "c",
  options: [{ key: "a", label: "First", pluses: [], minuses: [] }, { key: "b", label: "Second", pluses: [], minuses: [] }],
  recommendation: "a", why: "w", why_otherwise: "o", status: "open", sha256: "a".repeat(64), answer: null, folder: null, machine: null, ...over,
});

describe("the list in memory", () => {
  const all = (machines: DecisionsRow[], entries: OpenEntry[]): AllDecisions => ({ machines, entries });

  it("counts decisions and risks, not flags", () => {
    expect(countAll(all([mrow("a")], [ask("a"), ask("a", "x", { kind: "risk" }), flag("a", "y")]))).toBe(2);
  });

  it("keeps a machine's entries while it is asked again, drops them when it is gone, and never brings back an answered one", () => {
    const before = all([mrow("a"), mrow("b")], [ask("a"), ask("b")]);
    const asking = mergeAll(before, all([mrow("a"), mrow("b", "asking")], [ask("a")]), new Set());
    expect(asking.entries.map((e) => e.key).sort()).toEqual([`/m/a/${ID}`, `/m/b/${ID}`]);
    expect(mergeAll(before, all([mrow("a"), mrow("b", "offline")], [ask("a")]), new Set()).entries.map((e) => e.stored_on)).toEqual(["a"]);
    const gone = new Set([`/m/b/${ID}`]);
    expect(mergeAll(before, all([mrow("a"), mrow("b", "asking")], [ask("a")]), gone).entries.map((e) => e.stored_on)).toEqual(["a"]);
    expect(mergeAll(null, before, gone).entries.map((e) => e.stored_on)).toEqual(["a"]); // the same id on "a" stays
  });

  it("keeps the entry somebody writes to while its machine does not answer, and only that one", () => {
    const before = all([mrow("a"), mrow("b")], [ask("a"), flag("b", "f1"), flag("b", "f2")]);
    const held = new Set(["/m/b/f1", `/m/a/${ID}`]);
    const ids = (next: AllDecisions, gone: string[] = []) => mergeAll(before, next, new Set(gone), held).entries.map((e) => e.key);
    for (const state of ["offline", "no-answer", "bad-answer", "update-needed"] as const) expect(ids(all([mrow("a"), mrow("b", state)], []))).toEqual(["/m/b/f1"]);
    expect(ids(all([mrow("a"), mrow("b", "offline")], []), ["/m/b/f1"])).toEqual([]); // sent meanwhile
    expect(ids(all([mrow("a"), mrow("b")], []))).toEqual([]); // the machine says it is no longer open
    expect(ids(all([mrow("a")], []))).toEqual([]); // no machine of the hub any more
  });

  it("each machine's first list is its baseline, however late it comes", () => {
    const one = freshAll(new Map(), all([mrow("a"), mrow("b", "asking")], [ask("a")]));
    expect(one.fresh).toEqual([]);
    const two = freshAll(one.seen, all([mrow("a"), mrow("b")], [ask("a"), ask("b")]));
    expect(two.fresh).toEqual([]);
    const three = freshAll(two.seen, all([mrow("a"), mrow("b")], [ask("a"), ask("b"), ask("b", "new"), flag("b", "f")]));
    expect(three.fresh.map((e) => e.key)).toEqual(["/m/b/new"]);
    expect(freshAll(three.seen, all([mrow("a"), mrow("b")], [ask("b", "new")])).fresh).toEqual([]);
  });
});

describe("the page", () => {
  let host: HTMLDivElement;
  let root: Root;
  let prev: Transport;
  let stop: () => void;
  let list: AllDecisions;
  let details: Record<string, unknown>;
  let posts: { path: string; body: unknown }[];
  let gets: string[];
  let refuse: boolean;
  const MACHINES: Machines = {
    hub: true,
    machines: [
      { name: "hubbox", self: true, base: "", online: true, last_seen: null, version: "0.2.0", update_needed: false },
      { name: "lab", self: false, base: "/m/lab", online: true, last_seen: NOW, version: "0.2.0", update_needed: false },
    ],
  };
  const shell = { dark: false, narrow: false, machines: MACHINES, health: { state: "ok", recheck: () => undefined }, slots: { actions: null, toolbar: null } } as unknown as ShellCtx;

  beforeEach(() => {
    localStorage.clear();
    resetPageMachine();
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
    posts = [];
    gets = [];
    refuse = false;
    details = {};
    prev = transport();
    const json = (status: number, body: unknown) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
    setTransport({
      ...prev,
      fetch: async (path: string, init?: RequestInit) => {
        if (init?.method === "POST") {
          const body = JSON.parse(String(init.body)) as { option?: string; comment: string };
          posts.push({ path, body });
          if (refuse) return json(409, { detail: "the decision changed" });
          const of = path.replace(/\/(answer|object)$/, "");
          const reply = { id: ID, comment: body.comment, identity: "hub:hub.example.test/demo@example.test", at: "2026-12-25T13:00:00+00:00" };
          return path.endsWith("/object")
            ? json(200, { ...flag("x", of.split("/").pop()), stored_on: undefined, machine: null, status: "objected", objection: { ...reply, objection: true, decision_sha256: "f" } })
            : json(200, { ...(details[of] as object), status: "answered", answer: { ...reply, option: body.option } });
        }
        gets.push(path);
        if (path === "/api/machines/decisions") return json(200, list);
        return path in details ? json(200, details[path]) : json(404, { detail: "no such decision" });
      },
    } as Transport);
    stop = () => undefined;
  });
  afterEach(() => {
    stop();
    act(() => root.unmount());
    host.remove();
    setTransport(prev);
    navigate("/");
    localStorage.clear();
  });

  const show = async (path: string, l: AllDecisions, ctx: ShellCtx = shell) => {
    list = l;
    navigate(path);
    await act(async () => {
      stop = startDecisionsPoll(true);
      root.render(<Shell.Provider value={ctx}><DecisionsView /></Shell.Provider>);
    });
    await vi.waitFor(() => expect(host.textContent).not.toContain("Loading…"));
  };
  const button = (text: string) => [...host.querySelectorAll("button")].find((b) => b.textContent!.trim() === text)!;
  const type = (area: HTMLTextAreaElement, text: string) =>
    act(() => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(area, text);
      area.dispatchEvent(new Event("input", { bubbles: true }));
    });

  it("two machines with the same id are two entries; the answer goes to the one that was opened", async () => {
    details[`/api/decisions/${ID}`] = full({ question: "Which on hubbox?" });
    details[`/m/lab/api/decisions/${ID}`] = full({ question: "Which on lab?", machine: "build-box" });
    await show("/decisions", { machines: [mrow("hubbox", "ok", { self: true }), mrow("lab")], entries: [ask("hubbox", ID, { self: true }), ask("lab", ID, { posted_by: "build-box" })] });
    const rows = [...host.querySelectorAll<HTMLAnchorElement>("[data-entry]")];
    expect(rows.map((r) => r.getAttribute("href"))).toEqual([`/decisions?id=${ID}`, `/decisions?on=lab&id=${ID}`]);
    expect(rows.map((r) => r.querySelector("[data-stored-on]")!.textContent)).toEqual(["on hubbox (this hub)", "on lab"]);
    expect(rows[1]!.textContent).toContain("lab says: posted by build-box");

    await act(async () => rows[1]!.click());
    await vi.waitFor(() => expect(host.textContent).toContain("Which on lab?"));
    expect(gets).toContain(`/m/lab/api/decisions/${ID}`);
    expect(gets).not.toContain(`/api/decisions/${ID}`);
    await act(async () => button("Second").click());
    expect(host.querySelector("[data-goes-to]")!.textContent).toMatch(/^It goes to lab and counts on that machine only/);
    expect(posts).toEqual([]);
    list = { ...list, entries: list.entries.slice() }; // the hub may still list it
    await act(async () => button("Confirm").click());
    expect(posts).toEqual([{ path: `/m/lab/api/decisions/${ID}/answer`, body: { option: "b", comment: "", sha256: "a".repeat(64) } }]);
    await vi.waitFor(() => expect(host.textContent).toContain("Answered: Second"));

    await act(async () => navigate("/decisions"));
    await vi.waitFor(() => expect(host.querySelectorAll("[data-entry]")).toHaveLength(1));
    expect(host.querySelector("[data-stored-on]")!.textContent).toBe("on hubbox (this hub)"); // the hub's own waits still
  });

  it("an objection goes to the flag's machine, and only that flag leaves", async () => {
    const id = "20261225-130000-00000f";
    await show("/decisions", { machines: [mrow("hubbox", "ok", { self: true }), mrow("lab"), mrow("box")], entries: [flag("lab", id), flag("box", id)] });
    const [lab] = [...host.querySelectorAll<HTMLElement>("[data-flag]")];
    act(() => [...lab!.querySelectorAll("button")].find((b) => b.textContent === "Object")!.click());
    act(() => [...lab!.querySelectorAll("button")].find((b) => b.textContent === "Object")!.click());
    expect(lab!.querySelector("[data-goes-to]")!.getAttribute("data-goes-to")).toBe("lab");
    await act(async () => [...lab!.querySelectorAll("button")].find((b) => b.textContent === "Confirm")!.click());
    expect(posts.map((p) => p.path)).toEqual([`/m/lab/api/decisions/${id}/object`]);
    await vi.waitFor(() => expect(host.textContent).toContain("Your objection is stored on lab."));
    expect([...host.querySelectorAll("[data-stored-on]")].map((e) => e.textContent)).toEqual(["on box"]); // though the hub still lists both
  });

  it("an objection being typed outlives a machine that stops answering, and can be sent once it is back", async () => {
    const [f1, f2] = ["20261225-160000-0000a1", "20261225-160000-0000a2"];
    const up = { machines: [mrow("hubbox", "ok", { self: true }), mrow("lab")], entries: [flag("lab", f1), flag("lab", f2)] };
    await show("/decisions", up);
    const first = () => host.querySelector<HTMLElement>("[data-flag]")!;
    act(() => [...first().querySelectorAll("button")].find((b) => b.textContent === "Object")!.click());
    const area = first().querySelector("textarea")!;
    act(() => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(area, "please do not");
      area.dispatchEvent(new Event("input", { bubbles: true }));
    });
    for (const state of ["no-answer", "offline"] as const) {
      list = { machines: [mrow("hubbox", "ok", { self: true }), mrow("lab", state)], entries: [] };
      await act(async () => refreshDecisions());
      expect(host.querySelectorAll("[data-flag]")).toHaveLength(1);
      expect(host.querySelector("textarea")).toBe(area);
      expect(area.value).toBe("please do not");
      expect(host.querySelector("[data-away]")!.textContent).toMatch(/^lab is not answering now: /);
    }
    list = up;
    await act(async () => refreshDecisions());
    expect(host.querySelector("[data-away]")).toBeNull();
    expect(host.querySelectorAll("[data-flag]")).toHaveLength(2);
    expect(host.querySelector("textarea")!.value).toBe("please do not");
    // given up while the machine is away: the card goes
    list = { machines: [mrow("hubbox", "ok", { self: true }), mrow("lab", "offline")], entries: [] };
    await act(async () => refreshDecisions());
    act(() => button("Cancel").click());
    await act(async () => refreshDecisions());
    expect(host.querySelector("[data-flag]")).toBeNull();
  });

  it("text typed for a flag is never sent to another flag that took its id", async () => {
    const id = "20261225-170000-0000b1";
    const rows = [mrow("hubbox", "ok", { self: true }), mrow("lab")];
    await show("/decisions", { machines: rows, entries: [flag("lab", id, { sha256: "1".repeat(64) })] });
    const card = () => host.querySelector<HTMLElement>("[data-flag]")!;
    act(() => [...card().querySelectorAll("button")].find((b) => b.textContent === "Object")!.click());
    const area = card().querySelector("textarea")!;
    act(() => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(area, "for the first flag");
      area.dispatchEvent(new Event("input", { bubbles: true }));
    });
    // the machine goes away and comes back with another flag under the same id
    list = { machines: [rows[0]!, mrow("lab", "offline")], entries: [] };
    await act(async () => refreshDecisions());
    list = { machines: rows, entries: [flag("lab", id, { sha256: "2".repeat(64), chosen: "ANOTHER FLAG" })] };
    await act(async () => refreshDecisions());
    expect(card().textContent).toContain("ANOTHER FLAG");
    expect(card().querySelector("[data-flag-changed]")!.textContent).toContain("is not sent");
    expect(card().querySelector("textarea")!.value).toBe("for the first flag"); // kept, to copy
    const object = [...card().querySelectorAll("button")].find((b) => b.textContent!.trim() === "Object")!;
    expect(object.disabled).toBe(true);
    act(() => object.click());
    expect(card().querySelector("[data-goes-to]")).toBeNull(); // no confirm step
    expect(posts).toEqual([]);
    // starting again is for the flag as it is now
    act(() => button("Cancel").click());
    act(() => [...card().querySelectorAll("button")].find((b) => b.textContent === "Object")!.click());
    expect(card().querySelector("[data-flag-changed]")).toBeNull();
    // the text is still the one written for the first flag: not sent until it is edited
    expect(card().querySelector("[data-stale-text]")!.textContent).toContain("is not sent");
    const again = () => [...card().querySelectorAll("button")].find((b) => b.textContent!.trim() === "Object")!;
    expect(again().disabled).toBe(true);
    act(() => again().click());
    expect(posts).toEqual([]);
    type(card().querySelector("textarea")!, "for the second flag");
    expect(card().querySelector("[data-stale-text]")).toBeNull();
    act(() => again().click());
    await act(async () => [...card().querySelectorAll("button")].find((b) => b.textContent === "Confirm")!.click());
    expect(posts).toEqual([{ path: `/m/lab/api/decisions/${id}/object`, body: { comment: "for the second flag", sha256: "2".repeat(64) } }]);
  });

  it("text left in a flag's box over Cancel is not sent for another flag under that id", async () => {
    const id = "20261225-170000-0000b3";
    const rows = [mrow("hubbox", "ok", { self: true }), mrow("lab")];
    await show("/decisions", { machines: rows, entries: [flag("lab", id, { sha256: "1".repeat(64) })] });
    const card = () => host.querySelector<HTMLElement>("[data-flag]")!;
    const object = () => [...card().querySelectorAll("button")].find((b) => b.textContent!.trim() === "Object")!;
    act(() => object().click());
    type(card().querySelector("textarea")!, "for flag one");
    act(() => button("Cancel").click());
    list = { machines: rows, entries: [flag("lab", id, { sha256: "2".repeat(64), chosen: "ANOTHER FLAG" })] }; // its machine stays "ok"
    await act(async () => refreshDecisions());
    act(() => object().click());
    expect(card().querySelector("textarea")!.value).toBe("for flag one");
    expect(card().querySelector("[data-stale-text]")).not.toBeNull();
    expect(object().disabled).toBe(true);
    act(() => object().click());
    expect(card().querySelector("[data-goes-to]")).toBeNull();
    expect(posts).toEqual([]);
    type(card().querySelector("textarea")!, ""); // cleared: an objection without a comment, to the flag shown
    act(() => object().click());
    await act(async () => [...card().querySelectorAll("button")].find((b) => b.textContent === "Confirm")!.click());
    expect(posts).toEqual([{ path: `/m/lab/api/decisions/${id}/object`, body: { comment: "", sha256: "2".repeat(64) } }]);
  });

  it("a comment written for one decision is not sent with an answer to another that took its id", async () => {
    const at = `/m/lab/api/decisions/${ID}`;
    details[at] = full({ question: "Which first?" });
    await show(`/decisions?on=lab&id=${ID}`, { machines: [mrow("hubbox", "ok", { self: true }), mrow("lab")], entries: [ask("lab")] });
    await vi.waitFor(() => expect(host.textContent).toContain("Which first?"));
    type(host.querySelector("textarea")!, "comment for the first");
    await act(async () => button("First").click());
    // the machine now holds another decision under this id, and refuses the answer made for the first
    details[at] = full({ question: "Which second?", sha256: "b".repeat(64), options: [{ key: "a", label: "Delete all", pluses: [], minuses: [] }, { key: "b", label: "Keep", pluses: [], minuses: [] }] });
    refuse = true;
    await act(async () => button("Confirm").click());
    await vi.waitFor(() => expect(host.textContent).toContain("Which second?"));
    expect(posts).toEqual([{ path: `${at}/answer`, body: { option: "a", comment: "comment for the first", sha256: "a".repeat(64) } }]);
    refuse = false;
    expect(host.querySelector("textarea")!.value).toBe("comment for the first");
    expect(host.querySelector("[data-stale-text]")!.textContent).toContain("is not sent");
    expect(host.querySelector("[data-goes-to]")).toBeNull(); // the pick made on the first is gone
    expect(button("Delete all").disabled).toBe(true);
    expect(button("Keep").disabled).toBe(true);
    act(() => button("Delete all").click());
    expect(host.querySelector("[data-goes-to]")).toBeNull();
    expect(posts).toHaveLength(1);
    type(host.querySelector("textarea")!, "comment for the second");
    await act(async () => button("Keep").click());
    await act(async () => button("Confirm").click());
    expect(posts[1]).toEqual({ path: `${at}/answer`, body: { option: "b", comment: "comment for the second", sha256: "b".repeat(64) } });
  });

  it("a flag that changes after the confirm step is open is not objected to with the old text", async () => {
    const id = "20261225-170000-0000b2";
    const rows = [mrow("hubbox", "ok", { self: true }), mrow("lab")];
    await show("/decisions", { machines: rows, entries: [flag("lab", id, { sha256: "1".repeat(64) })] });
    const card = () => host.querySelector<HTMLElement>("[data-flag]")!;
    act(() => [...card().querySelectorAll("button")].find((b) => b.textContent === "Object")!.click());
    act(() => [...card().querySelectorAll("button")].find((b) => b.textContent === "Object")!.click());
    list = { machines: rows, entries: [flag("lab", id, { sha256: "2".repeat(64) })] };
    await act(async () => refreshDecisions());
    const confirm = [...card().querySelectorAll("button")].find((b) => b.textContent === "Confirm")!;
    expect(confirm.disabled).toBe(true);
    await act(async () => confirm.click());
    expect(posts).toEqual([]);
  });

  it("names the machines whose entries are missing, and says when a list was cut", async () => {
    await show("/decisions", {
      machines: [mrow("hubbox", "ok", { self: true }), mrow("lab", "ok", { more: 7 }), mrow("cold", "offline"), mrow("slow", "no-answer"), mrow("liar", "bad-answer"), mrow("old", "update-needed", { version: EVIL }), mrow("older", "update")],
      entries: [],
    });
    const names = [...host.querySelectorAll("[data-missing-machine]")].map((e) => e.getAttribute("data-missing-machine"));
    expect(names).toEqual(["cold", "slow", "liar", "old", "older"]);
    expect(host.textContent).toContain("cold: offline, last seen 2h ago");
    expect(host.querySelector("[data-more=lab] a")!.getAttribute("href")).toBe("/m/lab/decisions");
    expect(host.textContent).toContain("Nothing waits on the machines that answered.");
    expect(host.querySelector("img")).toBeNull();
  });

  it("an entry's texts are text; a machine that refuses answers gets no buttons", async () => {
    const [id1, id2] = ["20261225-150000-00000d", "20261225-140000-00000e"]; // not one answered above: that never comes back
    details[`/m/lab/api/decisions/${id1}`] = full({ id: id1, question: EVIL, context: EVIL });
    await show("/decisions", {
      machines: [mrow("hubbox", "ok", { self: true }), mrow("lab", "ok", { answerable: false })],
      entries: [ask("lab", id1, { question: EVIL, answerable: false, asked_by: { phase: EVIL, step: EVIL } }), flag("lab", id2, { chosen: EVIL, why: EVIL, answerable: false })],
    });
    expect(host.querySelector("img")).toBeNull();
    expect(host.textContent).toContain("cannot be answered through the hub");
    expect(host.querySelector("[data-flag] button")).toBeNull();
    for (const a of host.querySelectorAll("a")) expect(a.getAttribute("href")).toMatch(/^\/decisions/);
    await act(async () => host.querySelector<HTMLElement>("[data-entry]")!.click());
    await vi.waitFor(() => expect(host.querySelector("[data-not-answerable]")).not.toBeNull());
    expect(host.textContent).toContain(EVIL);
    expect(host.querySelector("img")).toBeNull();
    expect(host.querySelector("textarea")).toBeNull();
  });

  it.each([
    ["another decision's id", { id: "20200101-000000-000000" }],
    ["an object where a text belongs", { question: { a: 1 } }],
    ["no options", { options: undefined }],
    ["an option that is none", { options: [null] }],
    ["an unknown status", { status: "approved" }],
  ])("a lying machine's decision is not shown: %s", async (_what, over) => {
    details[`/m/lab/api/decisions/${ID}`] = { ...full(), ...over };
    await show(`/decisions?on=lab&id=${ID}`, { machines: [mrow("hubbox", "ok", { self: true }), mrow("lab")], entries: [] });
    await vi.waitFor(() => expect(host.textContent).toContain("lab sent something that is not this decision"));
    expect(button("First")).toBeUndefined();
  });

  it("a machine name in the address that none can have asks nobody", async () => {
    await show(`/decisions?on=..%2F..&id=${ID}`, { machines: [mrow("hubbox", "ok", { self: true })], entries: [] });
    expect(host.textContent).toContain("This address names no machine.");
    expect(gets.every((g) => g === "/api/machines/decisions")).toBe(true);
  });

  it("a link to a machine that is gone shows and answers nothing, though the hub has a decision of that id", async () => {
    details[`/api/decisions/${ID}`] = full({ question: "The hub's own" });
    const others = [MACHINES, { hub: true, machines: [MACHINES.machines[0]!] }, { hub: false, machines: [] }];
    for (const machines of others) {
      await show(`/decisions?on=prdt&id=${ID}`, { machines: [mrow("hubbox", "ok", { self: true })], entries: [] }, { ...shell, machines } as ShellCtx);
      expect(host.querySelector("[data-no-machine=prdt]")!.textContent).toContain("no such machine here");
      expect(host.textContent).not.toContain("The hub's own");
      expect(host.querySelector("button")).toBeNull();
      stop();
    }
    expect(gets.filter((g) => g.includes(ID))).toEqual([]);
  });

  it("a label that turns the direction of text does not reach the words around it", async () => {
    const label = "Yes\u2069\u202e";
    details[`/m/lab/api/decisions/${ID}`] = full({ options: [{ key: "a", label, pluses: [], minuses: [] }, { key: "b", label: "No", pluses: [], minuses: [] }] });
    await show(`/decisions?on=lab&id=${ID}`, { machines: [mrow("hubbox", "ok", { self: true }), mrow("lab")], entries: [] });
    await vi.waitFor(() => expect(button(label)).toBeDefined());
    await act(async () => button(label).click());
    const sentence = host.querySelector("[data-goes-to]")!.parentElement!;
    expect(sentence.querySelector("bdi")!.textContent).toBe("Yes");
    expect(sentence.textContent).toMatch(/^Your answer: Yes, without a comment\. It goes to lab and counts on that machine only\. It cannot be changed here afterwards\.$/);
  });

  it("an instance that is no hub, or has no machine yet, has the page it always had", async () => {
    for (const machines of [undefined, { hub: false, machines: [] }, { hub: true, machines: [MACHINES.machines[0]!] }]) {
      details["/api/decisions"] = { decisions: [], open: 0, flags: [], flags_open: 0 };
      await show(`/decisions`, { machines: [], entries: [] }, { ...shell, machines } as ShellCtx);
      expect(host.textContent).toContain("Nothing waits for you.");
      expect(host.textContent).not.toMatch(/everywhere|of all machines/i);
      stop();
    }
  });
});
