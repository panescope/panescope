# P26: a host without Netdata, GPU, docker, git and VS Code. The distro tmux (3.5a on
# Debian 13) is the "too old" one; run.sh mounts a tmux 3.8 build for the normal run.
FROM python:3.13-slim
RUN apt-get update && apt-get install -y --no-install-recommends tmux procps \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt
RUN useradd -m -s /bin/bash demo
USER demo
WORKDIR /home/demo
