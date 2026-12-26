"""Two machines (two.sh), the hub's page of all machines, the one list of decisions and the phone pushes.

Run by check_two.py, with both machines up and `lab` linked. Each guest has numbers of its own (two.sh gives
the member more memory and one more processor), no GPU and no Netdata. two.sh set `[notify]` on the hub to
fake_net.py inside the hub's guest, so no push leaves it. A third machine, `away`, joins here: its join was made on the
member's guest with a config of its own and no server ever runs with it, so it is offline from the start.

Nothing in the product is told that this is a test: the hub waits its real times, and so does this (about
13 minutes, of which 11 are waiting). In order:

* overview: the cards against `free`, `df`, `nproc`, /proc/loadavg and tmux in each guest, at 1280 and 390 px
* a member that hangs (its service gets SIGSTOP): the hub's card and the page as fast as before
* refusal: the member restarts with `refuse = ["sessions"]`, then without
* decisions: one posted on the member and one on the hub, both answered on the hub's page
* pushes 1: the hub up for longer than its quiet time, after a restart of its own and several of the member,
  with `away` offline for more than 5 minutes and muted: no push
* pushes 2: the member's service stopped: its card, the list that names it as missing, one push after 5 minutes
* pushes 3: the hub restarted with the member still off: no second push; then a critical alarm on the hub
  itself, from a made-up alarms source (fake_net.py): one push after 5 minutes
"""
from __future__ import annotations

import asyncio
import json
import re
import shlex
import time

from playwright.async_api import Error as PwError

TEXT = "A machine needs a look"
LONG, QUIET, OVER = 300, 330, 180      # hub/pushes.py and hub/collector.py: the times the hub waits
SLOW_ROUND = 60                        # the hub's rounds while nobody looks
LOG = "/run/fake-ntfy.log"
START = "systemctl --user reset-failed panescope; systemctl --user %s panescope"
TOML = "~/.config/panescope/panescope.toml"
CARD_JS = """(name) => { const a = document.querySelector(`article[data-card="${name}"]`);
  if (!a) return null;
  const rows = {};
  a.querySelectorAll('dl > div').forEach((d) => { rows[d.querySelector('dt').innerText] = d.querySelector('dd').innerText.replace(/\\s+/g, ' ').trim(); });
  return {state: a.dataset.state, text: a.innerText.replace(/\\s+/g, ' ').trim(), rows,
          links: [...a.querySelectorAll('a')].map((x) => x.innerText)}; }"""
FACTS = ("free -b | awk '/^Mem:/{print $2, $2-$7}'; df -B1 --output=size,used,avail / | tail -1; nproc; "
         "cut -d' ' -f1 /proc/loadavg; tmux list-sessions 2>/dev/null | wc -l; ls -d /dev/nvidia* 2>/dev/null | wc -l")
UNIT = {"B": 1, "KiB": 2**10, "MiB": 2**20, "GiB": 2**30, "TiB": 2**40}


def size(text: str) -> float:
    n, unit = text.split()
    return float(n) * UNIT[unit]


class Overview:
    """``t`` is check_two.py's module: its ``ssh``, ``line`` and names of the two guests."""

    def __init__(self, t, pg, phone, out):
        self.t, self.pg, self.phone, self.out = t, pg, phone, out
        self.restarts = 0
        self.first_restart = 0.0

    # --- helpers ----------------------------------------------------------------------------------

    def hub(self, cmd, user="demo"):
        return self.t.ssh(self.t.HUB, user, cmd)

    def lab(self, cmd):
        return self.t.ssh(self.t.MEM, "demo", cmd)

    def service(self, vm, verb):
        return self.t.ssh(vm, "demo", START % verb)

    def hub_up(self) -> float:
        """Seconds since the hub's service started, by the guest's own clock."""
        _, o = self.hub("echo $(( $(cut -d. -f1 /proc/uptime) - $(systemctl --user show -p ExecMainStartTimestampMonotonic --value panescope) / 1000000 ))")
        return float(o)

    def pushes(self) -> list[dict]:
        rc, o = self.hub(f"sudo cat {LOG}", "debian")
        if rc != 0:
            raise RuntimeError(f"the fake ntfy's log cannot be read: {o[:100]}")
        return [json.loads(x) for x in o.splitlines()]

    def journal(self) -> list[str]:
        _, o = self.hub("sudo journalctl --no-pager -o cat | grep -E 'a push was |a push for '", "debian")
        return [x[x.index("hub: a push"):] for x in o.splitlines()]

    async def rows(self, pg=None) -> dict[str, dict]:
        r = await (pg or self.pg).evaluate(self.t.FETCH, "/api/machines/summary")
        if r["status"] != 200:
            return {}
        return {("" if m["self"] else m["name"]): m for m in json.loads(r["body"])["machines"]}

    async def until(self, want, limit) -> tuple[bool, dict | None]:
        """Ask for lab's row until ``want(row)``."""
        end, row = time.monotonic() + limit, None
        while time.monotonic() < end:
            try:
                row = (await self.rows()).get(self.t.M)
                if row is not None and want(row):
                    return True, row
            except PwError:
                pass
            await asyncio.sleep(1)
        return False, row

    async def lab_ok(self, limit=60):
        return await self.until(lambda r: r["state"] == "ok", limit)

    async def restart_lab(self):
        self.restarts += 1
        self.first_restart = self.first_restart or time.monotonic()
        self.service(self.t.MEM, "restart")
        return await self.until(lambda r: r["state"] == "ok" and r["age"] is not None and r["age"] < 5, 60)

    async def card(self, name, pg=None, numbers=True) -> dict:
        """The card as the page shows it, loaded anew."""
        pg = pg or self.pg
        await pg.goto(self.t.ORIGIN + "/machines")
        await pg.locator(f'article[data-card="{name}"]' + (" dl" if numbers else "")).first.wait_for(timeout=20000)
        return await pg.evaluate(CARD_JS, name)

    # --- the cards ----------------------------------------------------------------------------------

    def facts(self, vm) -> dict:
        _, o = self.t.ssh(vm, "demo", FACTS)
        mem, disk, cores, load, sessions, gpus = o.splitlines()
        total, used = map(int, mem.split())
        dt, du, da = map(int, disk.split())
        return {"mem_total": total, "mem_used": used, "disk_total": dt, "disk_used": du, "disk_free": da,
                "cores": int(cores), "load": float(load), "sessions": int(sessions), "gpus": int(gpus)}

    def differs(self, f: dict, s: dict, rows: dict) -> list[str]:
        """What of the summary ``s`` and of the card's ``rows`` is not what the guest itself says (``f``). What
        moves between two looks has room: memory 150 MiB, disk 60 MiB, load 1.0."""
        bad = []

        def near(what, got, want, room):
            if got is None or abs(got - want) > room:
                bad.append(f"{what}: {got} for {want}")
        root = next((d for d in s["disks"]["fullest"] if d["mount"] == "/"), {})
        near("memory total", s["memory"]["total"], f["mem_total"], 0)
        near("memory used", s["memory"]["used"], f["mem_used"], 150 * 2**20)
        near("/ total", root.get("total"), f["disk_total"], 0)
        near("/ used", root.get("used"), f["disk_used"], 60 * 2**20)
        near("/ free", root.get("free"), f["disk_free"], 60 * 2**20)
        near("cores", s["cpu"]["cores"], f["cores"], 0)
        near("load", s["cpu"]["load"][0], f["load"], 1.0)
        near("sessions", s.get("sessions"), f["sessions"], 0)
        near("GPUs", len(s["gpus"]), f["gpus"], 0)
        used, total = rows["Memory"].split(" of ")
        near("card: memory total", size(total), f["mem_total"], 0.06 * 2**30)
        near("card: memory used", size(used), f["mem_used"], 210 * 2**20)
        m = re.search(r"/ (\d+)% · ([\d.]+ \w+) free", rows["Disks"])
        near("card: / free", m and size(m[2]), f["disk_free"], 0.12 * 2**30)
        near("card: / percent", m and int(m[1]), 100 * f["disk_used"] / (f["disk_used"] + f["disk_free"]), 2)
        m = re.fullmatch(r"(\d+)% · (\d+) cores · load ([\d.]+)", rows["Processor"])
        near("card: cores", m and int(m[2]), f["cores"], 0)
        near("card: load", m and float(m[3]), f["load"], 1.0)
        for name, want in (("GPUs", "none"), ("Alarms", "no alarms source"), ("Sessions", f"{f['sessions']} open")):
            if rows.get(name) != want:
                bad.append(f"card: {name}: {rows.get(name)!r} for {want!r}")
        return bad

    async def cards(self):
        """The summary, the card and the guest, read within a few seconds of each other."""
        self.hub("tmux new-session -d -s hub-one; tmux new-session -d -s hub-two")
        await self.lab_ok()
        await self.until(lambda r: (r["summary"] or {}).get("sessions") is not None, 30)
        await asyncio.sleep(12)                          # the hub's next question sees the two new sessions
        for width, pg in ((1280, self.pg), (390, self.phone)):
            for name, key, vm in ((self.me, "", self.t.HUB), (self.t.M, self.t.M, self.t.MEM)):
                c = await self.card(name, pg)
                s, f = (await self.rows(pg))[key]["summary"], self.facts(vm)
                bad = self.differs(f, s, c["rows"])
                wide = await pg.evaluate("document.documentElement.scrollWidth")
                self.t.line(not bad and c["state"] == "ok" and wide <= width,
                            f"overview, {width} px: {name}'s card and summary against its guest: "
                            f"{'as the guest says' if not bad else bad}; the card: {c['rows']}; the guest: {f}; "
                            f"the page is {wide} px wide")
            await pg.screenshot(path=str(self.out / f"two-machines-{width}.png"), full_page=True)

    async def hang(self):
        async def look():
            t0 = time.monotonic()
            rows = await self.rows()
            return time.monotonic() - t0, rows
        before = max([(await look())[0] for _ in range(5)])
        self.lab("systemctl --user kill -s STOP panescope")
        t0, slowest, hub_bad, seen, stale = time.monotonic(), 0.0, [], [], False
        listed, loaded, c, gone = [], None, {"rows": {}}, None
        while time.monotonic() - t0 < 25:
            t1 = time.monotonic()
            d = await self.pg.evaluate(self.t.FETCH, "/api/machines/decisions")
            listed.append(time.monotonic() - t1 if d["status"] == 200 else 99)
            if loaded is None and "no-answer" in seen:         # linked, and it does not answer: the page opened now
                t1 = time.monotonic()
                c = await self.card(self.me)
                loaded = time.monotonic() - t1
                gone = await self.pg.evaluate(CARD_JS, self.t.M)
                await self.pg.screenshot(path=str(self.out / "two-machines-hang.png"), full_page=True)
            took, rows = await look()
            slowest = max(slowest, took)
            h, m = rows.get(""), rows.get(self.t.M)
            if not h or h["state"] != "ok" or h["age"] > 13:
                hub_bad.append(h and (h["state"], h["age"]))
            if m and m["state"] not in seen:
                seen.append(m["state"])
            stale = stale or bool(m and m["state"] != "ok" and m["summary"])
            await asyncio.sleep(1)
        self.lab("systemctl --user kill -s CONT panescope")
        ok, _ = await self.lab_ok()
        self.t.line(slowest < 1.5 and not hub_bad and loaded is not None and loaded < 4 and not stale
                    and c["rows"].get("Memory") and gone["state"] == "no-answer" and not gone["rows"] and max(listed) < 1.5 and ok,
                    f"overview: {self.t.M}'s service hangs (SIGSTOP) for 25 s: the cards' answer took at most {slowest:.2f} s "
                    f"({before:.2f} s before), the hub's own row fresh all the time {not hub_bad}, {self.t.M} went {seen} "
                    f"with no old numbers {not stale}; the page, opened meanwhile, showed the hub's card after "
                    f"{loaded or 99:.1f} s, {self.t.M}'s says {gone and gone['text'][:90]!r}; the list of decisions took at most {max(listed):.2f} s; let go: ok again {ok}")

    async def refusal(self):
        self.lab(f"cp {TOML} ~/toml.before && printf '\\n[member]\\nrefuse = [\"sessions\"]\\n' >> {TOML}")
        await self.restart_lab()
        ok, r = await self.until(lambda r: r["state"] == "ok" and r["summary"]["refuses"] == ["sessions"], 30)
        c = await self.card(self.t.M)
        await self.pg.screenshot(path=str(self.out / "two-machines-refuses.png"), full_page=True)
        own = await self.pg.evaluate(self.t.FETCH, f"/m/{self.t.M}/api/system/summary")
        got = await self.pg.evaluate(self.t.FETCH, f"/m/{self.t.M}/api/sessions")
        n = self.facts(self.t.MEM)["sessions"]
        self.t.line(ok and "sessions" not in r["summary"] and own["status"] == 200 and "sessions" not in json.loads(own["body"])
                    and got["status"] == 403 and n > 0 and c["rows"].get("Sessions") == "not shared"
                    and c["rows"].get("Refuses") == "sessions and terminals" and "Sessions" not in c["links"],
                    f"refusal: {self.t.M} with refuse = [\"sessions\"] and {n} session(s) open: its card says Sessions "
                    f"{c['rows'].get('Sessions')!r}, Refuses {c['rows'].get('Refuses')!r}, links {c['links']}; no count in what the "
                    f"hub has {'sessions' not in (r['summary'] or {})} nor in {self.t.M}'s own answer over the link; its sessions: {got['status']}")
        self.lab(f"mv ~/toml.before {TOML}")
        await self.restart_lab()
        ok, r = await self.until(lambda r: r["state"] == "ok" and r["summary"].get("sessions") == n, 40)
        self.t.line(ok, f"refusal: taken back: the count is there again: {r and (r['summary'] or {}).get('sessions')}")

    # --- the decisions --------------------------------------------------------------------------------

    def post(self, vm, question) -> str:
        doc = {"asked_by": {"phase": "demo", "step": "1"}, "question": question, "context": "",
               "options": [{"key": "a", "label": "First", "pluses": [], "minuses": []},
                           {"key": "b", "label": "Second", "pluses": [], "minuses": []}],
               "recommendation": "a", "why": "quicker", "why_otherwise": "slower"}
        rc, o = self.t.ssh(vm, "demo", f"printf %s {shlex.quote(json.dumps(doc))} | panescope decide post -")
        if rc != 0:
            raise RuntimeError(f"panescope decide post: exit {rc}: {o[:200]}")
        return o.splitlines()[-1].strip()

    async def listed(self) -> dict:
        r = await self.pg.evaluate(self.t.FETCH, "/api/machines/decisions")
        return json.loads(r["body"]) if r["status"] == 200 else {"machines": [], "entries": []}

    async def answer(self, vm, name, question, base, who):
        did = self.post(vm, question)
        for _ in range(20):
            e = next((e for e in (await self.listed())["entries"] if e["id"] == did), None)
            if e:
                break
            await asyncio.sleep(1)
        await self.pg.goto(self.t.ORIGIN + "/decisions")
        row = self.pg.locator("[data-entry]", has_text=question)
        await row.first.wait_for(timeout=20000)
        text = " ".join((await row.first.inner_text()).split())
        await self.pg.screenshot(path=str(self.out / f"two-decisions-{name}.png"))
        await row.first.click()
        await self.pg.locator("textarea").first.fill("from the hub's page")
        await self.pg.get_by_role("button", name="Second").click()
        goes = await self.pg.locator("[data-goes-to]").first.inner_text()
        await self.pg.get_by_role("button", name="Confirm").click()
        for _ in range(20):
            rc, shown = self.t.ssh(vm, "demo", f"panescope decide show {did}")
            if "[answered]" in shown:
                break
            await asyncio.sleep(0.5)
        said = next((x for x in shown.splitlines() if x.startswith("answer")), "")
        other = self.t.MEM if vm == self.t.HUB else self.t.HUB
        _, elsewhere = self.t.ssh(other, "demo", f"ls ~/.local/state/panescope/decisions 2>/dev/null | grep -c {did}")
        open_still = did in [e["id"] for e in (await self.listed())["entries"]]
        self.t.line(bool(e) and e["stored_on"] == name and e["base"] == base and e["answerable"] and f"on {name}" in text
                    and f"It goes to {name}" in goes and rc == 0 and said.startswith(f"answer: b (Second) by {who} at ")
                    and "comment: from the hub's page" in shown and elsewhere == "0" and not open_still,
                    f"decisions: posted on {name} with `panescope decide post` ({did}): in the hub's list as {text[:110]!r}; the "
                    f"confirm step: {goes.strip()!r}; answered there: `panescope decide show` on {name}, exit {rc}: {said!r}; "
                    f"files of it on the other machine: {elsewhere}; still listed as open: {open_still}")

    # --- the pushes ------------------------------------------------------------------------------------

    def join_away(self):
        """A third machine that is never there: joined from the member's guest with a config and a state of its own."""
        _, o = self.hub("panescope hub invite away")
        invite = re.search(r"panescope join (psi1\.\S+)", o)[1]
        self.lab("mkdir -p -m 700 ~/away/state && printf '[paths]\\nstate_dir = \"/home/demo/away/state\"\\n' > ~/away/panescope.toml")
        rc, o = self.lab(f"PANESCOPE_CONFIG=~/away/panescope.toml panescope join {invite}")
        self.away_since = time.monotonic()
        return rc == 0, o

    async def mute_away(self):
        ok, o = self.join_away()
        await asyncio.sleep(2)
        c = await self.card("away", numbers=False)
        a = self.pg.locator('article[data-card="away"]')
        await a.get_by_role("button", name="Mute phone pushes").click()
        await a.get_by_role("button", name="Until I unmute").click()
        await a.locator("text=Phone pushes muted").wait_for(timeout=10000)
        row = (await self.rows())["away"]
        self.t.line(ok and c["state"] == "offline" and not c["rows"] and row["mute"] == {"until": None},
                    f"pushes: a third machine that never links, muted on its card: {c['text'][:80]!r}, mute {row['mute']}")

    async def wait_push(self, count, limit) -> list[dict]:
        end = time.monotonic() + limit
        while time.monotonic() < end:
            got = self.pushes()
            if len(got) >= count:
                return got
            await self.rows()                            # somebody looks: the hub asks every 10 s
            await asyncio.sleep(3)
        return self.pushes()

    def plain(self, p) -> list[str]:
        """What is in one push beside the fixed text, the topic and the link."""
        want = {"Host": "127.0.0.1:2586", "Accept-Encoding": "identity", "Content-Length": str(len(TEXT)), "Connection": "close",
                "Content-Type": "text/plain; charset=utf-8", "User-Agent": "panescope", "Click": self.t.ORIGIN + "/machines"}
        bad = [f"{k}: {p['headers'].get(k)!r}" for k in {*want, *p["headers"]} if p["headers"].get(k) != want.get(k)]
        if p["line"] != "POST /two-vm-test-topic HTTP/1.1" or p["body"] != TEXT:
            bad += [p["line"], p["body"]]
        return bad

    async def quiet_so_far(self, lab_fine_since):
        """The hub is past its quiet time and every reason a push could wait for is over; and lab's earlier
        troubles are, so that the next one starts from zero."""
        while True:
            up, now = self.hub_up(), time.monotonic()
            left = max(QUIET + 15 - up, self.away_since + LONG + SLOW_ROUND + 15 - now, self.first_restart + LONG + 15 - now,
                       lab_fine_since + OVER + 20 - now)
            if left <= 0:
                break
            await self.rows()
            await asyncio.sleep(min(left, 10))
        r = (await self.rows())
        got = self.pushes()
        self.t.line(got == [] and r["away"]["state"] == "offline" and r["away"]["failing_for"] > LONG and r[self.t.M]["state"] == "ok",
                    f"pushes: none for a restart of the hub ({up:.0f} s ago), {self.restarts} restarts of {self.t.M} (the first "
                    f"{now - self.first_restart:.0f} s ago), its hang of 25 s, or the muted machine (offline for {r['away']['failing_for']} s): {len(got)} sent")

    async def stopped(self):
        """lab's service stopped: what the pages say, then the one push."""
        left = self.post(self.t.MEM, "Left open on the member?")
        for _ in range(20):
            there = left in [e["id"] for e in (await self.listed())["entries"]]
            if there:
                break
            await asyncio.sleep(1)
        self.service(self.t.MEM, "stop")
        _, t = self.hub("cut -d' ' -f1 /proc/uptime")
        ok, row = await self.until(lambda r: r["state"] == "offline", 15)
        c = await self.card(self.t.M, numbers=False)
        await self.pg.screenshot(path=str(self.out / "two-machines-offline.png"), full_page=True)
        self.t.line(ok and row["summary"] is None and row["age"] is None and not c["rows"] and "offline last seen" in c["text"],
                    f"overview: {self.t.M}'s service stopped: {row['state']}, summary {row['summary']}, its card {c['text'][:90]!r}")
        d = await self.listed()
        await self.pg.goto(self.t.ORIGIN + "/decisions")
        gap = self.pg.locator(f'[data-missing-machine="{self.t.M}"]')
        await gap.first.wait_for(timeout=15000)
        text = " ".join((await gap.first.inner_text()).split())
        await self.pg.screenshot(path=str(self.out / "two-decisions-missing.png"))
        shown = await self.pg.locator("[data-entry]", has_text="Left open on the member?").count()
        self.t.line(there and left not in [e["id"] for e in d["entries"]] and shown == 0 and f"{self.t.M}: offline, last seen" in text,
                    f"decisions: {self.t.M} stopped with one open: the page names it: {text!r}; its entry is not in the list")
        got = await self.wait_push(1, LONG + 60)
        after = got[0]["up"] - float(t) if got else None
        await asyncio.sleep(5)
        got, said = self.pushes(), self.journal()
        self.t.line(len(got) == 1 and LONG <= after <= LONG + 20 and self.plain(got[0]) == []
                    and said == [f"hub: a push was sent for {self.t.M} (failing)"],
                    f"pushes: {self.t.M} offline: {len(got)} push, {after and round(after, 1)} s after the stop: {got[:1]}, beside the "
                    f"text, the topic and the link: {got and self.plain(got[0])}; the hub's journal: {said}")

    async def again(self):
        """The hub restarted with lab still off: nothing is repeated. Then the hub's own critical alarm."""
        self.service(self.t.HUB, "restart")
        for _ in range(60):
            try:
                if (await self.rows()).get(self.t.M):
                    break
            except PwError:
                pass
            await asyncio.sleep(1)
        while self.hub_up() < 60:
            await asyncio.sleep(3)
        self.hub("sudo systemd-run -q --unit=fake-alarms python3 /opt/harness/fake_net.py alarms 19999", "debian")
        _, t = self.hub("cut -d' ' -f1 /proc/uptime")
        for _ in range(30):
            s = (await self.rows())[""]["summary"]
            if s and s["alarms"]["critical"]:
                break
            await asyncio.sleep(1)
        c = await self.card(self.me)
        await self.pg.screenshot(path=str(self.out / "two-machines-critical.png"), full_page=True)
        while self.hub_up() < QUIET + 12:
            await self.rows()
            await asyncio.sleep(5)
        up, r, got = self.hub_up(), await self.rows(), self.pushes()
        self.t.line(len(got) == 1 and r[self.t.M]["state"] == "offline" and r["away"]["mute"] == {"until": None},
                    f"pushes: the hub restarted with {self.t.M} still off and away still muted, {up:.0f} s ago: no second push ({len(got)} in all)")
        got = await self.wait_push(2, LONG)
        after = got[1]["up"] - float(t) if len(got) > 1 else None
        await asyncio.sleep(20)
        got, said = self.pushes(), self.journal()
        self.t.line(len(got) == 2 and LONG <= after <= LONG + 40 and self.plain(got[1]) == []
                    and said[1:] == [f"hub: a push was sent for {self.me} (critical)"] and c["rows"].get("Alarms") == "1 critical",
                    f"pushes: a critical alarm on {self.me} (a made-up source): its card says {c['rows'].get('Alarms')!r}, one push "
                    f"{after and round(after, 1)} s after the source came up, {len(got)} in all; the hub's journal: {said[1:]}")

    async def run(self):
        self.me = (await self.rows())[""]["name"]
        lab_fine = 0.0
        for step in (self.mute_away, self.cards, self.hang, self.refusal):
            await self.guard(step)
        await self.lab_ok()
        lab_fine = time.monotonic()
        await self.guard(lambda: self.answer(self.t.MEM, self.t.M, "Which one, asked on the member?", f"/m/{self.t.M}",
                                             "hub:hub.test:8765/cert:laptop"), "a decision on the member")
        await self.guard(lambda: self.answer(self.t.HUB, self.me, "Which one, asked on the hub?", "", "cert:laptop"), "a decision on the hub")
        await self.guard(lambda: self.quiet_so_far(lab_fine), "no push so far")
        await self.guard(self.stopped)
        await self.guard(self.again)
        # Everything as before for the checks that follow: lab up, the third machine gone, no alarms source.
        self.hub("sudo systemctl stop fake-alarms", "debian")
        self.hub("panescope hub remove away; tmux kill-session -t hub-one; tmux kill-session -t hub-two")
        self.service(self.t.MEM, "start")
        ok, _ = await self.lab_ok()
        self.t.line(ok, f"overview: {self.t.M}'s service started again: its numbers are back")

    async def guard(self, step, what=None):
        """One step that breaks is one BAD line; the others still run."""
        try:
            await step()
        except Exception as e:  # noqa: BLE001
            self.t.line(False, f"{what or step.__name__}: {type(e).__name__}: {str(e).splitlines()[0][:200] if str(e) else ''}")
