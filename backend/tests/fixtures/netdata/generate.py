"""Writes the Netdata fixtures of this directory for an invented machine (P57: host ``demo``).

    python3 tests/fixtures/netdata/generate.py          # from backend/: rewrite the JSON files
    python3 tests/fixtures/netdata/generate.py --check  # exit 1 when a file differs from what it writes

Nothing here is captured from a real Netdata: the chart set, the series, the alarm events and their ids are
made up, from a fixed seed, in the shape of Netdata's v1 API (``/api/v1/charts``, ``/data`` with
``options=jsonwrap``, ``/allmetrics?format=json``, ``/alarms?active``, ``/alarm_log``). The machine has two
GPUs, five disks, five real mounts (and some the System view hides), two Ethernet ports, five containers
and four users. One mount and one disk stopped sending numbers an hour before ``NOW`` (``STOPPED``). ``test_system_netdata.py`` checks that the files are this script's output. Stdlib only.
"""
from __future__ import annotations

import json
import random
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SEED = 20250314
HOST = "demo"
NOW = 1741978800                 # 2025-03-14T19:00:00Z
FIRST = NOW - 86400 * 61         # oldest row the invented database holds
GPU_NAME = "NVIDIA Demo GPU 24GB"
GPU_MEM = 24 << 30
GPUS = ["00000000-0000-4000-8000-00000000000a", "00000000-0000-4000-8000-00000000000b"]
DISKS = ["sda", "sdb", "nvme0n1", "nvme1n1", "dm-0", "loop3"]             # loop devices are hidden
# mount -> (total GiB, used share); /run, /boot/efi, /run/user/... and snaps are hidden
MOUNTS = {"/": (457.6, 0.41), "/boot": (1.9, 0.18), "/boot/efi": (0.5, 0.01), "/data": (3724.0, 0.63),
          "/srv/media": (1862.0, 0.86), "/srv/archive": (931.0, 0.52), "/run": (12.6, 0.002),
          "/run/user/2000": (12.6, 0.0001), "/var/snap/demo/common/ns": (0.001, 0.0)}
# Charts whose numbers stopped arriving an hour before NOW (the collector hung, the device went away):
# Netdata keeps them in its lists with their last time (``last_entry`` / ``last_updated``)
STOPPED_AT = NOW - 3600
STOPPED = {"disk_space./srv/archive", "disk.nvme1n1"}
IFACES = ["eth0", "eth1", "docker0", "lxcbr0", "br-5d6e7f8091a2", "veth4c5d6e7"]  # the last three are hidden
# container -> (state, has cgroup charts)
CONTAINERS = {"build-box": ("running", True), "shop-api-1": ("running", True), "pg-main": ("running", True),
              "nightly-etl": ("exited", False), "jovial_hopper": ("created", False)}
USERS = ["alice", "carol", "postgres", "root"]
STATES = ["running", "exited", "paused", "created", "restarting", "removing", "dead"]


def last_time(cid: str, every: int = 1) -> int:
    """The time of a chart's last collected value: a stopped chart's, or the last whole interval before NOW."""
    return STOPPED_AT if cid in STOPPED else NOW - 1 - (NOW - 1) % every


def chart(cid: str, family: str, context: str, title: str, units: str, kind: str, every: int,
          dims: list[str], labels: dict | None = None) -> tuple[str, dict]:
    typ, _, _ = cid.partition(".")
    return cid, {"id": cid, "name": cid, "type": typ, "family": family, "context": context,
                 "title": f"{title} ({cid})", "units": units, "chart_type": kind, "update_every": every,
                 "first_entry": FIRST, "last_entry": last_time(cid, every),
                 "dimensions": {d.replace(" ", "_"): {"name": d} for d in dims}, "chart_labels": labels or {}}


def charts() -> dict:
    c = dict([
        chart("system.cpu", "cpu", "system.cpu", "Total CPU utilization", "percentage", "stacked", 1,
              ["guest_nice", "guest", "steal", "softirq", "irq", "user", "system", "nice", "iowait"]),
        chart("system.load", "load", "system.load", "System Load Average", "load", "line", 5,
              ["load1", "load5", "load15"]),
        chart("system.ram", "ram", "system.ram", "System RAM", "MiB", "stacked", 1,
              ["free", "used", "cached", "buffers"]),
        chart("system.io", "disk", "system.io", "Disk I/O", "KiB/s", "area", 1, ["in", "out"]),
        chart("system.net", "network", "system.net", "Physical Network", "kilobits/s", "area", 1,
              ["received", "sent"]),
        chart("system.uptime", "uptime", "system.uptime", "System Uptime", "seconds", "line", 1, ["uptime"]),
        chart("system.processes", "processes", "system.processes", "System Processes", "processes", "line", 1,
              ["running", "blocked"]),
        chart("system.cpu_some_pressure", "cpu", "system.cpu_some_pressure", "CPU some pressure", "percentage",
              "line", 1, ["some 10", "some 60", "some 300"]),
        chart("system.cpu_full_pressure", "cpu", "system.cpu_full_pressure", "CPU full pressure", "percentage",
              "line", 1, ["full 10", "full 60", "full 300"]),
        chart("system.memory_some_pressure", "ram", "system.memory_some_pressure", "Memory some pressure",
              "percentage", "line", 1, ["some 10", "some 60", "some 300"]),
        chart("system.io_some_pressure", "disk", "system.io_some_pressure", "I/O some pressure", "percentage",
              "line", 1, ["some 10", "some 60", "some 300"]),
        chart("mem.available", "overview", "mem.available", "Available RAM for applications", "MiB", "area", 1,
              ["avail"]),
    ])
    for d in DISKS:
        c.update([chart(f"disk.{d}", d, "disk.io", "Disk I/O Bandwidth", "KiB/s", "area", 1, ["reads", "writes"],
                        {"device": d, "_collect_plugin": "proc.plugin"})])
    for m in MOUNTS:
        c.update([chart(f"disk_space.{m}", m, "disk.space", f"Disk Space Usage for {m}", "GiB", "stacked", 1,
                        ["avail", "used", "reserved for root"], {"mount_point": m})])
    for i in IFACES:
        c.update([chart(f"net.{i}", i, "net.net", "Bandwidth", "kilobits/s", "area", 1, ["received", "sent"],
                        {"device": i, "interface_type": "real" if i.startswith("eth") else "virtual"})])
    metrics = [("pcie_bandwidth_usage", "PCI Express Bandwidth Usage", "B/s", ["rx", "tx"]),
               ("pcie_bandwidth_utilization", "PCI Express Bandwidth Utilization", "percentage", ["rx", "tx"]),
               ("gpu_utilization", "GPU Utilization", "percentage", ["gpu"]),
               ("memory_utilization", "Memory Bandwidth Utilization", "percentage", ["memory"]),
               ("frame_buffer_memory_usage", "Frame buffer memory usage", "B", ["free", "used", "reserved"]),
               ("temperature", "Temperature", "Celsius", ["temperature"]),
               ("clock_freq", "Clock current frequency", "MHz", ["graphics", "mem", "sm", "video"]),
               ("power_draw", "Power draw", "Watts", ["power_draw"])]
    for idx, u in enumerate(GPUS):
        for m, title, units, dims in metrics:
            c.update([chart(f"nvidia_smi.gpu_gpu-{u}_{m}", m.replace("_", " "), f"nvidia_smi.gpu_{m}", title,
                            units, "line", 10, dims, {"product_name": GPU_NAME, "index": str(idx),
                                                      "uuid": f"GPU-{u}", "_collect_module": "nvidia_smi"})])
    for name, (_, cg) in CONTAINERS.items():
        if not cg:
            continue
        g = f"cgroup_{name}"
        c.update([chart(f"{g}.cpu", "cpu", "cgroup.cpu", "CPU Usage (100%% = 1 core)", "percentage", "stacked", 1,
                        ["user", "system"], {"cgroup_name": name}),
                  chart(f"{g}.mem", "mem", "cgroup.mem", "Memory Usage", "MiB", "stacked", 1, ["rss", "cache"],
                        {"cgroup_name": name}),
                  chart(f"{g}.mem_usage", "mem", "cgroup.mem_usage", "Used Memory", "MiB", "stacked", 1,
                        ["ram", "swap"], {"cgroup_name": name}),
                  chart(f"{g}.io", "disk", "cgroup.io", "I/O Bandwidth (all disks)", "KiB/s", "area", 1,
                        ["read", "write"], {"cgroup_name": name}),
                  chart(f"{g}.pids_current", "pids", "cgroup.pids_current", "Number of processes", "pids", "line",
                        1, ["pids"], {"cgroup_name": name}),
                  chart(f"{g}.net_eth0", "net", "cgroup.net_net", "Bandwidth", "kilobits/s", "area", 1,
                        ["received", "sent"], {"cgroup_name": name, "container_device": "eth0"})])
    c.update([chart("docker_local.containers_state", "containers", "docker.containers_state",
                    "Total number of Docker containers in various states", "containers", "stacked", 1,
                    ["running", "paused", "exited"]),
              chart("docker_local.images_size", "images", "docker.images_size", "Images size", "bytes", "line", 1,
                    ["size"])])
    for name in CONTAINERS:
        c.update([chart(f"docker_local.container_{name}_state", "containers", "docker.container_state",
                        "Docker container state", "state", "line", 1, STATES, {"container_name": name})])
    for u in USERS:
        for m, title, units, dims in (("cpu_utilization", "User CPU utilization", "percentage", ["user", "system"]),
                                      ("mem_usage", "User memory usage", "MiB", ["rss"]),
                                      ("disk_physical_io", "User disk physical IO", "KiB/s", ["reads", "writes"]),
                                      ("processes", "User processes", "processes", ["processes"])):
            c.update([chart(f"user.{u}_{m}", m, f"user.{m}", title, units, "line", 1, dims, {"user": u})])
    return {"hostname": HOST, "version": "v1.45.3", "update_every": 1, "charts_count": len(c), "charts": c}


def series(rng: random.Random, cid: str, dims: list[str], before: int, points: int, every: int,
           base: list[float], spread: float, last_entry: int | None = None) -> dict:
    """``last_entry``: the chart's last collected value; a stopped chart's ``before`` is cut back to it, as
    Netdata does (the rows end where the numbers stopped)."""
    last_entry = before + 2 if last_entry is None else last_entry
    rows = []
    for i in range(points):
        rows.append([before - every * i, *(round(max(0.0, b + rng.uniform(-spread, spread) * b), 6) if b else 0.0
                                           for b in base)])
    flat = [v for r in rows for v in r[1:]]
    return {"api": 1, "id": f"chart://hosts:{HOST}/instance:{cid}", "name": cid, "view_update_every": every,
            "update_every": 1, "first_entry": FIRST, "last_entry": last_entry, "after": before - every * points + 1,
            "before": before, "group": "average", "options": ["jsonwrap", "natural-points"],
            "dimension_names": dims, "dimension_ids": [d.replace(" ", "_") for d in dims],
            "latest_values": rows[0][1:], "view_latest_values": rows[0][1:], "dimensions": len(dims),
            "points": points, "format": "json", "result": {"labels": ["time", *dims], "data": rows},
            "min": min(flat), "max": max(flat)}


def space(mount: str) -> dict[str, float]:
    total, share = MOUNTS[mount]
    reserved = 0.0 if mount.startswith(("/run", "/var/snap")) else round(total * 0.05, 4)
    used = round((total - reserved) * share, 4)
    return {"avail": round(total - reserved - used, 4), "used": used, "reserved_for_root": reserved}


def allmetrics(rng: random.Random) -> dict:
    out: dict[str, dict] = {}
    for m in MOUNTS:
        v = space(m)
        cid = f"disk_space.{m}"
        out[cid] = {"name": cid, "family": m, "context": "disk.space", "units": "GiB",
                    "last_updated": last_time(cid), "dimensions": {
                        k: {"name": k.replace("_", " "), "value": x} for k, x in v.items()}}
    for n, d in enumerate(DISKS):   # fixed values: the shared random stream stays as it was
        cid = f"disk.{d}"
        out[cid] = {"name": cid, "family": d, "context": "disk.io", "units": "KiB/s",
                    "last_updated": last_time(cid), "dimensions": {
                        k: {"name": k, "value": 0.0 if cid in STOPPED else 120.5 * (n + 1) + 7 * i}
                        for i, k in enumerate(("reads", "writes"))}}
    for name, (state, _) in CONTAINERS.items():
        cid = f"docker_local.container_{name}_state"
        out[cid] = {"name": cid, "family": "containers", "context": "docker.container_state", "units": "state",
                    "last_updated": NOW - 1, "dimensions": {s: {"name": s, "value": int(s == state)} for s in STATES}}
    for u in GPUS:
        cid = f"nvidia_smi.gpu_gpu-{u}_frame_buffer_memory_usage"
        reserved = 437 << 20
        used = rng.randrange(2 << 30, 20 << 30, 1 << 20)
        out[cid] = {"name": cid, "family": "frame buffer memory usage", "context": "nvidia_smi.gpu_frame_buffer_memory_usage",
                    "units": "B", "last_updated": NOW - 5, "dimensions": {
                        "free": {"name": "free", "value": GPU_MEM - used - reserved},
                        "used": {"name": "used", "value": used}, "reserved": {"name": "reserved", "value": reserved}}}
    return out


def alarm(uid: int, when: int, name: str, chart_id: str, status: str, old: str, value: str, summary: str) -> dict:
    return {"hostname": HOST, "utc_offset": 0, "timezone": "UTC", "unique_id": uid, "alarm_id": 3000 + len(name),
            "name": name, "chart": chart_id, "context": chart_id.split(".")[0], "processed": True, "updated": False,
            "exec_run": when, "recipient": "sysadmin", "units": "", "when": when, "duration": 0,
            "non_clear_duration": 0, "status": status, "old_status": old, "delay": 0, "value_string": value,
            "old_value_string": "-", "summary": summary, "info": summary + ".", "value": None, "old_value": None}


ALARMS = [  # name, chart, summary, value when raised
    ("ram_in_use", "system.ram", "System memory utilization", "91.2%"),
    ("disk_space_usage", "disk_space./srv/media", "Disk /srv/media space usage", "86.4%"),
    ("load_average_5", "system.load", "System load average (5 min)", "41.3 load"),
    ("gpu_temperature", f"nvidia_smi.gpu_gpu-{GPUS[1]}_temperature", "GPU temperature", "88 Celsius"),
    ("10min_cpu_usage", "system.cpu", "System CPU utilization", "93.6%"),
]


def alarm_log(rng: random.Random) -> tuple[list[dict], int]:
    """Events newest first, spread over the last 20 hours: raises, clears and the start-up churn
    (UNINITIALIZED, REMOVED) that the view filters out."""
    events, uid, t = [], 52_706, NOW - 20 * 3600
    for name, cid, summary, value in ALARMS:  # start-up: every alarm is created, then cleared
        uid += rng.randint(1, 4)
        events.append(alarm(uid, t, name, cid, "UNINITIALIZED", "REMOVED", "-", summary))
        uid += 1
        events.append(alarm(uid, t + 10, name, cid, "CLEAR", "UNINITIALIZED", "0%", summary))
    for _ in range(7):
        name, cid, summary, value = rng.choice(ALARMS[:4])
        t += rng.randint(900, 7200)
        uid += rng.randint(1, 9)
        events.append(alarm(uid, t, name, cid, "WARNING", "CLEAR", value, summary))
        if rng.random() < 0.4:
            uid += 1
            events.append(alarm(uid, t + 60, name, cid, "CRITICAL", "WARNING", value, summary))
            uid += 1
            events.append(alarm(uid, t + 300, name, cid, "WARNING", "CRITICAL", value, summary))
        t += rng.randint(300, 2400)
        uid += 1
        events.append(alarm(uid, t, name, cid, "CLEAR", "WARNING", "0%", summary))
    name, cid, summary, value = ALARMS[1]  # the one still raised (alarms_active.json)
    uid += rng.randint(1, 9)
    t += rng.randint(600, 1800)
    events.append(alarm(uid, t, name, cid, "WARNING", "CLEAR", value, summary))
    assert t < NOW
    return events[::-1], uid


def active(latest: int, since: int) -> dict:
    name, cid, summary, value = ALARMS[1]
    key = f"{cid}.{name}"
    return {"hostname": HOST, "latest_alarm_log_unique_id": latest, "status": True, "now": NOW, "alarms": {key: {
        "id": 3016, "name": name, "chart": cid, "class": "Utilization", "component": "Disk", "type": "System",
        "active": True, "disabled": False, "silenced": False, "recipient": "sysadmin", "units": "%",
        "summary": summary, "info": "Percentage of used space of the file system", "status": "WARNING",
        "last_status_change": since, "last_updated": NOW - 4, "next_update": NOW + 56, "update_every": 60,
        "value_string": value, "value": float(value.rstrip("%"))}}}


def build() -> dict[str, object]:
    rng = random.Random(SEED)
    files: dict[str, object] = {"charts.json": charts()}
    before = NOW - 4
    files["data_system_load.json"] = series(rng, "system.load", ["load1", "load5", "load15"], before, 6, 10,
                                            [7.4, 6.9, 6.1], 0.08)
    files["data_system_cpu.json"] = series(rng, "system.cpu", ["guest_nice", "guest", "steal", "softirq", "irq",
                                                               "user", "system", "nice", "iowait"],
                                           before, 3, 10, [0, 0, 0, 0.21, 0, 23.5, 6.2, 0.4, 1.7], 0.3)
    files["data_net_eth0.json"] = series(rng, "net.eth0", ["received", "sent"], before, 6, 10, [5210.0, 830.0],
                                         0.5)
    root = space("/")
    files["data_disk_space_root.json"] = series(rng, "disk_space./", ["avail", "used", "reserved for root"],
                                                before, 1, 10, list(root.values()), 0.0)
    files["allmetrics.json"] = allmetrics(rng)
    log, latest = alarm_log(rng)
    files["alarm_log.json"] = log
    files["alarms_active.json"] = active(latest, log[0]["when"])
    # a stopped mount's answer: its rows end an hour before NOW (its own seed, so the files above stay as they were)
    files["data_disk_space_stopped.json"] = series(random.Random(SEED + 1), "disk_space./srv/archive",
                                                   ["avail", "used", "reserved for root"], STOPPED_AT - 7, 6, 10,
                                                   list(space("/srv/archive").values()), 0.0, last_entry=STOPPED_AT)
    return files


def render(doc: object) -> str:
    return json.dumps(doc, indent=1) + "\n"


def main(argv: list[str]) -> int:
    files = build()
    if "--check" in argv:
        bad = [n for n, d in files.items() if not (HERE / n).is_file() or (HERE / n).read_text() != render(d)]
        extra = sorted(p.name for p in HERE.glob("*.json") if p.name not in files)
        for n in bad + extra:
            print(f"differs or is extra: {n}", file=sys.stderr)
        return 1 if bad or extra else 0
    for p in HERE.glob("*.json"):
        if p.name not in files:
            p.unlink()
    for n, d in files.items():
        (HERE / n).write_text(render(d))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
