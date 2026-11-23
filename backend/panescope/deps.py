"""Optional dependencies (P11/P24) for ``panescope doctor`` (P32): what each enables and
how to get it. The same texts as ``frontend/src/lib/deps.ts``; ``tests/test_deps_catalog.py``
keeps the two in step (keys, titles, ``enables`` and every step). Change both together.
"""
from __future__ import annotations

from typing import TypedDict


class Step(TypedDict, total=False):
    text: str
    cmd: str
    href: str


class Dep(TypedDict):
    title: str
    enables: str
    steps: list[Step]


DEPS: dict[str, Dep] = {
    "tmux": {
        "title": "tmux 3.8 or newer",
        "enables": "the Sessions view: every tmux pane live, agent status, interactive terminals",
        "steps": [
            {"text": "Distribution packages are often older than 3.8. Any of these gives a current tmux:"},
            {"text": "conda-forge (no root needed)", "cmd": "conda install -c conda-forge tmux"},
            {"text": "Homebrew / Linuxbrew", "cmd": "brew install tmux"},
            {"text": "or build a release from source", "href": "https://github.com/tmux/tmux/releases"},
            {"text": "Point the panel at it in panescope.toml, then restart the service:",
             "cmd": '[tmux]\nbin = "/path/to/tmux"'},
        ],
    },
    "netdata": {
        "title": "Netdata",
        "enables": "System charts (CPU, memory, disks, network, GPUs), alarms and disk sparklines",
        "steps": [
            {"text": "Install the Netdata agent (it listens on 127.0.0.1:19999 by default):",
             "cmd": "wget -O /tmp/netdata-kickstart.sh https://get.netdata.cloud/kickstart.sh && "
                    "sh /tmp/netdata-kickstart.sh --stable-channel --disable-telemetry"},
            {"text": "Another address? Set it in panescope.toml:", "cmd": '[netdata]\nurl = "http://127.0.0.1:19999"'},
            {"text": "Netdata documentation", "href": "https://learn.netdata.cloud/docs/netdata-agent/installation"},
        ],
    },
    "gpu": {
        "title": "NVIDIA GPU (NVML)",
        "enables": "GPU memory per process and pane, and the GPU charts",
        "steps": [
            {"text": "Needs an NVIDIA GPU with its driver loaded; check with", "cmd": "nvidia-smi"},
            {"text": "Driver installation", "href": "https://docs.nvidia.com/datacenter/tesla/driver-installation-guide/"},
        ],
    },
    "docker": {
        "title": "Docker",
        "enables": "containers per project (compose labels) and docker disk usage in Storage",
        "steps": [
            {"text": "Install Docker Engine", "href": "https://docs.docker.com/engine/install/"},
            {"text": "The panel's user must be able to talk to the daemon (log in again afterwards):",
             "cmd": "sudo usermod -aG docker $USER"},
        ],
    },
    "vscode": {
        "title": "VS Code in the browser",
        "enables": "“Open in VS Code” for every project",
        "steps": [
            {"text": "Turn it on in panescope.toml:", "cmd": "[vscode]\nenabled = true"},
            {"text": "No installer ships with Panescope yet. Put Microsoft's VS Code CLI (code-<commit>) in "
                     "[vscode] install_dir and link it as current:",
             "cmd": "ln -sfn code-<commit> ~/.local/opt/panescope-code/current"},
            {"text": "Then add a user systemd unit panescope-code.service that runs `code serve-web` on the "
                     "[vscode] socket; Panescope starts and stops it on demand."},
        ],
    },
    "git": {
        "title": "git",
        "enables": "branch, dirty state and recent commits of each project",
        "steps": [{"text": "Install git with your package manager, e.g.", "cmd": "sudo apt install git"}],
    },
    "bwrap": {
        "title": "bubblewrap (bwrap)",
        "enables": "the sandbox every file converter runs in (PDFs, old Word and Excel files in the file viewer)",
        "steps": [
            {"text": "Install bubblewrap with your package manager, e.g.", "cmd": "sudo apt install bubblewrap"},
            {"text": "It must be allowed to make user namespaces; this should print ok:",
             "cmd": "bwrap --ro-bind / / --unshare-all --dev /dev echo ok"},
            {"text": "Converters never run without it."},
        ],
    },
    "libreoffice": {
        "title": "LibreOffice",
        "enables": "old Word (.doc) and Excel (.xls) files in the file viewer, converted in the sandbox",
        "steps": [
            {"text": "Install its Writer (for .doc) and Calc (for .xls), e.g.",
             "cmd": "sudo apt install libreoffice-writer libreoffice-calc"},
            {"text": "It runs headless, in the sandbox, with no network; no desktop is needed."},
        ],
    },
    "poppler": {
        "title": "Poppler (pdftoppm, pdfinfo)",
        "enables": "PDFs in the file viewer, drawn page by page on the server in the sandbox",
        "steps": [
            {"text": "Install the poppler tools with your package manager, e.g.", "cmd": "sudo apt install poppler-utils"},
            {"text": "They are looked for in /usr/local/bin, /usr/bin and /bin, and run only in the sandbox."},
        ],
    },
    "ffmpeg": {
        "title": "FFmpeg (ffmpeg, ffprobe)",
        "enables": "videos the browser cannot play (.mkv, .avi, other codecs) in the file viewer, converted as they play in the sandbox",
        "steps": [
            {"text": "Install FFmpeg with your package manager, e.g.", "cmd": "sudo apt install ffmpeg"},
            {"text": "It needs the libx264 and aac encoders (most builds have them). It is looked for in "
                     "/usr/local/bin, /usr/bin and /bin, runs only in the sandbox, and only on the CPU."},
        ],
    },
}
