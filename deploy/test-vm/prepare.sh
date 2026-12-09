#!/usr/bin/env bash
# The test VM's base disk, prepared once into ~/.cache/panescope-test-vm (README.md):
#   the pinned Debian 13 cloud image (downloaded once, SHA-512 verified before use), copied and
#   grown to 8 GB, booted once with a cloud-init seed: python3, pipx, curl, dbus-user-session,
#   nfs-kernel-server (disabled at boot: only the hung-drive case starts it, nfs_guest.sh);
#   a login user `demo` with linger (no sudo, like the container); the cloud user `debian` (sudo)
#   for the harness; a throwaway ssh key and host key made here; cloud-init then disabled and the
#   guest powered off. base.qcow2 is read-only afterwards; every run starts on an overlay of it.
#   deploy/test-vm/prepare.sh [--force]   rebuild even when base.qcow2 matches this script
# With --stock it prepares base-stock.qcow2 instead, for `run.sh clean`: the same image and size, but
# cloud-init sets only the users (the cloud user `debian`, with sudo) and the ssh keys, then disables
# itself: no package added, no linger, no `demo`.
# It holds the cache's prep.lock while it checks or rebuilds; a second prepare.sh (or a run, which
# calls it) waits for it. Runs already booted keep their open base; the new one replaces it atomically.
set -uo pipefail
. "$(dirname "$0")/lib.sh"
need_kvm "$0" "$@"
force="" stock=""
for a in "$@"; do
  case $a in --force) force=1 ;; --stock) stock=1 ;; *) die "usage: $0 [--force] [--stock]" ;; esac
done
base=$BASE stampf="$CACHE/base.stamp"
[ -n "$stock" ] && base=$STOCK_BASE stampf="$CACHE/base-stock.stamp"
stop_traps; prep_lock
stamp="$IMG_SHA512 $(sha256sum "$here/prepare.sh" | cut -d' ' -f1)"
if [ -z "$force" ] && [ -s "$base" ] && [ "$(cat "$stampf" 2>/dev/null)" = "$stamp" ]; then
  echo "test-vm: $(basename "$base") is current"; exit 0
fi

img="$CACHE/$IMG_NAME"
if [ ! -s "$img" ]; then
  echo "test-vm: downloading $IMG_URL"
  curl -fL --retry 3 -o "$img.part" "$IMG_URL" || die "download failed"
  mv "$img.part" "$img"
fi
echo "$IMG_SHA512  $img" | sha512sum -c --quiet - || die "checksum mismatch for $img (delete it to download again)"
echo "test-vm: $IMG_NAME verified (SHA-512)"

for k in id_ed25519 host_ed25519; do
  [ -s "$CACHE/$k" ] || ssh-keygen -q -t ed25519 -N '' -C "panescope-test-vm-$k" -f "$CACHE/$k"
done

prep="$CACHE/prep"; rm -rf "$prep"; mkdir -p "$prep/seed"
key=$(cat "$CACHE/id_ed25519.pub")
cat > "$prep/seed/meta-data" <<EOF
instance-id: panescope-test-vm-base
local-hostname: test-vm
EOF
{
  cat <<EOF
#cloud-config
hostname: test-vm
users:
  - default
EOF
  [ -n "$stock" ] || cat <<EOF
  - name: demo
    shell: /bin/bash
    lock_passwd: true
    ssh_authorized_keys: ["$key"]
EOF
  cat <<EOF
ssh_authorized_keys: ["$key"]
ssh_pwauth: false
ssh_deletekeys: true
ssh_keys:
  ed25519_private: |
EOF
  sed 's/^/    /' "$CACHE/host_ed25519"
  cat <<EOF
  ed25519_public: $(cat "$CACHE/host_ed25519.pub")
EOF
  if [ -n "$stock" ]; then cat <<EOF
runcmd:
  - [touch, /etc/cloud/cloud-init.disabled]
  - [sh, -c, 'test ! -e /var/lib/systemd/linger/debian && ! command -v pipx && echo PANESCOPE-TEST-VM-PREPARED > /dev/ttyS0']
EOF
  else cat <<EOF
package_update: true
packages: [python3, pipx, curl, dbus-user-session, nfs-kernel-server]
runcmd:
  - [loginctl, enable-linger, demo]
  - [systemctl, disable, --now, nfs-server.service]
  - [touch, /etc/cloud/cloud-init.disabled]
  - [apt-get, clean]
  - [sh, -c, 'test "\$(loginctl show-user demo -p Linger --value)" = yes && command -v pipx && command -v exportfs && echo PANESCOPE-TEST-VM-PREPARED > /dev/ttyS0']
EOF
  fi
  cat <<EOF
power_state:
  mode: poweroff
  timeout: 60
EOF
} > "$prep/seed/user-data"
chmod 600 "$prep/seed/user-data"
xorriso -as mkisofs -quiet -o "$prep/seed.iso" -V cidata -J -r "$prep/seed" 2>/dev/null || die "xorriso failed"

need_libvirtd_kvm
tmp="$base.tmp"; rm -f "$tmp"
qemu-img convert -O qcow2 "$img" "$tmp" && qemu-img resize -q "$tmp" 8G || die "qemu-img failed"
name=$PREP_DOM; dom_destroy "$name"   # a leftover of this cache's preparation (we hold prep.lock)
# Interrupted or failed: destroy our prep guest and drop the half-made disk; no signal cuts it short.
trap 'rc=$?; hold_signals; [ $rc = 0 ] || { dom_destroy "$name"; rm -f "$tmp"; }' EXIT
domain_xml "$name" "$tmp" "$prep/serial.log" "$prep/seed.iso" > "$prep/domain.xml"
virsh create "$prep/domain.xml" >/dev/null || die "virsh create failed"
echo "test-vm: preparing $(basename "$base") (cloud-init in the guest; a few minutes; serial log $prep/serial.log)"
for _ in $(seq 1 900); do dom_running "$name" || break; sleep 1; done
if dom_running "$name"; then dom_destroy "$name"; rm -f "$tmp"; die "the guest did not power off within 15 min (see $prep/serial.log)"; fi
grep -aq PANESCOPE-TEST-VM-PREPARED "$prep/serial.log" || { rm -f "$tmp"; die "cloud-init did not finish (see $prep/serial.log)"; }
chmod 444 "$tmp"; mv -f "$tmp" "$base"   # rename: never a moment without a base
echo "$stamp" > "$stampf"
rm -f "$prep/seed/user-data" "$prep/seed.iso"   # the host key's copy; the key stays in the cache
echo "test-vm: base ready: $(du -h "$base" | cut -f1) $base"
