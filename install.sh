#!/usr/bin/env bash
#set -euo pipefail

if [[ $# -ge 1 ]]; then
  NAME="$1"
elif [[ -n "${NEURAVPS_SERVER_NAME:-}" ]]; then
  NAME="$NEURAVPS_SERVER_NAME"
else
  echo "Usage: $0 <server-name>" >&2
  echo "Example:  $0 0000002-AX162-R" >&2
  echo "Or:       NEURAVPS_SERVER_NAME=0000002-AX162-R $0   (used by SSH jump / automation)" >&2
  echo "" >&2
  echo "From URL (pass hostname or curl error 23 when piping):" >&2
  echo "  curl -fsSL https://raw.githubusercontent.com/NeuraVPS/hetzner-proxmox-provisioning/refs/heads/master/install.sh -o /tmp/install.sh \\" >&2
  echo "    && bash /tmp/install.sh 0000002-AX162-R" >&2
  echo "" >&2
  echo "This will generate:" >&2
  echo "  - Hostname: <server-name>" >&2
  exit 1
fi

echo "Hostname: $NAME"

### --- CONFIG -------------------------------------------------------

PVE_VERSION="9.2-1"
PVE_ISO_URL="https://enterprise.proxmox.com/iso/proxmox-ve_${PVE_VERSION}.iso"
ISO_PATH="/root/proxmox-ve_${PVE_VERSION}.iso"
AUTO_ISO_PATH="/root/proxmox-ve_${PVE_VERSION}-auto-from-iso.iso"
ANSWER_FILE="/root/answer.toml"
FIRST_BOOT_SCRIPT_PATH="/root/neuravps-first-boot.sh"

# Must be set before running, or edit here:
: "${PVE_FQDN:=$NAME.neuravps.com}"
: "${PVE_EMAIL:=soporte@neuravps.com}"
: "${PVE_TIMEZONE:=Europe/Madrid}"

# Per-disk raw swap reserved OUTSIDE the ZFS pool (GB). install reserves this much
# free space per ZFS disk via zfs.hdsize; first_boot.sh turns it into a swap
# partition (one per pool disk, swapon'd at equal priority = striped).
# AUTO-DETECTED from the hardware below (after the log helpers) when not passed
# explicitly — an explicit SWAP_GB_PER_DISK env always wins.

NETWORK_FUNCS="/root/.oldroot/nfs/install/network_config.functions.sh"

### --- UTILS --------------------------------------------------------

log() { echo "[$(date +'%F %T')] $*"; }
# die() must actually ABORT. It was a print-and-continue no-op until
# 2026-07-07, when 0000148 sailed past "Auto ISO not created" into the
# QEMU/zpool/network steps over already-wiped disks. Every call site is a
# cannot-proceed condition; log any FIX hint BEFORE calling die.
die() { echo "ERROR: $*" >&2; exit 1; }

# ---- SWAP_GB_PER_DISK auto-detection (fleet standard 2026-07-02) --------------
# The fleet converges on exactly four hardware configs; swap sizing follows the
# class's RAM-overcommit vs disk-thin-provisioning balance (measured fleet data):
#   EPYC 9454(P) + >=320 GB RAM (AX162/384, SQX <=135t) -> 75   150 GB swap; DISK is the scarce
#                                                              resource (~3.8 TB thin-sold on a 1.7 TB pool)
#   EPYC 9454(P) + <320 GB RAM  (AX162/256, SQX <=110t) -> 100  200 GB swap; most RAM-overcommitted SQX tier (~1.6x)
#   Ryzen 9 7950X3D            (AX102/128, MT 48 VMs)  -> 100  200 GB swap; 1.5x chronic RAM overcommit
#                                                              + reboot storms while KSM re-warms
#   i5-13500                   (EX44/64, legacy VPS E) -> 23   46 GB; the pool is the tightest (512 GB sold
#                                                              on ~450 GB usable); no new signups on this class
#   Ryzen 7 PRO 8700GE         (AX42/64, 2x512 GB)     -> 23   46 GB; same shape as the EX44 above (64 GB RAM,
#                                                              ~448 GB usable pool) -> same reserve
#   Xeon 6787P                 (R470 — being retired)  -> 256  unchanged until the class is gone
# Detection keys on SILICON + RAM, never the hostname — hostnames have lied
# before (0000186/192/193 "AX162-R" are Naples/48-thread boxes). Unknown
# hardware falls back to a conservative 23 with a loud warning: pass
# SWAP_GB_PER_DISK explicitly when installing a brand-new hardware class.
if [ -z "${SWAP_GB_PER_DISK:-}" ]; then
  _SWAP_CPU_MODEL="$(awk -F': ' '/^model name/{print $2; exit}' /proc/cpuinfo 2>/dev/null)"
  _SWAP_RAM_GB="$(awk '/^MemTotal/{print int($2/1024/1024)}' /proc/meminfo 2>/dev/null)"
  case "$_SWAP_CPU_MODEL" in
    # Match WITHOUT the P suffix: the AX162-2-LTD line ships the non-P
    # "AMD EPYC 9454" (same Genoa 25/17 silicon) — the literal "9454P" match
    # sent 0000203/204/205 to the unknown-hardware 23 GB fallback (2026-07-02).
    *"EPYC 9454"*)
      if [ "${_SWAP_RAM_GB:-0}" -ge 320 ]; then SWAP_GB_PER_DISK=75; else SWAP_GB_PER_DISK=100; fi ;;
    *"Ryzen 9 7950X3D"*) SWAP_GB_PER_DISK=100 ;;
    *"i5-13500"*)        SWAP_GB_PER_DISK=23 ;;
    # AX42-1: 64 GB RAM on a ~448 GB pool — the EX44's profile, so the EX44's
    # reserve. Measured 2026-07-27 on 0000184 (the evaluation box).
    *"Ryzen 7 PRO 8700GE"*) SWAP_GB_PER_DISK=23 ;;
    *"Xeon"*"6787P"*)    SWAP_GB_PER_DISK=256 ;;
    *)
      SWAP_GB_PER_DISK=23
      log "WARNING: unknown hardware class for swap sizing (cpu='${_SWAP_CPU_MODEL:-?}', ram=${_SWAP_RAM_GB:-?}GB) — using conservative ${SWAP_GB_PER_DISK} GB/disk. Pass SWAP_GB_PER_DISK explicitly for new hardware classes." ;;
  esac
  log "SWAP_GB_PER_DISK auto-detected: ${SWAP_GB_PER_DISK} GB/disk (cpu='${_SWAP_CPU_MODEL:-?}', ram=${_SWAP_RAM_GB:-?}GB)"
else
  log "SWAP_GB_PER_DISK explicitly set: ${SWAP_GB_PER_DISK} GB/disk (auto-detection skipped)"
fi

require_cmd() {
  for c in "$@"; do
    command -v "$c" >/dev/null 2>&1 || die "Missing command: $c"
  done
}

detect_disks() {
  # All non-USB disks; adjust if you want something stricter
  lsblk -dpno NAME,TYPE,TRAN | awk '$2=="disk" && $3!="usb"{print $1}'
}

disk_size_bytes() {
  local d="$1"
  blockdev --getsize64 "$d" 2>/dev/null || echo ""
}

select_zfs_mirror_disks() {
  local -a candidates=("$@")
  local -a sized=()
  local d bytes

  [ "${#candidates[@]}" -ge 2 ] || return 1

  for d in "${candidates[@]}"; do
    bytes="$(disk_size_bytes "$d")"
    [ -n "$bytes" ] || continue
    sized+=("${bytes}:${d}")
  done

  [ "${#sized[@]}" -ge 2 ] || return 1

  # Choose the largest size bucket that has at least 2 disks.
  local -A size_count=()
  local entry size
  for entry in "${sized[@]}"; do
    size="${entry%%:*}"
    size_count["$size"]=$(( ${size_count["$size"]:-0} + 1 ))
  done

  local best_size=""
  local count
  for size in "${!size_count[@]}"; do
    count="${size_count[$size]}"
    if [ "$count" -ge 2 ] && { [ -z "$best_size" ] || [ "$size" -gt "$best_size" ]; }; then
      best_size="$size"
    fi
  done

  [ -n "$best_size" ] || return 1

  # Use 4 same-size disks when available (ZFS raid10), otherwise 2 (raid1). A
  # 3-disk node still resolves to 2 here; its 3rd disk becomes a dedicated swap
  # disk in first_boot.
  local want=2
  [ "${size_count[$best_size]}" -ge 4 ] && want=4

  local picked=0
  for d in "${candidates[@]}"; do
    bytes="$(disk_size_bytes "$d")"
    if [ "$bytes" = "$best_size" ]; then
      echo "$d"
      picked=$((picked + 1))
      [ "$picked" -eq "$want" ] && break
    fi
  done

  [ "$picked" -eq "$want" ] || return 1
}

detect_firmware() {
  if [ -d /sys/firmware/efi ]; then
    echo "UEFI"
  else
    echo "BIOS"
  fi
}

### --- STEP 1: prepare environment ----------------------------------

# admin/nodos knows the provider location. Prefer its explicit region over a
# boot-time RTT probe that can race BASE tunnel provisioning.
INSTALL_HOME_REGION="${NEURAVPS_HOME_REGION:-auto}"
case "$INSTALL_HOME_REGION" in fsn|hel|auto) ;; *) die "Invalid NEURAVPS_HOME_REGION" ;; esac

log "Checking required tools"
require_cmd wget curl lsblk awk ip dmidecode udevadm

# --- DEFAULT_V4_VIA_TUNNEL auto-detection ---------------------------
# NAMING TRAP, read before touching this: DEFAULT_V4_VIA_TUNNEL=0 means the
# node HAS its own public IPv4 and keeps a normal default route. =1 means it
# does NOT, and its own (host, not guest) v4 egress must go via the tunnel
# with an explicit `src` — see neuravps-tunnel-select.sh below, which is the
# code this constant actually drives. Anyone reading just the name guesses
# the opposite of what it does.
#
# Until 2026-09-14 this was hardcoded to 0, i.e. "every node has its own
# IPv4". That stopped being true a while ago: the fleet buys nodes WITHOUT a
# public IPv4 now (~212/215 today), so every fresh install silently shipped
# with no v4 egress at all — neither the node nor its guests — until someone
# noticed and hand-fixed /etc/default/neuravps-tunnels. Caught installing
# 0000019-AX102-3 today; confirmed against a healthy production AX102
# (0000006-AX102, which runs with =1) that the fleet's real value is the
# opposite of the constant this script wrote.
#
# Detection: does the rescue's own uplink carry a real (scope global) IPv4
# address? Hetzner boots the rescue system with the server's actual purchased
# addressing — a node bought without IPv4 boots an IPv6-only rescue (the
# reason install.sh already special-cases IPv6-only rescues elsewhere, for
# fetching over curl and for ZFS prep) — so "does rescue have a global IPv4"
# is the same signal, just read earlier and used for a different config.
#
# An explicit DEFAULT_V4_VIA_TUNNEL in the environment always wins, for the
# rare exception (e.g. reinstalling a node whose IPv4 order hasn't landed
# yet, or the inverse).
is_private_ipv4() {
  case "$1" in
    10.*|192.168.*|169.254.*) return 0 ;;
    172.1[6-9].*|172.2[0-9].*|172.3[01].*) return 0 ;;
    *) return 1 ;;
  esac
}
detect_public_ipv4() {
  local ifc addr addr_only
  while read -r ifc addr; do
    case "$ifc" in
      lo|docker*|veth*|virbr*|tap*|br-*|tun*|fwbr*|fwln*|fwpr*) continue ;;
    esac
    addr_only="${addr%%/*}"
    is_private_ipv4 "$addr_only" && continue
    echo "$ifc $addr"
    return 0
  done < <(ip -4 -o addr show scope global up 2>/dev/null | awk '{print $2, $4}')
  return 1
}
if [ -z "${DEFAULT_V4_VIA_TUNNEL:-}" ]; then
  if PUBLIC_V4_FOUND="$(detect_public_ipv4)"; then
    DEFAULT_V4_VIA_TUNNEL=0
    log "Public IPv4 detected on rescue (${PUBLIC_V4_FOUND}) -> DEFAULT_V4_VIA_TUNNEL=0 (node keeps its own v4 egress)"
  else
    # Inconclusive is treated the same as "confirmed no IPv4": that's the safe
    # default today (fleet buys nodes without one). A node that gets the
    # tunnel route it didn't need is harmless; one that silently doesn't get a
    # route it needed loses ALL v4 egress, host and guests, until someone
    # notices — that's the failure this fix exists to stop. So: fail safe, but
    # LOUDLY, so a wrong guess here doesn't cost another half hour to find.
    DEFAULT_V4_VIA_TUNNEL=1
    log "=============================================================================="
    log "WARNING: no public IPv4 detected on the rescue system's uplink."
    log "Defaulting DEFAULT_V4_VIA_TUNNEL=1 (this node's own v4 egress will go via the tunnel to the base, like the rest of the fleet)."
    log "If this node DOES have its own public IPv4 and this guess is wrong, re-run with DEFAULT_V4_VIA_TUNNEL=0 in the environment, or fix /etc/default/neuravps-tunnels by hand after install and re-run neuravps-tunnel-select.sh."
    log "=============================================================================="
  fi
else
  case "$DEFAULT_V4_VIA_TUNNEL" in
    0|1) log "DEFAULT_V4_VIA_TUNNEL explicitly set via environment: ${DEFAULT_V4_VIA_TUNNEL} (auto-detection skipped)" ;;
    *) die "Invalid DEFAULT_V4_VIA_TUNNEL '$DEFAULT_V4_VIA_TUNNEL' (expected 0 or 1)" ;;
  esac
fi

# --- Require UEFI boot (NeuraVPS fleet standard) -------------------
# The whole fleet boots UEFI. The QEMU/SeaBIOS (Legacy BIOS) path leaves
# the node with an empty/non-functional bootloader (empty ESPs, no
# zfs.mod): it installs fine but never boots and stays unreachable. Abort
# before touching any disk instead of silently shipping a dead node
# (root cause of 0000192, 2026-06-23).
FIRMWARE="$(detect_firmware)"
log "Detected firmware (rescue): $FIRMWARE"
if [ "$FIRMWARE" != "UEFI" ]; then
  log "FIX: Hetzner KVM/LARA console -> BIOS setup -> enable UEFI, disable CSM/Legacy boot; re-activate the rescue (must boot UEFI: '[ -d /sys/firmware/efi ]'), then retry."
  die "Rescue booted in Legacy BIOS, but NeuraVPS installs in UEFI only — installing now would produce a node that never boots."
fi

# --- Require the fleet SSH key in rescue ---------------------------
# install.sh copies /root/.ssh/neuravps_id into the new system and
# first_boot.sh needs it to pull firebase-credentials.json + cluster.fw
# from the Storage Box. Without it the node comes up half-configured (no
# Firestore creds for sync-dnat.py, no smartd wear filter, ESP-first
# BootOrder) — root cause of the 14 half-configured nodes on 2026-07-04.
# The admin "Instalar Proxmox" flow seeds it automatically; manual rescue
# runs must scp it in first.
if [ ! -s /root/.ssh/neuravps_id ]; then
  log "FIX: seed it from a BASE first: scp /root/.ssh/neuravps_id root@<rescue-ip>:/root/.ssh/ — then retry."
  die "Missing /root/.ssh/neuravps_id in rescue — the installed node could not pull its credentials/firewall from the Storage Box."
fi

# Fetch with the rescue host's native networking, before wiping disks. The
# installer runs behind QEMU user networking, whose IPv4 NAT cannot reach the
# Internet on IPv6-only servers. Embedding the hook keeps installation offline.
log "Fetching and validating the first-boot script for inclusion in the ISO"
curl -fsSL --retry 3 \
  https://raw.githubusercontent.com/NeuraVPS/hetzner-proxmox-provisioning/refs/heads/master/first_boot.sh \
  -o "$FIRST_BOOT_SCRIPT_PATH" \
  || die "Cannot fetch first-boot script — refusing to wipe disks"
bash -n "$FIRST_BOOT_SCRIPT_PATH" \
  || die "Invalid first-boot script — refusing to wipe disks"
chmod 755 "$FIRST_BOOT_SCRIPT_PATH"

log "Preparing ZFS support in rescue before touching disks"
curl -fsSL --retry 3 \
  https://raw.githubusercontent.com/NeuraVPS/hetzner-proxmox-provisioning/refs/heads/master/run_remotes/prepare-rescue-zfs.sh \
  -o /root/neuravps-prepare-rescue-zfs.sh \
  || die "Cannot fetch rescue ZFS preparation helper"
bash /root/neuravps-prepare-rescue-zfs.sh \
  || die "Rescue ZFS preparation failed — refusing to wipe disks"
require_cmd zpool zfs

log "Installing qemu, OVMF, and proxmox-auto-install-assistant (this may take a bit)..."

# Add Proxmox repositories and keys
echo "deb [arch=amd64] http://download.proxmox.com/debian/pve bookworm pve-no-subscription" > /etc/apt/sources.list.d/pve-install-repo.list
wget https://enterprise.proxmox.com/debian/proxmox-release-bookworm.gpg -O /etc/apt/trusted.gpg.d/proxmox-release-bookworm.gpg 

apt-get update -y
# mdadm: to tear down Hetzner's default MD RAID before wiping (see STEP 2).
# gdisk: sgdisk --zap-all to clear residual GPT. Both are usually present in
# the Hetzner rescue, but install explicitly so the disk-prep never no-ops.
apt-get install -y qemu-system-x86 ovmf proxmox-auto-install-assistant mdadm gdisk \
  || die "apt-get install failed (qemu/OVMF/proxmox-auto-install-assistant/mdadm/gdisk) — cannot build or run the auto-installer. Check rescue apt sources/network and retry."

[ -f "$NETWORK_FUNCS" ] || die "network_config.functions.sh not found at $NETWORK_FUNCS"

### --- STEP 2: select disks & wipe signatures -----------------------

log "Detecting candidate disks"
mapfile -t DISKS < <(detect_disks)
[ "${#DISKS[@]}" -gt 0 ] || die "No disks detected"

log "Using disks: ${DISKS[*]}"

# Tear down any pre-existing Linux MD RAID before wiping. Hetzner's default
# installimage ships mdadm RAID1 across the disks (md0=ESP, md1=swap,
# md2=/boot, md3=root). Those arrays auto-assemble in the rescue and HOLD the
# member disks, so wipefs/sgdisk and the Proxmox auto-installer cannot
# repartition them — the ZFS rpool is never created and the install fails
# later with "no pools available to import" / empty root dataset (root cause of
# the 0000148-EX44 reinstall failure, 2026-07-05). Stop every array and zero
# the member superblocks so they cannot re-assemble mid-install.
if command -v mdadm >/dev/null 2>&1; then
  for md in /dev/md?*; do
    [ -b "$md" ] || continue
    log "  mdadm --stop $md"
    mdadm --stop "$md" 2>/dev/null || true
  done
  for d in "${DISKS[@]}"; do
    for part in "$d"p[0-9]* "$d"[0-9]*; do
      [ -b "$part" ] || continue
      mdadm --zero-superblock "$part" 2>/dev/null || true
    done
  done
fi

log "Wiping old partition signatures to avoid confusion"
for d in "${DISKS[@]}"; do
  log "  wipefs -a $d"
  wipefs -a "$d" || true
  # Clear residual GPT/MBR so the auto-installer starts from a clean table.
  if command -v sgdisk >/dev/null 2>&1; then sgdisk --zap-all "$d" 2>/dev/null || true; fi
done

[ "${#DISKS[@]}" -ge 2 ] || die "At least 2 disks required for ZFS mirror"

# Disks used for ZFS mirror: pick a same-size pair (required by installer).
mapfile -t ZFS_DISKS < <(select_zfs_mirror_disks "${DISKS[@]}" || true)
if [ "${#ZFS_DISKS[@]}" != 2 ] && [ "${#ZFS_DISKS[@]}" != 4 ]; then
  log "Detected disk sizes:"
  for d in "${DISKS[@]}"; do
    bytes="$(disk_size_bytes "$d")"
    if [ -n "$bytes" ]; then
      gib=$((bytes / 1024 / 1024 / 1024))
      log "  $d -> ${gib} GiB (${bytes} bytes)"
    else
      log "  $d -> unknown size"
    fi
  done
  die "Could not find 2 or 4 equal-sized disks for the ZFS pool (raid1 needs 2, raid10 needs 4)"
  exit 1
fi
log "Selected ZFS disks: ${ZFS_DISKS[*]}"

# RAID level + answer.toml disk-list derive from the ZFS disk count: 2 -> raid1
# (2-way mirror), 4 -> raid10 (stripe of two mirrors: ~half the raw capacity,
# still mirror-redundant). Override with ZFS_RAID=... only if you need otherwise.
NUM_ZFS_DISKS="${#ZFS_DISKS[@]}"
if [ "$NUM_ZFS_DISKS" -eq 4 ]; then
  : "${ZFS_RAID:=raid10}"
  DISK_LIST='["vda", "vdb", "vdc", "vdd"]'
else
  : "${ZFS_RAID:=raid1}"
  DISK_LIST='["vda", "vdb"]'
fi
log "ZFS layout: ${NUM_ZFS_DISKS} disk(s) -> ${ZFS_RAID}; disk-list=${DISK_LIST}; swap reserve=${SWAP_GB_PER_DISK} GB/disk"

# Ensure the selected ZFS disks are first in QEMU, so they map to vda/vdb (disk-list in answer.toml).
REMAINING_DISKS=()
for d in "${DISKS[@]}"; do
  skip=0
  for zd in "${ZFS_DISKS[@]}"; do
    if [ "$d" = "$zd" ]; then
      skip=1
      break
    fi
  done
  [ "$skip" -eq 1 ] || REMAINING_DISKS+=("$d")
done
QEMU_DISKS=( "${ZFS_DISKS[@]}" "${REMAINING_DISKS[@]}" )
log "QEMU disk order (vda,vdb first): ${QEMU_DISKS[*]}"

# Reserve SWAP_GB_PER_DISK per disk for raw swap on ZFS disks (carved from free space by zfs.hdsize; with 3 disks we use the first two fully and the 3rd as a swap disk)
log "Computing ZFS hdsize for disks: ${ZFS_DISKS[*]}"
MIN_GB=""
for d in "${ZFS_DISKS[@]}"; do
  bytes=$(blockdev --getsize64 "$d" 2>/dev/null || true)
  [ -n "$bytes" ] || continue
  gb=$((bytes / 1024 / 1024 / 1024))
  if [ -z "$MIN_GB" ] || [ "$gb" -lt "$MIN_GB" ]; then
    MIN_GB=$gb
  fi
done
if [ "${#DISKS[@]}" -eq 3 ]; then
  log "Three disks: no swap reserve on main disks (third disk will be used for swap in first_boot)"
  ZFS_HDSIZE_LINE=""
elif [ -z "$MIN_GB" ] || [ "$MIN_GB" -lt 1 ]; then
  log "WARNING: Could not get disk sizes, not setting zfs.hdsize (installer will use full disks)"
  ZFS_HDSIZE_LINE=""
else
  ZFS_HDSIZE=$((MIN_GB - SWAP_GB_PER_DISK))
  if [ "$ZFS_HDSIZE" -lt 32 ]; then
    log "WARNING: Disks too small (min ${MIN_GB} GB); not setting zfs.hdsize (no swap reservation)"
    ZFS_HDSIZE_LINE=""
  else
    log "Using zfs.hdsize = ${ZFS_HDSIZE} GB (${SWAP_GB_PER_DISK} GB free per disk for raw swap)"
    ZFS_HDSIZE_LINE="zfs.hdsize = ${ZFS_HDSIZE}"
  fi
fi

# disk-list (DISK_LIST) was set above from the ZFS disk count. The installer runs
# inside QEMU (Step 5) where the -drive arguments appear as /dev/vda, vdb, vdc,
# vdd in the guest, in QEMU_DISKS order (ZFS disks first).

### --- STEP 3: download Proxmox ISO --------------------------------

if [ ! -f "$ISO_PATH" ]; then
  log "Downloading Proxmox VE ${PVE_VERSION} ISO from $PVE_ISO_URL"
  wget -O "$ISO_PATH" "$PVE_ISO_URL"
else
  log "ISO already present at $ISO_PATH, skipping download"
fi

### --- STEP 4: build answer.toml for automated install --------------

log "Building Proxmox automated installation answer file at $ANSWER_FILE"

# We let the installer use DHCP inside QEMU user-mode networking.
# Final host networking will be overwritten via network_config.functions.sh.
cat >"$ANSWER_FILE" <<EOF
[global]
keyboard = "en-us"
country = "es"
fqdn = "${PVE_FQDN}"
mailto = "${PVE_EMAIL}"
timezone = "${PVE_TIMEZONE}"
root-password-hashed = "\$6\$snErXYs0ZtgB1odl\$1SfK3X4p59VX9wQ1S8xi.nt1qfjzrdRtfG0nk/trcz1gV.vAqvvfgT6l1U4VbvTKQWOpBBunF3OFfMuP.ulfd1"
root-ssh-keys = [
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOOE6gYT2jDMJhKgQ7O1A8lsrLz5apOMlNDK2iSIMVpI"
]
reboot-mode = "power-off"

[network]
source = "from-dhcp"

[disk-setup]
filesystem = "zfs"
zfs.raid = "${ZFS_RAID}"
${ZFS_HDSIZE_LINE}
disk-list = ${DISK_LIST}

[first-boot]
source = "from-iso"
ordering = "fully-up"
EOF

log "Validating answer file"
proxmox-auto-install-assistant validate-answer "$ANSWER_FILE"

log "Preparing auto-install ISO"
# The assistant will output something like proxmox-ve_9.0-1-auto-from-iso.iso
proxmox-auto-install-assistant prepare-iso \
  --fetch-from iso \
  --answer-file "$ANSWER_FILE" \
  --on-first-boot "$FIRST_BOOT_SCRIPT_PATH" \
  --output "$AUTO_ISO_PATH" \
  "$ISO_PATH"

[ -f "$AUTO_ISO_PATH" ] || die "Auto ISO not created at $AUTO_ISO_PATH"

### --- STEP 5: run Proxmox installer inside QEMU --------------------

FIRMWARE=$(detect_firmware)
log "Detected firmware: $FIRMWARE"

BIOS_ARGS=()
if [ "$FIRMWARE" = "UEFI" ]; then
  # Debian 12 rescue: /usr/share/OVMF/OVMF_CODE.fd. The Debian 13 rescue (seen
  # 2026-11-23) only ships the 4M split images there, which -bios cannot boot;
  # its unified /usr/share/ovmf/OVMF.fd (CODE+VARS) can.
  OVMF_BIOS=""
  for f in /usr/share/OVMF/OVMF_CODE.fd /usr/share/ovmf/OVMF.fd /usr/share/qemu/OVMF.fd; do
    [ -f "$f" ] && { OVMF_BIOS="$f"; break; }
  done
  if [ -z "$OVMF_BIOS" ]; then
    log "ERROR: no OVMF image usable with -bios found — cannot run the UEFI installer"
    exit 1
  fi
  log "OVMF firmware: $OVMF_BIOS"
  BIOS_ARGS+=(-bios "$OVMF_BIOS")
fi

DRIVE_ARGS=()
for d in "${QEMU_DISKS[@]}"; do
  DRIVE_ARGS+=(-drive "file=${d},format=raw,if=virtio")
done

log "Starting QEMU installer; this will run unattended and exit when done"
qemu-system-x86_64 \
  -enable-kvm \
  -cpu host \
  -m 16384 \
  -boot d \
  -cdrom "$AUTO_ISO_PATH" \
  "${DRIVE_ARGS[@]}" \
  "${BIOS_ARGS[@]}" \
  -vnc 127.0.0.1:0 \
  -no-reboot
QEMU_RC=$?
# die() does not exit (see top of file): a QEMU that never started must not be
# taken for a finished install.
if [ "$QEMU_RC" -ne 0 ]; then
  log "ERROR: QEMU exited with code $QEMU_RC — the Proxmox installer did not run"
  exit 1
fi

log "QEMU exited; assuming installation finished"

### --- STEP 6: mount ZFS root and generate Hetzner-style networking -

log "Importing ZFS pool"
echo y | zpool list || die "Failed to install zpool"
zpool import -a -f || die "Failed to import any ZFS pools"

ROOT_DS=$(zfs list -H -o name | awk '/\/ROOT\//{print $1; exit}')
[ -n "$ROOT_DS" ] || die "Could not detect root ZFS dataset (*/ROOT/*)"

log "Using root dataset: $ROOT_DS"

log "Temporarily setting mountpoint=/mnt and mounting root dataset"
zfs set mountpoint=/mnt "$ROOT_DS"

# Prepare layout expected by network_config.functions.sh: $FOLD/hdd/...
export FOLD="/mnt"
if [ ! -e "/mnt/hdd" ]; then
  ln -s . /mnt/hdd
fi

log "Generating /etc/network/interfaces using Hetzner network_config.functions.sh"
# This will look at the current Rescue networking and predict the final
# NIC name (via predict-check), then write the interfaces file with both
# IPv4 and IPv6 in Hetzner's routed style.

# Set up required environment variables for network_config.functions.sh
export COMPANY="Hetzner Online GmbH"
export IAM="debian"  # Required for setup_etc_network_interfaces to work
export IMG_VERSION=0  # Not critical for Debian/Ubuntu
export IPV4_ONLY=0
export DNSRESOLVER=("185.12.64.1" "185.12.64.2")
export DNSRESOLVER_V6=("2a01:4ff:ff00::add:1" "2a01:4ff:ff00::add:2")
export DEBUGFILE="/tmp/installimage_debug.log"

# Detect system type for is_virtual_machine() function
export SYSTYPE="$(dmidecode -s system-product-name 2>/dev/null | tail -n1 || echo '')"
export SYSMFC="$(dmidecode -s system-manufacturer 2>/dev/null | tail -n1 || echo '')"

# Simple debug function (network_config.functions.sh requires it)
debug() {
  local line="${@}"
  printf '[%(%H:%M:%S)T] %s\n' -1 "${line}" >> "${DEBUGFILE}" 2>/dev/null || true
}

# Simple debugoutput function (for stderr redirection)
debugoutput() {
  while read -r line; do
    printf '[%(%H:%M:%S)T] :   %s\n' -1 "${line}" >> "${DEBUGFILE}" 2>/dev/null || true
  done
}

# is_virtual_machine function (required by network_config.functions.sh)
is_virtual_machine() {
  case "$SYSTYPE" in
    vServer|Bochs|Xen|KVM|VirtualBox|'VMware,Inc.')
      return 0;;
    *)
      case "$SYSMFC" in
        QEMU)
          return 0;;
        *)
          return 1;;
      esac
      return 1;;
  esac
}

# Stub functions that might be referenced but aren't critical for Debian
# (predict_network_interface_name uses early return for Debian, so these won't be called)
image_i40e_driver_exposes_port_name() { return 1; }
image_ice_driver_exposes_port_name() { return 1; }
installed_os_systemd_version() { echo "0"; }
systemd_nspawn_wo_debug() { return 1; }

# Source the network functions
log "Sourcing network functions from $NETWORK_FUNCS"
source "$NETWORK_FUNCS" || die "Failed to source network functions from $NETWORK_FUNCS"

# Verify required functions are available after sourcing
if ! declare -f physical_network_interfaces >/dev/null 2>&1; then
  die "physical_network_interfaces function not found after sourcing $NETWORK_FUNCS"
fi

# Override predict_network_interface_name to use udevadm directly (like predict-check)
# The original function tries to use systemd_nspawn which doesn't work in our context
# We'll use udevadm test-builtin net_id directly on the host system
predict_network_interface_name() {
  local network_interface="$1"
  
  # Use udevadm directly on the host system (same as predict-check script)
  local network_interface_driver=""
  if [ -d "/sys/class/net/$network_interface/device/driver" ]; then
    network_interface_driver="$(basename "$(readlink -f "/sys/class/net/$network_interface/device/driver")" 2>/dev/null || echo "")"
  fi
  
  # Run udevadm test-builtin net_id (same as predict-check)
  local d="$(echo; udevadm test-builtin net_id "/sys/class/net/$network_interface" 2>/dev/null)"
  
  # Try to extract predicted name from udevadm output (same priority as predict-check)
  local predicted_name=""
  
  [[ "$d" =~ $'\n'ID_NET_NAME_ONBOARD=([^$'\n']+) ]] && predicted_name="${BASH_REMATCH[1]}" && echo "$predicted_name" && return 0
  [[ "$d" =~ $'\n'ID_NET_NAME_SLOT=([^$'\n']+) ]] && predicted_name="${BASH_REMATCH[1]}" && echo "$predicted_name" && return 0
  
  # Convert ID_NET_NAME_PATH to ID_NET_NAME_SLOT for e1000 and 8139cp
  if [[ "$network_interface_driver" =~ ^(e1000|8139cp)$ ]] && [[ "$d" =~ $'\n'ID_NET_NAME_PATH=([a-z]{2})p0([^$'\n']+) ]]; then
    predicted_name="${BASH_REMATCH[1]}${BASH_REMATCH[2]}"
    echo "$predicted_name"
    return 0
  fi
  
  [[ "$d" =~ $'\n'ID_NET_NAME_PATH=([^$'\n']+) ]] && predicted_name="${BASH_REMATCH[1]}" && echo "$predicted_name" && return 0
  [[ "$d" =~ $'\n'ID_NET_NAME_MAC=([^$'\n']+) ]] && predicted_name="${BASH_REMATCH[1]}" && echo "$predicted_name" && return 0
  
  # Fallback: if udevadm fails or returns nothing, use the original interface name
  echo "$network_interface"
  return 0
}

# Verify we can detect network interfaces
log "Detecting network interfaces..."
if ! physical_network_interfaces | head -1 > /dev/null; then
  die "Failed to detect any physical network interfaces"
fi

log "Found network interfaces: $(physical_network_interfaces | tr '\n' ' ')"

# Test the function to ensure it works
FIRST_IF=$(physical_network_interfaces | head -1)
if [ -z "$FIRST_IF" ]; then
  die "No network interface found"
fi
PREDICTED=$(predict_network_interface_name "$FIRST_IF")
log "Interface '$FIRST_IF' will be configured as: '$PREDICTED'"
if [ -z "$PREDICTED" ]; then
  die "predict_network_interface_name returned empty string for '$FIRST_IF'"
fi

# Generate the network configuration
setup_etc_network_interfaces

# Verify the file was created and has content
if [ ! -s "/mnt/etc/network/interfaces" ]; then
  die "Generated /etc/network/interfaces is empty!"
fi

if ! grep -q "auto vmbr0" /mnt/etc/network/interfaces; then
# Determine the ACTUAL uplink NIC from the interfaces Hetzner just generated,
# instead of trusting ${PREDICTED} (= physical_network_interfaces | head -1).
# On multi-NIC hosts the active uplink isn't always first, and a mismatch
# silently breaks guest networking — the netmask fix, the IPv6-gateway
# derivation and the IPv4 MASQUERADE all key off the NIC name, so a wrong guess
# yields a node with no guest IPv6 + NAT on the wrong NIC (every VM then fails
# to provision: no egress for the in-guest installer). Pick the iface that
# actually carries the routed global IPv6.
UPLINK_IF="$(awk '
    $1=="iface" && $3=="inet6" && $4=="static" {ifc=$2; next}
    ifc && $1=="address" && $2 ~ /::/ && $2 !~ /^fe80/ {print ifc; exit}
    $1=="iface" {ifc=""}
  ' /mnt/etc/network/interfaces)"
[[ -z "$UPLINK_IF" ]] && UPLINK_IF="$PREDICTED"
log "Uplink NIC for vmbr0 NAT/routing: ${UPLINK_IF} (predicted was ${PREDICTED})"

# Routed-/64 model: the host main IPv6 must be /128 on the uplink so the whole
# /64 can live on vmbr0 for the guests.
sed -i -e "/^iface ${UPLINK_IF} inet6 static$/,/^$/{
    s/^\([[:space:]]*netmask[[:space:]]\)64$/\1128/
}" /mnt/etc/network/interfaces

# Derive vmbr0 IPv6 gateway (…::1/64) from the first GLOBAL inet6 address in the
# generated file — NIC-name agnostic, so a prediction mismatch can't skip it.
VM_V6_GATEWAY=""
VM_V6_PREFIXLEN="64"
PRIMARY_V6_ADDR="$(awk '
    $1=="iface" && $3=="inet6" && $4=="static" {inblk=1; next}
    inblk && $1=="address" && $2 ~ /::/ && $2 !~ /^fe80/ {print $2; exit}
    inblk && $1=="iface" {inblk=0}
  ' /mnt/etc/network/interfaces)"
if [[ -n "$PRIMARY_V6_ADDR" ]]; then
  ADDR_ONLY="${PRIMARY_V6_ADDR%%/*}"
  ADDR_ONLY="${ADDR_ONLY//[[:space:]]/}"
  # Hetzner main IP is usually n:n:n:n::h → routed /64 is n:n:n:n::/64; vmbr0 = n:n:n:n::1/64
  if [[ "$ADDR_ONLY" == *::* ]]; then
    PREFIX64="${ADDR_ONLY%%::*}"
    COLONS="${PREFIX64//[^:]/}"
    if [[ "${#COLONS}" -eq 3 ]]; then
      VM_V6_GATEWAY="${PREFIX64}::1"
      log "vmbr0 inet6: ${VM_V6_GATEWAY}/${VM_V6_PREFIXLEN} (from ${PRIMARY_V6_ADDR} on ${UPLINK_IF})"
    fi
  fi
fi
# A node without guest IPv6 has no working egress and fails to provision every
# VM. Fail loudly here rather than silently shipping a broken node into the pool.
[[ -z "$VM_V6_GATEWAY" ]] && die "Could not derive vmbr0 IPv6 gateway from /etc/network/interfaces (uplink=${UPLINK_IF}); refusing to ship a node without guest IPv6."

# A port-less bridge must not inherit a guest TAP MAC: removing that VM would
# change the gateway MAC for every remaining guest. Stable, locally administered
# per-node value for new installs; existing nodes keep their current MAC.
NVPS_BRIDGE_MAC_HEX="$(printf '%s' "$PRIMARY_V6_ADDR" | sha256sum)"
NVPS_BRIDGE_MAC="02:${NVPS_BRIDGE_MAC_HEX:0:2}:${NVPS_BRIDGE_MAC_HEX:2:2}:${NVPS_BRIDGE_MAC_HEX:4:2}:${NVPS_BRIDGE_MAC_HEX:6:2}:${NVPS_BRIDGE_MAC_HEX:8:2}"
{
  echo ""
  echo "auto vmbr0"
  echo "iface vmbr0 inet static"
  echo "    hwaddress ${NVPS_BRIDGE_MAC}"
  # ⚠️ El MASQUERADE de estos dos rangos se retiro el 16-08-2026. Salia por
  # ${UPLINK_IF}, que ya NO tiene IPv4 (bajas de Hetzner de ese dia), asi que
  # no podia funcionar. Medido antes de quitarlo: contadores a cero y 0
  # paquetes en 150 s en un nodo con 40 VMs. La salida IPv4 del invitado va por
  # el tunel a la base, no por el nodo.
  # La 10.0.0.1/16 se queda: no cuesta nada y da puerta de enlace a cualquier
  # invitado viejo que apareciera; el rango ya no lo usa ninguna VM.
  echo "    address 10.0.0.1/16"
  # Sin inundación de unicast desconocido hacia las VMs (01/10/2026). Proxmox
  # lee esta línea en cada tap_plug y deja cada tap con una entrada FDB
  # ESTÁTICA de la MAC de su VM, learning 0 y unicast_flood 0: la entrega nunca
  # depende de inundar, y el tráfico que aún llega para una VM que se fue del
  # nodo (migración) ya no sale por los tap de las demás. ARP/ND (difusión y
  # multidifusión) no cambian. Ver run_remotes/neuravps-bridge-no-flood.py.
  echo "    bridge-disable-mac-learning 1"
  echo "    bridge-ports none"
  echo "    bridge-stp off"
  echo "    bridge-fd 0"
  echo "    post-up   echo 1 > /proc/sys/net/ipv4/ip_forward"
  echo "    post-up   iptables -t raw -I PREROUTING -i fwbr+ -j CT --zone 1"
  echo "    post-down iptables -t raw -D PREROUTING -i fwbr+ -j CT --zone 1"
  # --- Esquema de direccionamiento por-VM (2026-08-13) ---------------------
  # La IPv4 del invitado pasa a ser 10.64.<vmid_hi>.<vmid_lo>/16 con puerta de
  # enlace 10.64.255.1, IDÉNTICA en todos los nodos, para que la dirección
  # VIAJE CON LA VM y deje de derivarse del nodo. Ver
  # base/docs/egress-failover-e-ipv6-estable.md §11bis.
  #
  # Es ADITIVO a propósito: el 10.0.0.1/16 y su MASQUERADE se quedan sirviendo
  # a los invitados que aún estén en el esquema viejo, así que un nodo se puede
  # convertir sin tocar a ninguna de sus VMs y la flota se migra en secuencia
  # sin ventana de colisión (10.64.0.0/16 no solapa con 10.0.0.0/16).
  echo "    post-up   ip addr add 10.64.255.1/16 dev vmbr0"
  echo ""
  echo "iface vmbr0 inet6 static"
  echo "    address ${VM_V6_GATEWAY}/${VM_V6_PREFIXLEN}"
  echo "    post-up   echo 1 > /proc/sys/net/ipv6/conf/all/forwarding"
  # Puerta de enlace IPv6 UNIFORME para el invitado. Hoy migrate_vm.sh calcula
  # DST_GATEWAY="<prefijo_del_nodo>::1", así que la ruta por defecto del
  # invitado depende del nodo y hay que reescribirla dentro de Windows en cada
  # migración — justo lo que el proyecto elimina. Con fe80::1 en el bridge de
  # TODOS los nodos, la puerta de enlace deja de cambiar.
  #
  # No colisiona con el fe80::1 del uplink (Hetzner usa esa misma dirección
  # como gateway v6 del nodo): las link-local tienen ámbito por interfaz.
  echo "    post-up   ip -6 addr add fe80::1/64 dev vmbr0 || true"
} >> /mnt/etc/network/interfaces
fi

# Persist forwarding independently of the vmbr0 post-up hooks, so the node keeps
# forwarding even if the interfaces stanza is ever regenerated or reloaded.
mkdir -p /mnt/etc/sysctl.d
cat > /mnt/etc/sysctl.d/99-neuravps-forwarding.conf <<'SYSCTL'
net.ipv4.ip_forward = 1
net.ipv6.conf.all.forwarding = 1
# proxy_arp en el bridge: con el esquema 10.64.<vmid>/16 la puerta de enlace
# (10.64.255.1) es la misma en todos los nodos, así que el invitado considera
# on-link todo 10.64.0.0/16 — incluidas VMs de OTROS nodos, que nunca
# contestarían al ARP. Con proxy_arp el nodo responde por lo que sepa enrutar.
net.ipv4.conf.vmbr0.proxy_arp = 1
SYSCTL

# --- tuneles base<->nodo anclados a las VIPs (egress-failover §4.5) ---

# El nodo ya no depende de su IPv4 publica: sale por un tunel ip6gre hacia la
# VIP de failover de su region, y la base hace el SNAT. Anclar a la VIP y no a
# la IP principal de la base es lo que hace que un mantenimiento de base sea
# invisible: al moverse la VIP el tunel la sigue hasta la superviviente.
# Ver base/docs/egress-failover-e-ipv6-estable.md §4.5, §15, §17.
mkdir -p /mnt/usr/local/sbin /mnt/etc/systemd/system /mnt/etc/default
NODE_NUM=$((10#$(echo "$NAME" | cut -d- -f1)))

cat > /mnt/usr/local/sbin/neuravps-tunnels.sh <<'NVXEOF'
#!/usr/bin/env bash
# Lado NODO de los tuneles base<->nodo. Idempotente.
# Ver base/docs/egress-failover-e-ipv6-estable.md §4.5.
#
# v2 (2026-08-14): ANCLADO A LAS VIPs DE FAILOVER, no a las IPs principales de
# las bases. El tunel deja de apuntar a una MAQUINA y apunta a un SERVICIO: al
# moverse una VIP, el tunel la sigue sin tocar nada y termina en la
# superviviente. Es lo que hace invisible el mantenimiento de una base.
set -u

. /etc/default/neuravps-tunnels

: "${NODE_ID:?falta NODE_ID}"
SLOT="${SLOT:-$NODE_ID}"
TRANSIT_BASE="${TRANSIT_BASE:-2a01:4f9:c01f:e:ffff::}"
VIP_FSN="${VIP_FSN:-2a01:4f8:fff2:95::2}"
VIP_HEL="${VIP_HEL:-2a01:4f9:fff1:5f::2}"
IDENT6="${IDENT6:-2a01:4f9:c01f:e::/64}"
HOME_REGION="${HOME_REGION:-fsn}"

# El /112 da 4096 huecos de 16 direcciones. El hueco 0 esta RESERVADO para las
# direcciones canonicas de las bases, asi que un nodo nunca puede ocuparlo.
[ "$SLOT" -ge 1 ] && [ "$SLOT" -le 4095 ] || { echo "SLOT $SLOT fuera de rango 1-4095" >&2; exit 1; }

transit() { printf '%s%x' "$TRANSIT_BASE" $(( $1 * 16 + $2 )); }

# NODE_V6 y TUN_MTU pueden venir de /etc/default/neuravps-tunnels (nodos fuera de
# Hetzner, p. ej. Kademar 0000266: su /64 no es /128 y su camino IPv6 de salida
# es de 1476, asi que el tunel va a 1432). Sin ellos, lo de siempre: la /128
# global del nodo y MTU 1456.
TUN_MTU="${TUN_MTU:-1456}"
[ -n "${NODE_V6:-}" ] || NODE_V6="$(ip -6 addr show scope global | sed -n 's#.*inet6 \([0-9a-f:]*\)/128.*#\1#p' | head -1)"
[ -n "$NODE_V6" ] || NODE_V6="$(ip -6 addr show dev "$(ip -6 route show default | sed -n 's/.*dev \([^ ]*\).*/\1/p' | head -1)" scope global | sed -n 's#.*inet6 \([0-9a-f:]*\)/.*#\1#p' | head -1)"
NODE_V4="10.65.$(( NODE_ID / 256 )).$(( NODE_ID % 256 ))"

# Direcciones canonicas: son DE LA VIP, no de la maquina. Por eso el nodo puede
# enrutarlas siempre por el mismo tunel aunque la base de detras cambie.
CANON_FSN="$(transit 0 0)"
CANON_HEL="$(transit 0 2)"

mk() { # iface remoto direccion_local/127
  local show cur curl
  show="$(ip -6 tunnel show "$1" 2>/dev/null)"
  cur="$(printf '%s' "$show" | sed -n 's/.*remote \([0-9a-f:]*\) .*/\1/p')"
  curl="$(printf '%s' "$show" | sed -n 's/.*local \([0-9a-f:]*\) .*/\1/p')"
  # El extremo local tambien cuenta: si cambia NODE_V6, el tunel se recrea.
  if [ "$cur" != "$2" ] || [ "$curl" != "$NODE_V6" ] || ! printf '%s' "$show" | grep -q 'encaplimit none'; then
    ip link del "$1" 2>/dev/null
    # `encaplimit none` es OBLIGATORIO: por defecto ip6gre mete una cabecera
    # DSTOPT, el nexthdr pasa a 60 en vez de 47 y las reglas de firewall que
    # casan GRE dejan de casar. El tunel muere EN SILENCIO: UP en los dos
    # extremos, TX subiendo, RX clavado a 0.
    ip link add name "$1" type ip6gre local "$NODE_V6" remote "$2" encaplimit none || return 1
  fi
  ip link set "$1" mtu "$TUN_MTU" up
  ip -6 addr replace "$3" dev "$1"
  # rp_filter=0 en los tuneles. Con anclaje a VIP el camino es asimetrico A
  # PROPOSITO: el trafico entra por el tunel de la VIP que la base posee y sale
  # por el de casa. El filtro de ruta inversa lo tira como "martian source" y el
  # sintoma es desconcertante — IPv6 pasa (Linux no tiene rp_filter para v6) y
  # IPv4 no. El modo laxo (2) NO basta: tiene que ser 0.
  # Riesgo acotado: estos enlaces solo llevan GRE entre maquinas nuestras, ya
  # filtrado por [IPSET base]; la uplink conserva su rp_filter.
  # `all` tambien: el kernel usa el MAXIMO de all y de la interfaz, y PVE deja
  # all=2 desde /usr/lib/sysctl.d/pve-firewall.conf. Con all=2 no hay forma de
  # bajar de laxo, que ya medimos que NO basta.
  sysctl -qw "net.ipv4.conf.all.rp_filter=0" 2>/dev/null
  sysctl -qw "net.ipv4.conf.$1.rp_filter=0" 2>/dev/null
}

[ -x /usr/local/sbin/nvx-mss.sh ] && /usr/local/sbin/nvx-mss.sh >/dev/null 2>&1

mk tun-fsn "$VIP_FSN" "$(transit "$SLOT" 1)/127"
mk tun-hel "$VIP_HEL" "$(transit "$SLOT" 3)/127"

# Direccion propia del nodo para su trafico saliente. NO 10.64.255.1: esa es la
# puerta de enlace de los invitados y es identica en todos los nodos, asi que la
# base no sabria a que tunel devolver el retorno.
ip addr replace "${NODE_V4}/32" dev lo

ip -6 route replace "$IDENT6" dev vmbr0

# Cada canonica por SU tunel. Esto es lo que hace que el retorno acabe siempre
# en la base que emitio, sea cual sea.
#
# Y los DOS /127 de transito de este nodo, cada uno por su tunel. Son
# imprescindibles en la tabla 100: el transito vive DENTRO del /64 de identidad,
# asi que una respuesta del invitado hacia la direccion de transito de una base
# casa la regla de politica y cae en la tabla 100. Sin estas rutas solo encuentra
# la ruta por defecto y sale por el tunel de CASA — de modo que todo lo que
# origine la base REMOTA (sondeo cruzado de conncheck, file-bridge) se pierde.
for T in main 100; do
  ip -6 route replace "${CANON_FSN}/128" dev tun-fsn table $T
  ip -6 route replace "${CANON_HEL}/128" dev tun-hel table $T
  ip -6 route replace "$(transit "$SLOT" 0)/127" dev tun-fsn table $T
  ip -6 route replace "$(transit "$SLOT" 2)/127" dev tun-hel table $T
done

# Tablas de politica. Identificadores NUMERICOS a proposito: /etc/iproute2/
# rt_tables no existe en todos los nodos y con nombre falla en silencio.
# `iif vmbr0` es OBLIGATORIO: las direcciones de transito viven DENTRO del /64
# de identidad, asi que sin acotar por interfaz el trafico que llega DE la base
# tambien casaria y el nodo lo devolveria por el tunel: bucle.
ip -6 rule del from "$IDENT6" iif vmbr0 lookup 100 2>/dev/null
ip -6 rule add from "$IDENT6" iif vmbr0 lookup 100 priority 100
ip rule del from 10.64.0.0/16 iif vmbr0 lookup 101 2>/dev/null
ip rule add from 10.64.0.0/16 iif vmbr0 lookup 101 priority 101
ip rule del from "$NODE_V4" lookup 102 2>/dev/null
ip rule add from "$NODE_V4" lookup 102 priority 102

# --- region de casa ----------------------------------------------------------
# `auto` = la mas cercana, medida. Es el criterio correcto (el trafico del
# cliente debe salir por la base LOCAL) y ademas evita que install.sh tenga que
# averiguar en que centro de datos esta el nodo: la separacion es de ~1 ms
# contra ~20 ms, asi que no hay ambiguedad posible.
if [ "$HOME_REGION" = auto ]; then
  best=""; bestms=999999
  for r in fsn hel; do
    c=$([ "$r" = fsn ] && echo "$CANON_FSN" || echo "$CANON_HEL")
    t0=$(date +%s%N)
    if timeout 3 bash -c "</dev/tcp/$c/443" 2>/dev/null; then
      ms=$(( ($(date +%s%N) - t0) / 1000000 ))
      [ "$ms" -lt "$bestms" ] && { bestms=$ms; best=$r; }
    fi
  done
  HOME_REGION="${best:-fsn}"
  if [ -n "$best" ]; then
    logger -t neuravps-tunnels "region de casa detectada: $HOME_REGION (${bestms} ms)"
    sed -i "s/^HOME_REGION=.*/HOME_REGION=$HOME_REGION/" /etc/default/neuravps-tunnels
  else
    # BASE may not have installed this new node's tunnels yet. Keep auto in
    # the config so the probe can retry; fsn is only a temporary fallback.
    logger -t neuravps-tunnels "bases not ready; temporary fsn fallback, detection pending"
  fi
fi

# Rutas por defecto hacia el tunel de casa. El sondeo
# (neuravps-tunnel-probe.sh) las reapunta al otro si esta base deja de contestar.
/usr/local/sbin/neuravps-tunnel-select.sh "$HOME_REGION"

exit 0
NVXEOF

cat > /mnt/usr/local/sbin/neuravps-tunnel-select.sh <<'NVXEOF'
#!/usr/bin/env bash
# Apunta las rutas por defecto del nodo (las suyas y las de sus invitados) al
# tunel de una region. Idempotente y sin efecto si ya esta apuntando ahi.
# Uso: neuravps-tunnel-select.sh <fsn|hel>
set -u
. /etc/default/neuravps-tunnels
REGION="$1"
TUN="tun-$REGION"
NODE_V4="10.65.$(( NODE_ID / 256 )).$(( NODE_ID % 256 ))"

ip link show "$TUN" >/dev/null 2>&1 || { echo "$TUN no existe" >&2; exit 1; }

# Si ya estamos ahi, no tocar nada: reescribir la ruta por defecto tira las
# conexiones en curso de los invitados.
cur6="$(ip -6 route show default table 100 | sed -n 's/.*dev \([^ ]*\).*/\1/p' | head -1)"
cur4="$(ip -4 route show default table 101 | sed -n 's/.*dev \([^ ]*\).*/\1/p' | head -1)"
curhost="$(ip -4 route show default table 102 | sed -n 's/.*dev \([^ ]*\).*/\1/p' | head -1)"
curmain="$TUN"
if [ "${DEFAULT_V4_VIA_TUNNEL:-0}" = 1 ]; then
  curmain="$(ip -4 route show default | sed -n 's/.*dev \([^ ]*\).*/\1/p' | head -1)"
fi
[ "$cur6" = "$TUN" ] && [ "$cur4" = "$TUN" ] && [ "$curhost" = "$TUN" ] && [ "$curmain" = "$TUN" ] && exit 0

ip -6 route replace default dev "$TUN" table 100
ip route    replace default dev "$TUN" table 101
ip route    replace default dev "$TUN" src "$NODE_V4" table 102

# El nodo ya no tiene IPv4 publica: TODA su salida v4 va por el tunel y la base
# hace el SNAT. El `src` es obligatorio: sin direccion de origen el kernel no
# puede elegir una y la conexion ni sale.
if [ "${DEFAULT_V4_VIA_TUNNEL:-0}" = "1" ]; then
  ip route replace default dev "$TUN" src "$NODE_V4"
fi

logger -t neuravps-tunnels "salida por defecto -> $TUN"
echo "salida por defecto -> $TUN"
NVXEOF

cat > /mnt/usr/local/sbin/neuravps-tunnel-probe.sh <<'NVXEOF'
#!/usr/bin/env bash
# Sondeo del tunel activo. GRE es SIN ESTADO: el tunel NO se cae cuando la base
# muere, sigue UP para siempre apuntando a una caja muerta. Sin esto, la unica
# recuperacion posible es que alguien mueva la VIP (~5-6 min en una caida no
# planificada). Con esto, el nodo se pasa al otro tunel en ~30 s.
#
# El anclado a VIPs y el sondeo son ORTOGONALES y cubren casos distintos:
#   - mantenimiento PLANIFICADO: movemos la VIP antes -> 0 s, sin sondeo.
#   - muerte NO planificada     : el sondeo salta a la otra region -> ~30 s.
set -u
. /etc/default/neuravps-tunnels

TRANSIT_BASE="${TRANSIT_BASE:-2a01:4f9:c01f:e:ffff::}"
HOME_REGION="${HOME_REGION:-fsn}"
STATE=/run/neuravps-tunnel-probe.state
FAILS_TO_SWITCH=2      # ~30 s con el timer a 15 s
OKS_TO_RETURN=4        # volver a casa cuesta mas: evita el ping-pong

canon() { [ "$1" = fsn ] && printf '%s0' "$TRANSIT_BASE" || printf '%s2' "$TRANSIT_BASE"; }

# La base contesta 443 (nginx) por su direccion canonica. Un TCP completo prueba
# ida Y vuelta; el ping NO sirve: PVE tira el eco ICMPv6 y da falso negativo.
alive() { timeout 4 bash -c "</dev/tcp/$(canon "$1")/443" 2>/dev/null; }

cur="$(ip -6 route show default table 100 | sed -n 's/.*dev tun-\([a-z]*\).*/\1/p' | head -1)"
[ -n "$cur" ] || exit 0

# A brand-new node can boot before BASE has created its tunnels. Retry the
# initial measurement instead of permanently caching an unreachable fallback.
if [ "$HOME_REGION" = auto ]; then
  best=""; bestms=999999
  for r in fsn hel; do
    t0=$(date +%s%N)
    if alive "$r"; then
      ms=$(( ($(date +%s%N) - t0) / 1000000 ))
      [ "$ms" -lt "$bestms" ] && { bestms=$ms; best=$r; }
    fi
  done
  [ -n "$best" ] || exit 0
  HOME_REGION="$best"
  sed -i "s/^HOME_REGION=.*/HOME_REGION=$HOME_REGION/" /etc/default/neuravps-tunnels
fi
OTHER_REGION=$([ "$HOME_REGION" = fsn ] && echo hel || echo fsn)

read -r st n < "$STATE" 2>/dev/null || { st=""; n=0; }
[ "$st" = "$cur" ] || n=0

if [ "$cur" = "$HOME_REGION" ]; then
  if alive "$HOME_REGION"; then n=0; else
    n=$((n+1))
    if [ "$n" -ge "$FAILS_TO_SWITCH" ] && alive "$OTHER_REGION"; then
      logger -t neuravps-tunnel-probe "casa ($HOME_REGION) no responde x$n -> me paso a $OTHER_REGION"
      /usr/local/sbin/neuravps-tunnel-select.sh "$OTHER_REGION" && { echo "$OTHER_REGION 0" > "$STATE"; exit 0; }
    fi
  fi
else
  # Estamos fuera de casa: volver solo cuando casa lleve un rato estable.
  if alive "$HOME_REGION"; then
    n=$((n+1))
    if [ "$n" -ge "$OKS_TO_RETURN" ]; then
      logger -t neuravps-tunnel-probe "casa ($HOME_REGION) estable x$n -> vuelvo"
      /usr/local/sbin/neuravps-tunnel-select.sh "$HOME_REGION" && { echo "$HOME_REGION 0" > "$STATE"; exit 0; }
    fi
  else n=0; fi
fi

echo "$cur $n" > "$STATE"
NVXEOF

chmod 755 /mnt/usr/local/sbin/neuravps-tunnel*.sh

# Clamp de MSS. SIN esto el invitado anuncia MSS 1460 (su interfaz es 1500) pero
# el camino real pasa por un tunel de 1456: los paquetes grandes se pierden EN
# SILENCIO y el handshake TLS se cuelga. Medido el 2026-08-15: 5 clientes en 13 h
# con "Program cannot connect to internet". neuravps-tunnels.sh lo invoca al
# arrancar, asi que basta con dejar el fichero.
cat > /mnt/usr/local/sbin/nvx-mss.sh <<'NVXEOF'
#!/usr/bin/env bash
# Clamp de MSS para el trafico de los invitados que sale por el tunel.
#
# EL PROBLEMA QUE RESUELVE (medido en produccion el 2026-08-15)
# El invitado tiene la interfaz a MTU 1500 y anuncia MSS 1460, pero su camino
# real pasa por un ip6gre de MTU 1456 (1500 - 40 de cabecera IPv6 - 4 de GRE).
# Sin clamp, los paquetes grandes se pierden EN SILENCIO: el TCP conecta, y
# luego el handshake TLS se cuelga con retransmisiones (3,2 s y 6,5 s = backoff
# 1+2 y 1+2+4) o da timeout. StrategyQuant sale solo por IPv4
# (-Djava.net.preferIPv4Stack=true) asi que se lo come entero, mientras el
# navegador del mismo servidor va por IPv6 y funciona — lo que despista mucho.
# Prueba controlada: api.strategyquant.com daba 000 a los 25 s en nodos sin
# clamp y 200 en 0,24 s en nodos con clamp, con el MISMO MTU en el invitado.
#
# ⚠️ POR QUE LOS DOS SENTIDOS SON DISTINTOS
# La opcion MSS es POR SENTIDO: la que va en el SYN le dice al SERVIDOR cuanto
# puede mandar, y la del SYN-ACK se lo dice al INVITADO. Hay que tocar las dos.
#   - saliente (oifname tun-*): la decision de ruta ya esta tomada y es la de la
#     tabla de politica, que apunta al tunel -> `rt mtu` resuelve 1456. Correcto
#     y se autoajusta si cambia el MTU del tunel.
#   - entrante (iifname tun-*): la ruta de SALIDA es vmbr0, que es 1500, asi que
#     `rt mtu` daria MSS 1460 y seria un NO-OP. Hay que fijarlo al MTU real del
#     tunel. Se recalcula en cada ejecucion, asi que sigue atado a la realidad.
#
# Idempotente: reconstruye su propia tabla, no toca el resto del cortafuegos.
set -u

TUN=$(ip -br link show type ip6gre 2>/dev/null | grep -oE '^tun-[a-z]+' | head -1)
[ -n "$TUN" ] || { echo "nvx-mss: sin tuneles, nada que hacer"; exit 0; }
MTU=$(cat "/sys/class/net/$TUN/mtu" 2>/dev/null)
[ -n "$MTU" ] && [ "$MTU" -gt 100 ] 2>/dev/null || { echo "nvx-mss: MTU de $TUN ilegible" >&2; exit 1; }

MSS4=$(( MTU - 40 ))   # 20 IP + 20 TCP
MSS6=$(( MTU - 60 ))   # 40 IPv6 + 20 TCP

nft delete table inet nvxmss 2>/dev/null
nft -f - <<EOF
table inet nvxmss {
    chain clamp {
        type filter hook forward priority mangle; policy accept;

        # Saliente por el tunel: rt mtu resuelve la ruta REAL del invitado
        # (la de la tabla de politica), no la principal.
        oifname "tun-*" tcp flags syn tcp option maxseg size set rt mtu

        # Entrante del tunel hacia el invitado: aqui rt mtu daria el MTU de
        # vmbr0 (1500) y no serviria de nada. Valor explicito, recalculado.
        iifname "tun-*" meta nfproto ipv4 tcp flags syn tcp option maxseg size set $MSS4
        iifname "tun-*" meta nfproto ipv6 tcp flags syn tcp option maxseg size set $MSS6
    }
}
EOF
echo "nvx-mss: clamp puesto sobre $TUN (mtu $MTU -> mss v4 $MSS4 / v6 $MSS6)"
NVXEOF
chmod 755 /mnt/usr/local/sbin/nvx-mss.sh

cat > /mnt/etc/systemd/system/neuravps-tunnels.service <<'NVXEOF'
[Unit]
Description=NeuraVPS: tuneles base<->nodo + direccionamiento propio
Wants=network-online.target
After=network-online.target
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/neuravps-tunnels.sh
[Install]
WantedBy=multi-user.target
NVXEOF

# --- guarda frente a recargas de ifupdown2 (26/11/2026) ---------------------
# `ifreload -a` (y el «Apply Configuration» de la red en la GUI de PVE) purga de
# `lo` la /32 propia del nodo que pone neuravps-tunnels.sh, y con ella se va la
# ruta por defecto IPv4 del HOST. nvx-netguard.sh mantiene una copia en la dummy
# `nvx-src` (ifupdown2 no la conoce), y el hook de if-post-up.d comprueba y repara
# tras cada recarga. Ver base/docs/ifreload-guard.md.
# ⚠️ Fuente unica: scripts/despliega-netguard.py y adoptar-nodo-externo.sh
# extraen estos heredocs LITERALMENTE de aqui.
mkdir -p /mnt/etc/network/if-post-up.d /mnt/etc/systemd/system/neuravps-tunnels.service.d
cat > /mnt/usr/local/sbin/nvx-netguard.sh <<'NVXEOF'
#!/usr/bin/env bash
# Guarda de red del NODO frente a recargas de ifupdown2 (`ifreload -a`, «Apply
# Configuration» de la red en la GUI de PVE, `ifup`/`ifdown`, `systemctl reload
# networking`). Ver base/docs/ifreload-guard.md.
#
# Por que existe (medido el 26/11/2026 en 0000038 y 0000266): ifupdown2 gestiona
# `lo` y, al recargar, PURGA de ella toda direccion global que no este en
# /etc/network/interfaces. neuravps-tunnels.sh pone ahi la /32 propia del nodo
# (10.65.x.y) y, al desaparecer, el kernel borra con ella la ruta por defecto
# IPv4 del nodo (`default dev tun-* src 10.65.x.y`, main): el HOST se queda sin
# salida IPv4 (apt, Firestore, GitHub, Storage Box por v4) hasta relanzar los
# tuneles. Ademas el post-up de vmbr0 se vuelve a ejecutar y duplica en cada
# recarga la regla raw `-i fwbr+ -j CT --zone 1`.
#
# Que hace:
#  1) La /32 propia vive TAMBIEN en `nvx-src`, una interfaz dummy que ifupdown2
#     no conoce y por tanto nunca toca. Con una copia viva, quitar la de `lo` no
#     arrastra ninguna ruta: no hay ni un instante sin salida. (La de `lo` la
#     sigue poniendo neuravps-tunnels.sh; es prescindible.)
#  2) Comprueba lo que la red del nodo necesita (tuneles, reglas 100/101/102,
#     rutas por defecto de las tablas 100/101/102 y main, IDENT6 por vmbr0,
#     pasarelas de invitados en vmbr0) y, si falta algo, relanza
#     neuravps-tunnels.sh (idempotente: es la recuperacion de siempre).
#  3) Deja una sola copia de la regla raw del post-up de vmbr0.
#
# Uso:
#   nvx-netguard.sh            asegurar + comprobar + reparar (arranque, despliegue)
#   nvx-netguard.sh --hook     igual, pero solo si neuravps-tunnels.service ya
#                              esta activo (desde /etc/network/if-post-up.d; en
#                              el arranque no hace nada: ahi manda la unidad)
#   nvx-netguard.sh --check    solo mirar; imprime CLAVE=valor y sale 1 si falta algo
# Sin --hook sale 1 si tras reparar sigue faltando algo (el hook sale siempre 0).
#
# Nunca hace `ifreload`, nunca toca /etc/network/interfaces y nunca recrea vmbr0.
set -u
PATH=/usr/sbin:/usr/bin:/sbin:/bin
MODE="${1:-}"
CONF=/etc/default/neuravps-tunnels
DEV=nvx-src
CTRULE="PREROUTING -i fwbr+ -j CT --zone 1"

[ -r "$CONF" ] || { [ "$MODE" = --check ] && echo "NVXG=sin_conf"; exit 0; }
. "$CONF"
[ -n "${NODE_ID:-}" ] || { [ "$MODE" = --check ] && echo "NVXG=sin_node_id"; exit 0; }
NODE_V4="10.65.$(( NODE_ID / 256 )).$(( NODE_ID % 256 ))"
IDENT6="${IDENT6:-2a01:4f9:c01f:e::/64}"

log() { logger -t nvx-netguard -- "$*"; }

if [ "$MODE" = --hook ]; then
  # En el arranque los hooks corren con networking.service, ANTES de los
  # tuneles: no hay nada que guardar todavia.
  systemctl is-active -q neuravps-tunnels.service || exit 0
fi

# --- comprobaciones (cada una imprime su clave) ----------------------------
FALTA=""
falta() { FALTA="$FALTA $1"; }
chk() { # chk CLAVE condicion...
  local k=$1; shift
  if "$@" >/dev/null 2>&1; then echo "$k=si"; else echo "$k=no"; falta "$k"; fi
}
has_src()   { ip -4 -o addr show dev "$DEV" 2>/dev/null | grep -q " inet ${NODE_V4}/32 "; }
is_local()  { ip -4 route show table local "$NODE_V4" 2>/dev/null | grep -q '^local '; }
tun_up()    { ip link show "$1" 2>/dev/null | grep -q ',UP'; }
tuns()      { tun_up tun-fsn && tun_up tun-hel; }
# -N: tablas en numero (en 0000228/0000238 rt_tables llama ident/ident4 a 100/101).
rules()     { ip -N -6 rule show pref 100 | grep -q 'lookup 100' && ip -N -4 rule show pref 101 | grep -q 'lookup 101' \
              && ip -N -4 rule show pref 102 | grep -q "from ${NODE_V4} lookup 102"; }
defs()      { ip -6 route show default table 100 | grep -q 'dev tun-' && ip -4 route show default table 101 | grep -q 'dev tun-' \
              && ip -4 route show default table 102 | grep -q "dev tun-.* src ${NODE_V4}"; }
defmain()   { [ "${DEFAULT_V4_VIA_TUNNEL:-0}" != 1 ] || ip -4 route show default | grep -q "dev tun-.* src ${NODE_V4}"; }
ident6()    { ! ip link show vmbr0 >/dev/null 2>&1 || ip -6 route show "$IDENT6" | grep -q 'dev vmbr0'; }
# Pasarelas de los invitados: las pone el post-up de vmbr0 (no son `address`
# del fichero). Solo se exigen si el fichero las declara.
gw4_cfg()   { grep -qs 'ip addr add 10.64.255.1/16 dev vmbr0' /etc/network/interfaces; }
gw6_cfg()   { grep -qs 'ip -6 addr add fe80::1/64 dev vmbr0' /etc/network/interfaces; }
gw4()       { ! gw4_cfg || ip -4 -o addr show dev vmbr0 | grep -q ' inet 10.64.255.1/16 '; }
gw6()       { ! gw6_cfg || ip -6 -o addr show dev vmbr0 | grep -q ' inet6 fe80::1/64 '; }
ctcount()   { iptables -w 5 -t raw -S PREROUTING 2>/dev/null | grep -c -- '-i fwbr+ -j CT --zone 1'; }
tunsvc()    { systemctl is-active -q neuravps-tunnels.service; }

check_all() {
  FALTA=""
  chk NVXSRC has_src
  chk LOCAL4 is_local
  chk TUNS tuns
  chk RULES rules
  chk DEFS defs
  chk DEFMAIN defmain
  chk IDENT6 ident6
  chk GW4 gw4
  chk GW6 gw6
  echo "CT=$(ctcount)"
  echo "TUNSVC=$(tunsvc && echo si || echo no)"
  echo "HOOK=$([ -x /etc/network/if-post-up.d/nvx-netguard ] && echo si || echo no)"
  echo "DROPIN=$(grep -qs nvx-netguard /etc/systemd/system/neuravps-tunnels.service.d/nvx-netguard.conf && echo si || echo no)"
}

if [ "$MODE" = --check ]; then
  out="$(check_all)"
  echo "$out"
  case "$out" in *=no*) exit 1 ;; esac
  exit 0
fi

# --- asegurar y reparar (con cerrojo: ifreload lanza el hook una vez por
# interfaz y la unidad puede coincidir con el) ------------------------------
exec 9>/run/nvx-netguard.lock
flock -w 60 9 || { log "no consigo el cerrojo; otra pasada en curso"; exit 0; }

ensure_src() {
  if ! ip link show "$DEV" >/dev/null 2>&1; then
    # numdummies=0: que cargar el modulo no cree ademas una dummy0 inutil.
    [ -d /sys/module/dummy ] || modprobe dummy numdummies=0 2>/dev/null
    ip link add "$DEV" type dummy || { log "no pude crear $DEV"; return 1; }
  fi
  # Sin IPv6 en la dummy: no debe aparecer ninguna direccion (ni link-local)
  # que algo pudiera elegir como origen.
  sysctl -qw "net.ipv6.conf.${DEV}.disable_ipv6=1" 2>/dev/null
  ip link set "$DEV" up
  ip addr replace "${NODE_V4}/32" dev "$DEV"
}

ensure_gw() {
  ip link show vmbr0 >/dev/null 2>&1 || return 0
  if gw4_cfg && ! gw4; then ip addr add 10.64.255.1/16 dev vmbr0 2>/dev/null && log "repuesta 10.64.255.1/16 en vmbr0"; fi
  if gw6_cfg && ! gw6; then ip -6 addr add fe80::1/64 dev vmbr0 2>/dev/null && log "repuesta fe80::1/64 en vmbr0"; fi
}

dedupe_ct() {
  local n i
  n=$(ctcount); [ "${n:-0}" -gt 1 ] 2>/dev/null || return 0
  for i in $(seq 2 "$n"); do iptables -w 5 -t raw -D $CTRULE 2>/dev/null; done
  log "regla raw del post-up de vmbr0: $n copias -> $(ctcount)"
}

ensure_src
ensure_gw
dedupe_ct
check_all >/dev/null
# Relanzar los tuneles solo arregla lo suyo; NVXSRC/GW4/GW6 los reponen
# ensure_src/ensure_gw. Asi un fallo persistente de esos no relanza los tuneles
# (microcortes, y vuelta a casa si el sondeo habia cambiado de region) en cada
# recarga.
case " $FALTA " in
  *" LOCAL4 "*|*" TUNS "*|*" RULES "*|*" DEFS "*|*" DEFMAIN "*|*" IDENT6 "*)
    log "falta:${FALTA} (${MODE:-manual}${IFACE:+ iface=$IFACE}) -> relanzo neuravps-tunnels.sh"
    # 9>&- : que ningun hijo herede el cerrojo.
    timeout 90 /usr/local/sbin/neuravps-tunnels.sh >/dev/null 2>&1 9>&- || log "neuravps-tunnels.sh rc=$?"
    ensure_src
    check_all >/dev/null
    if [ -n "$FALTA" ]; then log "sigue faltando:${FALTA}"; else log "reparado"; fi ;;
  "  ") ;;
  *) log "falta:${FALTA} y no se pudo reponer" ;;
esac
[ "$MODE" = --hook ] && exit 0
[ -z "$FALTA" ]
NVXEOF
chmod 755 /mnt/usr/local/sbin/nvx-netguard.sh

cat > /mnt/etc/network/if-post-up.d/nvx-netguard <<'NVXEOF'
#!/bin/sh
# ifupdown2 (ifreload/ifup, «Apply» de la GUI de PVE) -> guarda de red NeuraVPS.
# En if-post-up.d (fase post-up, DESPUES de los post-up de la estrofa: en
# if-up.d correria antes y el post-up de vmbr0 volveria a duplicar la regla
# raw). Una vez por interfaz; la guarda es idempotente y lleva cerrojo. Nunca
# devuelve error: un hook que falla no debe romper la recarga de red.
[ "${MODE:-}" = start ] || exit 0
[ -x /usr/local/sbin/nvx-netguard.sh ] || exit 0
/usr/local/sbin/nvx-netguard.sh --hook >/dev/null 2>&1 || true
exit 0
NVXEOF
chmod 755 /mnt/etc/network/if-post-up.d/nvx-netguard

cat > /mnt/etc/systemd/system/neuravps-tunnels.service.d/nvx-netguard.conf <<'NVXEOF'
[Service]
# Tras los tuneles, la /32 propia tambien en la dummy nvx-src (sobrevive a
# ifreload) + comprobacion. El '-' hace que un fallo no marque la unidad.
ExecStartPost=-/usr/local/sbin/nvx-netguard.sh
NVXEOF

# ⚠️ El clamp NECESITA su propia unidad, no basta con que lo llame el script de
# tuneles. `/etc/nftables.conf` empieza por `flush ruleset`, asi que cuando
# nftables carga BORRA la tabla del clamp que los tuneles acababan de poner. En
# un nodo recien arrancado el resultado es 0 reglas maxseg y los invitados con
# agujero negro de PMTU: TCP conecta y luego se cuelga. Medido el 16-08-2026 en
# 10 nodos reiniciados ese dia, con 9 VMs de clientes afectadas — y el sintoma
# despista porque el navegador (IPv6) va bien y solo falla lo que sale por IPv4.
# Por eso esta unidad va DESPUES de nftables, no solo despues de los tuneles.
cat > /mnt/etc/systemd/system/nvx-mss.service <<'NVXEOF'
[Unit]
Description=NeuraVPS: clamp de MSS del trafico de invitados por el tunel
# ⚠️ NI Requires= NI Wants= sobre nftables.service: el 16-08-2026 un
# `enable --now` con Requires= arranco nftables —inactivo en los nodos— en los
# 227 a la vez, y su `flush ruleset` borro el clamp MSS de toda la flota.
# PartOf= repone la tabla si alguien reinicia nftables.
After=neuravps-tunnels.service nftables.service network-online.target
Wants=neuravps-tunnels.service
PartOf=nftables.service
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/nvx-mss.sh
Restart=on-failure
RestartSec=15s
StartLimitBurst=10
[Install]
WantedBy=multi-user.target
NVXEOF


# --- Aislamiento VM<->VM en el puente ----------------------------------------
# Las VMs de un nodo cuelgan del mismo puente. El encaminamiento manda su
# trafico por el tunel, pero eso es capa 3 y el cliente es Administrador de su
# Windows: puede ponerse una direccion on-link y hablar con sus vecinas por
# capa 2, saltandose el nodo y la base. Comprobado el 16-08-2026 entre dos VMs
# del operador: con las dos en /16 el 3389 respondia; con la regla puesta, no
# (contador: 1 paquete ARP descartado).
cat > /mnt/usr/local/sbin/nvx-aisla.sh <<'NVXEOF'
#!/usr/bin/env bash
# Aisla a las VMs entre si dentro del puente vmbr0.
#
# QUE RESUELVE
# Las VMs de un mismo nodo cuelgan todas del mismo puente. El encaminamiento
# manda su trafico por el tunel a la base —incluso el que va de una VM a su
# vecina— pero eso es una decision de CAPA 3, y el cliente es Administrador de
# su propio Windows: puede ponerse una direccion on-link y hablar con sus
# vecinas por capa 2, saltandose el nodo y la base enteros.
#
# Hasta 2026-08-16 eso lo tapaba el firewall POR VM (el `fwbr` que crea PVE con
# `firewall=1`). Esta regla lo sustituye por algo mucho mas barato: una tabla
# estatica por nodo en vez de tres interfaces de red por VM (5628 en la flota).
#
# ⚠️ NO basta con el /32 del invitado. El /32 quita la vecindad on-link, pero es
# configuracion DENTRO de la VM y el cliente puede deshacerla en diez segundos,
# a proposito o al reparar la red. El control tiene que vivir donde el cliente
# no llega: aqui.
#
# ⚠️ `bridge link set ... isolated on` NO sirve. Se probo el 16-08-2026 y dejo a
# la VM sin salida: el puerto aislado pierde tambien el camino hacia el propio
# puente, que es por donde sale TODO su trafico legitimo.
#
# POR QUE ESTAS CUATRO REGLAS Y NO MAS
# `vmbr0` se declara con `bridge-ports none` en los 227 nodos (comprobado en
# muestra): sus unicos puertos son los de las VMs. Asi que lo UNICO que ese
# puente reenvia es trafico VM<->VM. Todo lo legitimo —salida a Internet, y el
# SMB entre las VMs de un mismo cliente, que viaja por la base— es entrega
# LOCAL al puente y lo enruta el nodo, no pasa por el hook de forward.
#
# Los nombres dependen de si la VM lleva `firewall=1` (el puerto en vmbr0 es
# `fwpr<vmid>p0`) o `firewall=0` (es `tap<vmid>i0`). Se cubren las cuatro
# combinaciones para que la flota pueda estar mezclada durante la transicion.
# El puente interno `fwbr<vmid>i0` de cada VM reenvia tap<->fwln, que no casa
# con ninguna regla: no se toca.
#
# `policy accept` a proposito: si algun nombre se me escapa, el trafico pasa en
# vez de cortarse. Una regla de aislamiento que se equivoca hacia "abierto" es
# un fallo; hacia "cerrado" es una averia de cliente.
#
# Idempotente: reconstruye su propia tabla y no toca el resto del cortafuegos.
set -u

nft delete table bridge nvxaisla 2>/dev/null
nft -f - <<'EOF'
table bridge nvxaisla {
    chain aisla {
        type filter hook forward priority filter; policy accept;

        # `counter` a proposito: en condiciones normales estas reglas NUNCA
        # deben casar, porque el /32 del invitado ya evita que lo intente. Un
        # contador que sube significa que alguien esta hablando con sus vecinas
        # por capa 2 — o una VM mal configurada, o alguien probando. Convierte
        # la regla en detector ademas de control, y cuesta nada.
        iifname "tap*"  oifname "tap*"  counter drop
        iifname "tap*"  oifname "fwpr*" counter drop
        iifname "fwpr*" oifname "tap*"  counter drop
        iifname "fwpr*" oifname "fwpr*" counter drop
    }
}
EOF

N=$(nft list chain bridge nvxaisla aisla 2>/dev/null | grep -c drop)
[ "$N" = "4" ] || { echo "nvx-aisla: esperaba 4 reglas, hay $N" >&2; exit 1; }
echo "nvx-aisla: aislamiento VM<->VM puesto en el puente ($N reglas)"
NVXEOF
chmod 755 /mnt/usr/local/sbin/nvx-aisla.sh

# ⚠️ DESPUES de nftables por el mismo motivo que nvx-mss: `flush ruleset`
# borraria la tabla. Y aqui el fallo seria peor de detectar: nada se rompe,
# solo deja de haber aislamiento, y eso no da sintomas hasta que se aprovecha.
cat > /mnt/etc/systemd/system/nvx-aisla.service <<'NVXEOF'
[Unit]
Description=NeuraVPS: aislamiento VM<->VM en el puente vmbr0
# ⚠️ NI Requires= NI Wants= sobre nftables.service: el 16-08-2026 un
# `enable --now` con Requires= arranco nftables —inactivo en los nodos— en los
# 227 a la vez, y su `flush ruleset` borro el clamp MSS de toda la flota.
# PartOf= repone la tabla si alguien reinicia nftables.
After=nftables.service network-online.target
PartOf=nftables.service
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/nvx-aisla.sh
Restart=on-failure
RestartSec=15s
StartLimitBurst=10
[Install]
WantedBy=multi-user.target
NVXEOF

# Aislamiento de CAPA 3 (vmbr0<->vmbr0). nvx-aisla corta VM<->VM por capa 2;
# esto cierra el atajo L3 (origen ajeno enrutado a la vecina por vmbr0).
# Nace en modo drop (canario de flota validado 18/09/2026). MODE por drop-in.
cat > /mnt/usr/local/sbin/nvx-aisla-l3.sh <<'NVXEOF'
#!/usr/bin/env bash
# D) Aislamiento de CAPA 3 en el nodo: descarta el reenvío vmbr0 -> vmbr0.
#
# QUE RESUELVE
# `nvx-aisla` (tabla bridge) corta el trafico VM<->VM directo por CAPA 2. Pero
# el cliente es Administrador y puede ponerse una direccion de ORIGEN ajena
# (fuera de 10.64/16 o del /64 de identidad); entonces el nodo, que tiene
# `ip_forward=1` y `send_redirects=1`, lo ENRUTA por capa 3 a la vecina del
# mismo nodo por vmbr0, saltandose la puerta de enlace y la base. La cadena
# forward del nodo esta vacia con `policy accept` y `cluster.fw` (policy_forward
# DROP) no se aplica porque no corre el backend nftables de proxmox-firewall.
# Medido el 18/09/2026: con origen 10.0.99.99 / 192.168.1.10 / 2001:db8::5 el
# nodo decide `dev vmbr0` hacia la vecina.
#
# QUE HACE
# Una tabla propia `inet nvxaisla3` con un hook forward que descarta
# `iifname "vmbr0" oifname "vmbr0"`. En operacion normal ese reenvio NO existe:
# la salida del invitado es vmbr0->tun, la entrada tun->vmbr0, y el SMB entre
# VMs del mismo cliente viaja por la base (tun->vmbr0 en la vuelta). Solo el
# atajo L3 entre vecinas es vmbr0->vmbr0.
#
# MODE=count (defecto en el canario): solo cuenta, NO descarta — para medir en
#            nodos vivos que no hay trafico legitimo vmbr0->vmbr0 antes de armar.
# MODE=drop: descarta (y cuenta).
#
# ⚠️ `policy accept` a proposito: si algo se escapa, pasa en vez de cortarse.
# ⚠️ La unidad va con After= + PartOf= nftables.service, NUNCA Requires=/Wants=
#    (la trampa del flush ruleset; ver nvx-aisla.service).
#
# Idempotente: reconstruye su propia tabla. Rollback: `nft delete table inet nvxaisla3`.
set -u
MODE=${MODE:-drop}
case "$MODE" in
  count) VERDICT="counter" ;;
  drop)  VERDICT="counter drop" ;;
  *) echo "nvx-aisla-l3: MODE debe ser count o drop" >&2; exit 2 ;;
esac

nft delete table inet nvxaisla3 2>/dev/null
nft -f - <<EOF
table inet nvxaisla3 {
    chain aisla3 {
        type filter hook forward priority filter; policy accept;
        # vmbr0 -> vmbr0 = atajo L3 entre vecinas del mismo nodo. En condiciones
        # normales NUNCA casa (todo va por el tunel a la base). Un contador que
        # sube = alguien enrutando a su vecina con origen ajeno.
        iifname "vmbr0" oifname "vmbr0" $VERDICT
    }
}
EOF

N=$(nft list chain inet nvxaisla3 aisla3 2>/dev/null | grep -c 'iifname "vmbr0" oifname "vmbr0"')
[ "$N" = "1" ] || { echo "nvx-aisla-l3: esperaba 1 regla, hay $N" >&2; exit 1; }
echo "nvx-aisla-l3: aislamiento L3 vmbr0<->vmbr0 puesto (modo $MODE)"
NVXEOF
chmod 755 /mnt/usr/local/sbin/nvx-aisla-l3.sh

cat > /mnt/etc/systemd/system/nvx-aisla-l3.service <<'NVXEOF'
[Unit]
Description=NeuraVPS: aislamiento L3 vmbr0<->vmbr0 en el nodo
# ⚠️ Mismo motivo que nvx-aisla.service: /etc/nftables.conf empieza por
# `flush ruleset`. NI Requires= NI Wants= sobre nftables.service (un enable
# arrancaria nftables inactivo y su flush borraria esta tabla y el clamp MSS
# en toda la flota, como el 16-08-2026). After= conserva el orden; PartOf=
# repone la tabla si alguien reinicia nftables.
After=nftables.service network-online.target
PartOf=nftables.service

[Service]
Type=oneshot
RemainAfterExit=yes
# MODE lo fija el operador por drop-in (Environment=MODE=count|drop); defecto drop.
ExecStart=/usr/local/sbin/nvx-aisla-l3.sh
Restart=on-failure
RestartSec=15s
StartLimitBurst=10

[Install]
WantedBy=multi-user.target
NVXEOF

# Guarda del /64 propio del nodo: un invitado con una IPv6 de ese /64 (modelo
# anterior a IDENT, o puesta a mano) quedaria accesible desde Internet sin pasar
# por las bases. Copia de base/snippets/nvx-node64.py (+ .service/.timer).
# Arranca en MODE=drop y SALIDA_MODE=drop (defecto del script, sin drop-in) A
# PROPOSITO: un nodo nuevo no tiene VMs heredadas y la flota ya esta en drop.
cat > /mnt/usr/local/sbin/nvx-node64.py <<'NVXEOF'
#!/usr/bin/env python3
# E) Guarda del /64 propio del NODO: corta la entrada directa desde Internet a
#    las VMs que conservan (o se ponen) una IPv6 del /64 del nodo.
#
# QUE RESUELVE
# Cada nodo tiene su /64 publico on-link en vmbr0 (::1/64 en el puente, ::2/128
# en la uplink). La IPv6 publica de las VMs ya NO sale de ahi: es el /64 de la
# BASE + vmid, que la base traduce a la IDENT (2a01:4f9:c01f:e::/64) y filtra
# (ipv6Enabled, rdp/ssh/samba, rdpguard, IPs de confianza, modo cerrado). Pero si
# un invitado conserva `<node64>::<vmid hex>` (modelo anterior a IDENT) o se pone
# a mano cualquier direccion del /64 del nodo (es Administrador), Internet llega
# DIRECTO por la uplink del nodo -> vmbr0 y se salta todo lo anterior. Caso real
# el 25/11/2026: VM1409 (nodo 0000061, ipv6Enabled=false) con 3389/445/22
# abiertos desde fuera por 2a01:4f9:3081:3cdd::581.
#
# QUE HACE
# Tabla `inet nvxnode64`, hook FORWARD (nunca input: la ::2 y la ::1 del host,
# y el SSH bases->nodo, no pasan por aqui). Lo que se reenvia hacia vmbr0 con
# destino en el /64 del nodo solo pasa si:
#   - nv-excl: el destino es la direccion derivada (<node64>::<vmid hex>) de una
#     VM excluida (ipv6Enabled=true, /etc/neuravps/node64-guard-allow-vmids) QUE
#     RESIDE EN ESTE NODO; y la tabla `bridge nvxnode64b` la entrega SOLO al
#     puerto de esa VM (tap<vmid>iN / fwpr<vmid>pN): una vecina que se ponga esa
#     direccion no se beneficia.
#   - nv-infra: el origen es una direccion de HOST de la infraestructura: ::1 y
#     ::2 de cada prefijo <=/64 de [IPSET base] y de hosts-ipv6 en cluster.fw.
#     Nunca el /64 entero: el de las bases es tambien el SNAT de salida de los
#     clientes (base/64 + sufijo de la VM, vmid >= 100 => sufijo >= ::64) y el de
#     los nodos incluye invitados.
#   - nv-infra-tun: prefijos mas largos que /64 de [IPSET base] (el transito
#     /112 de los tuneles), y solo si entra por un tun-*.
#   - nv-est / nv-rel: respuesta a una conexion que inicio la VM (ct direction
#     reply + established) o ICMPv6 relacionado (PMTU, errores). Una conexion
#     ENTRANTE ya abierta antes de armar no se conserva.
# Lo demas: nv-final, descarta (MODE=drop) o solo cuenta + log limitado
# (MODE=count).
#
# SALIDA (desde el 25/11/2026): lo que un invitado envia desde vmbr0 hacia fuera
# con ORIGEN en el /64 del nodo sale por la uplink del nodo, saltandose las
# bases (pools de salida, «Internet apagado»): la regla de politica 100 solo
# lleva a la base el origen IDENT. Con SALIDA_MODE=drop solo pasan las
# respuestas a lo que la entrada ya permite (nv-salida-resp/-rel); lo demas se
# rechaza: TCP con RST (nv-salida) y el resto con ICMPv6 policy-fail
# (nv-salida-otro), para que el invitado no espere un timeout y use su IDENT o
# IPv4, que si van por las bases. Con SALIDA_MODE=count solo se cuentan los
# paquetes en estado new (incluye retransmisiones; no son conexiones distintas)
# con log limitado "nvx-node64 out:". El trafico del propio
# host (::2, ::1) no es forward y no pasa por aqui.
#
# nv-spoof: descarta lo que un invitado envia por vmbr0 con ORIGEN en las
# direcciones reservadas de la IDENT (::1, ::2 y el transito /112). La base hace
# `snat prefix` de la IDENT a su /64 conservando el sufijo, asi que un invitado
# con IDENT ::2 saldria a Internet como la propia base (::2) y pasaria por
# nv-infra en cualquier nodo. Ninguna VM usa esas direcciones (vmid >= 100).
#
# Reconciliable: lo lanza un timer cada 5 min, con cerrojo. Solo reconstruye las
# tablas (una transaccion nft atomica) si el conjunto calculado cambia o si la
# estructura viva no es la esperada (un `flush ruleset`, un reinicio), asi que
# los contadores se conservan. Ante un ERROR leyendo el estado (ip, cluster.fw,
# lista de excluidas) NO toca lo que haya puesto y sale con error. Si vmbr0
# existe y no tiene /64 propio (Kademar, con el marcador SIN64), pone la tabla
# con node64 vacio: solo actua nv-spoof.
#
#   nvx-node64.py            aplica (MODE y SALIDA_MODE del entorno; defecto drop;
#                            SALIDA_MODE sin definir = MODE)
#   nvx-node64.py --mirar    estado en una linea KEY=VALOR
#   nvx-node64.py --quitar   borra las tablas (marcha atras inmediata)
#
# ⚠️ `policy accept` a proposito y sin tocar otras tablas: un `accept` aqui no
#    anula nvxaisla3 ni nada mas; solo los `drop` son efectivos.
import fcntl
import ipaddress
import json
import os
import re
import subprocess
import sys

TABLE = "nvxnode64"
BTABLE = "nvxnode64b"
IDENT = ipaddress.ip_network("2a01:4f9:c01f:e::/64")
# Rutas sobreescribibles solo para la prueba en netns (test-node64-netns.py).
CLUSTER_FW = os.environ.get("NVX_NODE64_CLUSTER_FW", "/etc/pve/firewall/cluster.fw")
EXCL_FILE = os.environ.get("NVX_NODE64_EXCL", "/etc/neuravps/node64-guard-allow-vmids")
QEMU_DIR = os.environ.get("NVX_NODE64_QEMU_DIR", "/etc/pve/local/qemu-server")
STATE = os.environ.get("NVX_NODE64_STATE", "/run/nvx-node64.nft")
# Marcador persistente: este nodo NO tiene /64 propio en vmbr0 (Kademar). Sin el,
# un vmbr0 sin /64 es un error y la guarda vigente se conserva.
SIN64 = os.environ.get("NVX_NODE64_SIN64", "/etc/neuravps/node64-guard-sin64")
IDENT_RESERVADAS = ["2a01:4f9:c01f:e::1", "2a01:4f9:c01f:e::2", "2a01:4f9:c01f:e:ffff::/112"]
LOCK = STATE + ".lock"
# Solo si NO hay tabla puesta y cluster.fw no se puede leer (primer arranque sin
# pmxcfs): las bases vigentes (25/11/2026). Con tabla puesta, un fallo de lectura
# conserva la tabla.
BASE_FALLBACK = [
    "2a01:4f8:2b01:124::/64",   # BASE 0 (FSN)
    "2a01:4f9:2a:2d56::/64",    # BASE 1 (HEL)
    "2a01:4f8:fff2:95::/64",    # VIP FSN
    "2a01:4f9:fff1:5f::/64",    # VIP HEL
    "2a01:4f9:c01f:e:ffff::/112",  # transito de los tuneles base<->nodo
]


class Fallo(Exception):
    pass


def sh(*cmd, inp=None):
    return subprocess.run(cmd, input=inp, capture_output=True, text=True)


def node64_prefixes():
    """Lista de /64 propios de vmbr0. [] = vmbr0 existe sin /64. Fallo = no se sabe."""
    r = sh("ip", "-6", "-j", "addr", "show", "dev", "vmbr0")
    if r.returncode != 0:
        raise Fallo(f"ip addr vmbr0: {r.stderr.strip()[:120] or r.returncode}")
    try:
        links = json.loads(r.stdout)
    except ValueError as e:
        raise Fallo(f"ip -j ilegible: {e}")
    if not links:
        raise Fallo("vmbr0 no existe")
    out = []
    for link in links:
        for a in link.get("addr_info", []):
            if a.get("family") != "inet6" or a.get("scope") != "global" or a.get("prefixlen") != 64:
                continue
            net = ipaddress.ip_network(f"{a['local']}/64", strict=False)
            if net.overlaps(IDENT) or net in out:
                continue
            out.append(net)
    return out


def ipsets():
    """{nombre: [red IPv6]} de cluster.fw. Fallo si no se puede leer o no hay base."""
    sets, cur = {}, None
    try:
        text = open(CLUSTER_FW, encoding="utf-8", errors="replace").read()
    except OSError as e:
        raise Fallo(f"cluster.fw: {e}")
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("["):
            low = line.lower()
            cur = low[len("[ipset "):-1].strip() if low.startswith("[ipset ") else None
            if cur is not None:
                sets.setdefault(cur, [])
            continue
        if cur is None:
            continue
        tok = line.split()[0]
        if tok.startswith("!"):
            continue  # exclusion dentro del ipset: nunca se convierte en permiso
        try:
            net = ipaddress.ip_network(tok, strict=False)
        except ValueError:
            continue
        if net.version == 6:
            sets[cur].append(net)
    if not sets.get("base"):
        raise Fallo("cluster.fw sin [IPSET base] IPv6")
    return sets


def _hosts(net):
    if net.prefixlen == 128:
        return [net]
    return [ipaddress.ip_network(net.network_address + 1),
            ipaddress.ip_network(net.network_address + 2)]


def infra_nets(sets):
    """(direcciones de host /128 de la infraestructura, prefijos solo-por-tunel)."""
    hosts, tun = [], []
    for n in sets.get("base", []) + sets.get("hosts-ipv6", []):
        if n.prefixlen <= 64 or n.prefixlen == 128:
            hosts += _hosts(n)
        elif n in sets.get("base", []):
            tun.append(n)
    dedup = lambda xs: list(dict.fromkeys(xs))
    return dedup(hosts), dedup(tun)


def excl_vms(hay_tabla=False):
    """{vmid: [puertos del puente]} de las excluidas QUE RESIDEN aqui."""
    try:
        lines = open(EXCL_FILE).read().split()
    except FileNotFoundError:
        if hay_tabla:  # la lista la escriben install.sh y el despliegue: si falta, algo va mal
            raise Fallo(f"falta {EXCL_FILE}")
        return {}
    except OSError as e:
        raise Fallo(f"lista de excluidas: {e}")
    out = {}
    for x in lines:
        if not (x.isdigit() and 100 <= int(x) <= 999999):
            continue
        v = int(x)
        try:
            conf = open(os.path.join(QEMU_DIR, f"{v}.conf")).read()
        except FileNotFoundError:
            continue  # no reside en este nodo
        except OSError as e:
            raise Fallo(f"config de {v}: {e}")
        conf = conf.split("\n[", 1)[0]  # sin snapshots
        idx = sorted({int(m) for m in re.findall(r"^net(\d+):", conf, re.M)})
        ports = [p for i in idx for p in (f"tap{v}i{i}", f"fwpr{v}p{i}")]
        if ports:
            out[v] = ports
    return out


def ruleset(mode, p64, infra, infra_tun, excl, smode=None):
    smode = smode or mode
    final = "counter drop" if mode == "drop" else \
        'counter limit rate 6/minute log prefix "nvx-node64 in: " level info'
    ajena = "counter drop" if mode == "drop" else "counter"
    spoof = ajena
    if smode == "drop":
        sal_tcp = "meta l4proto tcp counter reject with tcp reset"
        sal_otro = "counter reject with icmpv6 type policy-fail"
    else:
        sal_tcp = ('meta l4proto tcp ct state new counter '
                   'limit rate 6/minute log prefix "nvx-node64 out: " level info')
        sal_otro = ('meta l4proto != tcp ct state new counter '
                    'limit rate 6/minute log prefix "nvx-node64 out: " level info')
    el = lambda xs: f"elements = {{ {', '.join(xs)} }}" if xs else ""
    pref = [str(n) for n in p64]
    ex_addr, ex_own = [], []
    for n in p64:
        for v, ports in sorted(excl.items()):
            a = str(n.network_address + v)
            ex_addr.append(a)
            ex_own += [f'{a} . "{p}"' for p in ports]
    return f"""table inet {TABLE}
delete table inet {TABLE}
table bridge {BTABLE}
delete table bridge {BTABLE}
table inet {TABLE} {{
    comment "nvx-node64 modo={mode} salida={smode}"
    set node64 {{ type ipv6_addr; flags interval; {el(pref)} }}
    set infra6 {{ type ipv6_addr; {el([str(n.network_address) for n in infra])} }}
    set infra6tun {{ type ipv6_addr; flags interval; auto-merge; {el([str(n) for n in infra_tun])} }}
    set excl6 {{ type ipv6_addr; {el(ex_addr)} }}
    set ident_resv {{ type ipv6_addr; flags interval; elements = {{ {', '.join(IDENT_RESERVADAS)} }} }}
    chain guarda {{
        type filter hook forward priority filter; policy accept;
        iifname "vmbr0" ip6 saddr @ident_resv {spoof} comment "nv-spoof"
        oifname "vmbr0" ip6 daddr @node64 jump entrada
        iifname "vmbr0" oifname != "vmbr0" ip6 saddr @node64 jump salida64
    }}
    chain salida64 {{
        ct direction reply counter accept comment "nv-salida-resp"
        ct state related counter accept comment "nv-salida-rel"
        {sal_tcp} comment "nv-salida"
        {sal_otro} comment "nv-salida-otro"
    }}
    chain entrada {{
        ip6 daddr @excl6 counter accept comment "nv-excl"
        ip6 saddr @infra6 counter accept comment "nv-infra"
        iifname "tun-*" ip6 saddr @infra6tun counter accept comment "nv-infra-tun"
        ct direction reply ct state established counter accept comment "nv-est"
        ct state related counter accept comment "nv-rel"
        {final} comment "nv-final"
    }}
}}
table bridge {BTABLE} {{
    comment "nvx-node64 modo={mode} salida={smode}"
    set excl6 {{ type ipv6_addr; {el(ex_addr)} }}
    set excl_own {{ type ipv6_addr . ifname; {el(ex_own)} }}
    chain salida {{
        type filter hook output priority filter; policy accept;
        ip6 daddr @excl6 ip6 daddr . oifname != @excl_own {ajena} comment "nv-excl-ajena"
    }}
}}
"""


ESPERADAS = {"nv-spoof", "nv-salida", "nv-salida-resp", "nv-salida-rel", "nv-salida-otro", "nv-excl", "nv-infra", "nv-infra-tun", "nv-est", "nv-rel", "nv-final"}


def estado():
    """(modo, {comentario: paquetes}, ok_estructura) o None si no hay tabla inet."""
    r = sh("nft", "-j", "list", "table", "inet", TABLE)
    if r.returncode != 0:
        return None
    c, mode, jumps = {}, "?", set()
    for o in json.loads(r.stdout).get("nftables", []):
        t = o.get("table")
        if t and "comment" in t:
            mode = t["comment"].split("modo=")[-1]
        rule = o.get("rule")
        if not rule:
            continue
        for e in rule.get("expr", []):
            if "jump" in e:
                jumps.add(e["jump"].get("target"))
            if "counter" in e and "comment" in rule:
                c[rule["comment"]] = e["counter"]["packets"]
    rb = sh("nft", "-j", "list", "table", "bridge", BTABLE)
    if rb.returncode == 0:
        for o in json.loads(rb.stdout).get("nftables", []):
            rule = o.get("rule")
            if rule and "comment" in rule:
                for e in rule.get("expr", []):
                    if "counter" in e:
                        c[rule["comment"]] = e["counter"]["packets"]
    ok = {"entrada", "salida64"} <= jumps and ESPERADAS <= set(c) and "nv-excl-ajena" in c
    return mode, c, ok, set64()


def set64():
    """Prefijos que la tabla viva guarda de verdad (conjunto node64)."""
    r = sh("nft", "-j", "list", "set", "inet", TABLE, "node64")
    out = set()
    if r.returncode != 0:
        return out
    for o in json.loads(r.stdout).get("nftables", []):
        for e in (o.get("set") or {}).get("elem", []) or []:
            e = e.get("elem", {}).get("val", e) if isinstance(e, dict) and "elem" in e else e
            if isinstance(e, dict) and "prefix" in e:
                out.add(f"{e['prefix']['addr']}/{e['prefix']['len']}")
            elif isinstance(e, str):
                out.add(e)
    return out


def unit(prop, name):
    r = sh("systemctl", prop, name)
    return (r.stdout.strip() or "?").split()[0]


def mirar():
    try:
        vivos = node64_prefixes()
        p64 = ",".join(map(str, vivos)) or "-"
    except Fallo:
        vivos, p64 = None, "error"
    st = estado()
    tail = (f"TIMER={unit('is-enabled', 'nvx-node64.timer')} "
            f"TIMERACT={unit('is-active', 'nvx-node64.timer')} "
            f"SERVICIO={unit('is-enabled', 'nvx-node64.service')} "
            f"ULTIMA={sh('systemctl', 'show', '-p', 'Result', '--value', 'nvx-node64.service').stdout.strip() or '?'}")
    if st is None:
        br = "si" if sh("nft", "list", "table", "bridge", BTABLE).returncode == 0 else "no"
        print(f"TABLA=no BR={br} NODE64={p64} {tail}")
        return
    mode, c, ok, s64 = st
    mode, _, smode = mode.partition(" salida=")
    n64ok = "si" if vivos is not None and s64 == {str(n) for n in vivos} else "no"
    print(f"TABLA={'si' if ok else 'incompleta'} MODO={mode} MODOSAL={smode or '?'} NODE64={p64} N64OK={n64ok} SPOOF={c.get('nv-spoof', 0)} "
          f"EXCL={c.get('nv-excl', 0)} AJENA={c.get('nv-excl-ajena', 0)} "
          f"INFRA={c.get('nv-infra', 0) + c.get('nv-infra-tun', 0)} "
          f"EST={c.get('nv-est', 0) + c.get('nv-rel', 0)} FINAL={c.get('nv-final', 0)} "
          f"SALIDA={c.get('nv-salida', 0) + c.get('nv-salida-otro', 0)} "
          f"SALRESP={c.get('nv-salida-resp', 0) + c.get('nv-salida-rel', 0)} {tail}")


def quitar():
    sh("nft", "delete", "table", "inet", TABLE)
    sh("nft", "delete", "table", "bridge", BTABLE)
    try:
        os.unlink(STATE)
    except OSError:
        pass
    print("nvx-node64: tablas quitadas")


def aplicar(mode, smode):
    tag = f"{mode} salida={smode}"
    st = estado()
    p64 = node64_prefixes()          # Fallo => no se toca nada
    if not p64 and not os.path.exists(SIN64):
        raise Fallo(f"vmbr0 sin /64 propio y sin el marcador {SIN64}")
    # Sin /64 (Kademar, marcado): la tabla va igual, con node64 vacio. La entrada
    # no tiene nada que guardar, pero nv-spoof si (el nodo lleva IDENT a la base).
    try:
        sets = ipsets()
    except Fallo:
        if st is not None:
            raise                    # conserva la tabla puesta
        sets = {"base": [ipaddress.ip_network(x) for x in BASE_FALLBACK]}
    infra, infra_tun = infra_nets(sets)
    text = ruleset(mode, p64, infra, infra_tun, excl_vms(st is not None), smode)
    try:
        prev = open(STATE).read()
    except OSError:
        prev = None
    if st is not None and st[2] and st[0] == tag and prev == text \
            and st[3] == {str(n) for n in p64}:
        return 0
    r = sh("nft", "-f", "-", inp=text)
    if r.returncode != 0:
        raise Fallo(f"nft: {r.stderr.strip()[:300]}")
    st = estado()
    if st is None or not st[2] or st[0] != tag or st[3] != {str(n) for n in p64}:
        raise Fallo("la tabla no quedo como se esperaba")
    with open(STATE + ".tmp", "w") as f:
        f.write(text)
    os.replace(STATE + ".tmp", STATE)
    print(f"nvx-node64: guarda puesta (modo {mode}, salida {smode}) en {', '.join(map(str, p64)) or 'ningun /64 (solo nv-spoof)'}")
    return 0


def main():
    if "--mirar" in sys.argv:
        mirar()
        return 0
    mode = os.environ.get("MODE", "drop")
    smode = os.environ.get("SALIDA_MODE") or mode
    if "--quitar" not in sys.argv and (mode not in ("count", "drop") or smode not in ("count", "drop")):
        print("nvx-node64: MODE y SALIDA_MODE deben ser count o drop", file=sys.stderr)
        return 2
    with open(LOCK, "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        if "--quitar" in sys.argv:
            quitar()
            return 0
        try:
            return aplicar(mode, smode)
        except Fallo as e:
            print(f"nvx-node64: ERROR, no se cambia nada: {e}", file=sys.stderr)
            return 1


if __name__ == "__main__":
    sys.exit(main())
NVXEOF
chmod 755 /mnt/usr/local/sbin/nvx-node64.py
mkdir -p /mnt/etc/neuravps
# ipv6Enabled=true el 25/11/2026; ver scripts/despliega-node64.py (EXCLUIR_DEFECTO).
printf '%s\n' 520 1306 1712 1713 > /mnt/etc/neuravps/node64-guard-allow-vmids

cat > /mnt/etc/systemd/system/nvx-node64.service <<'NVXEOF'
[Unit]
Description=NeuraVPS: guarda del /64 propio del nodo (entrada directa a VMs)
# ⚠️ Mismo motivo que nvx-aisla.service: /etc/nftables.conf empieza por
# `flush ruleset`. NI Requires= NI Wants= sobre nftables.service. After= conserva
# el orden; el timer repone la tabla si un flush la borra (<= 5 min) y PartOf=
# la repone si alguien reinicia nftables mientras corre.
After=nftables.service network-online.target pve-firewall.service
PartOf=nftables.service

[Service]
Type=oneshot
# MODE lo fija el operador por drop-in (Environment=MODE=count|drop); defecto drop.
ExecStart=/usr/bin/python3 /usr/local/sbin/nvx-node64.py

[Install]
WantedBy=multi-user.target
NVXEOF

cat > /mnt/etc/systemd/system/nvx-node64.timer <<'NVXEOF'
[Unit]
Description=NeuraVPS: reconcilia la guarda del /64 propio del nodo

[Timer]
OnBootSec=45s
OnUnitActiveSec=5min
AccuracySec=30s

[Install]
WantedBy=timers.target
NVXEOF

# Guarda IPv4 anti-suplantacion 10.64 (bridge nvxspoof4): un invitado con el origen
# de OTRA VM del nodo saldria por la base con su IP. Copia de
# base/snippets/nvx-spoof4.py (+ .service/.timer); doc: base/docs/spoof4-guard.md.
# Arranca en MODE=drop SIN drop-in (defecto del script, igual que nvx-node64) A
# PROPOSITO: un nodo nuevo no tiene VMs heredadas ni nada que contar, y el set
# own4 es estatico (cubre cualquier vmid). Para count: drop-in
# /etc/systemd/system/nvx-spoof4.service.d/mode.conf con Environment=MODE=count.
cat > /mnt/usr/local/sbin/nvx-spoof4.py <<'NVXEOF'
#!/usr/bin/env python3
"""nvx-spoof4: guarda IPv4 anti-suplantación en un NODO (modo COUNT o DROP).

POR QUE. Un invitado puede salir con el origen 10.64.x.y de OTRA VM de su
mismo nodo: el cortafuegos de PVE no filtra (NIC firewall=0, sin ipfilter),
rp_filter es laxo con 10.64/16 conectado en vmbr0 y ebtables acepta IPv4. La
base hace SNAT por IPv4 privada (pools, IP dedicada, general), asi que ese
invitado podria salir con la IP de su vecina. Detalle y evidencia:
base/docs/spoof4-guard.md.

QUE. Tabla `bridge nvxspoof4`, hook prerouting priority -300, con un set
ESTATICO `own4` = "tap<vmid>i<n>" . 10.64.<vmid//256>.<vmid%256> para todos los
vmid 100-9999 y NIC i0-i3 (39.600 elementos; la regla de
functions/_compute_vm_ipv4). No depende de que VMs hay en el nodo: migraciones,
restauraciones y altas quedan cubiertas desde el primer paquete.
Solo mira origenes 10.64.0.0/16 que entran por un tap (IPv4 y emisor ARP):
DHCP 0.0.0.0, APIPA, 10.0/16 e IPv6 no se tocan.

MODO COUNT: NO descarta nada. Cuenta, y
apunta en los sets dinamicos `hit4`/`hitarp` cada par tap . IP que habria
caido, con su propio contador (caducan a las 26 h). `nv-spoof4-total` cuenta
TODO el 10.64 que entra por un tap (control positivo: demuestra que la cadena
evalua el trafico de las VMs; añadida el 03/12 en los 3 pilotos).
MODO DROP (OK de Ivan 03/12, plan acelerado): las mismas dos reglas con
`drop`; el par se sigue apuntando en hit4/hitarp y contando. El total va
PRIMERO, asi que tambien cuenta lo que luego cae. `--mode count|drop` cambia
SOLO las reglas de la cadena en una transaccion (flush chain + reglas),
validada antes con nft -c: own4, hit4 y hitarp (y sus contadores) se quedan.
Marcha atras: `--mode count` o `--remove`.

PERSISTENCIA (03/12): `--ensure` + nvx-spoof4.service/.timer (patron de nvx-node64).
`--ensure` lee MODE del entorno (count|drop; defecto drop; otro valor = error, sin
tocar nada) y reconcilia: tabla ausente -> la carga ya en MODE (una transaccion,
validada con nft -c); presente en el mismo modo -> NO HACE NADA (sets y contadores
sobreviven); presente en el otro modo -> mismo camino que --mode. Idempotente: el
timer lo corre cada 5 min y repone la tabla tras un `flush ruleset`. El script se
instala en /usr/local/sbin/nvx-spoof4.py; MODE lo fija un drop-in del servicio.
Sin --ensure no se persiste nada: --apply-count / --mode siguen siendo manuales.

Uso (en el nodo, como root):
    nvx-spoof4.py                 SIMULACRO: genera la tabla y la valida con nft -c
    nvx-spoof4.py --apply-count   carga la tabla en modo count (una transaccion)
    nvx-spoof4.py --mode drop     tabla presente: pasa sus reglas a drop (una transaccion)
    nvx-spoof4.py --mode count    tabla presente: vuelve a count (marcha atras)
    nvx-spoof4.py --ensure        reconcilia con MODE=count|drop del entorno (defecto drop)
    nvx-spoof4.py --mirar         estado en UNA linea KEY=VALOR (TABLA, MODO, SPOOF, ARP, TOTAL, ...)
    nvx-spoof4.py estado          contadores y pares tap . IP contados
    nvx-spoof4.py volcar FICHERO  como estado, a un fichero (para el temporizador)
    nvx-spoof4.py --remove        nft delete table bridge nvxspoof4
"""
from __future__ import annotations

import fcntl
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone

TABLE = "nvxspoof4"
VMID_MIN, VMID_MAX, NICS = 100, 9999, 4


def vm_ipv4(vmid: int) -> str:
    return f"10.64.{vmid // 256}.{vmid % 256}"


def own_elements() -> list[str]:
    return [f'"tap{v}i{n}" . {vm_ipv4(v)}'
            for v in range(VMID_MIN, VMID_MAX + 1) for n in range(NICS)]


def rules(mode: str) -> list[str]:
    """The chain's rules. Total first: it also counts what a drop rule then
    drops. The per-pair rules end in `drop` only in drop mode."""
    act = " drop" if mode == "drop" else ""
    return [
        'iifname "tap*" ether type ip ip saddr 10.64.0.0/16 counter comment "nv-spoof4-total"',
        'iifname "tap*" ether type ip ip saddr 10.64.0.0/16 iifname . ip saddr != @own4 '
        f'add @hit4 {{ iifname . ip saddr }} counter{act} comment "nv-spoof4"',
        'iifname "tap*" ether type arp arp saddr ip 10.64.0.0/16 iifname . arp saddr ip != @own4 '
        f'add @hitarp {{ iifname . arp saddr ip }} counter{act} comment "nv-spoof4-arp"',
    ]


def render_mode(mode: str) -> str:
    """One transaction that swaps the chain's rules on a loaded table."""
    return f"flush chain bridge {TABLE} pre\n" + "".join(
        f"add rule bridge {TABLE} pre {r}\n" for r in rules(mode))


def current_mode(out: str) -> str:
    body = re.sub(r'comment "[^"]*"', "", out)
    return "drop" if re.search(r"\bdrop\b", body) else "count"


def render(stamp: str, mode: str = "count") -> str:
    """The whole table, loaded directly in `mode` (count|drop)."""
    if mode not in ("count", "drop"):
        raise ValueError(f"modo invalido: {mode}")
    desc = "(descarta)" if mode == "drop" else "(sin drop)"
    els = ",\n        ".join(own_elements())
    chain = "\n        ".join(rules(mode))
    return f"""table bridge {TABLE} {{
    comment "nvx-spoof4 modo={mode} {desc} desde {stamp}"
    set own4 {{
        type ifname . ipv4_addr
        size 65536
        elements = {{ {els} }}
    }}
    set hit4 {{
        type ifname . ipv4_addr
        size 65536
        flags dynamic,timeout
        timeout 26h
        counter
    }}
    set hitarp {{
        type ifname . ipv4_addr
        size 65536
        flags dynamic,timeout
        timeout 26h
        counter
    }}
    chain pre {{
        type filter hook prerouting priority -300; policy accept;
        {chain}
    }}
}}
"""


def sh(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, input=stdin, capture_output=True, text=True)


def table_exists() -> bool:
    return sh("nft", "list", "table", "bridge", TABLE).returncode == 0


def check(text: str) -> None:  # nft -c against the live ruleset
    fd, path = tempfile.mkstemp(prefix="nvxspoof4.", suffix=".nft")
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    r = sh("nft", "-c", "-f", path)
    os.unlink(path)
    if r.returncode != 0:
        sys.exit(f"ABORTO: nft -c rechaza la tabla (no se ha tocado nada):\n{r.stderr}")


def estado() -> str:
    if not table_exists():
        return "TABLA=ausente\n"
    out = sh("nft", "list", "table", "bridge", TABLE).stdout
    lines = [f"TABLA=presente {datetime.now(timezone.utc).isoformat()}"]
    m = re.search(r'comment "([^"]+)"', out)
    lines.append(f"MODO={current_mode(out)} (reglas)  CARGA={m.group(1) if m else '?'}")
    for tag in ("nv-spoof4", "nv-spoof4-arp", "nv-spoof4-total"):
        c = re.search(r'counter packets (\d+) bytes (\d+) (?:drop )?comment "' + re.escape(tag) + '"', out)
        lines.append(f"{tag}: paquetes={c.group(1) if c else '?'} bytes={c.group(2) if c else '?'}")
    for name in ("hit4", "hitarp"):
        s = sh("nft", "list", "set", "bridge", TABLE, name).stdout
        hits = re.findall(r'"([^"]+)" \. ([0-9.]+) counter packets (\d+) bytes (\d+)', s)
        lines.append(f"{name}: {len(hits)} par(es) tap . IP")
        for tap, ip, pk, by in sorted(hits, key=lambda h: -int(h[2])):
            lines.append(f"  {tap} . {ip}  paquetes={pk} bytes={by}")
    return "\n".join(lines) + "\n"


def switch_mode(mode: str) -> None:
    """Swap the chain's rules on the loaded table (one transaction, nft -c first)."""
    text = render_mode(mode)
    check(text)
    r = sh("nft", "-f", "-", stdin=text)
    if r.returncode != 0:
        sys.exit(f"ABORTO al cambiar de modo (transaccion atomica, sigue como estaba): {r.stderr.strip()}")
    now = current_mode(sh("nft", "list", "table", "bridge", TABLE).stdout)
    if now != mode:
        sys.exit(f"ABORTO: tras el cambio el modo es {now}, no {mode}")


def ensure(mode: str) -> int:
    """Reconcile the live table with `mode`. Idempotent; never touches a table
    that is already right (counters and sets survive)."""
    if mode not in ("count", "drop"):
        print("nvx-spoof4: MODE debe ser count o drop", file=sys.stderr)
        return 2
    with open(os.environ.get("NVX_SPOOF4_LOCK", "/run/nvx-spoof4.lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _ensure_locked(mode)


def _ensure_locked(mode: str) -> int:
    if not table_exists():
        text = render(datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ"), mode)
        check(text)
        r = sh("nft", "-f", "-", stdin=text)
        if r.returncode != 0:
            print(f"nvx-spoof4: ERROR al cargar (transaccion atomica, no quedo nada): {r.stderr.strip()}",
                  file=sys.stderr)
            return 1
        print(f"nvx-spoof4: tabla repuesta en modo {mode}")
        return 0
    out = sh("nft", "list", "table", "bridge", TABLE).stdout
    have = current_mode(out)
    complete = all(f'comment "{t}"' in out for t in ("nv-spoof4-total", "nv-spoof4", "nv-spoof4-arp"))
    if have == mode and complete:
        return 0
    if not complete:
        # A `flush chain` (or a hand edit) left the table without all its rules:
        # put them back in MODE (sets and pair counters stay).
        switch_mode(mode)
        print(f"nvx-spoof4: reglas incompletas repuestas en modo {mode}")
        return 0
    switch_mode(mode)
    print(f"nvx-spoof4: modo {have} -> {mode} (sets y contadores conservados)")
    return 0


def unit(prop: str, name: str) -> str:
    out = sh("systemctl", prop, name).stdout.strip()
    return out.split()[0] if out else "?"


def mirar() -> str:
    tail = (f"SERVICIO={unit('is-enabled', 'nvx-spoof4.service')} "
            f"TIMER={unit('is-enabled', 'nvx-spoof4.timer')}")
    if not table_exists():
        return f"TABLA=no MODO=- SPOOF=0 ARP=0 TOTAL=0 PARES4=0 PARESARP=0 {tail}"
    out = sh("nft", "list", "table", "bridge", TABLE).stdout

    def pk(tag: str) -> str:
        c = re.search(r'counter packets (\d+) bytes \d+ (?:drop )?comment "' + re.escape(tag) + '"', out)
        return c.group(1) if c else "?"

    def pares(name: str) -> int:
        s = sh("nft", "list", "set", "bridge", TABLE, name).stdout
        return len(re.findall(r'"[^"]+" \. [0-9.]+ counter packets', s))

    return (f"TABLA=si MODO={current_mode(out)} SPOOF={pk('nv-spoof4')} ARP={pk('nv-spoof4-arp')} "
            f"TOTAL={pk('nv-spoof4-total')} PARES4={pares('hit4')} PARESARP={pares('hitarp')} {tail}")


def main() -> None:
    args = sys.argv[1:]
    if args[:1] == ["estado"]:
        print(estado(), end="")
        return
    if args[:1] == ["volcar"] and len(args) == 2:
        with open(args[1], "w") as fh:
            fh.write(estado())
            fh.write("\n--- tabla completa (sin own4) ---\n")
            full = sh("nft", "list", "table", "bridge", TABLE).stdout
            fh.write(re.sub(r"set own4 \{.*?\n\t\}\n", "set own4 { ... }\n", full, flags=re.S))
        print(f"volcado en {args[1]}")
        return
    if args[:1] == ["--mirar"]:
        print(mirar())
        return
    if args[:1] == ["--ensure"]:
        sys.exit(ensure(os.environ.get("MODE", "drop")))
    if args[:1] == ["--remove"]:
        if not table_exists():
            print("tabla ausente: nada que quitar")
            return
        r = sh("nft", "delete", "table", "bridge", TABLE)
        if r.returncode != 0:
            sys.exit(f"ABORTO: {r.stderr.strip()}")
        print("tabla bridge nvxspoof4 quitada")
        return
    if args[:1] == ["--mode"]:
        if len(args) != 2 or args[1] not in ("count", "drop"):
            sys.exit("uso: --mode count|drop")
        if not table_exists():
            sys.exit("ABORTO: tabla ausente; primero --apply-count")
        switch_mode(args[1])
        print(f"modo {args[1]} aplicado (sets y contadores de pares conservados, sin persistir)")
        print(estado(), end="")
        return
    if any(a in ("--apply-drop", "drop", "--drop") for a in args):
        sys.exit("uso: --apply-count para cargar; --mode drop para pasar a drop")
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    text = render(stamp)
    check(text)
    print(f"tabla validada con nft -c ({len(own_elements())} elementos en own4, modo count)")
    if args[:1] != ["--apply-count"]:
        print("SIMULACRO: nada aplicado (--apply-count)")
        return
    if table_exists():
        print("ya presente: no se recarga (los contadores siguen). Para empezar de cero: --remove")
        return
    r = sh("nft", "-f", "-", stdin=text)
    if r.returncode != 0:
        sys.exit(f"ABORTO al cargar (transaccion atomica, no quedo nada): {r.stderr.strip()}")
    print("cargada en modo COUNT (sin drop, sin persistir)")
    print(estado(), end="")


if __name__ == "__main__":
    main()
NVXEOF
chmod 755 /mnt/usr/local/sbin/nvx-spoof4.py

cat > /mnt/etc/systemd/system/nvx-spoof4.service <<'NVXEOF'
[Unit]
Description=NeuraVPS: guarda IPv4 anti-suplantacion 10.64 de los invitados (bridge nvxspoof4)
# ⚠️ Mismo motivo que nvx-node64.service: /etc/nftables.conf empieza por
# `flush ruleset`. NI Requires= NI Wants= sobre nftables.service. After= conserva
# el orden; el timer repone la tabla si un flush la borra (<= 5 min) y PartOf=
# la repone si alguien reinicia nftables mientras corre.
After=nftables.service network-online.target pve-firewall.service
PartOf=nftables.service

[Service]
Type=oneshot
# MODE lo fija el operador por drop-in (Environment=MODE=count|drop); defecto drop.
ExecStart=/usr/bin/python3 /usr/local/sbin/nvx-spoof4.py --ensure

[Install]
WantedBy=multi-user.target
NVXEOF

cat > /mnt/etc/systemd/system/nvx-spoof4.timer <<'NVXEOF'
[Unit]
Description=NeuraVPS: reconcilia la guarda IPv4 anti-suplantacion 10.64

[Timer]
OnBootSec=45s
OnUnitActiveSec=5min
AccuracySec=30s

[Install]
WantedBy=timers.target
NVXEOF

cat > /mnt/etc/systemd/system/neuravps-tunnel-probe.service <<'NVXEOF'
[Unit]
Description=NeuraVPS: sondeo del tunel activo del nodo
After=neuravps-tunnels.service
[Service]
Type=oneshot
ExecStart=/usr/local/sbin/neuravps-tunnel-probe.sh
NVXEOF

cat > /mnt/etc/systemd/system/neuravps-tunnel-probe.timer <<'NVXEOF'
[Unit]
Description=NeuraVPS: sondeo del tunel activo cada 15 s
[Timer]
OnBootSec=60
OnUnitActiveSec=15
AccuracySec=1s
[Install]
WantedBy=timers.target
NVXEOF


# HOME_REGION=auto: el nodo mide a que base llega antes y se queda con ella,
# cacheando el resultado en este mismo fichero. Asi install.sh no necesita saber
# en que centro de datos esta la maquina (la separacion es ~1 ms contra ~20 ms).
cat > /mnt/etc/default/neuravps-tunnels <<NVXEOF
# Parametros de ESTE nodo. Ver docs/egress-failover-e-ipv6-estable.md §4.5.
NODE_ID=${NODE_NUM}
SLOT=${NODE_NUM}
HOME_REGION=${INSTALL_HOME_REGION}
IDENT6=2a01:4f9:c01f:e::/64
TRANSIT_BASE=2a01:4f9:c01f:e:ffff::
VIP_FSN=2a01:4f8:fff2:95::2
VIP_HEL=2a01:4f9:fff1:5f::2
# 0 = this node has its OWN public IPv4 (normal default route). 1 = it does
# NOT, and its host (not guest) v4 egress goes via the tunnel with an
# explicit src — see neuravps-tunnel-select.sh. The name says the opposite of
# what it means; read the block above (STEP 1) for why and how this value was
# chosen. Autodetected from the rescue's own addressing unless the operator
# forced it via the DEFAULT_V4_VIA_TUNNEL environment variable.
DEFAULT_V4_VIA_TUNNEL=${DEFAULT_V4_VIA_TUNNEL}
NVXEOF

cat > /mnt/etc/sysctl.d/zz-neuravps-rpfilter.conf <<'NVXEOF'
# Filtro de ruta inversa: los tuneles base<->nodo lo necesitan a 0.
#
# Con los tuneles anclados a las VIPs de failover el camino es ASIMETRICO A
# PROPOSITO: el trafico entra por el tunel de la VIP que la base posee y sale por
# el de casa. rp_filter lo tira como "martian source", y el sintoma engana
# muchisimo porque Linux NO tiene rp_filter para IPv6: v6 pasa y v4 no, con
# tcpdump viendo el paquete en LOS DOS extremos y cero conntrack.
# El modo laxo (2) NO basta. Tiene que ser 0.
#
# El kernel usa el MAXIMO de conf.all y conf.<iface>, asi que poner `all` a 0 no
# afloja nada por si solo: cada interfaz conserva el suyo. Las que miran al
# cliente (vmbr0 en el nodo, enp6s0 en la base) siguen con el valor que tenian, y
# `default` se queda en 2 para que toda interfaz nueva nazca filtrada. El 0 lo
# pone explicitamente neuravps-tunnels.sh / neuravps-base-tunnels.sh sobre cada
# tunel, y solo sobre ellos: solo llevan GRE entre maquinas nuestras, ya filtrado
# por gre_peers y por el [IPSET base] del nodo.
#
# ⚠️ NO BASTA con que el script ponga el 0 sobre cada tunel: udev lo pisa. Al
# aparecer una interfaz, udev lanza `systemd-sysctl --prefix=.../<iface>`, que
# reaplica el comodin `net.ipv4.conf.*.rp_filter = 2` de 50-default.conf. Es
# ASINCRONO y gana casi siempre al `sysctl -w` del script. En geo-split no se
# nota (camino simetrico); solo muerde DURANTE UN FAILOVER, cuando una maquina
# sostiene la VIP de la otra region, y entonces los invitados se quedan sin
# Internet con el RDP de entrada funcionando, asi que no alerta nada. El comodin
# acotado a `tun-*` gana a 50-default.conf por el orden de nombre de fichero y
# deja `default` en 2. Medido 2026-08-27: 162 s sin salida en b1 recien
# reiniciada.
net.ipv4.conf.all.rp_filter = 0
net.ipv4.conf.default.rp_filter = 2
net.ipv4.conf.tun-*.rp_filter = 0
NVXEOF


# Los enlaces se activan al arrancar; el sondeo cada 15 s reapunta la salida a
# la otra region si la base de casa deja de contestar (GRE es SIN ESTADO: el
# tunel no se cae solo cuando la base muere).
chroot /mnt systemctl enable neuravps-tunnels.service >/dev/null 2>&1 || true
chroot /mnt systemctl enable neuravps-tunnel-probe.timer >/dev/null 2>&1 || true
chroot /mnt systemctl enable nvx-mss.service >/dev/null 2>&1 || true
chroot /mnt systemctl enable nvx-aisla.service >/dev/null 2>&1 || true
chroot /mnt systemctl enable nvx-aisla-l3.service >/dev/null 2>&1 || true
chroot /mnt systemctl enable nvx-node64.service nvx-node64.timer >/dev/null 2>&1 || true
chroot /mnt systemctl enable nvx-spoof4.service nvx-spoof4.timer >/dev/null 2>&1 || true
log "Tuneles anclados a VIP + sondeo instalados (nodo ${NODE_NUM}, region auto)"

log "Successfully generated /etc/network/interfaces ($(wc -l < /mnt/etc/network/interfaces) lines)"

# Configure DNS resolvers in /etc/resolv.conf
# This is critical for hostname resolution (e.g., being able to ping google.com)
log "Configuring DNS resolvers in /etc/resolv.conf"
generate_resolvconf() {
  # For Debian/Ubuntu, check if resolv.conf is a symlink (systemd-resolved)
  local resolv_conf="/mnt/etc/resolv.conf"
  local resolv_file="$resolv_conf"
  
  # Check if systemd-resolved is managing DNS (symlink to stub-resolv.conf)
  if [[ -L "$resolv_conf" ]]; then
    local link_target="$(readlink "$resolv_conf")"
    log "Detected /etc/resolv.conf is a symlink to: $link_target"
    
    # If it points to systemd-resolved stub, we need to configure systemd-resolved
    if [[ "$link_target" == *"systemd/resolve/stub-resolv.conf"* ]]; then
      log "systemd-resolved detected, configuring /etc/systemd/resolved.conf"
      local resolved_conf="/mnt/etc/systemd/resolved.conf"
      
      # Backup original if exists
      if [ -f "$resolved_conf" ]; then
        cp "$resolved_conf" "${resolved_conf}.bak"
      fi
      
      # Configure systemd-resolved with Hetzner DNS servers
      {
        echo "[Resolve]"
        echo "DNS=$(IFS=' '; echo "${DNSRESOLVER[*]}")"
        echo "FallbackDNS=$(IFS=' '; echo "${DNSRESOLVER_V6[*]}")"
        echo "Domains=~."
      } > "$resolved_conf"
      
      log "systemd-resolved configured with DNS servers"
    else
      # If it's a symlink to something else, write to resolvconf base file
      resolv_file="/mnt/etc/resolvconf/resolv.conf.d/base"
      mkdir -p "$(dirname "$resolv_file")"
    fi
  fi
  
  # Also write to the actual file if it's not a systemd-resolved symlink
  if [[ "$resolv_file" == "$resolv_conf" ]] || [[ "$resolv_file" != *"systemd"* ]]; then
    log "Writing DNS resolvers to $resolv_file"
    {
      echo "### ${COMPANY} installimage"
      echo "# nameserver config"
      # Use randomized_nsaddrs to get nameservers in random order
      while read nsaddr; do
        echo "nameserver ${nsaddr}"
      done < <(randomized_nsaddrs)
    } > "$resolv_file"
    
    log "DNS configuration:"
    cat "$resolv_file" | while read line; do
      log "  $line"
    done
  fi
}

generate_resolvconf

# Verify DNS configuration
if [ ! -s "/mnt/etc/resolv.conf" ] && [ ! -L "/mnt/etc/resolv.conf" ]; then
  log "WARNING: /etc/resolv.conf not found or empty, but may be handled by systemd-resolved"
fi

# Generate /etc/hosts in the same format as installimage
log "Generating /etc/hosts (installimage-style)"

# Get main IP addresses - try using network_config.functions.sh functions first,
# fall back to manual extraction from the main interface if needed
MAIN_IPV4=""
MAIN_IPV6=""

# Try to use v4_main_ip() and v6_main_ip() if available (from network_config.functions.sh)
if declare -f v4_main_ip >/dev/null 2>&1; then
  MAIN_IPV4="$(v4_main_ip 2>/dev/null || true)"
fi
if declare -f v6_main_ip >/dev/null 2>&1; then
  MAIN_IPV6="$(v6_main_ip 2>/dev/null || true)"
fi

# Fallback: extract IPs directly from the main network interface
if [[ -z "$MAIN_IPV4" ]] && [[ -n "$FIRST_IF" ]]; then
  MAIN_IPV4_INFO=$(ip -4 addr show dev "$FIRST_IF" scope global | awk '/inet/{print $2; exit}')
  if [[ -n "$MAIN_IPV4_INFO" ]]; then
    MAIN_IPV4="$MAIN_IPV4_INFO"
    log "Extracted IPv4 from interface $FIRST_IF: $MAIN_IPV4"
  fi
fi

if [[ -z "$MAIN_IPV6" ]] && [[ -n "$FIRST_IF" ]]; then
  MAIN_IPV6_INFO=$(ip -6 addr show dev "$FIRST_IF" scope global | awk '/inet6/{print $2; exit}')
  if [[ -n "$MAIN_IPV6_INFO" ]]; then
    MAIN_IPV6="$MAIN_IPV6_INFO"
    log "Extracted IPv6 from interface $FIRST_IF: $MAIN_IPV6"
  fi
fi

# Extract shortname from FQDN
SHORTNAME="${PVE_FQDN%%.*}"
FQDN_NAME="${PVE_FQDN}"

# If FQDN equals shortname, set FQDN_NAME to empty (like installimage does)
if [[ "${FQDN_NAME}" == "${SHORTNAME}" ]]; then
  FQDN_NAME=""
fi

# Generate /etc/hosts file (same format as installimage's set_hostname function)
HOSTSFILE="/mnt/etc/hosts"
{
  echo "### ${COMPANY} installimage"
  echo "127.0.0.1 localhost.localdomain localhost"
  if [[ -n "$MAIN_IPV4" ]]; then
    # Strip CIDR suffix if present
    IPV4_WITHOUT_SUFFIX="${MAIN_IPV4%%/*}"
    if [[ -n "$FQDN_NAME" ]]; then
      echo "$IPV4_WITHOUT_SUFFIX $FQDN_NAME $SHORTNAME"
    else
      echo "$IPV4_WITHOUT_SUFFIX $SHORTNAME"
    fi
  fi
  echo "::1     ip6-localhost ip6-loopback"
  echo "fe00::0 ip6-localnet"
  echo "ff00::0 ip6-mcastprefix"
  echo "ff02::1 ip6-allnodes"
  echo "ff02::2 ip6-allrouters"
  echo "ff02::3 ip6-allhosts"
  if [[ -n "$MAIN_IPV6" ]]; then
    # Strip CIDR suffix if present
    IPV6_WITHOUT_SUFFIX="${MAIN_IPV6%%/*}"
    if [[ -n "$FQDN_NAME" ]]; then
      echo "$IPV6_WITHOUT_SUFFIX $FQDN_NAME $SHORTNAME"
    else
      echo "$IPV6_WITHOUT_SUFFIX $SHORTNAME"
    fi
  fi
} > "$HOSTSFILE"

log "Generated /etc/hosts with IPv4: ${MAIN_IPV4:-none}, IPv6: ${MAIN_IPV6:-none}, FQDN: ${FQDN_NAME:-$SHORTNAME}"

# Integrated GPU (Intel xe/i915, AMD amdgpu) disabled in first_boot.sh

# Copy SSH key from rescue environment into new install (for first_boot SSH config)
if [ -f /root/.ssh/neuravps_id ]; then
  mkdir -p /mnt/root/.ssh
  cp -a /root/.ssh/neuravps_id /mnt/root/.ssh/neuravps_id
  chmod 600 /mnt/root/.ssh/neuravps_id
  log "Copied /root/.ssh/neuravps_id into new install"
fi

log "Cleaning up /mnt/hdd symlink"
rm -f /mnt/hdd

# --- Verify the bootloader actually installed before rebooting -----
# A completed OS install with EMPTY ESPs reboots into nothing and the
# node is unreachable (root cause of 0000192, 2026-06-23). Confirm at
# least one EFI System Partition holds a UEFI bootloader; otherwise fail
# loudly here instead of rebooting into a dead system.
log "Verifying bootloader on ESP(s) before reboot"
udevadm settle 2>/dev/null || true
ESP_MNT="/tmp/esp-verify"
mkdir -p "$ESP_MNT"
mapfile -t ESP_PARTS < <(lsblk -rno NAME,PARTTYPE 2>/dev/null | awk 'tolower($2)=="c12a7328-f81f-11d2-ba4b-00a0c93ec93b"{print "/dev/"$1}')
if [ "${#ESP_PARTS[@]}" -eq 0 ]; then
  die "No EFI System Partition found on the installed disks — the installer produced no UEFI bootloader. NOT rebooting (node would be unreachable)."
  exit 1
fi
ESP_OK=0
for _dev in "${ESP_PARTS[@]}"; do
  if mount -o ro "$_dev" "$ESP_MNT" 2>/dev/null; then
    if find "$ESP_MNT" -iname '*.efi' -print -quit 2>/dev/null | grep -q .; then
      log "  ESP $_dev: bootloader present"
      ESP_OK=1
    else
      log "  ESP $_dev: EMPTY (no .efi found)"
    fi
    umount "$ESP_MNT" 2>/dev/null || true
  else
    log "  ESP $_dev: mount failed"
  fi
done
rmdir "$ESP_MNT" 2>/dev/null || true
if [ "$ESP_OK" -ne 1 ]; then
  die "All ESPs are empty (no UEFI bootloader) — the install did not produce a bootable system. NOT rebooting. Re-run the install; if it recurs, inspect proxmox-boot-tool / the QEMU installer step."
  exit 1
fi
log "Bootloader verified on at least one ESP."

# Put the PXE/network entries FIRST in the permanent BootOrder. Hetzner's
# rescue engages via PXE: with disk-first order an armed rescue is silently
# skipped and the box boots the local OS again (hit on 0000008, 2026-07-03 —
# two reboots wasted). Hetzner PXE chainloads the local disk when no rescue
# is armed, so normal boots are unaffected. Non-fatal on quirky firmware.
if command -v efibootmgr >/dev/null 2>&1; then
  PXE_IDS=$(efibootmgr | sed -n 's/^Boot\([0-9A-Fa-f]\{4\}\)\*\{0,1\}[[:space:]].*PXE.*/\1/p' | paste -sd, -)
  CUR_ORDER=$(efibootmgr | sed -n 's/^BootOrder:[[:space:]]*//p')
  if [ -n "$PXE_IDS" ] && [ -n "$CUR_ORDER" ]; then
    REST=$(echo "$CUR_ORDER" | tr ',' '\n' | grep -v -F -x -f <(echo "$PXE_IDS" | tr ',' '\n') | paste -sd, -)
    NEW_ORDER="${PXE_IDS}${REST:+,$REST}"
    if efibootmgr -o "$NEW_ORDER" >/dev/null 2>&1; then
      log "BootOrder set network-first: $NEW_ORDER (was: $CUR_ORDER)"
    else
      log "WARN: efibootmgr -o $NEW_ORDER failed — BootOrder unchanged ($CUR_ORDER)"
    fi
  else
    log "WARN: no PXE entries or no BootOrder visible; leaving boot order as-is"
  fi
else
  log "WARN: efibootmgr not available; leaving boot order as-is"
fi

log "Unmounting root dataset and restoring mountpoint=/"
zfs umount "$ROOT_DS"
zfs set mountpoint=/ "$ROOT_DS"

log "Exporting ZFS pool"
zpool export "$(echo "$ROOT_DS" | cut -d'/' -f1)"

### --- STEP 7: reboot into Proxmox ---------------------------------

log "All done. Rebooting into installed Proxmox VE..."
reboot
