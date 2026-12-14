#!/usr/bin/env bash
# migrate_vm.sh — Migrate a Proxmox VM to a different node.
#
# Usage:  migrate_vm.sh <VMID> <NEW_NODE_ID>
#
# Run on a BASE server. Resolves source/dest nodes from the local state files
# written by sync-base-nat.py:
#   - $PVE_NODES_FILE  (nodeId -> vmbr0 IPv6)         "sync nodes"
#   - $STATE_FILE      (vmid   -> current VM IPv6)    "sync"
# then orchestrates a Proxmox `pvesh remote_migrate` over SSH and reconciles
# Firestore + local NAT.
#
# Idempotent. Re-running after success is a no-op (source == dest). Re-running
# after a partial failure resumes from wherever it left off — if the VM is
# already on the destination, only the post-migration sync runs.
#
# Stopped VMs are migrated offline (no --online), then briefly started on dest
# to apply the in-guest IPv6 reconfig, then gracefully shut back down so the
# original power state is preserved.
#
# For ONLINE migrations the cutover-downtime budget is STAGED (2026-07-31):
# start at MIGRATE_DOWNTIME_INITIAL (default 1 s since 2026-10-01; it was 15 s,
# which froze every converging VM ~15 s). QEMU cuts over as soon as
# remaining/bandwidth fits the budget, so the old flat 90 didn't just allow
# long freezes — it caused them (25/25 defrag cutovers froze 12-90 s, median
# ~38 s). When pre-copy does not converge, PROXMOX itself doubles the limit
# (1, 2, 4 … 128 s, about every 30 s) without looking at any ceiling of ours, so
# a background guard (_downtime_guard) enforces MIGRATE_DOWNTIME by CANCELLING
# the RAM phase before the doubling that would exceed it: the VM stays running
# on source and the migration fails cleanly. The ceiling is squeezed between TWO
# independent failure modes proven empirically over this ~180 MiB/s
# cross-DC WAN:
#   (a) TOO LOW → RAM never converges → many pre-copy rounds → the tiny efidisk0
#       drive-mirror (mirrored AFTER the big data disk) sits idle through the
#       whole RAM phase until the remote_migrate websocket tunnel reaps its
#       forwarded NBD socket → "mirror-efidisk0: Input/output error (io-status:
#       ok)" at finalize (the default of 10 was far too low — Proxmox even
#       auto-raised it to ~20 and it still looped).
#   (b) TOO HIGH → Proxmox decides it can finish within the budget, SKIPS
#       pre-copy, and does one giant stop-and-copy blackout ≈ RAM_state / WAN
#       rate. A ~108 s blackout (19 GiB-state VM) survived; a ~175 s blackout
#       (31 GiB-state VM) made the DESTINATION QEMU exit on resume
#       ("VM not running", migration "finished with problems"). There is a hard
#       dest-exit / tunnel-timeout threshold somewhere in (108 s, 175 s].
# NOTE: this is NOT a kernel-skew issue (dest nodes 57 and 13 ran the identical
# kernel with opposite outcomes) and NOT a removable bwlimit (there is none) —
# it is purely blackout duration vs. that dest-exit threshold. The ceiling was
# 90 (just under it) until 2026-12-14 and is 30 since, for the sake of the
# guest: see MIGRATE_DOWNTIME below. It is a one-time HOT freeze at switchover,
# never a reboot/offline.
# Very large / fast-dirtying guests that can't converge under the ceiling are
# cancelled by the guard (or fail (a)); either way the VM is kept on source.
# MIGRATE_DOWNTIME=0 leaves the VM default and disables the guard.
#
# Before the migration phase, BOTH source and dest are `apt dist-upgrade`d (in
# that order) so dest pve-qemu-kvm is >= source's — live migration is only
# forward-compatible and independently-patched nodes drift. Any upgrade failure
# aborts the migration before the VM is touched. This never reboots the node or
# the guest. Bypass with SKIP_NODE_APT_UPGRADE=1 (QEMU parity then NOT
# guaranteed). In batch runs migrate_vms_batch.sh does this once per node up
# front, so the per-VM check here just sees "0 pending" and skips in seconds.
#
# wget https://raw.githubusercontent.com/NeuraVPS/hetzner-proxmox-provisioning/refs/heads/master/scripts/migrate_vm.sh
#
# ----- Error handling & logging -----------------------------------------------
#
# Every _die (fatal, exits non-zero) and _warn (non-fatal, continues) line is
# mirrored to $ERROR_LOG with a UTC timestamp + VMID + PID prefix, e.g.:
#   2026-05-02T12:17:41Z [ERROR] vmid=123 pid=22867 pvesh remote_migrate failed.
#   2026-05-02T08:03:11Z [WARN]  vmid=455 pid=18120 Could not resolve dest public IPv4...
#
# Defaults:
#   ERROR_LOG=/var/log/migrate_vm/errors.log     (parent dir is auto-created)
#
# Override per run:
#   ERROR_LOG=/tmp/today.log ./migrate_vm.sh 123 99
#
# Logging never breaks the migration: if the log path can't be written, the
# message still goes to stderr and the script continues. stdout/stderr go to
# the terminal (or the calling process) unchanged — the file is purely an
# additive review trail.
#
# ----- Batch / parallel runs --------------------------------------------------
#
# For multiple migrations, use the companion migrate_vms_batch.sh which reads
# "VMID NEW_NODE_ID" pairs from a file or stdin, resolves all sources upfront,
# parallelises with per-node + total concurrency caps, and aggregates errors
# into one review log.
#
# Examples:
#   # 1) From a file with comments + blank lines
#   cat > migrations.txt <<'TXT'
#   # one VMID NEW_NODE_ID pair per line
#   123 99
#   111 44
#   145 7
#   TXT
#   ./migrate_vms_batch.sh -f migrations.txt              # defaults: -c 2 -m 8
#
#   # 2) Higher per-node concurrency on 10 Gbps fabric
#   ./migrate_vms_batch.sh -f migrations.txt -c 3
#
#   # 3) From stdin
#   echo "201 44
#   202 44" | ./migrate_vms_batch.sh
#
#   # 4) Custom log directory
#   ./migrate_vms_batch.sh -f migrations.txt -l /var/log/migrations/2026-05-02
#
# Batch log layout (default /var/log/migrate_vm/, override with -l DIR):
#   batch-<ts>.log              master timeline: STARTED / OK / FAIL lines + summary
#   jobs/vm-<vmid>-<ts>.log     full stdout+stderr of each job (success or fail)
#   errors-<ts>.log             aggregated review log:
#                                 - full body of every FAILED job
#                                 - every WARN/ERROR line from any job
#                                   (each child runs with ERROR_LOG pointed
#                                    at this file, so non-fatal warnings from
#                                    successful jobs land here too)
#
# Batch exits 0 if every job succeeded, 1 if any failed, 2 on usage error.
#
# ----- Exit codes (this script) -----------------------------------------------
#   0   migrated (or already on dest) and nothing wrong was seen.
#   1   failure (_die). Before the commit point the VM stays on source; after it
#       (MIGRATION_DEGRADED) the VM is on dest and a human must finish it.
#   2   usage error.
#   86  GUEST_REBOOTED: the VM IS on dest, routing and Firestore point there,
#       but Windows rebooted after the live migration (its boot time changed).
#       Do NOT retry or roll back: the move is done. Look at the guest (BugCheck
#       in the System log) and tell the customer if needed. Files a
#       `migration_guest_rebooted` doc → ONE mail to soporte@ (since 11/10).
#       2026-10-10: two live AMD→Intel moves with cpu x86-64-v4 bugchecked
#       (0xA) ~20 s after resuming and the script still said rc=0 and
#       "reachable" — RDP came back after the reboot.
#
# ----- Cross-vendor LIVE migrations are refused -------------------------------
# AMD↔Intel live migration is refused for EVERY cpu model, both directions
# (not only cpu=host): a named model such as x86-64-v4 does not hide the vendor,
# the guest keeps seeing the vendor of the node it booted on. Measured
# 2026-10-10 (memory/neuravps-ex131-prueba-sqx-2026-10-10.md). Cross-vendor
# moves are OFFLINE only (stop the VM; the SQX Hardware ID changes with the
# vendor, so the customer is warned first — cold-move runbook).
# LAB ONLY: NV_LAB_ALLOW_CROSS_VENDOR_LIVE=<vmid> lets that single VMID through,
# to reproduce the crash on a lab VM. Never on a customer VM.
#
# ----- Silicios distintos en caliente (25/11 y 26/11/2026) --------------------
# Mismo fabricante no basta. cpu=host/max, kvm64 o un modelo con nombre: solo
# entre vendor|family|model idénticos. Una CPU genérica x86-64-v2/v3/v4 sin
# opciones, además, entre los silicios de un grupo probado
# (LIVE_GENERIC_SILICON_GROUPS: hoy AX162 Genoa ↔ Kademar Turin, 26/11, Iván:
# «Se debe poder migrar en caliente»). AX102 (Raphael) no está en el grupo.
# Si el origen es un nodo externo (B+), el token del destino es acotado
# (_token_create) y, con un extremo externo, la migración usa BBR (_bbr_route_arm).
# Ver _live_silicon_guard. LAB ONLY: NV_LAB_ALLOW_CROSS_SILICON_LIVE=<vmid>.
#
# ----- Traslados en frío (y por qué aquí no hay precopia) ---------------------
# Si la VM está PARADA, este script hace `remote_migrate` sin --online: PVE
# copia los discos enteros por el túnel websocket de la API (puerto 8006) con
# la VM apagada todo el rato, y la deja PARADA en destino (no la arranca). No
# hay precopia. Por un enlace no-Hetzner eso es caro: en el piloto Kademar
# (08/11) ese mismo túnel tardó 1 h 05 min con un disco de 146 GB (en caliente;
# en frío, ese tiempo sería todo corte). Con precopia ZFS (snapshot + `zfs send` con la VM
# encendida, apagado ordenado, incremental, config al destino) el corte fue de
# 38 s / 18 s.
# Esa precopia ya existe y está probada en producción (6 traslados EX44→AX162,
# 01/10-18/11): el kit rtmig_* (rtmig_send.sh base|incr|verify|resume y
# rtmig_cutover.sh shutdown|park|push|start|rollback, nodo→nodo por SSH directo
# con ~/.ssh/neuravps_id y el IPSET hosts-ipv6). Tras `rtmig_cutover.sh start`
# se ejecuta ESTE script, que entra por la rama «VM is already on dest» y solo
# reconcilia NAT, hookscript, Firestore, sonda RDP y reloj (w32tm). No se
# duplica aquí: el kit aparca la config del origen (nadie puede arrancarla) y
# conserva sus zvols para el rollback, cosa que el flujo de `remote_migrate
# --delete` de este script no hace. El kit está en scripts/coldmove/ (README.md
# con el flujo y el rollback) desde el 25/11/2026.

set -euo pipefail

# ----- Constants ----------------------------------------------------------------
PVE_NODES_FILE="${PVE_NODES_FILE:-/var/lib/base-nat/pve_nodes.json}"
STATE_FILE="${STATE_FILE:-/var/lib/base-nat/state.json}"
SYNC_BASE_NAT="${SYNC_BASE_NAT:-/usr/local/sbin/sync-base-nat.py}"
# NAT on the PEER base is NOT pushed from here: base->base SSH is deliberately
# unauthorized (2026-08-01 key rotation). The nat64 Cloud Function converges
# every base from Firestore within seconds of the server-doc update this
# script performs as its final step.
TARGET_STORAGE="${TARGET_STORAGE:-local-zfs}"
RDP_BASE_PORT="${RDP_BASE_PORT:-20000}"
MIGRATE_DOWNTIME="${MIGRATE_DOWNTIME:-30}"  # CEILING cutover freeze (s) for ONLINE migrations. 90 → 30 on 2026-12-14: with the 1 s start, only 2 of the defrag moves logged since 2026-10-02 ever needed more than 16 s of budget, and they froze the guest 31 and 61 s; better not to move those VMs. Set 90 by hand for an evacuation that cannot wait. Origin of the 90: Empirically derived: a ~108s blackout survived (19GiB-state VM) but a ~175s one killed the dest QEMU on resume (31GiB-state VM) — there is a hard dest-exit/tunnel-timeout threshold in (108,175]. 90 keeps the worst-case blackout safely under it AND forces real pre-copy so large VMs don't go straight to one giant blackout. Too-high (e.g. 300) makes Proxmox skip pre-copy → multi-min blackout → dest dies; too-low → never converges → efidisk0 reap (now a SAFE rollback via the verification gate). Enforced by _downtime_guard: since Proxmox only ever DOUBLES the limit, the longest one really granted is the last 1·2ⁿ ≤ ceiling (90 → 64 s, 30 → 16 s). 0 = leave VM default AND disable the guard.
MIGRATE_DOWNTIME_INITIAL="${MIGRATE_DOWNTIME_INITIAL:-1}"  # STARTING cutover budget (s). 15 → 1 on 2026-10-01: measured on a lab VM, the guest froze 14.9 / 11.6 / 13.2 s with 15 and 0.73 s with 1 — QEMU does not freeze "the minimum", it cuts over as soon as what is left fits the budget, so 15 s × ~110 MiB/s froze any VM with ≥1.6 GB of RAM ~15 s, enough to kill MetaTrader's broker sessions (memory/neuravps-migracion-corta-sesiones-2026-10-01.md). Original rationale, still valid: QEMU cuts over as soon as remaining_dirty/bandwidth <= budget, so a 90s budget doesn't just ALLOW a 90s freeze — it CAUSES one: QEMU stops the guest with up to 90s of data still to copy instead of pre-copying it hot. Measured on 25 defrag migrations 2026-07-31: every single cutover froze the guest 12-90s (median ~38s) under the flat 90. Starting at 15s makes a converging guest freeze <=15s (typically 2-5s: it pre-copies until ~15s of data remain); guests whose dirty rate outruns the link get a bigger budget from Proxmox's own doubling, bounded by _downtime_guard. 0 = no staging and no guard (set the ceiling up front, old behaviour).
DOWNTIME_GUARD_POLL_S="${DOWNTIME_GUARD_POLL_S:-10}"  # guard cadence (s) while the disks are still mirroring.
DOWNTIME_GUARD_RAM_POLL_S="${DOWNTIME_GUARD_RAM_POLL_S:-2}"  # guard cadence (s) once the RAM phase is running.
DOWNTIME_GUARD_HOLD_S="${DOWNTIME_GUARD_HOLD_S:-15}"  # seconds the last allowed limit is given to cut over before cancelling. Proxmox takes ~30 s between doublings at that height (28-30 s minimum over ~90 logged jobs), so it must stay clearly below that, poll and round trip included.
TOKEN_NAME_PREFIX="${TOKEN_NAME_PREFIX:-migrate-full}"
HOOKSCRIPT="${HOOKSCRIPT:-shared:snippets/sync-dnat.py}"
RDP_GUEST_PORT="${RDP_GUEST_PORT:-3389}"
CONNECTIVITY_TIMEOUT="${CONNECTIVITY_TIMEOUT:-420}"  # seconds — RDP listener can take a moment after the in-guest IPv6 rebind.
# 120 was too short and it cried wolf: the defrag run of 2026-08-19 logged 24
# "VM unreachable ... check the network interface" warnings on a run where every
# single VM was fine (all 30 verified answering RDP minutes later). Windows can
# take several minutes to bring the RDP listener back after a cutover, so the
# probe was reporting its own impatience as a customer outage — and an alert
# that its own evidence contradicts is worse than no alert, because it teaches
# whoever reads it to skip the real ones.
POST_MIGRATE_RUN_TIMEOUT="${POST_MIGRATE_RUN_TIMEOUT:-300}"  # seconds — after a COMMITTED online migration, how long to wait for the dest VM to reach `running` before downgrading to a warning + fix-forward. On a slow/degraded cutover the dest can sit in `inmigrate` for minutes; the old hard 120s here false-rolled-back migrations that had actually landed (VMs 1785/1790/1791, 2026-07-01). A timeout now NEVER rolls back — the VM is already on dest.
ERROR_LOG="${ERROR_LOG:-/var/log/migrate_vm/errors.log}"
# Guest-reboot check after a LIVE migration of a Windows VM (see exit 86 above).
# The boot time is read over QGA before the move and again once the guest has
# been running on dest for GUEST_REBOOT_SETTLE_S (the 2026-10-10 bugchecks hit
# ~20 s after resume; keep this >= 60). If QGA does not answer, retry until
# GUEST_REBOOT_DEADLINE_S after resume, then only WARN (unknown is not failure).
GUEST_REBOOT_CHECK="${GUEST_REBOOT_CHECK:-1}"
GUEST_REBOOT_SETTLE_S="${GUEST_REBOOT_SETTLE_S:-90}"
GUEST_REBOOT_DEADLINE_S="${GUEST_REBOOT_DEADLINE_S:-300}"
# LastBootUpTime is derived from the clock, so it shifts by the seconds the
# guest clock is corrected after the pause; a real reboot moves it by the
# whole migration (minutes) or more.
GUEST_REBOOT_TOLERANCE_S="${GUEST_REBOOT_TOLERANCE_S:-120}"
EXIT_GUEST_REBOOTED=86
EXIT_CUT_OVER=87    # la VM está BIEN en el destino, pero el corte pasó del techo o no se sabe cuánto duró
EXIT_UNCERTAIN=88   # no se sabe en qué nodo corre la VM: no se ha tocado ni la ruta, ni Firestore, ni la VM
VM_PROBE_TRIES="${VM_PROBE_TRIES:-6}"; VM_PROBE_WAIT_S="${VM_PROBE_WAIT_S:-10}"   # lecturas antes de dar un nodo por ilegible

# Controller state uses a non-blocking lock shared with the reconciler.
# Retry before copying, or after routing has recovered; never in the cutover.
_balloon_state_retry() {
  local ssh_fn="$1" command="$2" attempt output
  for ((attempt=1; attempt<=12; attempt++)); do
    if output=$("$ssh_fn" "$command" 2>/dev/null); then
      printf '%s\n' "$output"
      return 0
    fi
    if (( attempt < 12 )); then sleep 5; fi
  done
  return 1
}

# ----- Modelo de direccionamiento: se DEDUCE, no se pasa por parametro --------
# Una VM del modelo nuevo lleva su propia identidad de red, que NO se deriva del
# nodo: IPv6 `<IDENT>::<vmid>` y puerta de enlace `fe80::1`, iguales en toda la
# flota. Al migrar NO hay que tocar el invitado: lo unico que se mueve son las
# rutas en las bases.  Ver base/docs/egress-failover-e-ipv6-estable.md §11bis.
#
# Esto fue un flag NEW_IPS=0/1 que habia que acordarse de pasar. Durante
# una migracion de flota larga eso es una bomba en las dos direcciones:
#   - olvidarlo en una VM YA migrada -> el bloque de reconfiguracion le calcula
#     la direccion desde el prefijo del nodo DESTINO y le MACHACA su IDENT,
#     dejandola atada al nodo y al cliente fuera;
#   - ponerlo de mas sobre una VM del modelo VIEJO -> se queda sin reconfigurar
#     y pierde la red al aterrizar.
#
# Ahora se decide mirando la direccion que la VM tiene DE VERDAD: si cae dentro
# del /64 de identidad, es del modelo nuevo. La fuente es state.json, la misma
# que usa el resolver, asi que no puede desincronizarse de lo que ve el script.
#
# (Hecho el 16-08-2026: eliminados los caminos del modelo viejo.)
IDENT_PREFIX="${IDENT_PREFIX:-2a01:4f9:c01f:e::/64}"

_is_ident() {   # rc 0 si $1 cae dentro de $IDENT_PREFIX
  [[ -n "${1:-}" ]] || return 1
  python3 -c '
import ipaddress, sys
try:
    sys.exit(0 if ipaddress.ip_address(sys.argv[1]) in ipaddress.ip_network(sys.argv[2]) else 1)
except Exception:
    sys.exit(1)
' "$1" "$IDENT_PREFIX" 2>/dev/null
}

# ----- Logging helpers ---------------------------------------------------------
# All warnings + errors are mirrored to $ERROR_LOG with a timestamp + VMID for
# post-run review. Failures during file writes are silently ignored — logging
# must never break the migration.
_log_to_file() {
  local tag="$1" msg="$2" dir
  dir=$(dirname "$ERROR_LOG")
  [[ -d "$dir" ]] || mkdir -p "$dir" 2>/dev/null || return 0
  printf '%s [%s] vmid=%s pid=%s %s\n' \
    "$(date -u +'%Y-%m-%dT%H:%M:%SZ')" "$tag" "${VMID:-?}" "$$" "$msg" \
    >> "$ERROR_LOG" 2>/dev/null || true
}
_die()  { _log_to_file ERROR "$*"; printf '❌ %s\n' "$*" >&2; exit 1; }
_info() { printf 'ℹ️  %s\n' "$*" >&2; }
_ok()   { printf '✅ %s\n' "$*" >&2; }
_warn() { _log_to_file WARN  "$*"; printf '⚠️  %s\n' "$*" >&2; }

usage() {
  cat >&2 <<EOF
Usage: $(basename "$0") <VMID> <NEW_NODE_ID>
  VMID         Proxmox VM ID (integer)
  NEW_NODE_ID  Destination node host_num (integer; matches the leading number
               in pve_nodes.json keys, e.g. 7 -> "0000007-AX162-R")

Reads:
  - $PVE_NODES_FILE  (nodeId -> vmbr0 IPv6, written by sync-base-nat.py sync nodes)
  - $STATE_FILE      (vmid   -> current VM IPv6, written by sync-base-nat.py sync)
EOF
  exit 2
}

# ----- Argument parsing + preflight --------------------------------------------
[[ $# -eq 2 ]] || usage
[[ "$1" =~ ^[0-9]+$ ]] || _die "VMID must be a non-negative integer; got: $1"
[[ "$2" =~ ^[0-9]+$ ]] || _die "NEW_NODE_ID must be a non-negative integer; got: $2"
VMID=$1
NEW_NODE_NUM=$2

# Per-VMID token name avoids "Token already exists" races when multiple jobs
# target the same destination in parallel (batch runner). Honour an explicit
# TOKEN_NAME if the caller set one.
TOKEN_NAME="${TOKEN_NAME:-${TOKEN_NAME_PREFIX}-${VMID}}"

[[ -f "$PVE_NODES_FILE" ]] || _die "Missing $PVE_NODES_FILE — is this a BASE server? Run sync-base-nat.py sync nodes."
[[ -f "$STATE_FILE" ]]     || _die "Missing $STATE_FILE — run sync-base-nat.py sync first."
for cmd in python3 ssh iconv base64; do
  command -v "$cmd" >/dev/null || _die "$cmd is required."
done

# La direccion ACTUAL de la VM decide el modelo. state.json es la misma fuente
# que usa el resolver, asi que ambos ven exactamente lo mismo. Se calcula aqui,
# antes de bifurcar, para que valga tanto en la migracion normal como en la
# reconciliacion SRC_EQ_DST.
CUR_VM_IPV6=$(VMID="$VMID" STATE_FILE="$STATE_FILE" python3 -c '
import json, os, sys
try:
    s = json.load(open(os.environ["STATE_FILE"]))
    sys.stdout.write(((s.get(os.environ["VMID"]) or {}).get("ipv6") or "").strip())
except Exception:
    pass
' 2>/dev/null || true)
# La IPv4 privada (10.64.x.y) sale de la misma fuente; la usa el corte temprano
# (ruta /32 de la BASE, ARP dirigido, blackhole en el nodo viejo). Vacía = solo IPv6.
CUR_VM_IPV4=$(VMID="$VMID" STATE_FILE="$STATE_FILE" python3 -c '
import ipaddress, json, os, sys
try:
    s = json.load(open(os.environ["STATE_FILE"]))
    v = ((s.get(os.environ["VMID"]) or {}).get("ipv4") or "").strip()
    sys.stdout.write(str(ipaddress.IPv4Address(v)) if v else "")
except Exception:
    pass
' 2>/dev/null || true)

# Toda la flota vive en <IDENT>::<vmid> desde el 16-08-2026. Si apareciera una
# VM fuera de ese prefijo seria un dato corrupto o una VM que nunca se convirtio:
# en cualquier caso, este script ya no sabe reconfigurar invitados y seguir seria
# peor que parar.
if ! _is_ident "$CUR_VM_IPV6"; then
  _die "la VM ${VMID} tiene ${CUR_VM_IPV6:-(sin ipv6)}, fuera de ${IDENT_PREFIX}. Este script solo migra VMs del modelo actual."
fi
_info "IPv6 del invitado: ${CUR_VM_IPV6} — no se toca al migrar."

# Per-VMID lock so two BASE operators can't migrate the same VM in parallel.
LOCKFILE="/run/migrate_vm.${VMID}.lock"
exec 9>"$LOCKFILE" || _die "Cannot open lock file: $LOCKFILE"
command -v flock >/dev/null && { flock -n 9 || _die "Another migration is already running for VMID ${VMID} (lock=$LOCKFILE)"; }

# ----- Resolve source + destination from local state --------------------------
# Single python call: looks up dest by host_num, source by /64-prefix match
# against the VM's current IPv6 in state.json. Prints space-separated:
#   SRC_NODE SRC_IPV6 DST_NODE DST_IPV6 EXPECTED_VM_IPV6 OLD_VM_IPV6
RESOLVED=$(VMID="$VMID" NEW_NODE_NUM="$NEW_NODE_NUM" IDENT_PREFIX="$IDENT_PREFIX" \
           PVE_NODES_FILE="$PVE_NODES_FILE" STATE_FILE="$STATE_FILE" \
           python3 - <<'PY'
import ipaddress, json, os, sys

vmid       = int(os.environ["VMID"])
target_num = int(os.environ["NEW_NODE_NUM"])
nodes      = json.load(open(os.environ["PVE_NODES_FILE"]))
state      = json.load(open(os.environ["STATE_FILE"]))

def fail(msg, code=1):
    sys.stderr.write(msg + "\n"); sys.exit(code)

def prefix64(s):
    a = int(ipaddress.IPv6Address(s))
    return ipaddress.IPv6Network((a & ~((1 << 64) - 1), 64))

def short_prefix64_str(s):
    """First four hextets joined with ':' then '::' (e.g. 2a01:4f9:3070:2ccf::)."""
    parts = ipaddress.IPv6Address(s).exploded.split(":")
    return ":".join(p.lstrip("0") or "0" for p in parts[:4]) + "::"

# --- Destination by leading host_num in nodeId ---
dst = None
for h, ip in nodes.items():
    head = h.split("-", 1)[0]
    if head.isdigit() and int(head) == target_num:
        dst = (h, ip)
        break
if not dst:
    fail(f"NEW_NODE_ID={target_num} not found in {os.environ['PVE_NODES_FILE']}")
dst_node, dst_ipv6 = dst
try:
    ipaddress.IPv6Address(dst_ipv6)
except ValueError:
    fail(f"Dest node {dst_node} has invalid ipv6 in pve_nodes.json: {dst_ipv6!r}")

# --- Source: VM's current ipv6 in state.json -> match /64 to a node ---
vm = state.get(str(vmid)) or {}
old_vm_ipv6 = (vm.get("ipv6") or "").strip()
if not old_vm_ipv6:
    fail(f"VMID {vmid} has no ipv6 in {os.environ['STATE_FILE']} — cannot infer source node")
try:
    src_net = prefix64(old_vm_ipv6)
except ValueError:
    fail(f"VMID {vmid} ipv6 in state.json is not a valid IPv6: {old_vm_ipv6!r}")

# El modelo NUEVO rompe el truco del /64: la direccion de la VM ya NO deriva
# del nodo — ese es justamente el objetivo del proyecto — asi que ningun nodo
# comparte /64 con ella y el emparejamiento no puede funcionar. El nodo de
# origen lo dice `nodeId`, que sync-base-nat.py escribe en state.json desde
# Firestore y que migrate_vm actualiza al terminar cada migracion.
ident_prefix = (os.environ.get("IDENT_PREFIX") or "").strip()
es_modelo_nuevo = False
if ident_prefix:
    try:
        es_modelo_nuevo = ipaddress.ip_address(old_vm_ipv6) in ipaddress.ip_network(ident_prefix)
    except ValueError:
        pass

src = None
if es_modelo_nuevo:
    node_id = (vm.get("nodeId") or "").strip()
    if not node_id:
        fail(f"VM {vmid} es del modelo nuevo ({old_vm_ipv6}) pero no tiene nodeId en "
             f"{os.environ['STATE_FILE']} — corre `sync-base-nat.py sync` y reintenta")
    if node_id not in nodes:
        fail(f"VM {vmid} dice estar en {node_id}, que no esta en "
             f"{os.environ['PVE_NODES_FILE']} — corre `sync-base-nat.py sync nodes`")
    src = (node_id, nodes[node_id])
else:
    for h, ip in nodes.items():
        try:
            if prefix64(ip) == src_net:
                src = (h, ip)
                break
        except ValueError:
            continue
    if not src:
        fail(f"No node in pve_nodes shares /64 ({src_net}) with VM {vmid} ipv6 {old_vm_ipv6}")
src_node, src_ipv6 = src

if src_node == dst_node:
    # Idempotent no-op: signal with sentinel exit code 99 (caller maps to "ok, nothing to do").
    sys.stderr.write(f"Source and destination resolve to the same node ({src_node}) — nothing to do.\n")
    sys.exit(99)

expected = f"{short_prefix64_str(dst_ipv6)}{vmid:x}"
print(src_node, src_ipv6, dst_node, dst_ipv6, expected, old_vm_ipv6)
PY
) || {
  rc=$?
  if [[ $rc -eq 99 ]]; then
    # state.json says VM is already in dest's /64. Defer the Firestore
    # reconcile until after _firestore_update_servers is defined further
    # below — covers the case where a prior run was interrupted between NAT
    # sync (which writes state.json) and the Firestore update.
    SRC_EQ_DST=1
  else
    _die "Could not resolve source/destination from local state (rc=$rc)."
  fi
}
SRC_EQ_DST="${SRC_EQ_DST:-0}"

if (( SRC_EQ_DST == 0 )); then
  [[ -n "$RESOLVED" ]] || _die "Resolver produced empty output."
  read -r SRC_NODE SRC_IPV6 DST_NODE DST_IPV6 EXPECTED_VM_IPV6 OLD_VM_IPV6 <<< "$RESOLVED"
  RDP_PORT=$((RDP_BASE_PORT + VMID))
  # La dirección del invitado NO cambia al migrar. El resolver aún la calcula
  # desde el prefijo del nodo destino (herencia del modelo viejo); aquí se
  # descarta ese cálculo y se conserva la que ya tiene, de modo que todo lo que
  # viene después —NAT local, sonda RDP, Firestore— apunte a la dirección real
  # y no a una derivada del nodo.
  EXPECTED_VM_IPV6="$OLD_VM_IPV6"
  _info "VMID:           ${VMID}"
  _info "Source node:    ${SRC_NODE} (${SRC_IPV6})"
  _info "Dest node:      ${DST_NODE} (${DST_IPV6})"
  _info "VM IPv6:        ${OLD_VM_IPV6}  (no cambia al migrar)"
  _info "Public RDP port: ${RDP_PORT}"
fi

# ----- SSH multiplexing: one persistent control connection per host ------------
# Only allocate the control dir when we'll actually do SSH (skipped in the
# SRC_EQ_DST short-circuit path which only touches Firestore).
if (( SRC_EQ_DST == 0 )); then
  SSH_CTL_DIR=$(mktemp -d -t mvm.XXXXXX)
fi
SSH_BASE_OPTS=(
  -o LogLevel=ERROR
  -o StrictHostKeyChecking=no
  -o UserKnownHostsFile=/dev/null
  -o ConnectTimeout=10
  -o ServerAliveInterval=60
  -o ServerAliveCountMax=3
  -o BatchMode=yes
)
src_ssh() {
  ssh "${SSH_BASE_OPTS[@]}" \
    -o ControlMaster=auto -o ControlPath="$SSH_CTL_DIR/src" -o ControlPersist=600 \
    "root@${SRC_IPV6}" "$@"
}
dst_ssh() {
  ssh "${SSH_BASE_OPTS[@]}" \
    -o ControlMaster=auto -o ControlPath="$SSH_CTL_DIR/dst" -o ControlPersist=600 \
    "root@${DST_IPV6}" "$@"
}
_ssh_close() {
  for sock in "$SSH_CTL_DIR"/*; do
    [[ -S "$sock" ]] && ssh -o ControlPath="$sock" -O exit . 2>/dev/null || true
  done
  rm -rf "$SSH_CTL_DIR"
}

# Reads "vendor|family|model" (from /proc/cpuinfo) of one node via the given
# multiplexed ssh fn. Used by the cpu=host live-migration pre-check below.
# /proc/cpuinfo is NOT localized (unlike lscpu) so this is locale-safe. Prints
# empty / not-"a|b|c" on error, which the caller treats as "couldn't verify".
# `model name` is deliberately NOT used (it's the marketing string, e.g. "EPYC
# 9454" vs "9224", which differs between migration-compatible same-gen CPUs).
_node_cpu_sig() {
  local ssh_fn="$1"
  "$ssh_fn" '
    v=$(grep -m1 "^vendor_id"  /proc/cpuinfo | cut -d: -f2 | tr -d " \t\r\n")
    f=$(grep -m1 "^cpu family" /proc/cpuinfo | cut -d: -f2 | tr -d " \t\r\n")
    m=$(grep -m1 -E "^model[[:space:]]*:" /proc/cpuinfo | cut -d: -f2 | tr -d " \t\r\n")
    printf "%s|%s|%s" "$v" "$f" "$m"
  ' 2>/dev/null
}

# LIVE migrations only, AFTER _live_cross_vendor_guard (so same vendor here).
# Regla (25/11/2026, alta del nodo Kademar 2× EPYC 9755 «Turin», AMD familia 26
# modelo 2, frente a los AX162 «Genoa» 25/17 y los AX102 «Raphael» 25/97):
#   - cpu=host/max: el invitado ve la CPUID real del nodo → solo con
#     vendor|family|model IDÉNTICO (EPYC 9454 y 9454P son ambos 25|17). Sin
#     excepciones: entre silicios distintos, en frío y con el cliente avisado.
#   - cualquier otro modelo (kvm64, con nombre…): mismo vendor|family|model.
#   - modelo GENÉRICO x86-64-v2/v3/v4 (26/11/2026, Iván: «Se debe poder migrar
#     en caliente» entre Kademar y la flota): además del mismo silicio, entre
#     los silicios de UN MISMO GRUPO de LIVE_GENERIC_SILICON_GROUPS (hoy Genoa
#     25|17 ↔ Turin 26|2, medido en el piloto 08/11 y otra vez el 26/11 en las
#     dos direcciones, sin BugCheck ni reinicio). El invitado ve la misma CPU
#     virtual (qemu64 + flags, familia/modelo de QEMU, no los del nodo) en los
#     dos lados. Condiciones, todas comprobadas aquí y si falta un dato se
#     rechaza:
#       · el QEMU en marcha lleva `enforce` en -cpu: si al destino le faltara
#         una flag, su QEMU no arranca y la migración falla ANTES del corte, con
#         la VM intacta en el origen (PVE lo pone siempre en los x86-64-v*);
#       · el destino tiene `tsc_scale`: Genoa cuenta el TSC a 2,75 GHz y Turin a
#         2,70; QEMU migra la frecuencia del invitado y KVM la reescala;
#       · x86-64-v4: el destino tiene AVX-512 (f, bw, cd, dq, vl).
#     Raphael (AX102, 25|97) NO está en el grupo: no se ha probado y hoy no hay
#     AX102 de SQX en servicio. Ampliar un grupo = medir antes (ida y vuelta en
#     caliente con una VM de laboratorio) y cambiar esta constante en un PR. No
#     es configurable por entorno (`readonly`), como pidió la revisión de #291.
# Firma ilegible → se rechaza (no se adivina). Único escape, SOLO de
# laboratorio y por VMID: NV_LAB_ALLOW_CROSS_SILICON_LIVE=<esta VMID>.
# Args: firma origen, firma destino ("vendor|family|model"), modelo de CPU y,
# para el caso genérico entre silicios del grupo, los argumentos de -cpu del
# QEMU en marcha y la línea `flags` del destino.
LIVE_SILICON_MATCH="${LIVE_SILICON_MATCH:-model}"
readonly LIVE_GENERIC_SILICON_GROUPS="AuthenticAMD|25|17,AuthenticAMD|26|2"
# 0 si las dos firmas están en el mismo grupo (grupos separados por «;»,
# miembros por «,»).
_silicon_same_group() {
  local a="$1" b="$2" g m in_a in_b
  local -a _members
  local IFS=';'
  for g in $LIVE_GENERIC_SILICON_GROUPS; do
    in_a=0; in_b=0
    IFS=',' read -r -a _members <<< "$g"
    for m in "${_members[@]}"; do
      [[ "$m" == "$a" ]] && in_a=1
      [[ "$m" == "$b" ]] && in_b=1
    done
    (( in_a == 1 && in_b == 1 )) && return 0
  done
  return 1
}
# Caso genérico entre silicios del mismo grupo. Imprime el motivo del rechazo
# (vacío = se puede). Args: modelo, args de -cpu en marcha, flags del destino.
_generic_cross_silicon_why() {
  local cpu_model="$1" run_args="$2" dst_flags="$3" cfg_raw="${4-}" lc f tok
  lc=$(printf '%s' "$cpu_model" | tr '[:upper:]' '[:lower:]')
  [[ "$lc" =~ ^x86-64-v[234](-[a-z0-9]+)?$ ]] \
    || { echo "cpu=${cpu_model} no es un modelo genérico x86-64-v2/v3/v4"; return; }
  # La línea cpu: de la config, sin opciones: phys-bits=host, flags=… o
  # hidden=… pueden enseñar al invitado algo que depende del nodo (revisión).
  [[ "$cfg_raw" != *,* ]] \
    || { echo "la línea cpu: lleva opciones ('${cfg_raw}'), que pueden depender del nodo"; return; }
  [[ ",${run_args}," == *",enforce,"* ]] \
    || { echo "no pude confirmar 'enforce' en el -cpu del QEMU en marcha ('${run_args:0:80}')"; return; }
  local IFS=','
  for tok in $run_args; do
    case "$tok" in
      host-*|*phys-bits*|migratable=*|l3-cache*|hv-passthrough*|vendor=*|model-id=*|level=*|xlevel=*)
        echo "el -cpu en marcha lleva '${tok}', que depende del nodo"; return ;;
    esac
  done
  unset IFS
  # El modelo EFECTIVO manda: si el QEMU corre con AVX-512, el destino lo
  # necesita aunque la config ya diga otra cosa (cambio pendiente).
  [[ ",${run_args}," == *",+avx512f,"* ]] && lc="x86-64-v4"
  [[ -n "${dst_flags// /}" ]] || { echo "no pude leer las flags de CPU del destino"; return; }
  grep -qw tsc_scale <<< "$dst_flags" \
    || { echo "el destino no tiene tsc_scale (no puede conservar la frecuencia del TSC del invitado)"; return; }
  if [[ "$lc" == x86-64-v4* ]]; then
    for f in avx512f avx512bw avx512cd avx512dq avx512vl; do
      grep -qw "$f" <<< "$dst_flags" || { echo "x86-64-v4 y el destino no tiene ${f}"; return; }
    done
  fi
}
_live_silicon_guard() {
  local src_sig="$1" dst_sig="$2" cpu_model="$3" run_args="${4:-}" dst_flags="${5:-}" cfg_raw="${6-}"
  local lc why="" rule="mismo vendor|family|model" gwhy sv sf sm dv df dm
  IFS='|' read -r sv sf sm <<< "$src_sig"
  IFS='|' read -r dv df dm <<< "$dst_sig"
  [[ -n "$sv" && "$sf" =~ ^[0-9]+$ && "$sm" =~ ^[0-9]+$ && -n "$dv" && "$df" =~ ^[0-9]+$ && "$dm" =~ ^[0-9]+$ ]] \
    || _die "Firma de CPU ilegible (origen '${src_sig}', destino '${dst_sig}'): no se puede descartar un cambio de silicio en caliente. Para la VM (con el cliente avisado) y repite en FRÍO, o reintenta. Abortado antes de tocar la VM."
  lc=$(printf '%s' "$cpu_model" | tr '[:upper:]' '[:lower:]')
  if [[ "$lc" == "host" || "$lc" == "max" ]]; then
    [[ "$src_sig" == "$dst_sig" ]] \
      || why="cpu=${cpu_model} enseña al invitado la CPU real y origen ${SRC_NODE} [${src_sig//|/ }] y destino ${DST_NODE} [${dst_sig//|/ }] son silicios distintos (vendor family model)"
  else
    [[ "$LIVE_SILICON_MATCH" == model ]] \
      || _die "LIVE_SILICON_MATCH solo admite 'model' (vale '${LIVE_SILICON_MATCH}'): no hay modo global para relajar la regla. Para una VM de laboratorio: NV_LAB_ALLOW_CROSS_SILICON_LIVE=<vmid>."
    if [[ "$sv" == "$dv" && "$sf" == "$df" && "$sm" == "$dm" ]]; then
      :
    elif [[ "$sv" == "$dv" ]] && _silicon_same_group "${sv}|${sf}|${sm}" "${dv}|${df}|${dm}"; then
      gwhy=$(_generic_cross_silicon_why "$cpu_model" "$run_args" "$dst_flags" "$cfg_raw")
      if [[ -z "$gwhy" ]]; then
        rule="CPU genérica entre silicios del mismo grupo (enforce, tsc_scale"
        if [[ "$lc" == x86-64-v4* ]]; then rule+=", AVX-512)"; else rule+=")"; fi
      else
        why="cpu=${cpu_model}: origen ${SRC_NODE} [${src_sig//|/ }] y destino ${DST_NODE} [${dst_sig//|/ }] son silicios del mismo grupo, pero ${gwhy}"
      fi
    else
      why="cpu=${cpu_model}: cambia el silicio (origen ${SRC_NODE} [${src_sig//|/ }], destino ${DST_NODE} [${dst_sig//|/ }]; regla vendor|family|model, y no están en el mismo grupo de LIVE_GENERIC_SILICON_GROUPS)"
    fi
  fi
  if [[ -z "$why" ]]; then
    _ok "Silicio compatible para migrar en caliente: [${src_sig//|/ }] → [${dst_sig//|/ }], cpu=${cpu_model} (regla: ${rule})."
    return 0
  fi
  if [[ -n "${NV_LAB_ALLOW_CROSS_SILICON_LIVE:-}" && "${NV_LAB_ALLOW_CROSS_SILICON_LIVE}" == "${VMID}" ]]; then
    _warn "LAB OVERRIDE NV_LAB_ALLOW_CROSS_SILICON_LIVE=${VMID}: dejo pasar en caliente: ${why}. Solo VMs de laboratorio."
    return 0
  fi
  _die "Cambio de silicio — se rechaza la migración EN CALIENTE de la VM ${VMID}: ${why}. Regla: nada en caliente entre fabricantes; entre silicios distintos solo una CPU genérica x86-64-v* dentro de un grupo probado (hoy Genoa ↔ Turin). Si no, única vía: traslado en FRÍO con el cliente avisado (VM parada; con disco grande o enlace lento, kit de precopia ZFS + este script para rutas y Firestore, ver cabecera «Traslados en frío»). No cambies el modelo de CPU para esquivarlo: cambia el Hardware ID de SQX (política 10/10: solo en frío, con CHANGE_CPU=1 y el cliente avisado). Abortado antes de tocar la VM."
}

# LIVE migrations only: refuse AMD<->Intel for ANY cpu model. Args: source and
# dest "vendor|family|model" (from _node_cpu_sig) and the running cpu model
# (for the message). Returns 0 when both vendors are the same; dies otherwise,
# and also when a signature is unreadable (refuse to guess). The single escape
# hatch is the lab override NV_LAB_ALLOW_CROSS_VENDOR_LIVE=<this VMID>.
_live_cross_vendor_guard() {
  local src_sig="$1" dst_sig="$2" cpu_model="$3" src_vendor dst_vendor
  [[ "$src_sig" == *"|"*"|"* ]] || _die "Could not read source ${SRC_NODE} CPU signature (got: '${src_sig}'), so a cross-vendor LIVE migration cannot be ruled out. Stop the VM and migrate OFFLINE, or retry. Aborting before any VM state is touched."
  [[ "$dst_sig" == *"|"*"|"* ]] || _die "Could not read dest ${DST_NODE} CPU signature (got: '${dst_sig}'), so a cross-vendor LIVE migration cannot be ruled out. Stop the VM and migrate OFFLINE, or retry. Aborting before any VM state is touched."
  src_vendor="${src_sig%%|*}"; dst_vendor="${dst_sig%%|*}"
  [[ -n "$src_vendor" && -n "$dst_vendor" ]] || _die "Empty CPU vendor (source '${src_sig}', dest '${dst_sig}'). Refusing to guess. Aborting before any VM state is touched."
  [[ "$src_vendor" == "$dst_vendor" ]] && return 0
  if [[ -n "${NV_LAB_ALLOW_CROSS_VENDOR_LIVE:-}" && "${NV_LAB_ALLOW_CROSS_VENDOR_LIVE}" == "${VMID}" ]]; then
    _warn "LAB OVERRIDE NV_LAB_ALLOW_CROSS_VENDOR_LIVE=${VMID}: letting a LIVE ${src_vendor} → ${dst_vendor} migration through (cpu=${cpu_model}). Expect Windows to crash (BugCheck 0xA) ~20 s after resume. Lab VMs only."
    return 0
  fi
  _die "CPU vendor mismatch — refusing LIVE migration. Source ${SRC_NODE} is ${src_vendor}, dest ${DST_NODE} is ${dst_vendor}; VM ${VMID} runs cpu=${cpu_model}. This is refused for EVERY cpu model, x86-64-v4/v3 included: a named model does not hide the vendor (the guest keeps the one it booted on), and on 2026-10-10 a live AMD→Intel move with x86-64-v4 crashed Windows (BugCheck 0xA) ~20 s after resume, 2 of 2. Changing the cpu model does not fix it. The only way across vendors is OFFLINE: stop the VM (customer warned first — the SQX Hardware ID changes with the vendor) and re-run. Aborting before any VM state is touched."
}

# OFFLINE (VM parada) — constancia del aviso de Hardware ID (25/11/2026, revisión
# del PR #291). En frío cualquier CPU arranca, pero el invitado verá la del
# destino. Con un modelo genérico (x86-64-v*) el Hardware ID de SQX no cambia;
# con cpu=host/max, otro modelo con nombre o sin línea cpu (kvm64), si cambia
# vendor|family|model, sí. Igual que el kit scripts/coldmove (push), se exige
# ACK_HWID_CHANGE=<esta VMID> y CPU_NOTICE='<cuándo y por dónde se avisó>'. Este
# script nunca cambia la CPU (política 10/10). Firma ilegible → se rechaza.
_cold_hwid_guard() {
  local src_sig="$1" dst_sig="$2" cpu_model="$3" lc
  lc=$(printf '%s' "$cpu_model" | tr '[:upper:]' '[:lower:]')
  [[ "$lc" =~ ^x86-64-v[0-9]+(-[a-z0-9]+)?$ ]] && return 0
  [[ "$src_sig" =~ ^[^|]+\|[0-9]+\|[0-9]+$ && "$dst_sig" =~ ^[^|]+\|[0-9]+\|[0-9]+$ ]] \
    || _die "Firma de CPU ilegible (origen '${src_sig}', destino '${dst_sig}') para una VM parada con cpu=${cpu_model}: no se puede saber si cambia el Hardware ID. Reintenta. Abortado antes de tocar la VM."
  [[ "$src_sig" == "$dst_sig" ]] && return 0
  if [[ "${ACK_HWID_CHANGE:-}" == "${VMID}" && -n "${CPU_NOTICE:-}" ]]; then
    _warn "ACK_HWID_CHANGE=${VMID}: traslado en frío con cpu=${cpu_model} de [${src_sig//|/ }] a [${dst_sig//|/ }]; el Hardware ID de SQX cambiará (aviso al cliente: ${CPU_NOTICE})."
    return 0
  fi
  _die "VM ${VMID} parada con cpu=${cpu_model}: el silicio cambia (${SRC_NODE} [${src_sig//|/ }] → ${DST_NODE} [${dst_sig//|/ }]) y el invitado verá la CPU nueva al arrancar, así que el Hardware ID de SQX y las licencias del Market cambiarán. Hace falta dejar constancia del aviso al cliente: ACK_HWID_CHANGE=${VMID} CPU_NOTICE='<cuándo y por dónde se avisó>'. Abortado antes de tocar la VM."
}

# OFFLINE: una VM x86-64-v4 no arranca en un nodo sin AVX-512 (PVE pone
# `enforce`), y remote_migrate --delete ya habría borrado el origen. Se rechaza
# antes de copiar nada (2.ª revisión del PR #291). Flags ilegibles → se rechaza.
_cold_avx512_guard() {
  local cpu_model="$1" flags="$2" f
  [[ "$(printf '%s' "$cpu_model" | tr '[:upper:]' '[:lower:]')" == x86-64-v4* ]] || return 0
  [[ -n "${flags// /}" ]] || _die "No pude leer las flags de CPU de ${DST_NODE} para una VM ${cpu_model} parada: no se puede saber si arrancará allí. Abortado antes de tocar la VM."
  for f in avx512f avx512bw avx512cd avx512dq avx512vl; do
    grep -qw "$f" <<< "$flags" || _die "VM ${VMID} con cpu=${cpu_model}: ${DST_NODE} no tiene ${f} y la VM no arrancaría allí (y remote_migrate --delete borra el origen). Elige un destino con AVX-512, o traslado en frío con el kit (CHANGE_CPU=1 pone x86-64-v3, con el cliente avisado). Abortado antes de tocar la VM."
  done
}

# Reads Windows' boot time over the guest agent, on whichever node holds the VM
# (ssh fn = src_ssh before the move, dst_ssh after). Prints
# "OK <boot_epoch> <guest_now_epoch> <node_now_epoch>" or "FAIL <reason>"; never
# fails the script. Guest epochs come from the guest clock.
# qemu-ga can hand back ANOTHER process's output under a reused PID
# (memory/neuravps-qga-pid-reutilizado-nonce-2026-10-04.md), so this follows the
# fleet pattern (PR #261/#262): --synchronous 0, the command prints
# NV-RUN-<nonce> first, the SAME pid is polled until that line shows up, a
# foreign result is discarded and polled again, and after 3 it gives up. Never
# relaunches. Short -Command line on purpose (no -EncodedCommand: Defender).
# Optional 3rd arg "resync" (25/11/2026): same runner, but the guest runs
# `w32tm /resync` and the result is "OK <exitcode> <output>" (see
# _guest_time_resync).
_GUEST_BOOT_PY=$(cat <<'PY'
import json, os, subprocess, sys, time
vmid, budget = sys.argv[1], float(sys.argv[2])
mode = sys.argv[3] if len(sys.argv) > 3 else "boot"
nonce = os.urandom(16).hex()
end = time.monotonic() + budget

def qm(*args):
    left = max(5.0, end - time.monotonic())
    r = subprocess.run(["qm", "guest", *args], stdin=subprocess.DEVNULL,
                       capture_output=True, text=True, timeout=min(60.0, left))
    return (r.stdout or "") + (r.stderr or "")

def js(raw):
    try:
        return json.loads(raw[raw.index("{"):raw.rindex("}") + 1], strict=False)
    except Exception:
        return None

def short(raw):
    return " ".join((raw or "").split())[:160]

if mode == "resync":
    ps = (r"'NV-RUN-%s';$o=(w32tm /resync 2>&1|Out-String) -replace '\s+',' ';"
          r"'RC:'+$LASTEXITCODE;'OUT:'+$o.Trim();'NV-END-%s'") % (nonce, nonce)
else:
    ps = ("'NV-RUN-%s';$o=Get-CimInstance Win32_OperatingSystem;"
          "'BOOT:'+([DateTimeOffset]$o.LastBootUpTime).ToUnixTimeSeconds();"
          "'NOW:'+([DateTimeOffset](Get-Date)).ToUnixTimeSeconds();'NV-END-%s'") % (nonce, nonce)
try:
    raw = qm("exec", vmid, "--synchronous", "0", "--",
             "powershell", "-NoProfile", "-NonInteractive", "-Command", ps)
except Exception as e:
    print("FAIL exec-error " + short(str(e))); sys.exit()
d = js(raw)
pid = d.get("pid") if isinstance(d, dict) else None
if not pid:
    print("FAIL exec-error " + short(raw)); sys.exit()
foreign = 0
while True:
    if time.monotonic() > end:
        print("FAIL guest-timeout pid=%s" % pid); sys.exit()
    try:
        raw = qm("exec-status", vmid, str(pid))
    except subprocess.TimeoutExpired:
        continue
    d = js(raw)
    if not isinstance(d, dict):
        print("FAIL exec-status-error pid=%s %s" % (pid, short(raw))); sys.exit()
    if not d.get("exited"):
        time.sleep(1); continue
    body = (d.get("out-data") or "").lstrip("﻿ \t\r\n")
    first, _, rest = body.partition("\n")
    if first.strip() != "NV-RUN-" + nonce:
        foreign += 1
        if foreign >= 3:
            print("FAIL foreign-result pid=%s" % pid); sys.exit()
        continue
    break
if mode == "resync":
    rc, out = None, ""
    for line in rest.splitlines():
        k, _, v = line.strip().partition(":")
        if k == "RC" and v.strip().lstrip("-").isdigit():
            rc = int(v.strip())
        elif k == "OUT":
            out = v.strip()
    if "NV-END-" + nonce not in rest or rc is None:
        print("FAIL unreadable exitcode=%s %s" % (d.get("exitcode"), short(rest))); sys.exit()
    print(("OK %d %s" % (rc, short(out))).rstrip()); sys.exit()
vals = {}
for line in rest.splitlines():
    k, _, v = line.strip().partition(":")
    if k in ("BOOT", "NOW") and v.strip().lstrip("-").isdigit():
        vals[k] = int(v.strip())
if "NV-END-" + nonce not in rest or "BOOT" not in vals or "NOW" not in vals:
    print("FAIL unreadable exitcode=%s %s" % (d.get("exitcode"), short(rest))); sys.exit()
print("OK %d %d %d" % (vals["BOOT"], vals["NOW"], int(time.time())))
PY
)
_guest_boot_read() {
  local ssh_fn="$1" budget="${2:-45}" out
  out=$("$ssh_fn" "echo $(printf '%s' "$_GUEST_BOOT_PY" | base64 -w0) | base64 -d | python3 - '${VMID}' '${budget}'" 2>/dev/null | tail -n 1 | tr -d '\r') || true
  case "$out" in
    "OK "*|"FAIL "*) printf '%s\n' "$out" ;;
    *) printf 'FAIL node-error %s\n' "${out:0:120}" ;;
  esac
}

# `w32tm /resync` in a Windows guest that is RUNNING on dest after the move
# (25/11/2026). Each live pause leaves the guest clock behind (piloto Kademar
# 08/11: −2.0 s and −4.4 s) and MetaTrader/brokers notice. Best-effort: never
# fails the script. Args: <ssh_fn> <live 0|1>. After a live move a failure is a
# _warn; otherwise (cold move just booted: QGA may not be up yet and Windows
# syncs at startup anyway) only an _info. GUEST_TIME_RESYNC=0 turns it off.
GUEST_TIME_RESYNC="${GUEST_TIME_RESYNC:-1}"
GUEST_TIME_RESYNC_BUDGET_S="${GUEST_TIME_RESYNC_BUDGET_S:-45}"
# w32tm sale con 0 también cuando NO sincroniza porque w32time aún no tiene
# muestras (26/11/2026, VMs 963/1267 tras salir de Kademar: «El equipo no se
# sincronizó porque no tenía información hora disponible» / «did not resync
# because no time data was available»). Ese caso se reintenta y, si persiste, es
# un aviso, no un ✅ (medido: w32time lo corrige solo en ~5 min).
GUEST_TIME_RESYNC_RETRIES="${GUEST_TIME_RESYNC_RETRIES:-2}"
GUEST_TIME_RESYNC_RETRY_S="${GUEST_TIME_RESYNC_RETRY_S:-15}"
_w32tm_no_data() {
  grep -qiE 'no time data|did not resync|no se sincroniz|no ten.a informaci' <<< "$1"
}
_guest_time_resync() {
  local ssh_fn="$1" live="${2:-0}" out msg try=0
  [[ "$GUEST_TIME_RESYNC" == "1" ]] || return 0
  while :; do
    out=$("$ssh_fn" "echo $(printf '%s' "$_GUEST_BOOT_PY" | base64 -w0) | base64 -d | python3 - '${VMID}' '${GUEST_TIME_RESYNC_BUDGET_S}' resync" 2>/dev/null | tail -n 1 | tr -d '\r') || true
    case "$out" in "OK 0"|"OK 0 "*) _w32tm_no_data "$out" || break ;; *) break ;; esac
    (( try >= GUEST_TIME_RESYNC_RETRIES )) && break
    try=$(( try + 1 ))
    _info "w32tm /resync: w32time aún sin muestras de hora; reintento ${try}/${GUEST_TIME_RESYNC_RETRIES} en ${GUEST_TIME_RESYNC_RETRY_S}s."
    sleep "$GUEST_TIME_RESYNC_RETRY_S"
  done
  case "$out" in
    "OK 0"|"OK 0 "*)
      if _w32tm_no_data "$out"; then
        msg="w32tm /resync en la VM ${VMID} no sincronizó (w32time sin muestras de hora tras ${try} reintentos: ${out#OK 0 })"
      else
        _ok "Reloj del invitado resincronizado (w32tm /resync): ${out#OK 0}"
        return 0
      fi ;;
    "OK "*)   msg="w32tm /resync en la VM ${VMID} devolvió rc=$(cut -d' ' -f2 <<<"$out"): $(cut -d' ' -f3- <<<"$out")" ;;
    "FAIL "*) msg="no se pudo lanzar w32tm /resync en la VM ${VMID} por el guest agent (${out})" ;;
    *)        msg="no se pudo lanzar w32tm /resync en la VM ${VMID} (nodo: ${out:0:120})" ;;
  esac
  if [[ "$live" == "1" ]]; then
    _warn "${msg}. El reloj de Windows puede ir unos segundos atrasado tras la pausa de la migración; se corrige solo en la siguiente sincronización de w32time, o a mano: qm guest exec ${VMID} -- w32tm /resync"
  else
    _info "${msg} (traslado en frío: Windows sincroniza al arrancar; no es un fallo)."
  fi
  return 0
}

# After a LIVE move: wait until the guest has run GUEST_REBOOT_SETTLE_S on dest,
# read the boot time again (retrying while QGA is silent, up to
# GUEST_REBOOT_DEADLINE_S after resume) and compare. Sets GUEST_REBOOTED=1 and
# GUEST_REBOOT_DETAIL; a reading that never arrives is only a warning.
_guest_reboot_postcheck() {
  [[ -n "$PRE_GUEST_BOOT" && -n "$RESUMED_AT" ]] || return 0
  local wait_s res="" post="" guest_now="" node_now="" boot_vs_resume
  wait_s=$(( GUEST_REBOOT_SETTLE_S - (SECONDS - RESUMED_AT) ))
  if (( wait_s > 0 )); then
    _info "Waiting ${wait_s}s so the guest has run ${GUEST_REBOOT_SETTLE_S}s on dest before re-reading Windows' boot time…"
    sleep "$wait_s"
  fi
  while :; do
    res=$(_guest_boot_read dst_ssh 45)
    if [[ "$res" == "OK "* ]]; then
      read -r _ post guest_now node_now <<< "$res"
      break
    fi
    (( SECONDS - RESUMED_AT < GUEST_REBOOT_DEADLINE_S )) || break
    sleep 10
  done
  if [[ -z "$post" ]]; then
    _warn "Could not re-read Windows' boot time on dest ${GUEST_REBOOT_DEADLINE_S}s after resume (${res}). Whether VM ${VMID} rebooted after the migration is UNKNOWN — not treated as a failure; check its System log (BugCheck/Kernel-Power 41) if the customer reports a restart."
    return 0
  fi
  if _guest_boot_changed "$PRE_GUEST_BOOT" "$post"; then
    GUEST_REBOOTED=1
    # Guest clock → BASE clock via the node's clock at the same reading.
    boot_vs_resume="?"
    if [[ -n "$RESUMED_EPOCH" && "$guest_now" =~ ^[0-9]+$ && "$node_now" =~ ^[0-9]+$ ]]; then
      boot_vs_resume=$(( post - guest_now + node_now - RESUMED_EPOCH ))
    fi
    GUEST_REBOOT_DETAIL="boot time $(date -u -d "@${PRE_GUEST_BOOT}" +%FT%TZ 2>/dev/null || echo "$PRE_GUEST_BOOT") before the move, $(date -u -d "@${post}" +%FT%TZ 2>/dev/null || echo "$post") after it (booted ${boot_vs_resume}s after the VM was seen running on dest)"
    _log_to_file ERROR "GUEST_REBOOTED vm=${VMID} dest=${DST_NODE}: ${GUEST_REBOOT_DETAIL}"
  else
    _ok "Windows did not reboot: boot time unchanged on dest ($(date -u -d "@${post}" +%FT%TZ 2>/dev/null || echo "$post"))."
  fi
}

# Files ONE `migration_guest_rebooted` doc for an exit-86 move, whoever ran the
# script (defrag, batch or a human at a shell). The 5-minute liveness sweep
# (functions/node_liveness.py: check_migration_guest_rebooted) turns it into a
# single mail to soporte@ with the customer's email, and stamps `alertedAt`; the
# defrag failure mail leaves these VMIDs to that mail instead of repeating them.
# Same pattern as migration_degraded. Best-effort: never masks the exit 86.
_report_guest_rebooted() {
  python3 - "$VMID" "$SRC_NODE" "$DST_NODE" "$GUEST_REBOOT_DETAIL" <<'PYREB' || _warn "Could not file migration_guest_rebooted for VM ${VMID}: nobody will be mailed — tell soporte@ by hand."
import os, sys, socket
try:
    import firebase_admin
    from firebase_admin import credentials, firestore
    creds = os.environ.get("FIREBASE_CREDENTIALS_FILE", "/etc/firebase-credentials.json")
    if not firebase_admin._apps:
        firebase_admin.initialize_app(credentials.Certificate(creds))
    firestore.client().collection("migration_guest_rebooted").document().set({
        "vmid": int(sys.argv[1]), "src": sys.argv[2], "dest": sys.argv[3],
        "detail": sys.argv[4], "host": socket.gethostname(),
        "at": firestore.SERVER_TIMESTAMP,
    })
except Exception as e:  # noqa: BLE001
    sys.stderr.write(f"guest-rebooted event failed: {e}\n")
    sys.exit(1)
PYREB
}

# rc 0 = Windows rebooted between the two readings: the boot time moved later
# by more than the clock-correction tolerance. Args: pre_boot post_boot [tol].
_guest_boot_changed() {
  local pre="$1" post="$2" tol="${3:-$GUEST_REBOOT_TOLERANCE_S}"
  [[ "$pre" =~ ^[0-9]+$ && "$post" =~ ^[0-9]+$ ]] || return 1
  (( post - pre > tol ))
}

# ----- Pre-migration node package convergence ---------------------------------
# Live (online) migration requires the destination's pve-qemu-kvm to be at least
# as new as the source's; independently-patched nodes drift, and a newer source
# than dest fails the migration. We converge BOTH nodes before touching the VM.
#
# On Proxmox the blessed upgrade is `apt dist-upgrade` (plain `apt upgrade` holds
# back kernel/qemu and is explicitly discouraged in the Proxmox docs), so that is
# what actually moves pve-qemu-kvm forward.
#
# Safe w.r.t. running guests: a new qemu binary only applies to processes started
# AFTER the upgrade — already-running VMs keep their existing qemu until they are
# migrated/restarted, and dist-upgrade never reboots the node or any guest.
#
# IMPORTANT: this is identical to the per-node payload in migrate_vms_batch.sh —
# keep the two in sync. Markers (APT_UPGRADE_*) are parsed by both callers.
# Set SKIP_NODE_APT_UPGRADE=1 to bypass (emergency / offline-repo situations).
_APT_REMOTE_PAYLOAD='
set -o pipefail
export DEBIAN_FRONTEND=noninteractive
LOCK="-o DPkg::Lock::Timeout=300"
CONF="-o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold"
if ! apt-get $LOCK update -qq; then echo "APT_UPGRADE_FAIL apt-get update failed" >&2; exit 1; fi
n=$(LC_ALL=C apt-get -s dist-upgrade 2>/dev/null | awk "/^[0-9]+ upgraded,/{print \$1; exit}")
n=${n:-0}
if [ "$n" -eq 0 ]; then echo "APT_UPGRADE_SKIP already current"; exit 0; fi
echo "APT_UPGRADE_RUN $n package(s) pending"
if ! apt-get $LOCK $CONF -y dist-upgrade; then echo "APT_UPGRADE_FAIL dist-upgrade failed" >&2; exit 1; fi
echo "APT_UPGRADE_DONE"
'

# _apt_dist_upgrade <ssh_fn> <label> — runs the payload on one node via the
# given multiplexed SSH function. _die (abort this migration) on any failure.
_apt_dist_upgrade() {
  local ssh_fn="$1" label="$2" line
  if [[ "${SKIP_NODE_APT_UPGRADE:-0}" == "1" ]]; then
    _warn "SKIP_NODE_APT_UPGRADE=1 — not upgrading ${label}; QEMU parity NOT guaranteed."
    return 0
  fi
  _info "Pre-migration apt dist-upgrade on ${label}…"
  # Stream remote output to our log; capture it too so we can assert on markers.
  local out
  out=$("$ssh_fn" "$_APT_REMOTE_PAYLOAD" 2>&1) || {
    while IFS= read -r line; do [[ -n "$line" ]] && _warn "[${label}] $line"; done <<< "$out"
    _die "apt dist-upgrade failed on ${label} — aborting migration (QEMU parity not guaranteed)."
  }
  while IFS= read -r line; do [[ -n "$line" ]] && _info "[${label}] $line"; done <<< "$out"
  if grep -q 'APT_UPGRADE_SKIP' <<< "$out"; then
    _ok "${label} already current — nothing to upgrade."
  elif grep -q 'APT_UPGRADE_DONE' <<< "$out"; then
    _ok "${label} dist-upgrade complete."
  else
    _die "apt dist-upgrade on ${label} produced no success marker — aborting (QEMU parity not guaranteed)."
  fi
}

# ----- Clase de memoria del nodo: por nodeType, no por el nombre (25/11/2026) ---
# Decide dos cosas que antes se sacaban del NOMBRE (*AX162* / *EX44*): el globo
# de una VPS E al cambiar de clase y si se copia el historial del reconciliador
# de globo. Con el nodo Kademar (0000266-KDM-9755, nodeType SQX, solo vps-e) el
# nombre no dice nada: caía en «other», no se adaptaba el globo y una E de
# EX44 (memory 61440, globo = memory) llegaba con globo = 60 GB a una caja
# compartida. La fuente de verdad del tipo de nodo es proxmox_nodes.nodeType,
# puesto a mano (regla de Iván del 04/11; el defrag ya lo usa así):
#   SQX   → «shared»:    caja SQX multi-VM con reconciliador; suelo de globo de
#                        la E = VPSE_BALLOON_MIN_MB (AX162, AX102-SQX, Kademar).
#   VPS-E → «dedicated»: EX44 de una sola E; globo = memory (no se desinfla).
#   otro (MT5…) → «other»: no se toca nada.
# Si Firestore no contesta, respaldo por nombre (*AX162*/*-KDM-* → shared,
# *EX44* → dedicated) y se avisa: nunca peor que antes.
NODE_TYPE_SRC=""; NODE_TYPE_DST=""; _NODE_TYPES_LOADED=0
# proxmox_nodes.provider (26/11/2026): "" / "hetzner" = flota Hetzner; otro
# valor (hoy "kademar") = nodo externo, sin clave de flota (B+). Ver
# _node_is_external.
NODE_PROVIDER_SRC=""; NODE_PROVIDER_DST=""
# Rellena NODE_TYPE_SRC / NODE_TYPE_DST una sola vez.
_node_types_load() {
  (( _NODE_TYPES_LOADED == 1 )) && return 0
  _NODE_TYPES_LOADED=1
  local out
  out=$(timeout 60 python3 - "$SRC_NODE" "$DST_NODE" <<'PYNT' 2>/dev/null
import os, sys
import firebase_admin
from firebase_admin import credentials, firestore
creds = os.environ.get("FIREBASE_CREDENTIALS_FILE", "/etc/firebase-credentials.json")
if not firebase_admin._apps:
    firebase_admin.initialize_app(credentials.Certificate(creds))
db = firestore.client()
for node in sys.argv[1:3]:
    snap = db.collection("proxmox_nodes").document(node).get()
    if not snap.exists:
        t, prov = "NO-DOC", "-"
    else:
        d = snap.to_dict() or {}
        t = str(d.get("nodeType") or "").strip().replace(" ", "_") or "NO-FIELD"
        # Sin campo = desconocido ("-"), NO "hetzner": _node_is_external cae
        # entonces al respaldo por nombre/IPv6 (revisión: un doc de Kademar sin
        # provider no puede llevarse un token de root).
        prov = str(d.get("provider") or "").strip().lower().replace(" ", "_") or "-"
    print("NT %s %s %s" % (node, t, prov))
PYNT
) || true
  NODE_TYPE_SRC=$(awk -v n="$SRC_NODE" '$1=="NT" && $2==n {print $3; exit}' <<<"$out")
  NODE_TYPE_DST=$(awk -v n="$DST_NODE" '$1=="NT" && $2==n {print $3; exit}' <<<"$out")
  NODE_PROVIDER_SRC=$(awk -v n="$SRC_NODE" '$1=="NT" && $2==n {print $4; exit}' <<<"$out")
  NODE_PROVIDER_DST=$(awk -v n="$DST_NODE" '$1=="NT" && $2==n {print $4; exit}' <<<"$out")
  if [[ -z "$NODE_TYPE_SRC" || -z "$NODE_TYPE_DST" ]]; then
    _warn "No pude leer proxmox_nodes.nodeType de ${SRC_NODE}/${DST_NODE} en Firestore; la clase de memoria sale del nombre (respaldo)."
    return 0
  fi
  local n t
  for n in SRC DST; do
    t="NODE_TYPE_${n}"; local node_var="${n}_NODE"
    case "${!t}" in
      NO-DOC)   _warn "proxmox_nodes/${!node_var} no existe en Firestore; su clase de memoria sale del nombre (respaldo)." ;;
      NO-FIELD) _warn "proxmox_nodes/${!node_var} no tiene nodeType; su clase de memoria sale del nombre (respaldo)." ;;
    esac
  done
}
# <node_id> <nodeType|""> → shared | dedicated | other
_mem_class() {
  local node="$1" nt
  nt=$(printf '%s' "${2:-}" | tr '[:lower:]' '[:upper:]')
  case "$nt" in
    SQX)   echo shared; return ;;
    VPS-E) echo dedicated; return ;;
    ""|-|NO-DOC|NO-FIELD) ;;        # sin dato: respaldo por nombre
    *)     echo other; return ;;
  esac
  case "$node" in
    *AX162*|*-KDM-*) echo shared ;;
    *EX44*)          echo dedicated ;;
    *)               echo other ;;
  esac
}

# ----- Nodos externos (Kademar, B+) -------------------------------------------
# 0 si el nodo es externo (no Hetzner). Fuente: proxmox_nodes.provider; si
# Firestore no contesta o no hay dato, respaldo conservador: nombre *-KDM-* o
# IPv6 fuera de los prefijos de Hetzner (2a01:4f8::/32, 2a01:4f9::/32) cuentan
# como externos. Args: nodo, provider ("" si no se leyó), IPv6 del nodo.
_node_is_external() {
  local node="$1" prov="${2:-}" ip="${3:-}"
  prov=$(printf '%s' "$prov" | tr '[:upper:]' '[:lower:]')
  case "$prov" in
    hetzner) return 1 ;;
    ""|-)    ;;
    *)       return 0 ;;
  esac
  [[ "$node" == *-KDM-* ]] && return 0
  ip=$(printf '%s' "$ip" | tr '[:upper:]' '[:lower:]')
  [[ "$ip" == 2a01:4f8:* || "$ip" == 2a01:4f9:* ]] && return 1
  return 0
}

# ----- Token de migración ------------------------------------------------------
# `pvesh remote_migrate` corre en el ORIGEN y entra en el API del destino con un
# token creado en el destino para esta migración. Entre nodos Hetzner (todos con
# la clave de flota) es un token de root@pam con --privsep=0, como siempre.
# Si el ORIGEN es un nodo externo (Kademar en B+: sin clave de flota ni service
# account), darle un token de root completo de un nodo Hetzner rompería B+. Ahí
# el token es ACOTADO (26/11/2026): --privsep=1, caduca a las TOKEN_TTL_S y solo
# lleva lo que exige el destino de una migración remota (Qemu.pm `mtunnel`:
# VM.Allocate en /vms/<vmid> y Sys.Incoming en /; Datastore.AllocateSpace en el
# almacenamiento; SDN.Use en el puente):
#   /vms/<vmid>                 NVMigInVM  (VM.*: crear y configurar ESA VM)
#   /                           NVMigInSys (Sys.Incoming, sin propagar)
#   /storage/<TARGET_STORAGE>   NVMigInDS
#   /sdn/zones/localnetwork     NVMigInSDN
# Con ese token no se puede tocar ninguna otra VM ni el nodo. Los roles se
# quedan definidos en el nodo (no dan nada sin una ACL); las ACL y el token se
# borran al acabar, también si la migración falla.
TOKEN_TTL_S="${TOKEN_TTL_S:-43200}"
TOKEN_RESTRICTED=0
readonly _NVMIG_PRIVS_VM="VM.Allocate,VM.Audit,VM.Config.CDROM,VM.Config.CPU,VM.Config.Cloudinit,VM.Config.Disk,VM.Config.HWType,VM.Config.Memory,VM.Config.Network,VM.Config.Options,VM.Migrate,VM.PowerMgmt"
_token_create() {
  local out acl_tok="root@pam!${TOKEN_NAME}" code
  dst_ssh "pveum user token remove root@pam '${TOKEN_NAME}'" >/dev/null 2>&1 || true
  if (( TOKEN_RESTRICTED == 1 )); then
    _info "Creating RESTRICTED migration token on dest (source ${SRC_NODE} is external, B+)…"
    out=$(dst_ssh "set -e
      ensure_role() { pveum role add \"\$1\" --privs \"\$2\" >/dev/null 2>&1 || pveum role modify \"\$1\" --privs \"\$2\" >/dev/null; }
      ensure_role NVMigInVM '${_NVMIG_PRIVS_VM}'
      ensure_role NVMigInSys 'Sys.Audit,Sys.Incoming'
      ensure_role NVMigInDS 'Datastore.AllocateSpace,Datastore.Audit'
      ensure_role NVMigInSDN 'SDN.Use'
      echo ROLES-OK" 2>&1) || true
    [[ "$out" == *ROLES-OK* ]] || _die "Could not prepare the NVMigIn* roles on dest: ${out:0:300}"
    # Alta del token aparte: su salida lleva el secreto y nunca va a un mensaje.
    TOKEN_CREATED=1
    out=$(dst_ssh "pveum user token add root@pam '${TOKEN_NAME}' --privsep 1 --expire \$(( \$(date +%s) + ${TOKEN_TTL_S} )) --comment 'migrate_vm ${VMID} from external ${SRC_NODE}' 2>&1") \
      || _die "pveum token add (restricted) failed on dest (output withheld: it may contain the secret)."
  else
    _info "Creating migration token on dest…"
    TOKEN_CREATED=1
    out=$(dst_ssh "pveum user token add root@pam '${TOKEN_NAME}' --privsep=0 2>&1") \
      || _die "pveum token add failed on dest (output withheld: it may contain the secret)."
  fi
  TOKEN_SECRET=$(printf '%s' "$out" | grep -oE '[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}' | head -1 || true)
  [[ -n "$TOKEN_SECRET" ]] || _die "Could not parse token secret from pveum output."
  if (( TOKEN_RESTRICTED == 1 )); then
    out=$(dst_ssh "set -e
      pveum acl modify '/vms/${VMID}' --tokens '${acl_tok}' --roles NVMigInVM --propagate 0
      pveum acl modify / --tokens '${acl_tok}' --roles NVMigInSys --propagate 0
      pveum acl modify '/storage/${TARGET_STORAGE}' --tokens '${acl_tok}' --roles NVMigInDS --propagate 0
      pveum acl modify /sdn/zones/localnetwork --tokens '${acl_tok}' --roles NVMigInSDN --propagate 1
      echo ACL-OK" 2>&1) || true
    [[ "$out" == *ACL-OK* ]] || _die "Could not grant the restricted token's ACLs on dest: ${out//${TOKEN_SECRET}/<secret>}"
    # Comprobación con el propio token de las lecturas que hace remote_migrate
    # antes de abrir el túnel (GET /cluster/status → Sys.Audit). Se hace EN el
    # destino, contra 127.0.0.1, por el SSH ya autenticado: el token no viaja a
    # un 8006 sin verificar (revisión) ni aparece en la línea de órdenes (va por
    # stdin como cabecera).
    code=$(printf 'Authorization: PVEAPIToken=root@pam!%s=%s\n' "$TOKEN_NAME" "$TOKEN_SECRET" \
             | dst_ssh "curl -sk -o /dev/null -w '%{http_code}' --max-time 15 -H @- https://127.0.0.1:8006/api2/json/cluster/status" 2>/dev/null || true)
    if [[ "$code" == 000 || -z "$code" ]]; then
      _warn "Could not pre-check the restricted token on ${DST_NODE} (HTTP ${code:-none}); remote_migrate will tell."
    elif [[ "$code" != 200 ]]; then
      _die "The restricted token cannot read /cluster/status on ${DST_NODE} (HTTP ${code}): remote_migrate would fail before copying anything."
    fi
  fi
  _ok "Token created on dest$( (( TOKEN_RESTRICTED == 1 )) && echo " (restricted to VM ${VMID}, expires in ${TOKEN_TTL_S}s)")."
}
# Borra el token (y sus ACL si era acotado). Idempotente; nunca aborta.
_token_cleanup() {
  (( TOKEN_CREATED == 1 )) || return 0
  local acl_tok="root@pam!${TOKEN_NAME}"
  if (( TOKEN_RESTRICTED == 1 )); then
    dst_ssh "pveum acl delete '/vms/${VMID}' --tokens '${acl_tok}' --roles NVMigInVM >/dev/null 2>&1
      pveum acl delete / --tokens '${acl_tok}' --roles NVMigInSys >/dev/null 2>&1
      pveum acl delete '/storage/${TARGET_STORAGE}' --tokens '${acl_tok}' --roles NVMigInDS >/dev/null 2>&1
      pveum acl delete /sdn/zones/localnetwork --tokens '${acl_tok}' --roles NVMigInSDN >/dev/null 2>&1
      true" >/dev/null 2>&1 || true
  fi
  # Éxito solo si el listado responde con JSON válido y el token ya no está
  # (revisión: con remove y list fallando a la vez se daba por borrado).
  if dst_ssh "pveum user token remove root@pam '${TOKEN_NAME}' >/dev/null 2>&1
      out=\$(pveum user token list root@pam --output-format json 2>/dev/null) || exit 3
      printf '%s' \"\$out\" | python3 -c 'import json,sys; d=json.load(sys.stdin); sys.exit(1 if any(t.get(\"tokenid\")==sys.argv[1] for t in d) else 0)' '${TOKEN_NAME}'" >/dev/null 2>&1; then
    _ok "Token removed on dest."
    TOKEN_CREATED=0
  else
    _warn "Could not confirm the migration token is gone on ${DST_NODE}: remove it by hand (pveum user token remove root@pam ${TOKEN_NAME}; restricted tokens also expire on their own)."
  fi
}

# ----- BBR solo hacia el destino, solo durante el traslado ------------------------
# Medido el 26/11/2026 (un flujo TCP, 0000265 FSN ↔ Kademar): hacia Kademar,
# cubic da 268-348 Mbit/s y BBR 851; desde Kademar, ~840 con los dos. La ruta de
# entrada a Kademar pierde paquetes y cubic se frena; el túnel de la migración
# (websocket al 8006 del destino) es UN flujo que abre el ORIGEN. Así que, si
# uno de los dos extremos es externo, se pone en el origen una ruta /128 hacia
# el destino con `congctl bbr` mientras dura el remote_migrate y se quita
# después (también si falla). No toca el resto del tráfico del nodo, ni el de
# los túneles GRE (el control de congestión solo afecta a TCP local).
# MIGRATE_BBR=auto (por defecto: solo con un extremo externo) | 1 | 0.
MIGRATE_BBR="${MIGRATE_BBR:-auto}"
BBR_ROUTE_ADDED=0
_bbr_route_arm() {
  local out
  out=$(src_ssh "modprobe tcp_bbr 2>/dev/null
    if [ -n \"\$(ip -6 route show '${DST_IPV6}/128' 2>/dev/null)\" ]; then echo EXISTS; exit 0; fi
    set -- \$(ip -6 route get '${DST_IPV6}' 2>/dev/null | sed -n 's/.* via \\([^ ]*\\) dev \\([^ ]*\\).*/\\1 \\2/p')
    [ -n \"\${2:-}\" ] || { echo NOGW; exit 0; }
    ip -6 route add '${DST_IPV6}/128' via \"\$1\" dev \"\$2\" congctl bbr && echo ADDED || echo FAIL" 2>/dev/null || true)
  case "$out" in
    *ADDED*)  BBR_ROUTE_ADDED=1; _ok "BBR toward ${DST_NODE} on ${SRC_NODE} for this migration (temporary /128 route)." ;;
    *EXISTS*) _info "There is already a /128 route to ${DST_IPV6} on ${SRC_NODE}; left as is (no BBR route added)." ;;
    *NOGW*|*FAIL*) _warn "Could not add the temporary BBR route on ${SRC_NODE} (${out}); the migration goes on with the default congestion control (slower toward an external node)." ;;
    *)        BBR_ROUTE_ADDED=2   # respuesta perdida: puede que sí se pusiera; el desarme lo comprueba
              _warn "No answer while adding the temporary BBR route on ${SRC_NODE}; it may or may not be there (checked again when removing)." ;;
  esac
}
# Solo borra una /128 hacia el destino que siga siendo la nuestra (congctl
# bbr). Si dos traslados comparten origen y destino y el primero la quita, el
# segundo no pierde nada: el control de congestión se fija al abrir la conexión.
_bbr_route_disarm() {
  if (( BBR_ROUTE_ADDED == 2 )); then
    # Propiedad incierta (respuesta perdida): podría ser una /128 ajena. Se deja.
    _warn "Not touching any /128 route to ${DST_IPV6} on ${SRC_NODE}: whether this run added it is unknown. If 'ip -6 route show ${DST_IPV6}/128' shows 'congctl bbr' and nobody else set it, remove it by hand."
    BBR_ROUTE_ADDED=0
    return 0
  fi
  (( BBR_ROUTE_ADDED == 1 )) || return 0
  if src_ssh "r=\$(ip -6 route show '${DST_IPV6}/128' 2>/dev/null)
      case \"\$r\" in *'congctl bbr'*) ip -6 route del '${DST_IPV6}/128' ;; *) true ;; esac" >/dev/null 2>&1; then
    _info "Temporary BBR route to ${DST_IPV6} removed on ${SRC_NODE}."
  else
    _warn "Could not remove the temporary BBR route on ${SRC_NODE}: ip -6 route del ${DST_IPV6}/128 (harmless if the source VM is gone, but remove it)."
  fi
  BBR_ROUTE_ADDED=0
}

# ----- Globo de la VPS E al cambiar de clase de memoria -----------------------
# (03/07 EX44↔AX162; por nodeType desde el 25/11/2026.) Dedicated (EX44) =
# balloon == memory; shared (SQX multi-VM) = suelo VPSE_BALLOON_MIN_MB. La RAM
# (memory) no se toca. rc 0 = hecho o no hacía falta; rc 1 = falló el qm set.
VPSE_BALLOON_MIN_MB="${VPSE_BALLOON_MIN_MB:-47104}"
_vpse_balloon_adapt() {
  local src_fam dst_fam mem_mb target
  _node_types_load
  src_fam=$(_mem_class "$SRC_NODE" "$NODE_TYPE_SRC"); dst_fam=$(_mem_class "$DST_NODE" "$NODE_TYPE_DST")
  _info "vps-e: clase de memoria ${SRC_NODE}=${src_fam} (nodeType ${NODE_TYPE_SRC:-?}) → ${DST_NODE}=${dst_fam} (nodeType ${NODE_TYPE_DST:-?})."
  [[ "$src_fam" != "$dst_fam" && "$dst_fam" != "other" ]] || return 0
  mem_mb=$(dst_ssh "qm config '${VMID}'" 2>/dev/null | sed -n 's/^memory:[[:space:]]*//p' | head -1 | tr -d '\r' || true)
  if [[ "$dst_fam" == "shared" ]]; then target="$VPSE_BALLOON_MIN_MB"; else target="${mem_mb:-61440}"; fi
  if dst_ssh "qm set '${VMID}' --balloon '${target}'" >/dev/null 2>&1; then
    _ok "vps-e balloon adapted for ${dst_fam} dest: balloon=${target} MiB (memory=${mem_mb:-?}, sin cambiar)."
    return 0
  fi
  _warn "Could not set balloon=${target} on dest — set it manually: qm set ${VMID} --balloon ${target}"
  return 1
}
BALLOON_PENDING_DIR="${MIGRATE_STATE_DIR:-/var/lib/migrate_vm}/balloon-pending"
_balloon_mark() {
  mkdir -p "$BALLOON_PENDING_DIR" 2>/dev/null \
    && printf '%s %s\n' "$SRC_NODE" "$DST_NODE" > "$BALLOON_PENDING_DIR/${VMID}" 2>/dev/null \
    || _warn "No pude dejar la marca de globo pendiente en $BALLOON_PENDING_DIR (si la ejecución se corta, el globo de la VPS E habrá que ajustarlo a mano)."
}
_balloon_unmark() {
  rm -f "$BALLOON_PENDING_DIR/${VMID}" 2>/dev/null || true
}

# ----- Embedded Firestore helper (writes servers/{proxmoxId == VMID}) ----------
# Requires firebase_admin + /etc/firebase-credentials.json on BASE.
_firestore_update_servers() {
  python3 - "$@" <<'PY'
import argparse, os, sys
from pathlib import Path
try:
    import firebase_admin
    from firebase_admin import credentials, firestore
    try:
        from google.cloud.firestore_v1 import FieldFilter
        FF = True
    except ImportError:
        FF = False
except ImportError:
    sys.stderr.write("firebase_admin not installed\n"); sys.exit(3)

CREDS = os.environ.get("FIREBASE_CREDENTIALS_FILE", "/etc/firebase-credentials.json")

def init():
    if firebase_admin._apps: return True
    if not Path(CREDS).is_file():
        sys.stderr.write(f"missing creds: {CREDS}\n"); return False
    try:
        firebase_admin.initialize_app(credentials.Certificate(CREDS))
        return True
    except Exception as e:
        sys.stderr.write(f"firebase init failed: {e}\n"); return False

def docs_for_vmid(db, vmid):
    ref = db.collection("servers")
    q = ref.where(filter=FieldFilter("proxmoxId", "==", vmid)) if FF else ref.where("proxmoxId", "==", vmid)
    return list(q.stream())

def selected_base_ipv4(config, location):
    """Closed selector shared with the application watchdog; no network changes."""
    selection = config.get('activeBases', {'b0': 'legacy', 'b1': 'legacy'})
    if not isinstance(selection, dict) or set(selection) != {'b0', 'b1'}:
        raise ValueError('activeBases must contain exactly b0 and b1')
    if any(not isinstance(v, str) or v not in ('legacy', 'ecc') for v in selection.values()):
        raise ValueError('activeBases values must be legacy or ecc')
    role = {'falkenstein': 'b0', 'helsinki': 'b1'}.get(str(location or '').strip().lower())
    if role is None:
        return None
    addresses = {
        'legacy': {'b0': '188.40.153.120', 'b1': '37.27.135.250'},
        'ecc': {'b0': '116.202.118.221', 'b1': '95.216.102.179'},
    }
    return addresses[selection[role]][role]

p = argparse.ArgumentParser()
p.add_argument("--vmid", type=int, required=True)
p.add_argument("--maintenance", choices=("true", "false"))
p.add_argument("--node-id", default=None)
p.add_argument("--ipv6", default=None)
# Escritor PRE-ARMADO (corte temprano, 01/10/2026): hace todas las lecturas y
# la inicialización de Firebase por adelantado y escribe en cuanto aparece este
# fichero. Arrancar Python + Firebase cuesta 1-2 s, y en el corte cada segundo
# cuenta: la otra BASE solo mueve la ruta cuando el disparador ve el `nodeId`.
p.add_argument("--wait-file", default=None)
p.add_argument("--wait-timeout", type=float, default=0)
# --connection-url REMOVED 2026-07-07: legacy field, URL is generated everywhere.
args = p.parse_args()

if not init(): sys.exit(1)
db = firestore.client()
docs = docs_for_vmid(db, args.vmid)
if not docs:
    sys.stderr.write(f"no servers/* with proxmoxId={args.vmid}\n"); sys.exit(2)

patch = {}
if args.maintenance is not None:    patch["maintenance"] = (args.maintenance == "true")
if args.node_id is not None:
    patch["nodeId"] = args.node_id
    # Denormalize the destination node's datacenter so the panel/emails show
    # the region-aware connection URL (sqx-hel / sqx-fsn) after a migration
    # that crosses regions.
    try:
        nsnap = db.collection("proxmox_nodes").document(args.node_id).get()
        if nsnap.exists:
            ndata = nsnap.to_dict() or {}
            patch["location"] = ndata.get("location") or ""
            # D2 (2026-07-07): the node's egress IPv4 is mirrored on the
            # server doc (panel "Acceso a Internet" / broker allowlists) —
            # refresh it IMMEDIATELY on migration, same rule as nodeId/ipv6.
            # ⚠️ Solo para el modelo VIEJO. Una VM del esquema nuevo NO sale por
            # la IP de su nodo sino por la de su BASE, asi que espejar la del
            # nodo aqui le enseñaria al cliente en el panel una IP que no es la
            # suya — y es la que copia en la lista blanca de su broker.
            _ip6_vm = (args.ipv6 or (docs[0].to_dict() or {}).get("ipv6") or "")
            _es_nuevo = str(_ip6_vm).strip().lower().startswith("2a01:4f9:c01f:e:")
            if _es_nuevo:
                _cfg = db.collection("config").document("failover_watchdog").get(retry=None, timeout=5)
                _base = selected_base_ipv4(
                    (_cfg.to_dict() or {}) if _cfg.exists else {}, ndata.get("location"))
                if _base:
                    patch["publicIpv4"] = _base
            elif ndata.get("server_ipv4"):
                patch["publicIpv4"] = ndata["server_ipv4"]
    except Exception:
        pass
if args.ipv6 is not None:           patch["ipv6"]        = args.ipv6
if not patch:
    sys.exit(0)

if args.wait_file:
    import time
    print("FS_ARMED", flush=True)
    deadline = time.monotonic() + args.wait_timeout
    while not os.path.exists(args.wait_file):
        if time.monotonic() > deadline:
            print("FS_WAIT_TIMEOUT", flush=True)
            sys.exit(4)
        time.sleep(0.05)

for d in docs:
    db.collection("servers").document(d.id).update(patch)
if args.wait_file:
    from datetime import datetime, timezone
    print("FS_WRITTEN " + datetime.now(timezone.utc).strftime("%H:%M:%S.%f")[:-3], flush=True)
sys.exit(0)
PY
}

# ----- ¿Dónde está la VM? ------------------------------------------------------
# `qm config` falla igual si la VM no existe que si el nodo no contesta, y tomar
# lo segundo por lo primero manda las rutas y Firestore a una copia residual con
# el original vivo. Aquí «no está» solo se dice con prueba: el nodo contesta,
# /etc/pve está montado, no hay config y no hay ningún QEMU con ese número.
# → «PRESENT <qmpstatus> <lock|->» | «ABSENT» | «ORPHAN» (QEMU sin config) | «UNREADABLE»
_vm_probe() {   # <src_ssh|dst_ssh>
  local out
  out=$("$1" "V='${VMID}'"'
    c=/etc/pve/qemu-server/$V.conf
    [ -r /etc/pve/.version ] && [ -d /etc/pve/qemu-server/ ] && command -v pgrep >/dev/null || exit 3
    if [ -e "$c" ]; then
      s=$(qm status "$V" --verbose) || exit 4
      q=$(printf "%s\n" "$s" | sed -n "s/^qmpstatus: //p"); [ -n "$q" ] || q=$(printf "%s\n" "$s" | sed -n "s/^status: //p")
      l=$(sed -n "/^\[/q; s/^lock: //p" "$c") || exit 5
      [ -n "$q" ] && echo "NVX PRESENT $q ${l:--}"
    else
      pgrep -f "^[^ ]*kvm -id $V " >/dev/null; r=$?    # solo el 1 prueba que no hay ninguno; 2 y 3 son errores de pgrep
      [ "$r" = 0 ] && echo "NVX ORPHAN"; [ "$r" = 1 ] && echo "NVX ABSENT"
    fi' 2>/dev/null | tr -d '\r' | sed -n 's/^NVX //p' | head -n1) || true
  printf '%s\n' "${out:-UNREADABLE}"
}
_vm_probe_sure() {   # <src_ssh|dst_ssh>: insiste antes de rendirse
  local i r=UNREADABLE
  for ((i=0; i<VM_PROBE_TRIES; i++)); do
    (( i > 0 )) && sleep "$VM_PROBE_WAIT_S"
    r=$(_vm_probe "$1"); [[ "$r" != UNREADABLE ]] && break
  done
  printf '%s\n' "$r"
}
# Tras remote_migrate. $1 = 1 si la cancelamos nosotros: entonces no basta con
# que haya una config, la VM tiene que verse EN MARCHA en el nodo que se elija.
# → «moved …» (solo está en el destino) | «kept …» (sigue en el origen) | «uncertain …»
_migration_verdict() {
  local cancelled="$1" s d i v=""
  for ((i=0; i<12; i++)); do
    s=$(_vm_probe_sure src_ssh); d=$(_vm_probe_sure dst_ssh)
    case "$s|$d" in
      "ABSENT|PRESENT "*)
        if [[ "$d" == "PRESENT stopped migrate" ]]; then v=uncertain
        elif [[ "$cancelled" == 1 && "$d" != "PRESENT running "* ]]; then v=uncertain
        else v=moved; fi ;;
      "PRESENT "*)
        # Lock puesto = la tarea puede seguir viva. Y el destino tiene que cuadrar: sin
        # nada, o con una copia parada. Ilegible, con un QEMU suelto o con la VM en otro
        # estado, el origen ya no es prueba de nada. Tras un traslado en caliente, una
        # VM parada en los dos lados tampoco dice cuál es la buena.
        v=uncertain
        if [[ "$s" != *" migrate" && ( "$d" == ABSENT || "$d" == "PRESENT stopped "* ) ]]; then
          if [[ "$s" == "PRESENT running "* ]]; then v=kept
          elif [[ "$cancelled" != 1 && ( -z "${ONLINE_FLAG:-}" || "$d" == ABSENT ) ]]; then v=kept; fi
        fi ;;
      *) v=uncertain ;;
    esac
    # Lo ilegible ya se ha reintentado; lo demás puede ser un paso intermedio.
    [[ "$v" != uncertain || "$s$d" == *UNREADABLE* ]] && break
    sleep 5
  done
  printf '%s origen %s: %s; destino %s: %s\n' "$v" "$SRC_NODE" "$s" "$DST_NODE" "$d"
}
# ¿Había empezado ya el corte temprano (ruta de esta base + Firestore → destino)?
_cut_started() {
  [[ "${ROUTES_TOUCHED:-0}" == 1 ]] || [[ -n "${CUT_DIR:-}" && ( -e "$CUT_DIR/fs.go" || -e "$CUT_DIR/commit.done" ) ]] && echo si || echo no
}
_uncertain() {
  local cut
  DST_NODE="${DST_NODE:-nodo ${NEW_NODE_NUM:-?}}"; SRC_NODE="${SRC_NODE:-(origen desconocido)}"
  MIGRATION_UNCERTAIN=1
  cut="corte_iniciado=$(_cut_started)"
  _log_to_file ERROR "MIGRATION_UNCERTAIN vm=${VMID} ${cut}: $*; exit ${EXIT_UNCERTAIN}"
  if [[ "$cut" == *=si ]]; then
    cut+=" (OJO: la ruta de esta base y Firestore YA apuntan, o están a punto, a ${DST_NODE}: $(cat "${CUT_DIR:-/nada}/commit.done" 2>/dev/null || echo 'sin registro del corte temprano'))"
  else
    cut+=" (rutas y Firestore, como estaban antes de empezar)"
  fi
  printf '❌ %s\n' "MIGRATION_UNCERTAIN vm=${VMID} ${cut}: $*. A partir de aquí NO se toca nada: ni rutas, ni nodeId, ni 'qm start', ni se ha borrado ninguna copia. NO reintentar ni arrancar nada. Mirar 'qm status ${VMID} --verbose' y 'qm config ${VMID}' en ${SRC_NODE} y en ${DST_NODE}, y qué nodeId dice Firestore. Si la VM sigue en el origen puede haberse quedado sin hookscript: qm set ${VMID} --hookscript ${HOOKSCRIPT}." >&2
  exit "$EXIT_UNCERTAIN"
}

# state.json dice que la VM ya está en el destino, y state.json puede ir por
# detrás. Antes de escribir nodeId hace falta verla allí AHORA y, si Firestore la
# tiene en otro nodo, ver que en ese ya no está. rc 1 = no se sabe qué dice Firestore.
_eqdst_prove() {   # <nodo destino>
  local other d s ips
  DST_NODE="$1"; SRC_NODE="(desconocido)"
  other=$(python3 - "$VMID" <<'PY' 2>/dev/null
import os, sys, firebase_admin
from firebase_admin import credentials, firestore
firebase_admin.initialize_app(credentials.Certificate(os.environ.get("FIREBASE_CREDENTIALS_FILE", "/etc/firebase-credentials.json")))
db = firestore.client()
n = [(d.to_dict() or {}).get("nodeId") or "-" for d in db.collection("servers").where(filter=firestore.FieldFilter("proxmoxId", "==", int(sys.argv[1]))).stream()]
print(n[0] if len(n) == 1 else f"?{len(n)}")
PY
) || return 1
  # Sin nodeId («-») tampoco se sabe qué otro nodo habría que mirar.
  [[ -n "$other" && "$other" != \?* && "$other" != - ]] || return 1
  [[ "$other" == "$DST_NODE" ]] && other=""
  ips=$(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print(d.get(sys.argv[2],"-"), d.get(sys.argv[3],"-"))' "$PVE_NODES_FILE" "$DST_NODE" "$other" 2>/dev/null) || ips="- -"
  read -r DST_IPV6 SRC_IPV6 <<<"$ips"; [[ -n "$other" ]] && SRC_NODE="$other"
  SSH_CTL_DIR=$(mktemp -d -t mvm.XXXXXX)
  d=$(_vm_probe_sure dst_ssh); s=ABSENT
  [[ -n "$other" ]] && s=$(_vm_probe_sure src_ssh)
  _ssh_close
  [[ "$d" == "PRESENT "* && "$d" != "PRESENT stopped migrate" && "$s" == ABSENT ]] \
    || _uncertain "el estado de esta base la da ya en ${DST_NODE}, pero en vivo no se confirma. Destino ${DST_NODE}: ${d}; Firestore dice ${SRC_NODE}: ${s}"
}

# Deferred from the resolver: state.json says VM is already in dest's /64,
# but Firestore may still be stale (e.g. previous run was interrupted between
# NAT sync and the Firestore update). Reconcile the doc and exit before any
# SSH or rollback machinery initialises.
if (( SRC_EQ_DST == 1 )); then
  RECONCILE=$(VMID="$VMID" NEW_NODE_NUM="$NEW_NODE_NUM" PVE_NODES_FILE="$PVE_NODES_FILE" \
              python3 - <<'PY' 2>/dev/null || true
import ipaddress, json, os, sys
vmid       = int(os.environ["VMID"])
target_num = int(os.environ["NEW_NODE_NUM"])
nodes      = json.load(open(os.environ["PVE_NODES_FILE"]))
for h, ip in nodes.items():
    head = h.split("-", 1)[0]
    if head.isdigit() and int(head) == target_num:
        parts = ipaddress.IPv6Address(ip).exploded.split(":")
        prefix = ":".join(p.lstrip("0") or "0" for p in parts[:4]) + "::"
        print(h, f"{prefix}{vmid:x}"); sys.exit(0)
sys.exit(1)
PY
)
  if [[ -n "$RECONCILE" ]]; then
    read -r RC_DST_NODE RC_EXPECTED_IPV6 <<< "$RECONCILE"
    _info "Source equals destination (${RC_DST_NODE}); reconciling Firestore in case a prior run was interrupted…"
    # NO tocar `ipv6` aquí. Este resolver la calcula desde el prefijo
    # del nodo destino, y como el script es idempotente y se re-ejecuta a
    # propósito tras un fallo parcial, escribirla machacaría la IDENT de una VM
    # del modelo nuevo — y la Cloud Function lo propagaría a las DOS bases,
    # dejando al cliente inalcanzable. Se reconcilia el nodo, que
    # sí cambian; la dirección no cambia nunca al migrar.
    _rc_fs_args=(--vmid "$VMID" --node-id "$RC_DST_NODE")
    _info "Se reconcilia nodeId pero NO ipv6: la dirección no depende del nodo."
    if ! _eqdst_prove "$RC_DST_NODE"; then
      _uncertain "no se pudo leer en Firestore en qué nodo está (o no hay un único servidor con ese número), así que no se sabe qué otro nodo comprobar. Mirar /etc/firebase-credentials.json"
    elif _firestore_update_servers "${_rc_fs_args[@]}" 2>/dev/null; then
      _ok "Firestore reconciled (or was already up-to-date)."
    else
      _uncertain "la VM está comprobada en ${RC_DST_NODE}, pero Firestore no se ha podido escribir (Firestore reconcile failed; mirar /etc/firebase-credentials.json)"
    fi
  else
    _uncertain "el estado de esta base la da ya en el destino, pero no se sabe qué nodo es el ${NEW_NODE_NUM} (${PVE_NODES_FILE})"
  fi
  # Globo de VPS E pendiente de una ejecución anterior cortada tras mover rutas/Firestore.
  if [[ -f "$BALLOON_PENDING_DIR/${VMID}" ]]; then
    read -r _bp_src _bp_dst < "$BALLOON_PENDING_DIR/${VMID}" || true
    if [[ -n "${RC_DST_NODE:-}" && "${_bp_dst:-}" == "$RC_DST_NODE" ]]; then
      SRC_NODE="$_bp_src"; DST_NODE="$_bp_dst"
      DST_IPV6=$(DST_NODE="$DST_NODE" PVE_NODES_FILE="$PVE_NODES_FILE" python3 -c 'import json,os; print(json.load(open(os.environ["PVE_NODES_FILE"])).get(os.environ["DST_NODE"],""))' 2>/dev/null || true)
      if [[ -n "$DST_IPV6" ]]; then
        SSH_CTL_DIR=$(mktemp -d -t mvm.XXXXXX)
        _info "Globo de VPS E pendiente de una ejecución anterior (${SRC_NODE} → ${DST_NODE}): lo termino."
        if _vpse_balloon_adapt; then _balloon_unmark; fi
        _ssh_close
      else
        _warn "Globo de VPS E pendiente para ${DST_NODE}, pero no encuentro su IP en $PVE_NODES_FILE: ajústalo a mano."
      fi
    else
      _warn "Hay una marca de globo pendiente para la VM ${VMID} hacia ${_bp_dst:-?}, pero la VM está en ${RC_DST_NODE:-?}: no la aplico (revisa $BALLOON_PENDING_DIR/${VMID})."
    fi
  fi
  exit 0
fi



# Corte medido por Proxmox, contra el techo. Vacío = bien; si no, qué pasa.
_cut_problem() {   # <registro de remote_migrate>
  local ms
  ms=$(sed -nE 's/.*average migration speed: .* - downtime ([0-9]+) ms.*/\1/p' "$1" 2>/dev/null | tail -n1)
  if [[ -z "$ms" ]]; then echo "el registro de Proxmox no dice cuánto duró el corte"
  elif (( ms > MIGRATE_DOWNTIME * 1000 )); then echo "el corte duró ${ms} ms y el techo era de ${MIGRATE_DOWNTIME} s"
  fi
}

_wait_status_dst() {
  local want="$1" timeout="${2:-60}" elapsed=0 cur
  while (( elapsed < timeout )); do
    cur=$(dst_ssh "qm status '${VMID}'" 2>/dev/null | awk -F': ' '/status:/{print $2; exit}' | tr -d '\r' || true)
    [[ "$cur" == "$want" ]] && return 0
    sleep 3; (( elapsed += 3 ))
  done
  return 1
}

# After a COMMITTED online migration the dest VM can sit in `inmigrate` well
# beyond a few seconds on a slow/degraded cutover (multi-minute downtime, laggy
# dest). Wait up to `timeout` for `running`; if the cutover left the VM
# `stopped` (dest QEMU exited on a too-long blackout), nudge it cold ONCE — the
# disks are already on dest, so a cold start is safe. Best-effort: returns
# non-zero WITHOUT dying, so the caller fix-forwards (commit routing to dest)
# instead of rolling back to a source that remote_migrate --delete already removed.
_ensure_running_dst() {
  # NB: do NOT reference `timeout` in arithmetic on the declaration line
  # (`deadline=$(( SECONDS + timeout ))`) — under `set -u` bash expands the
  # arithmetic before the sibling local is assigned → "timeout: unbound
  # variable" abort. Use the same elapsed-counter shape as _wait_status_dst.
  local timeout="${1:-300}" elapsed=0 nudged=0 cur=""
  while (( elapsed < timeout )); do
    cur=$(dst_ssh "qm status '${VMID}'" 2>/dev/null | awk -F': ' '/status:/{print $2; exit}' | tr -d '\r' || true)
    if [[ "$cur" == "running" ]]; then return 0; fi
    if [[ "$cur" == "stopped" && $nudged -eq 0 ]]; then
      _warn "VM ${VMID} is 'stopped' on dest after cutover — nudging with 'qm start' (disks are on dest; cold start is safe)."
      dst_ssh "qm start '${VMID}'" >/dev/null 2>&1 || true
      nudged=1
    fi
    sleep 3; (( elapsed += 3 ))
  done
  # Never reached 'running'. If we never saw 'stopped' to nudge (e.g. stuck in
  # 'inmigrate'/locked), try one cold start before handing off to manual triage.
  if (( nudged == 0 )); then
    dst_ssh "qm start '${VMID}'" >/dev/null 2>&1 || true
    if _wait_status_dst running 60; then return 0; fi
  fi
  return 1
}

# ----- Corte temprano (01/10/2026) ---------------------------------------------
# Medido en laboratorio: con todo al final, una migración en vivo dejaba la VM
# 25-35 s sin red útil también DENTRO de la región, y MetaTrader perdía el
# bróker. Aparte de la pausa de QEMU, el hueco lo hacían dos cosas nuestras:
#   1. La MAC de la puerta de enlace (`vmbr0`) es distinta en cada nodo. Al
#      reanudar, Windows sigue mandando a la del nodo viejo ~8 s, hasta que su
#      caché ARP caduca. El RARP de QEMU actualiza switches, no al invitado.
#   2. Las BASE mueven la ruta /128 y /32 de la VM al túnel del nodo nuevo solo
#      cuando el disparador ve el `nodeId` nuevo en Firestore — y este script lo
#      escribía al final: 12-18 s después de reanudar. Mientras tanto la vuelta
#      llegaba al nodo viejo, que la INUNDABA a todas las VMs de su `vmbr0`
#      (16-34 VMs ajenas en cada migración medida).
# Ahora, en las migraciones en vivo, un vigía en el nodo destino espera el RARP
# con el que QEMU anuncia la VM al terminar y, en ese mismo instante:
#   - le manda a la VM (solo a su MAC) un ARP gratuito de 10.64.255.1 y un NA de
#     fe80::1 con la MAC de este `vmbr0` → sale por la puerta nueva en ~20 ms;
#   - avisa a esta BASE, que mueve SU ruta al túnel del destino al momento,
#     suelta el escritor de Firestore ya armado (→ el disparador mueve la otra
#     BASE en 3-5 s) y pone un `blackhole` temporal de las direcciones de la VM
#     en el nodo viejo, que descarta la vuelta tardía en vez de inundarla.
# Si el vigía no llega a ver el RARP, se hace lo mismo en cuanto la verificación
# confirma que la VM está en destino (respaldo). EARLY_CUTOVER=0 lo apaga todo.
EARLY_CUTOVER="${EARLY_CUTOVER:-1}"
RESUME_WATCH_TTL_S="${RESUME_WATCH_TTL_S:-14400}"   # tope del vigía (disco grande + RAM)
SRC_BLACKHOLE_TTL_S="${SRC_BLACKHOLE_TTL_S:-300}"   # el blackhole del nodo viejo se retira solo; 0 = no ponerlo
BASE_NAT_ENV="${BASE_NAT_ENV:-/etc/default/base-nat}"
CUT_DIR=""; _CUT_WATCH_PID=""; _CUT_FS_PID=""; _CUT_LOOP_PID=""; VM_MAC=""
CUT_COMMITTED=0

# Corre en el nodo DESTINO. argv: nvx-resume-watch <vmid> <mac> <ipv4|""> <ttl>
read -r -d '' _RESUME_WATCH_PY <<'PY' || true
import os, select, socket, struct, sys, time
from datetime import datetime, timezone
VM_MAC = bytes.fromhex(sys.argv[3].replace(':', ''))
VM_IP = sys.argv[4]
TTL = float(sys.argv[5])
BR_NAME = os.environ.get('NVX_BRIDGE', 'vmbr0')
GW4 = socket.inet_aton(os.environ.get('NVX_GW4', '10.64.255.1'))
GW6 = socket.inet_pton(socket.AF_INET6, os.environ.get('NVX_GW6', 'fe80::1'))
BR = bytes.fromhex(open(f'/sys/class/net/{BR_NAME}/address').read().strip().replace(':', ''))
def ts(): return datetime.now(timezone.utc).strftime('%H:%M:%S.%f')[:-3]
def arp(op, tha, tpa):
    return VM_MAC + BR + b'\x08\x06' + struct.pack('!HHBBH', 1, 0x0800, 6, 4, op) + BR + GW4 + tha + tpa
def csum(b):
    if len(b) % 2: b += b'\0'
    s = sum(struct.unpack('!%dH' % (len(b) // 2), b))
    while s >> 16: s = (s & 0xffff) + (s >> 16)
    return (~s) & 0xffff
def na():
    dst = socket.inet_pton(socket.AF_INET6, 'ff02::1')
    body = struct.pack('!BBHI', 136, 0, 0, 0xA0000000) + GW6 + struct.pack('!BB', 2, 1) + BR
    pseudo = GW6 + dst + struct.pack('!I3xB', len(body), 58)
    body = body[:2] + struct.pack('!H', csum(pseudo + body)) + body[4:]
    return VM_MAC + BR + b'\x86\xdd' + struct.pack('!IHBB', 0x60000000, len(body), 58, 255) + GW6 + dst + body
socks = []
for proto in (0x8035, 0x0806):          # RARP de QEMU; ARP por si lo anuncia el invitado
    s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(proto))
    s.bind((BR_NAME, 0)); socks.append(s)
tx = socket.socket(socket.AF_PACKET, socket.SOCK_RAW); tx.bind((BR_NAME, 0))
print('ARMED', ts(), BR.hex(':'), flush=True)
end = time.time() + TTL
seen = None
while seen is None and time.time() < end:
    for s in select.select(socks, [], [], 1.0)[0]:
        f = s.recv(2048)
        if f[6:12] == VM_MAC:
            seen = 'rarp' if f[12:14] == b'\x80\x35' else 'arp'
            break
if seen is None:
    print('TIMEOUT', ts(), flush=True); sys.exit(3)
print('RESUMED', ts(), seen, flush=True)
for i in range(4):
    if VM_IP:
        vip = socket.inet_aton(VM_IP)
        tx.send(arp(2, VM_MAC, vip)); tx.send(arp(1, b'\0' * 6, GW4))
    tx.send(na())
    if i == 0: print('ANNOUNCED', ts(), flush=True)
    time.sleep(0.4)
PY

# ----- Regla de gracia entre regiones (01/10/2026) -----------------------------
# Entre regiones morían TODAS las conexiones aunque el corte fuera instantáneo:
# el nodo destino saca a la VM por el túnel de SU región (tabla 101), así que los
# flujos viejos llegan a una BASE que no tiene su conntrack (otra IP de salida) y
# las respuestas siguen volviendo por la vieja. La regla: en el destino, durante
# GRACE_TTL_S, un TCP de la VM que el nodo recoge A MITAD (sin SYN: es de antes
# de la migración) se marca con `ct mark` y sale por el túnel de la región VIEJA;
# esa BASE lo reconoce, lo traduce con la IP de siempre y devuelve las respuestas
# al nodo nuevo, porque su ruta /32 ya apunta allí. Los SYN nuevos no se marcan:
# salen por la tabla 101 con la IP de la región nueva. Solo TCP (UDP no se
# distingue) y solo IPv4 (la IPv6 IDENT no lleva NAT). Caduca sola: el set tiene
# timeout y cada flujo conserva su marca mientras viva. Si el túnel viejo cae,
# la tabla 111/112 se queda sin ruta y el flujo sigue por la 101: muere, como
# habría muerto sin la regla.
GRACE_CROSS_REGION="${GRACE_CROSS_REGION:-1}"  # ON desde 02/10: validada en real (VM749 240→248→240, 0 cortes, marcas arrastradas); apagar con GRACE_CROSS_REGION=0
GRACE_TTL_S="${GRACE_TTL_S:-86400}"
SRC_TUN=""; DST_TUN=""; GRACE_ON=0
# Marcas que ARRASTRA la VM (02/10/2026, tras la X1 real de la VM749 240→248):
# una VM que ya saltó de región trae flujos marcados en su nodo actual (nacidos
# en la región vieja). La versión del 01/10 los trataba en el siguiente salto
# como nacidos en el ORIGEN (o borraba la gracia en un salto dentro de región):
# en la vuelta 248→240 los nacidos en HEL antes de la X1 habrían salido por
# tun-fsn hacia b0, que no tiene su conntrack, y habrían muerto. Ahora se leen
# los flujos marcados en el origen y se llevan al destino por 4-tupla:
#   - nacidos en la región del destino → @homeflows: sin marca, tabla 101;
#   - nacidos en la otra región → @helflows/@fsnflows: marca de su región;
#   - el resto de TCP recogido a mitad → región del origen (solo si cambia).
# La clave lleva la IP de la VM para no mezclar VMs del mismo nodo y para que
# `clear` pueda vaciar solo lo suyo.
read -r -d '' _GRACE_NODE_SH <<'SH' || true
set -e
op="$1"; ip4="${2:-}"; ttl="${3:-86400}"; old="${4:-}"; dst_tun="${5:-}"; flows="${6:-}"
mark_of() { case "$1" in hel) echo 0x4e5601 ;; fsn) echo 0x4e5602 ;; *) return 1 ;; esac; }
tbl_of()  { case "$1" in hel) echo 111 ;; fsn) echo 112 ;; *) return 1 ;; esac; }
ensure_region() {   # tabla 111/112 y su ip rule; falla si el túnel no existe
  local r="$1" m t
  m=$(mark_of "$r") && t=$(tbl_of "$r") || return 1
  ip link show "tun-$r" >/dev/null 2>&1 || { echo "GRACE_NO_TUN tun-$r"; return 1; }
  ip route replace default dev "tun-$r" table "$t"
  # `ip rule show` imprime "from all fwmark 0x4e5602 iif vmbr0 lookup 112": el iif va
  # ENTRE fwmark y lookup. Buscar "fwmark M lookup T" seguido no casaba nunca, y el
  # segundo VM hacia el mismo nodo repetía el add → "File exists" → set -e → sin gracia.
  ip rule show | grep -Eq "fwmark $m( .*)? lookup $t([[:space:]]|\$)" || ip rule add pref 99 iif vmbr0 fwmark "$m" lookup "$t"
}
ensure_table() {
  nft list table inet nvxgrace >/dev/null 2>&1 || nft -f - <<'NFT'
table inet nvxgrace {
  set hel4 { type ipv4_addr; flags timeout; }
  set fsn4 { type ipv4_addr; flags timeout; }
  set privada4 { type ipv4_addr; flags interval; elements = { 10.0.0.0/8, 100.64.0.0/10, 172.16.0.0/12, 192.168.0.0/16 } }
  set homeflows { type ipv4_addr . ipv4_addr . inet_service . inet_service; flags timeout; }
  set helflows { type ipv4_addr . ipv4_addr . inet_service . inet_service; flags timeout; }
  set fsnflows { type ipv4_addr . ipv4_addr . inet_service . inet_service; flags timeout; }
  chain pre {
    type filter hook prerouting priority mangle; policy accept;
    iifname "vmbr0" ip saddr . ip daddr . tcp dport . tcp sport @homeflows ct state new counter return comment "nvx-home"
    iifname "vmbr0" ip saddr . ip daddr . tcp dport . tcp sport @helflows ct state new counter ct mark set 0x4e5601 meta mark set 0x4e5601 return comment "nvx-flow-hel"
    iifname "vmbr0" ip saddr . ip daddr . tcp dport . tcp sport @fsnflows ct state new counter ct mark set 0x4e5602 meta mark set 0x4e5602 return comment "nvx-flow-fsn"
    iifname "vmbr0" ip saddr @hel4 ip daddr != @privada4 tcp flags & syn == 0 ct state new counter ct mark set 0x4e5601 comment "nvx-gen-hel"
    iifname "vmbr0" ip saddr @fsn4 ip daddr != @privada4 tcp flags & syn == 0 ct state new counter ct mark set 0x4e5602 comment "nvx-gen-fsn"
    iifname "vmbr0" ct mark { 0x4e5601, 0x4e5602 } meta mark set ct mark
  }
}
NFT
  # Tabla creada por la versión del 01/10 (sin flujos): se amplía en caliente.
  # `insert` pone la regla al PRINCIPIO, así que van en orden inverso para que
  # queden home, hel, fsn y después las genéricas.
  if ! nft list set inet nvxgrace homeflows >/dev/null 2>&1; then
    for s in homeflows helflows fsnflows; do
      nft add set inet nvxgrace "$s" '{ type ipv4_addr . ipv4_addr . inet_service . inet_service; flags timeout; }'
    done
    nft insert rule inet nvxgrace pre iifname "vmbr0" ip saddr . ip daddr . tcp dport . tcp sport @fsnflows ct state new counter ct mark set 0x4e5602 meta mark set 0x4e5602 return comment '"nvx-flow-fsn"'
    nft insert rule inet nvxgrace pre iifname "vmbr0" ip saddr . ip daddr . tcp dport . tcp sport @helflows ct state new counter ct mark set 0x4e5601 meta mark set 0x4e5601 return comment '"nvx-flow-hel"'
    nft insert rule inet nvxgrace pre iifname "vmbr0" ip saddr . ip daddr . tcp dport . tcp sport @homeflows ct state new counter return comment '"nvx-home"'
  fi
}
clear_vm() {   # todo lo de esta VM en este nodo: dirección y flujos
  nft delete element inet nvxgrace hel4 "{ $ip4 }" 2>/dev/null || true
  nft delete element inet nvxgrace fsn4 "{ $ip4 }" 2>/dev/null || true
  local s e
  for s in homeflows helflows fsnflows; do
    e=$(nft -j list set inet nvxgrace "$s" 2>/dev/null | python3 -c '
import json, sys
ip, out = sys.argv[1], []
try:
    data = json.load(sys.stdin)
except Exception:
    data = {}
for it in data.get("nftables", []):
    for e in (it.get("set") or {}).get("elem") or []:
        v = e.get("elem", {}).get("val") if isinstance(e, dict) and "elem" in e else e
        c = v.get("concat") if isinstance(v, dict) else None
        if c and str(c[0]) == ip:
            out.append(" . ".join(str(x) for x in c))
print(", ".join(out))
' "$ip4") || true
    [ -n "$e" ] && nft delete element inet nvxgrace "$s" "{ $e }" 2>/dev/null || true
  done
}
if [ "$op" = clear ]; then
  clear_vm; echo "GRACE_CLEAR $ip4"; exit 0
fi
dreg="${dst_tun#tun-}"
mark_of "$dreg" >/dev/null || { echo "GRACE_BAD_TUN $dst_tun"; exit 1; }
ensure_table
clear_vm
gen="-"
if [ -n "$old" ]; then
  oreg="${old#tun-}"
  mark_of "$oreg" >/dev/null || { echo "GRACE_BAD_TUN $old"; exit 1; }
  ensure_region "$oreg" || exit 1
  nft add element inet nvxgrace "${oreg}4" "{ $ip4 timeout ${ttl}s }"
  gen="$oreg"
fi
home=""; hel=""; fsn=""; nh=0; nl=0; nf=0; skipped=0
IFS=',' read -ra F <<< "$flows"
for f in "${F[@]}"; do
  IFS=':' read -r reg da dp sp <<< "$f"
  echo "$da" | grep -Eq '^[0-9]{1,3}(\.[0-9]{1,3}){3}$' || continue
  case "$dp$sp" in *[!0-9]*|"") continue ;; esac
  el="$ip4 . $da . $dp . $sp timeout ${ttl}s"
  if [ "$reg" = "$dreg" ]; then home="${home:+$home, }$el"; nh=$((nh+1))
  elif [ "$reg" = hel ]; then hel="${hel:+$hel, }$el"; nl=$((nl+1))
  elif [ "$reg" = fsn ]; then fsn="${fsn:+$fsn, }$el"; nf=$((nf+1))
  fi
done
[ -n "$home" ] && nft add element inet nvxgrace homeflows "{ $home }"
for r in hel fsn; do
  eval "els=\$$r"
  [ -n "$els" ] || continue
  if ensure_region "$r"; then nft add element inet nvxgrace "${r}flows" "{ $els }"
  else skipped=$((skipped + $([ "$r" = hel ] && echo $nl || echo $nf))); fi
done
echo "GRACE_ON ip=$ip4 generica=$gen home=$nh hel=$nl fsn=$nf sin_tunel=$skipped destino=$dreg"
SH

# Salida de `conntrack -L -p tcp -s <ip4>` en el ORIGEN → flujos que la VM trae
# marcados de un salto anterior, como "hel:<daddr>:<dport>:<sport>,…". conntrack
# imprime la marca en DECIMAL (0x4e5601 = 5133825); se aceptan ambas formas.
# Solo la tupla ORIGINAL (la primera src/dst/sport/dport) y solo si sale de la VM.
_grace_flows_from_conntrack() {   # <ip4> < salida de conntrack
  awk -v ip="$1" '
    $1 != "tcp" { next }
    / TIME_WAIT | CLOSE / { next }
    {
      src = dst = sp = dp = mk = ""
      for (i = 1; i <= NF; i++) {
        split($i, kv, "=")
        if (kv[1] == "src"   && src == "") src = kv[2]
        else if (kv[1] == "dst"   && dst == "") dst = kv[2]
        else if (kv[1] == "sport" && sp  == "") sp  = kv[2]
        else if (kv[1] == "dport" && dp  == "") dp  = kv[2]
        else if (kv[1] == "mark") mk = tolower(kv[2])
      }
      if (src != ip) next
      if (mk == "5133825" || mk == "0x4e5601" || mk == "0x004e5601") reg = "hel"
      else if (mk == "5133826" || mk == "0x4e5602" || mk == "0x004e5602") reg = "fsn"
      else next
      if (dst !~ /^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$/ || sp !~ /^[0-9]+$/ || dp !~ /^[0-9]+$/) next
      key = reg ":" dst ":" dp ":" sp
      if (!(key in seen)) { seen[key] = 1; out = out (out == "" ? "" : ",") key }
    }
    END { print out }'
}

_egress_tun() {   # <ssh_fn> → túnel de la tabla 101 del nodo (tun-hel|tun-fsn)
  "$1" "ip route show table 101" 2>/dev/null | sed -n 's/^default dev \([^ ]*\).*/\1/p' | head -1 | tr -d '\r'
}

# Antes de remote_migrate, en el destino. Con GRACE_CROSS_REGION=1: si cambia la
# región de salida, gracia genérica para lo recogido a mitad; y SIEMPRE (también
# dentro de región) se llevan los flujos que la VM ya trae marcados del origen.
# Sin nada que llevar, o con la gracia apagada, se borra cualquier resto de esta
# VM en el destino (vuelta a casa), como antes.
_grace_prepare() {
  [[ -n "$CUR_VM_IPV4" ]] || return 0
  SRC_TUN=$(_egress_tun src_ssh || true); DST_TUN=$(_egress_tun dst_ssh || true)
  local out old="" flows=""
  if [[ "$GRACE_CROSS_REGION" == "1" && -n "$DST_TUN" ]]; then
    flows=$(src_ssh "conntrack -L -p tcp -s '${CUR_VM_IPV4}' 2>/dev/null" | _grace_flows_from_conntrack "$CUR_VM_IPV4" || true)
    [[ -n "$SRC_TUN" && "$SRC_TUN" != "$DST_TUN" ]] && old="$SRC_TUN"
  fi
  if [[ -n "$old" || -n "$flows" ]]; then
    out=$(dst_ssh "bash -s -- on '${CUR_VM_IPV4}' '${GRACE_TTL_S}' '${old}' '${DST_TUN}' '${flows}'" <<<"$_GRACE_NODE_SH" 2>&1 || true)
    if [[ "$out" == *GRACE_ON* ]]; then
      GRACE_ON=1
      _ok "Gracia en ${DST_NODE}: ${out##*GRACE_ON } (TTL ${GRACE_TTL_S}s)."
    else
      _warn "No se pudo preparar la gracia en ${DST_NODE} (${out:-sin salida}); las conexiones abiertas de la VM nacidas en otra región se cortarán."
    fi
  else
    dst_ssh "bash -s -- clear '${CUR_VM_IPV4}'" <<<"$_GRACE_NODE_SH" >/dev/null 2>&1 || true
  fi
}

# Orden de shell para el nodo viejo/destino: blackhole de las direcciones de la VM.
_blackhole_cmd() {
  local del="ip -6 route del blackhole ${EXPECTED_VM_IPV6}/128 2>/dev/null;"
  [[ -n "$CUR_VM_IPV4" ]] && del+=" ip route del blackhole ${CUR_VM_IPV4}/32 2>/dev/null;"
  del+=" true"
  if [[ "$1" == "del" ]]; then printf '%s' "$del"; return 0; fi
  local add="ip -6 route replace blackhole ${EXPECTED_VM_IPV6}/128;"
  [[ -n "$CUR_VM_IPV4" ]] && add+=" ip route replace blackhole ${CUR_VM_IPV4}/32;"
  # Retirada programada con systemd-run (no ata la sesión SSH); si faltara, un
  # subshell con TODOS sus descriptores a /dev/null, que si no la dejaría colgada.
  add+=" systemd-run --quiet --collect --unit=nvx-unbh-${VMID}-\$(date +%s) --on-active=${SRC_BLACKHOLE_TTL_S} /bin/sh -c '${del}' >/dev/null 2>&1"
  add+=" || { (sleep ${SRC_BLACKHOLE_TTL_S}; ${del}) </dev/null >/dev/null 2>&1 & }"
  printf '%s' "$add"
}

# Conntrack de la VM en un nodo. Al TRAERLA a un nodo donde ya estuvo, sus
# flujos largos pueden tener allí una entrada de hace días (ESTABLISHED dura
# 5 d) con secuencias viejas: los paquetes nuevos salen INVALID y el cortafuegos
# de Proxmox (PVEFW-FORWARD … --ctstate INVALID -j DROP) los tira — medido en
# laboratorio el 01/10: tcpbin murió 20 s después de volver la VM al nodo 242
# con la red perfecta. Sin entrada, el nodo recoge el flujo a mitad
# (nf_conntrack_tcp_loose=1) y sigue. Se borra en el destino antes de traerla
# (aún no hay nada vivo suyo allí) y en el origen al cortar (ya no está).
_ct_flush_cmd() {
  local c="command -v conntrack >/dev/null 2>&1 || exit 0;"
  if [[ -n "$CUR_VM_IPV4" ]]; then
    c+=" conntrack -D -s ${CUR_VM_IPV4} >/dev/null 2>&1; conntrack -D -d ${CUR_VM_IPV4} >/dev/null 2>&1;"
  fi
  c+=" conntrack -D -f ipv6 -s ${EXPECTED_VM_IPV6} >/dev/null 2>&1; conntrack -D -f ipv6 -d ${EXPECTED_VM_IPV6} >/dev/null 2>&1; true"
  printf '%s' "$c"
}

# Ruta de ESTA base al túnel del destino, ya. Mismo nombre que da sync-base-nat
# (`<TUNNEL_IFACE_PREFIX>p<N>`). La otra base la mueve el disparador.
_route_local_to_dst() {
  local pfx iface
  pfx=$(sed -n 's/^[[:space:]]*TUNNEL_IFACE_PREFIX=//p' "$BASE_NAT_ENV" 2>/dev/null | tail -1 | tr -d "\"' \r")
  pfx="${pfx:-tun-}"
  iface="${pfx}p$((10#$NEW_NODE_NUM))"
  if [[ ! -e "/sys/class/net/${iface}" ]]; then
    echo "NO_IFACE ${iface}"; return 1
  fi
  ip -6 route replace "${EXPECTED_VM_IPV6}/128" dev "$iface" || return 1
  if [[ -n "$CUR_VM_IPV4" ]]; then ip route replace "${CUR_VM_IPV4}/32" dev "$iface" || return 1; fi
  echo "ROUTE ${iface}"
}

_cut_now() { date -u +%H:%M:%S.%3N; }

# El corte en sí. Idempotente (marca commit.done). $1 = rarp|arp|respaldo.
# Cuerpo en subshell: el `set +e` no debe escaparse al script principal.
_cutover_commit() (
  set +e
  [[ -n "$CUT_DIR" && ! -e "$CUT_DIR/commit.done" ]] || exit 0
  local t0 r pp
  t0=$(_cut_now)
  r=$(_route_local_to_dst 2>&1)
  : >"$CUT_DIR/fs.go"
  # La ruta puesta a mano la desharía el siguiente sync de CUALQUIER VM en esta
  # base (reconcilia todas desde state.json, que aún dice el nodo viejo):
  # medido en laboratorio, rebotó 1,5 s al nodo viejo. Se persiste ya con
  # node=; un sync-base-nat sin ese parámetro sale con rc=2 y queda el disparador.
  ( "$SYNC_BASE_NAT" sync "$VMID" "$EXPECTED_VM_IPV6" "node=${DST_NODE}" >/dev/null 2>&1; echo "$?" >"$CUT_DIR/persist.rc" ) &
  pp=$!
  if [[ "$SRC_BLACKHOLE_TTL_S" != "0" ]]; then
    src_ssh "$(_blackhole_cmd add)" >/dev/null 2>&1 && r+=" BLACKHOLE_SRC" || r+=" BLACKHOLE_SRC_FAIL"
  fi
  src_ssh "$(_ct_flush_cmd)" >/dev/null 2>&1
  wait "$pp"
  r+=" PERSIST_RC=$(cat "$CUT_DIR/persist.rc" 2>/dev/null)"
  # Si la VM tenía gracia en el nodo que deja (llegó de otra región hace poco),
  # se retira allí: ese nodo ya no la aloja.
  [[ -n "$CUR_VM_IPV4" ]] && src_ssh "bash -s -- clear '${CUR_VM_IPV4}'" <<<"$_GRACE_NODE_SH" >/dev/null 2>&1
  printf '%s %s %s → %s\n' "$1" "$t0" "$r" "$(_cut_now)" >"$CUT_DIR/commit.done"
)

_cutover_loop() {
  set +e
  while :; do
    if grep -q '^RESUMED' "$CUT_DIR/watch.out" 2>/dev/null; then
      _cutover_commit "$(awk '/^RESUMED/{print $3; exit}' "$CUT_DIR/watch.out")"
      return 0
    fi
    [[ -e "$CUT_DIR/migrate.returned" ]] && return 0
    sleep 0.05
  done
}

# Antes de remote_migrate. Nunca aborta: si algo no arma, queda el respaldo.
_cutover_arm() {
  [[ "$EARLY_CUTOVER" == "1" && -n "$ONLINE_FLAG" ]] || return 0
  CUT_DIR="$SSH_CTL_DIR/cut"; mkdir -p "$CUT_DIR"
  # Si la VM salió de este destino hace menos de SRC_BLACKHOLE_TTL_S, su
  # blackhole seguiría ahí: fuera antes de traerla.
  dst_ssh "$(_blackhole_cmd del)" >/dev/null 2>&1 || true
  dst_ssh "$(_ct_flush_cmd)" >/dev/null 2>&1 || true
  _grace_prepare
  VM_MAC=$(src_ssh "qm config '${VMID}'" 2>/dev/null | sed -n 's/^net0:.*=\(\([0-9A-Fa-f]\{2\}:\)\{5\}[0-9A-Fa-f]\{2\}\).*/\1/p' | head -1 | tr -d '\r' || true)
  if [[ -n "$VM_MAC" ]]; then
    dst_ssh "python3 - nvx-resume-watch '${VMID}' '${VM_MAC}' '${CUR_VM_IPV4}' '${RESUME_WATCH_TTL_S}'" \
      <<<"$_RESUME_WATCH_PY" >"$CUT_DIR/watch.out" 2>&1 9>&- &
    _CUT_WATCH_PID=$!
    local i
    for ((i=0; i<100; i++)); do grep -q '^ARMED' "$CUT_DIR/watch.out" 2>/dev/null && break; sleep 0.1; done
    if grep -q '^ARMED' "$CUT_DIR/watch.out" 2>/dev/null; then
      _ok "Vigía de reanudación armado en ${DST_NODE} (MAC ${VM_MAC}): ARP/NA y corte de rutas al reanudar."
    else
      _warn "El vigía de reanudación no armó en ${DST_NODE} ($(head -c 300 "$CUT_DIR/watch.out" 2>/dev/null | tr '\n' ' ')); el corte se hará al confirmar la migración (respaldo)."
    fi
  else
    _warn "No se pudo leer la MAC de net0 de la VM ${VMID}; sin vigía, el corte se hará al confirmar la migración (respaldo)."
  fi
  _firestore_update_servers --vmid "$VMID" --node-id "$DST_NODE" \
    --wait-file "$CUT_DIR/fs.go" --wait-timeout "$RESUME_WATCH_TTL_S" >"$CUT_DIR/fs.out" 2>&1 9>&- &
  _CUT_FS_PID=$!
  _cutover_loop 9>&- &
  _CUT_LOOP_PID=$!
}

# Tras remote_migrate (vaya bien o mal): para el bucle y el vigía.
_cutover_settle() {
  [[ -n "$CUT_DIR" ]] || return 0
  : >"$CUT_DIR/migrate.returned"
  if [[ -n "$_CUT_LOOP_PID" ]]; then wait "$_CUT_LOOP_PID" 2>/dev/null || true; _CUT_LOOP_PID=""; fi
  if [[ -n "$_CUT_WATCH_PID" ]]; then
    # Deja terminar los anuncios (1,6 s) si ya reanudó; si no, lo para.
    local i; for ((i=0; i<30; i++)); do kill -0 "$_CUT_WATCH_PID" 2>/dev/null || break; sleep 0.1; done
    dst_ssh "pkill -f 'nvx-resume-watc[h] ${VMID} '" >/dev/null 2>&1 || true
    _kill_job "$_CUT_WATCH_PID"
    _CUT_WATCH_PID=""
  fi
  local line
  line=$(grep -E '^(RESUMED|ANNOUNCED|TIMEOUT)' "$CUT_DIR/watch.out" 2>/dev/null | tr '\n' ' ' || true)
  [[ -n "$line" ]] && _info "Vigía: ${line}"
  if [[ -e "$CUT_DIR/commit.done" ]]; then
    CUT_COMMITTED=1
    _ok "Corte temprano: $(cat "$CUT_DIR/commit.done")"
  fi
}

# Mata un trabajo en segundo plano CON sus hijos. Matar solo el subshell deja
# vivo lo que estuviera ejecutando, con el descriptor del cerrojo heredado: tras
# una migración fallida, el escritor de Firestore lo retenía 4 h y cualquier
# reintento moría con «Another migration is already running» (14/12/2026).
# Alcanza a todos los descendientes (p. ej. dentro de una tubería) y los para
# antes de contarlos, para que no nazca otro entre la cuenta y la señal. Además,
# los trabajos en segundo plano se lanzan con el cerrojo cerrado (9>&-).
_descendants() {
  local p
  for p in $(pgrep -P "$1" 2>/dev/null || true); do echo "$p"; _descendants "$p"; done
}
_kill_job() {
  local i all="$1" now
  kill -STOP "$1" 2>/dev/null || true
  for ((i=0; i<20; i++)); do
    now="$1 $(_descendants "$1" | tr '\n' ' ')"
    [[ "$now" == "$all" ]] && break
    all="$now"
    # shellcheck disable=SC2086  # varios PID
    kill -STOP $all 2>/dev/null || true
  done
  # shellcheck disable=SC2086
  kill -TERM $all 2>/dev/null || true
  # shellcheck disable=SC2086
  kill -CONT $all 2>/dev/null || true
  wait "$1" 2>/dev/null || true
}

# Espera al escritor de Firestore ya soltado (o lo mata si nunca se soltó).
_cutover_fs_reap() {
  [[ -n "$_CUT_FS_PID" ]] || return 0
  local i
  if [[ -e "$CUT_DIR/fs.go" ]]; then
    for ((i=0; i<300; i++)); do kill -0 "$_CUT_FS_PID" 2>/dev/null || break; sleep 0.1; done
  fi
  _kill_job "$_CUT_FS_PID"
  _CUT_FS_PID=""
  if grep -q '^FS_WRITTEN' "$CUT_DIR/fs.out" 2>/dev/null; then
    _ok "Firestore (corte temprano): nodeId=${DST_NODE} escrito a las $(awk '/^FS_WRITTEN/{print $2}' "$CUT_DIR/fs.out")."
  elif [[ -e "$CUT_DIR/fs.go" ]]; then
    _warn "El escritor temprano de Firestore no confirmó ($(tr '\n' ' ' <"$CUT_DIR/fs.out" | head -c 300)); lo reintenta la escritura final."
  fi
}

# Para la vuelta atrás y la salida: que no quede nada colgando.
_cutover_cleanup() {
  set +e
  [[ -n "$_CUT_LOOP_PID" ]] && _kill_job "$_CUT_LOOP_PID"
  [[ -n "$_CUT_FS_PID" && ! -e "${CUT_DIR}/fs.go" ]] && _kill_job "$_CUT_FS_PID"
  if [[ -n "$_CUT_WATCH_PID" ]]; then
    dst_ssh "pkill -f 'nvx-resume-watc[h] ${VMID} '" >/dev/null 2>&1
    _kill_job "$_CUT_WATCH_PID"
  fi
  _CUT_LOOP_PID=""; _CUT_WATCH_PID=""
}


# ----- Cleanup / rollback state machine ----------------------------------------
TOKEN_CREATED=0
SRC_EXTERNAL=0; DST_EXTERNAL=0
HOOKSCRIPT_DETACHED=0
MIGRATION_DONE=0
WAS_STOPPED=0  # 1 if the source VM was stopped pre-migration (we started it temporarily on dest)
# 1 when the migration COMMITTED but left the VM in a state the customer cannot
# reach — in practice: the guest agent was down so the in-guest IPv6 could not
# be re-bound to the destination prefix, and/or the post-migration RDP probe
# never came up. Rolling back is not possible at that point (the VM already
# lives on dest), so we finish every reconciliation step and then exit NON-ZERO
# so the caller records a FAILURE. Before this (2026-07-24) those were plain
# _warns and the script still exited 0: migrate_vms_batch counted the move as
# ok, neuravps-defrag journalled ok=1/fail=0, and a customer was left
# unreachable with every layer reporting success.
MIGRATION_DEGRADED=0
DEGRADED_REASON=""
MIGRATION_UNCERTAIN=0   # 1 = no se sabe dónde corre la VM (ver _uncertain): la salida no toca nada suyo
CUT_PROBLEM=""          # corte por encima del techo o sin medir: rc EXIT_CUT_OVER al final
PRE_GUEST_BOOT=""   # Windows boot epoch read before a live move ("" = unknown)
RESUMED_AT=""       # $SECONDS when the dest VM was seen running after it
RESUMED_EPOCH=""    # same instant, epoch (BASE clock)
GUEST_REBOOTED=0
GUEST_REBOOT_DETAIL=""

_rollback() {
  local rc=$?
  set +e
  _cutover_cleanup
  # Token y ruta BBR temporales: fuera también cuando la migración ya está
  # hecha y algo posterior falla (antes el token se quedaba en ese caso).
  _bbr_route_disarm
  if (( MIGRATION_DONE == 1 )); then
    _token_cleanup
    _ssh_close
    return
  fi
  if (( MIGRATION_UNCERTAIN == 1 )); then
    # Ni hookscript, ni NAT, ni rutas: solo el token temporal, que es nuestro.
    _token_cleanup
    _ssh_close
    return
  fi
  _warn "Aborting (rc=${rc}); rolling back transient state…"
  if [[ -n "$CUT_DIR" && -e "$CUT_DIR/commit.done" ]]; then
    # El vigía vio a la VM anunciarse EN EL DESTINO, así que la memoria ya pasó
    # y la ruta y Firestore apuntan allí. No se revierte: devolver la ruta al
    # origen dejaría sin red a una VM que corre en destino.
    _warn "OJO: la VM ${VMID} se anunció en ${DST_NODE} ($(cat "$CUT_DIR/commit.done")): rutas y Firestore YA apuntan al destino y no se revierten. Comprobar 'qm status ${VMID}' en ${SRC_NODE} y ${DST_NODE}."
  fi
  if (( HOOKSCRIPT_DETACHED == 1 )); then
    _info "Re-attaching hookscript on source…"
    src_ssh "qm set '${VMID}' --hookscript '${HOOKSCRIPT}'" >/dev/null 2>&1 || true
  fi
  if (( TOKEN_CREATED == 1 )); then
    _info "Removing migration token on dest…"
    _token_cleanup
  fi
  # A failed/aborted migration can leave the BASEs' NAT entry for this VM
  # missing or stale (e.g. the aborted dest stub's stop event clobbers it via
  # the hookscript chain) even though the VM kept running on source — the
  # customer's connectionUrl then dies silently while direct-IPv6 RDP still
  # works (VM 1648, 2026-07-03). Firestore routing is untouched on rollback
  # by design, so a plain per-VM sync restores truth on THIS base. The peer's
  # entry is only ever written by the Cloud Function converging from (correct,
  # untouched) Firestore, so there is nothing to undo there.
  if [[ -x "$SYNC_BASE_NAT" ]]; then
    _info "Restoring NAT entry for ${VMID} from Firestore (local)…"
    "$SYNC_BASE_NAT" sync "$VMID" >/dev/null 2>&1 \
      || _warn "Local NAT restore failed — run: $SYNC_BASE_NAT sync ${VMID}"
  fi
  _ssh_close
}
trap _rollback EXIT
# Signal traps make $? at EXIT-trap entry deterministic. Without these, a
# SIGTERM/SIGINT mid-command (e.g. during pvesh remote_migrate) leaves $?
# at the value of the last *completed* command — which is often 0 — so the
# rollback message would misleadingly read "Aborting (rc=0)".
trap 'exit 130' INT
trap 'exit 143' TERM

# ----- SSH reachability + tool checks ------------------------------------------
src_ssh 'command -v qm && command -v pvesh' >/dev/null \
  || _die "Source ${SRC_NODE} (${SRC_IPV6}) unreachable or missing qm/pvesh"
dst_ssh 'command -v qm && command -v pveum && command -v openssl' >/dev/null \
  || _die "Dest ${DST_NODE} (${DST_IPV6}) unreachable or missing qm/pveum/openssl"

# ----- Idempotency: detect where the VM currently lives ------------------------
# «No está en el origen» tiene que estar PROBADO: es lo que autoriza a saltarse
# la migración y apuntar Firestore y las rutas al destino.
_pre_src=$(_vm_probe_sure src_ssh); _pre_dst=$(_vm_probe_sure dst_ssh)
case "|${_pre_src}|${_pre_dst}|" in
  *"|UNREADABLE|"*|*"|ORPHAN|"*) _uncertain "antes de empezar, origen ${SRC_NODE}: ${_pre_src}; destino ${DST_NODE}: ${_pre_dst}" ;;
  "|ABSENT|PRESENT stopped migrate|") _uncertain "la única copia está en ${DST_NODE}, parada y con «lock: migrate»" ;;
esac
_vm_on_src=0; _vm_on_dst=0
[[ "$_pre_src" == PRESENT* ]] && _vm_on_src=1
[[ "$_pre_dst" == PRESENT* ]] && _vm_on_dst=1

if (( _vm_on_src == 0 && _vm_on_dst == 0 )); then
  _die "VM ${VMID} not found on source (${SRC_NODE}) or dest (${DST_NODE})."
fi
if (( _vm_on_src == 1 && _vm_on_dst == 1 )); then
  _uncertain "existe en los DOS nodos (exists on BOTH). Origen ${SRC_NODE}: ${_pre_src}; destino ${DST_NODE}: ${_pre_dst}"
fi

# ----- Migration phase (skipped if VM already on dest from a prior run) --------
if (( _vm_on_src == 1 )); then
  _info "VM is on source — performing migration."

  # 0) Detect source run state to decide online vs offline migration. Stopped
  # VMs are migrated offline (no --online); we'll start them on dest after
  # migration to apply the in-guest IPv6 reconfig, then shut them back down.
  # Read-only, so it runs FIRST: the cpu=host pre-check (0a) needs it to skip
  # offline migrations (a stopped guest cold-boots on dest and picks up dest's
  # CPU features — only a LIVE migration restores vCPU state and can mismatch).
  SRC_STATUS=$(src_ssh "qm status '${VMID}'" 2>/dev/null | awk -F': ' '/status:/{print $2; exit}' | tr -d '\r' || true)
  _info "Source VM status: ${SRC_STATUS:-unknown}"

  ONLINE_FLAG="--online"
  if [[ "$SRC_STATUS" != "running" ]]; then
    ONLINE_FLAG=""
    WAS_STOPPED=1
    _info "Source VM is not running — using offline migration."
  fi

  # 0b) Memory config-vs-running pre-check — ONLINE migrations only. A pending
  # memory change (e.g. `qm set --memory` on a running VM, like the 2026-06
  # vps-e RAM standardization) leaves the RUNNING qemu with a different -m than
  # the config. remote_migrate builds the dest VM from the CONFIG, so the RAM
  # stream dies at the very end with "kvm: Size mismatch: pc.ram" — after ~40
  # wasted minutes of disk mirror (VM 1648: 4 identical failures at 38m50s).
  # Default: auto-align the config to the RUNNING value (always safe — it just
  # describes reality; re-apply the intended value as pending AFTER migrating).
  # Set MEMORY_MISMATCH_AUTOFIX=0 to abort instead.
  if [[ -n "$ONLINE_FLAG" ]]; then
    _run_m=$(src_ssh "tr '\\0' ' ' < /proc/\$(cat /var/run/qemu-server/${VMID}.pid 2>/dev/null)/cmdline 2>/dev/null" \
             | grep -oE '\-m +(size=)?[0-9]+' | grep -oE '[0-9]+' | head -1 || true)
    _cfg_m=$(src_ssh "qm config '${VMID}' 2>/dev/null" | sed -n 's/^memory:[[:space:]]*//p' | head -1 | tr -d '\r' || true)
    if [[ -n "$_run_m" && -n "$_cfg_m" && "$_run_m" != "$_cfg_m" ]]; then
      if [[ "${MEMORY_MISMATCH_AUTOFIX:-1}" == "1" ]]; then
        _warn "Memory mismatch: running -m ${_run_m} != config ${_cfg_m} MiB (pending change without reboot). AUTO-FIXING: config -> ${_run_m} MiB (+ dropping a memory-only [PENDING] entry) so the dest VM is built to match the running guest."
        src_ssh "python3 - <<'PYEOF'
lines = open('/etc/pve/qemu-server/${VMID}.conf').read().splitlines()
out, pend = [], False
for l in lines:
    if l.strip() == '[PENDING]': pend = True; continue
    if pend and l.startswith('['): pend = False
    if pend:
        if l.startswith('memory:'): continue
        out.append('[PENDING]') if '[PENDING]' not in out else None
        out.append(l); continue
    if l.startswith('memory:'): l = 'memory: ${_run_m}'
    out.append(l)
open('/etc/pve/qemu-server/${VMID}.conf','w').write('\n'.join(out).rstrip()+'\n')
PYEOF" || _die "Memory mismatch auto-fix failed — align manually: config memory=${_cfg_m} vs running ${_run_m} MiB."
        _ok "Config memory aligned to running value (${_run_m} MiB)."
        # Remember the INTENDED value: after the migration commits we re-apply
        # it on the dest as a pending change, so the customer's next reboot
        # still lands on the standardized size (e.g. vps-e 61440).
        MEMORY_INTENDED_MB="$_cfg_m"
      else
        _die "Memory mismatch: running -m ${_run_m} != config ${_cfg_m} MiB — a live migration WILL fail at the RAM phase (kvm: Size mismatch: pc.ram). Fix: align the config to the running value, or power-cycle the VM to apply the pending change. Aborting before any data is copied."
      fi
    fi
  fi

  # (Aqui habia una comprobacion previa del guest agent que ABORTABA la
  # migracion si no respondia. Existia porque despues habia que reconfigurar la
  # red DENTRO del invitado: con el agente muerto la VM llegaba al destino con
  # la IP del prefijo del nodo de origen y el cliente se quedaba inalcanzable
  # (vms 854/1023, 01-08).
  #
  # Desde el 16-08-2026 el invitado NO se toca al migrar: su IPv6 es
  # <IDENT>::<vmid> y su puerta fe80::1, iguales en toda la flota. Sin
  # reconfiguracion no hace falta el agente, asi que exigirlo solo servia para
  # bloquear migraciones perfectamente validas — y son justo las cajas mas
  # cargadas, donde el agente se cae, las que mas falta tienen de moverse.)

  # 0a) CPU pre-check — ONLINE migrations only (a stopped guest cold-boots on
  # dest and picks up dest's CPU in any direction; only a LIVE migration
  # restores vCPU state verbatim). `pvesh remote_migrate` does NO cross-node CPU
  # check, so it is done here — BEFORE the dist-upgrade and any disk copy, so a
  # block is a clean no-op abort. Two guards, in this order:
  #   1. _live_cross_vendor_guard: AMD<->Intel refused for EVERY cpu model
  #      (2026-10-10: two live AMD→Intel moves of an x86-64-v4 Windows VM
  #      bugchecked 0xA ~20 s after resume; a named model does not hide the
  #      vendor).
  #   2. _live_silicon_guard (25/11/2026): only between identical
  #      vendor|family|model, whatever the cpu model (no global relax switch;
  #      lab override per VMID only). Signatures come from
  #      /proc/cpuinfo, NOT the marketing name (EPYC 9454 and 9454P are both
  #      25|17). This replaced the old "dest is a feature-flag superset" rule
  #      for cpu=host (VMs 708/1670, Genoa→Naples, 2026): a superset no longer
  #      authorises a live move — different silicon goes cold, customer warned.
  # Unreadable signature → refused (never guessed).
  if [[ -n "$ONLINE_FLAG" ]]; then
    CPU_RAW=$(src_ssh "qm config '${VMID}' 2>/dev/null" | sed -n 's/^cpu:[[:space:]]*//p' | head -1 | tr -d '\r' || true)
    CPU_MODEL=""
    if [[ -n "$CPU_RAW" ]]; then
      _cpu_first="${CPU_RAW%%,*}"                       # strip ",flags=..." etc.
      if [[ "$_cpu_first" == cputype=* ]]; then CPU_MODEL="${_cpu_first#cputype=}"; else CPU_MODEL="$_cpu_first"; fi
    fi
    # The config is a statement of intent, not of fact: `qm set --cpu` on a
    # running VM only takes effect at its next start, so a guest whose config
    # already reads x86-64-v3 can still be EXECUTING with host-passthrough
    # CPUID. Deciding from the config alone would skip this entire check for
    # exactly those VMs — the ones mid-transition from `host` to a baseline
    # model, i.e. the ones being moved onto a different CPU type in the first
    # place. Trust the live QEMU cmdline instead (same source of truth as the
    # memory check in 0b); fall back to the config if it can't be read.
    _run_cpu=$(src_ssh "tr '\\0' '\\n' < /proc/\$(cat /var/run/qemu-server/${VMID}.pid 2>/dev/null)/cmdline 2>/dev/null" \
               | grep -A1 -x -- '-cpu' | tail -1 | tr -d '\r' || true)
    if [[ -n "$_run_cpu" && "$_run_cpu" != "-cpu" ]]; then
      _run_model="${_run_cpu%%,*}"
      # PVE runs its x86-64-v2/-v3/-v4 models as `-cpu qemu64,+flags…`, so
      # "qemu64" on the cmdline of a v-model VM is that same model, not a
      # pending change (the 2026-10-10 log warned about it on every move).
      if [[ "$_run_model" == "qemu64" && "$CPU_MODEL" == x86-64-v* ]]; then
        _run_model="$CPU_MODEL"
      fi
      if [[ -n "$_run_model" && "$_run_model" != "$CPU_MODEL" ]]; then
        _warn "VM config says cpu=${CPU_MODEL:-<proxmox default>} but the RUNNING guest was started with '${_run_model}' (pending change, applies on its next reboot) — the compatibility check follows what is actually running."
        CPU_MODEL="$_run_model"
      fi
    fi
    # Con un extremo externo, la línea cpu: que importa el túnel de PVE es la de
    # la sección principal (descarta [PENDING]): tiene que coincidir con la que
    # se valida aquí, o la VM podría entrar en Kademar y no volver a salir.
    _node_types_load
    if _node_is_external "$SRC_NODE" "$NODE_PROVIDER_SRC" "$SRC_IPV6" || _node_is_external "$DST_NODE" "$NODE_PROVIDER_DST" "$DST_IPV6"; then
      _cpu_cur=$(src_ssh "qm config '${VMID}' --current 2>/dev/null" | sed -n 's/^cpu:[[:space:]]*//p' | head -1 | tr -d '\r' || true)
      [[ "${_cpu_cur}" == "${CPU_RAW:-}" ]] \
        || _die "Traslado con un nodo externo: la VM ${VMID} tiene un cambio de CPU PENDIENTE (actual '${_cpu_cur:-kvm64}', pendiente '${CPU_RAW:-kvm64}'). Aplícalo en el próximo reinicio del cliente o descártalo antes. Abortado antes de tocar la VM."
    fi
    SRC_CPU_SIG=$(_node_cpu_sig src_ssh || true)
    DST_CPU_SIG=$(_node_cpu_sig dst_ssh || true)
    # Para el caso genérico entre silicios del mismo grupo (26/11/2026): los
    # argumentos de -cpu del QEMU en marcha (¿lleva enforce?) y las flags del
    # destino (tsc_scale, AVX-512). Vacíos si no se pueden leer → se rechaza.
    CPU_RUN_ARGS=""
    [[ -n "${_run_cpu:-}" && "$_run_cpu" != "-cpu" ]] && CPU_RUN_ARGS="$_run_cpu"
    DST_CPU_FLAGS=$(dst_ssh 'grep -m1 "^flags" /proc/cpuinfo' 2>/dev/null | tr -d '\r' || true)
    _live_cross_vendor_guard "$SRC_CPU_SIG" "$DST_CPU_SIG" "${CPU_MODEL:-<proxmox default>}"
    _live_silicon_guard "$SRC_CPU_SIG" "$DST_CPU_SIG" "${CPU_MODEL:-<proxmox default>}" "$CPU_RUN_ARGS" "$DST_CPU_FLAGS" "${CPU_RAW:-}"
  else
    # Offline: la CPU que verá el invitado es la de la config (sección principal).
    CPU_RAW=$(src_ssh "qm config '${VMID}' 2>/dev/null" | sed -n 's/^cpu:[[:space:]]*//p' | head -1 | tr -d '\r' || true)
    _cpu_first="${CPU_RAW%%,*}"; CPU_MODEL="${_cpu_first#cputype=}"
    SRC_CPU_SIG=$(_node_cpu_sig src_ssh || true)
    DST_CPU_SIG=$(_node_cpu_sig dst_ssh || true)
    # Hacia un nodo externo (Kademar) solo entra CPU genérica sin opciones, la única que podrá volver
    # a salir en caliente; ACK_HWID_CHANGE no vale aquí (26/11/2026). Para normalizarla: kit
    # scripts/coldmove con CHANGE_CPU=1 y el cliente avisado.
    _node_types_load
    if _node_is_external "$DST_NODE" "$NODE_PROVIDER_DST" "$DST_IPV6"; then
      # `qm config` sin --current devuelve el cambio [PENDING], pero el túnel de PVE importa la
      # sección principal: se exige que las dos coincidan (revisión).
      _cpu_cur=$(src_ssh "qm config '${VMID}' --current 2>/dev/null" | sed -n 's/^cpu:[[:space:]]*//p' | head -1 | tr -d '\r' || true)
      [[ "${_cpu_cur}" == "${CPU_RAW:-}" ]] \
        || _die "Destino externo ${DST_NODE}: la VM ${VMID} tiene un cambio de CPU PENDIENTE (actual '${_cpu_cur:-kvm64}', pendiente '${CPU_RAW:-kvm64}'). Aplícalo (arrancando la VM) o descártalo antes. Abortado antes de tocar la VM."
      _lcm=$(printf '%s' "${CPU_MODEL:-kvm64}" | tr '[:upper:]' '[:lower:]')
      [[ "$_lcm" =~ ^x86-64-v[234](-[a-z0-9]+)?$ && "${CPU_RAW:-}" != *,* ]] \
        || _die "Destino externo ${DST_NODE}: la VM ${VMID} tiene cpu=${CPU_RAW:-kvm64} y solo una CPU genérica x86-64-v* sin opciones puede volver a salir de allí en caliente. Normalízala con el kit scripts/coldmove (CHANGE_CPU=1, cliente avisado). Abortado antes de tocar la VM."
    fi
    _cold_hwid_guard "$SRC_CPU_SIG" "$DST_CPU_SIG" "${CPU_MODEL:-kvm64}"
    _cold_avx512_guard "${CPU_MODEL:-kvm64}" "$(dst_ssh 'grep -m1 "^flags" /proc/cpuinfo' 2>/dev/null || true)"
  fi

  # 0b) Converge packages on BOTH nodes before migrating so dest pve-qemu-kvm is
  # >= source's (live-migration is forward-compatible only). Source first, dest
  # last, so dest's apt snapshot is the newest and can't end up behind source.
  # Aborts the migration on any failure.
  _apt_dist_upgrade src_ssh "source ${SRC_NODE}"
  _apt_dist_upgrade dst_ssh "dest ${DST_NODE}"

  # 0c) Set the cutover downtime budget — see the header for the full
  # failure-mode box (too low → efidisk0 reap; too high → giant blackout →
  # dest QEMU exit). STAGED since 2026-07-31: start at MIGRATE_DOWNTIME_INITIAL
  # (guest freezes seconds, not tens of seconds); Proxmox doubles it when
  # pre-copy does not converge and _downtime_guard keeps that under the
  # MIGRATE_DOWNTIME ceiling — the flat 90 s didn't just allow long
  # freezes, it CAUSED them (QEMU stops the guest as soon as remaining/bw fits
  # the budget: 25/25 defrag cutovers froze 12-90 s). Travels with the VM
  # config to dest. Irrelevant for offline migrations. Non-fatal;
  # MIGRATE_DOWNTIME=0 skips everything (leave VM default).
  _DT_STAGED=0
  if [[ -n "$ONLINE_FLAG" && "${MIGRATE_DOWNTIME:-0}" != "0" ]]; then
    _dt_start="$MIGRATE_DOWNTIME"
    if [[ "${MIGRATE_DOWNTIME_INITIAL:-0}" != "0" ]]; then
      _dt_start="$MIGRATE_DOWNTIME_INITIAL"
      _DT_STAGED=1
    fi
    if src_ssh "qm set '${VMID}' --migrate_downtime '${_dt_start}'" >/dev/null 2>&1; then
      _ok "Set migrate_downtime=${_dt_start}s on source (staged=${_DT_STAGED}, ceiling=${MIGRATE_DOWNTIME}s)."
    else
      _warn "Could not set migrate_downtime on source; continuing (busy VMs may fail to converge over a slow link)."
    fi
  fi

  # 1) NO se marca `maintenance`. Una migracion en caliente ya no interrumpe al
  # cliente: no se toca el invitado, no se pide el guest agent y el corte de
  # cutover son segundos. Marcarla solo servia para ensuciar el panel con un
  # estado que el usuario no llega a notar. El flag sigue existiendo para uso
  # MANUAL del operador (--maintenance en el ayudante de Firestore), pero este
  # script no lo escribe.

  # 2) Detach hookscript on source — otherwise sync-dnat fires on remote_migrate's
  # implicit post-stop and clobbers Firestore status mid-migration.
  src_ssh "qm set '${VMID}' --delete hookscript" >/dev/null 2>&1 || true
  HOOKSCRIPT_DETACHED=1
  _ok "Hookscript detached on source."

  # 3) Token on dest (clean any stale, then create fresh). Acotado si el
  # ORIGEN es externo (B+, ver _token_create).
  _node_types_load
  SRC_EXTERNAL=0; DST_EXTERNAL=0
  _node_is_external "$SRC_NODE" "$NODE_PROVIDER_SRC" "$SRC_IPV6" && SRC_EXTERNAL=1
  _node_is_external "$DST_NODE" "$NODE_PROVIDER_DST" "$DST_IPV6" && DST_EXTERNAL=1
  (( SRC_EXTERNAL == 1 )) && TOKEN_RESTRICTED=1
  if (( SRC_EXTERNAL == 1 || DST_EXTERNAL == 1 )); then
    # Con el token acotado, el comando `config` del túnel rechazaría estas
    # opciones DESPUÉS de copiar el disco (args: solo root@pam; startup:
    # Sys.Modify en /; dispositivos del host: permisos de mapeo). Se mira antes,
    # también al ENTRAR en un nodo externo: una VM así no podría volver a salir.
    # Falla CERRADO: sin config legible no se sigue (revisión).
    _conf_top=$(src_ssh "sed '/^\\[/q' /etc/pve/qemu-server/${VMID}.conf" 2>/dev/null) || _conf_top=""
    [[ "$_conf_top" == *"memory:"* ]] \
      || _die "No pude leer la config de la VM ${VMID} en ${SRC_NODE} para comprobar opciones incompatibles con un nodo externo. Abortado antes de copiar nada."
    _bad_keys=$(grep -oE '^(args|startup|hostpci[0-9]+|usb[0-9]+|serial[0-9]+|parallel[0-9]+|virtiofs[0-9]+):' <<< "$_conf_top" | tr -d ':' | tr '\n' ' ' || true)
    [[ -z "${_bad_keys// /}" ]] \
      || _die "VM ${VMID} lleva ${_bad_keys}en su config: con el token acotado de un origen externo (B+) el destino la rechazaría tras copiar el disco. Quita esas opciones o muévela en frío. Abortado antes de copiar nada."
  fi
  _token_create

  # 4) Dest pveproxy SSL fingerprint — read from cert file (faster + more reliable
  # than openssl s_client). Try uploaded cert first, fall back to default.
  _info "Reading dest pveproxy SSL fingerprint…"
  FINGERPRINT=$(dst_ssh '
    for f in /etc/pve/local/pveproxy-ssl.pem /etc/pve/local/pve-ssl.pem; do
      if [ -f "$f" ]; then
        openssl x509 -in "$f" -noout -fingerprint -sha256 2>/dev/null | cut -d= -f2 && exit 0
      fi
    done
    exit 1' | tr -d '\r ' || true)
  [[ -n "$FINGERPRINT" ]] || _die "Could not read dest pveproxy SSL fingerprint."

  # 4b) Strip stale `snaptime` annotation from the TOP of the source VM config.
  # When a VM has been rolled back to a snapshot, Proxmox leaves a breadcrumb at
  # the top of the config (`snaptime: <unix_ts>` — when the snapshot the current
  # state came from was taken). This field is flagged `property_protected => 1`
  # in QemuServer's schema, which accepts ONLY a strict `root@pam` ticket — NEVER
  # an API token, regardless of `--privsep`. `pvesh remote_migrate` pushes the
  # source config to dest through the token we created in step 3
  # (`root@pam!<TOKEN_NAME>`), so dest aborts AFTER disks have already streamed
  # with:  failed to handle 'config' command - only root can set 'snaptime' config
  # The annotation is informational — removing it doesn't affect VM operation,
  # snapshot integrity, or rollback ability. We rewrite the TOP section only
  # (lines before the first `[snapshot_name]` header) so legitimate per-snapshot
  # snaptime inside those blocks is untouched. Idempotent.
  # NOTE: `parent: <snapname>` is NOT protected and migrates fine — leave it.
  _info "Checking source VM config for stale 'snaptime' (would abort remote_migrate via token auth)…"
  strip_out=$(src_ssh "
    CFG=/etc/pve/qemu-server/${VMID}.conf
    [ -f \"\$CFG\" ] || { echo NOFILE; exit 0; }
    TMP=\$(mktemp) || { echo NOTMP; exit 0; }
    if awk 'BEGIN{top=1; f=0} /^\\[/{top=0} top && /^snaptime:/{f=1; next} {print} END{exit f==0}' \"\$CFG\" > \"\$TMP\"; then
      if cat \"\$TMP\" > \"\$CFG\"; then echo STRIPPED; else echo WRITEFAIL; fi
    else
      echo CLEAN
    fi
    rm -f \"\$TMP\"
  " 2>&1)
  case "$strip_out" in
    STRIPPED) _ok   "Stripped stale 'snaptime' from source VM config (was a leftover from a prior snapshot rollback)." ;;
    CLEAN)    _info "No stale 'snaptime' in source VM config — nothing to strip." ;;
    NOFILE)   _warn "Source VM config not found at /etc/pve/qemu-server/${VMID}.conf; skipping strip." ;;
    *)        _warn "Could not strip 'snaptime' on source (result=${strip_out:-empty}); remote_migrate may fail with 'only root can set snaptime'." ;;
  esac

  # Vigilante del techo de corte (14/12/2026; sustituye al «downtime-escalator»).
  # Corre AL LADO de la migración. Quien sube el límite es Proxmox: el bucle de
  # fase 2 de QemuMigrate.pm lleva SU copia, la DUPLICA cuando lo pendiente
  # crece más de cinco veces (~30 s) y la escribe en QEMU sin mirar ningún techo
  # nuestro (1→2→…→128 s). Volver a bajar el límite después no sirve: QEMU corta
  # en cuanto lo pendiente cabe en el límite recién escrito. Lo único que
  # garantiza el techo es CANCELAR antes del doblaje que lo pasaría; la VM sigue
  # encendida en el origen y Proxmox da la migración por fallida.
  #
  # El escalador anterior solo entendía «Migration status: active»; QEMU 11
  # escribe «Status: <tab> active», así que no actuó en ninguna migración de las
  # que hay registro, y nadie lo vio. De ahí $_DT_STATE: si termina la migración
  # y el vigilante no llegó a ver la fase de RAM, se avisa. Su escalera por
  # rondas y su salto al techo a los 600 s no se conservan: quien ha subido el
  # límite en todas esas migraciones es Proxmox, y sumar otra subida (QEMU 11
  # deja «dirty_syncs» en 2 durante minutos) solo alargaría cortes.
  #
  # $_DT_STATE: vacío = no vio la RAM; «ram» = la vio; «cancel …» = canceló.
  _hmp() {   # <orden HMP> → texto; vacío si falla
    # pvesh y no `qm monitor`: este añade un saludo aunque QEMU no responda nada.
    src_ssh "timeout 10 pvesh create '/nodes/${SRC_NODE}/qemu/${VMID}/monitor' --command '$1' --output-format json" 2>/dev/null \
      | python3 -c 'import json,sys; print(json.load(sys.stdin))' 2>/dev/null
  }
  _migrate_status() {   # stdin: `info migrate` → active|completed|…; vacío si no hay
    # QEMU ≤10: «Migration status: active»; QEMU 11: «Status: \t\tactive».
    sed -nE 's/^[[:space:]]*(Migration status|Status):[[:space:]]*([a-z-]+).*$/\2/p' | head -n1
  }
  # Arranque de un proceso (campo 22 de /proc/PID/stat): PID + arranque no se repite.
  # Vacío si ya murió, aunque siga de zombi (Z/X): conserva PID y arranque hasta que lo recojan.
  _proc_start() { sed 's/.*) //' "/proc/$1/stat" 2>/dev/null | awk '$1 !~ /[ZXx]/ {print $20}'; }
  _migrate_total() {   # stdin: `info migrate` → ms que lleva la migración; vacío si no los dice
    # QEMU ≤10: «total time: 1000 ms»; QEMU 11: «Time (ms): \t\ttotal=170607, …».
    sed -nE 's/^[[:space:]]*(total time: |Time \(ms\):[[:space:]]*total=)([0-9]+).*$/\2/p' | head -n1
  }
  _downtime_guard() {
    set +e   # parent runs -euo pipefail; in here a failed poll must never kill the loop
    local out status live last="" since=0 now start poll why warned=0 st
    local ceil_ms=$(( MIGRATE_DOWNTIME * 1000 )) init_ms ram=0
    init_ms=$(LC_ALL=C awk -v s="$MIGRATE_DOWNTIME_INITIAL" 'BEGIN{printf "%d", s*1000}')   # admite decimales (0.1)
    poll="$DOWNTIME_GUARD_POLL_S"
    start=$(date +%s)
    # Vive lo que viva su migrate_vm.sh ($$): huérfano, cancelaría la migración
    # SIGUIENTE de la misma VM. Y `total` (ms que lleva la migración) no puede
    # bajar: si baja, QEMU ya está en otra, y esa no es nuestra.
    local dad total=0 t2; dad=$(_proc_start $$)
    while now=$(date +%s); (( now - start < 43200 )); do
      sleep "$poll"
      [[ -n "$dad" && "$(_proc_start $$)" == "$dad" ]] || return 0
      out=$(_hmp 'info migrate')
      # Vacío: copia de discos, tropiezo de SSH o la VM ya no está en el origen.
      [[ -z "${out//[[:space:]]/}" ]] && continue
      status=$(_migrate_status <<<"$out")
      case "$status" in
        active|postcopy-active|device|setup|cancelling|pre-switchover) ;;
        "")
          if (( warned == 0 )); then
            warned=1
            _warn "downtime-guard: no entiendo la salida de «info migrate» ($(head -n1 <<<"$out" | cut -c1-80)); el techo de ${MIGRATE_DOWNTIME}s NO está garantizado."
          fi
          continue ;;
        *)
          # Antes de la RAM es el estado final de una migración ANTERIOR.
          (( ram == 0 )) && continue
          return 0 ;;
      esac
      if (( ram == 0 )); then
        ram=1; poll="$DOWNTIME_GUARD_RAM_POLL_S"; echo ram > "$_DT_STATE"
      fi
      t2=$(_migrate_total <<<"$out")
      if [[ -n "$t2" ]]; then (( t2 >= total )) || return 0; total="$t2"; fi
      [[ "$status" == active ]] || continue
      live=$(_hmp 'info migrate_parameters' | sed -nE 's/^[[:space:]]*downtime-limit: ([0-9]+).*$/\1/p' | head -n1)
      if [[ -z "$live" ]]; then
        if (( warned == 0 )); then
          warned=1; _warn "downtime-guard: no pude leer downtime-limit; reintento en cada vuelta."
        fi
        continue
      fi
      now=$(date +%s)
      if [[ "$live" != "$last" ]]; then
        [[ -n "$last" ]] && _info "downtime-guard: Proxmox subió el límite de corte de ${last} a ${live} ms."
        last="$live"; since="$now"
      fi
      why=""
      if (( live > ceil_ms )); then
        why="límite ${live} ms por encima del techo de ${ceil_ms} ms"
      elif (( live > init_ms && live * 2 > ceil_ms && now - since >= DOWNTIME_GUARD_HOLD_S )); then
        why="no converge con ${live} ms y el siguiente doblaje pasaría del techo de ${ceil_ms} ms"
      fi
      [[ -z "$why" ]] && continue
      # Con el invitado ya parado el corte está en curso: cancelar ahora lo alarga.
      st=$(_hmp 'info status')
      if ! grep -q 'VM status: running' <<<"$st"; then
        _info "downtime-guard: ${why}, pero el corte ya está en curso; no cancelo."
        continue
      fi
      out=$(_hmp 'info migrate'); t2=$(_migrate_total <<<"$out")
      if [[ "$(_migrate_status <<<"$out")" != active || -z "$t2" ]] || (( t2 < total )) || [[ "$(_proc_start $$)" != "$dad" ]]; then
        _warn "downtime-guard: ${why}, pero no puedo confirmar que sea la misma migración; no cancelo."
        continue
      fi
      _warn "downtime-guard: cancelo la migración de la VM ${VMID}: ${why}. La VM sigue en ${SRC_NODE}."
      echo "cancel ${why}" > "$_DT_STATE"
      _hmp 'migrate_cancel' >/dev/null
    done
  }

  # 4c) Windows boot time BEFORE a live move, to tell afterwards whether the
  # guest rebooted (exit 86). Read-only; a missing reading only disables the
  # check, it never blocks the migration.
  if [[ -n "$ONLINE_FLAG" && "$GUEST_REBOOT_CHECK" == "1" ]]; then
    _src_ostype=$(src_ssh "qm config '${VMID}'" 2>/dev/null | awk -F': ' '/^ostype:/{print $2; exit}' | tr -d '\r' || true)
    if [[ "${_src_ostype:-}" == win* ]]; then
      _boot_res=$(_guest_boot_read src_ssh 45)
      if [[ "$_boot_res" == "OK "* ]]; then
        read -r _ PRE_GUEST_BOOT _ _ <<< "$_boot_res"
        _info "Windows boot time before the move: $(date -u -d "@${PRE_GUEST_BOOT}" +%FT%TZ 2>/dev/null || echo "$PRE_GUEST_BOOT") (guest agent)."
      else
        _warn "Could not read Windows' boot time over the guest agent before the move (${_boot_res}); a guest reboot after the migration will NOT be detected for VM ${VMID}."
      fi
    fi
  fi

  # 5) pvesh remote_migrate (deletes source after success; --online iff src running)
  BALLOON_HISTORY=""
  # Historial del reconciliador de globo: solo entre dos cajas «shared» (antes,
  # solo entre dos *AX162*; ver _mem_class).
  _node_types_load
  if [[ "$(_mem_class "$SRC_NODE" "$NODE_TYPE_SRC")" == shared && "$(_mem_class "$DST_NODE" "$NODE_TYPE_DST")" == shared ]]; then
    BALLOON_HISTORY=$(_balloon_state_retry src_ssh "python3 /usr/local/sbin/neuravps-ram-guard.py export-state '${VMID}' '${SRC_NODE}'") || BALLOON_HISTORY=""
    [[ "$BALLOON_HISTORY" =~ ^[A-Za-z0-9+/=]+$ ]] || BALLOON_HISTORY=""
    [[ -n "$BALLOON_HISTORY" ]] || _warn "Balloon history unavailable; destination will re-learn conservatively."
  fi
  TARGET_HOST="[${DST_IPV6}]"
  _info "Starting pvesh remote_migrate (${SRC_NODE} → ${DST_NODE}, mode=${ONLINE_FLAG:-offline})…"
  _DT_PID=""; _DT_STATE=""
  if [[ -n "$ONLINE_FLAG" && "${_DT_STAGED:-0}" == "1" ]]; then
    _DT_STATE=$(mktemp /tmp/migrate-downtime.XXXXXX)
    _downtime_guard 9>&- &
    _DT_PID=$!
    _info "downtime-guard armed (pid ${_DT_PID}): start ${MIGRATE_DOWNTIME_INITIAL}s, ceiling ${MIGRATE_DOWNTIME}s (cancels before exceeding it)."
  fi
  case "$MIGRATE_BBR" in
    1) _bbr_route_arm ;;
    0) ;;
    *) (( SRC_EXTERNAL == 1 || DST_EXTERNAL == 1 )) && _bbr_route_arm ;;
  esac
  _cutover_arm
  _migrate_log="$SSH_CTL_DIR/remote_migrate.log"
  set +e   # el código que vale es el de pvesh, no el de tee
  src_ssh "pvesh create '/nodes/${SRC_NODE}/qemu/${VMID}/remote_migrate' \
            --target-bridge=1 \
            --target-endpoint='apitoken=PVEAPIToken=root@pam!${TOKEN_NAME}=${TOKEN_SECRET},host=${TARGET_HOST},fingerprint=${FINGERPRINT}' \
            --target-storage='${TARGET_STORAGE}' \
            ${ONLINE_FLAG} \
            --delete" | tee "$_migrate_log"
  _migrate_rc=${PIPESTATUS[0]}
  set -e
  _dt_result=""
  if [[ -n "$_DT_PID" ]]; then
    _kill_job "$_DT_PID"
    _dt_result=$(cat "$_DT_STATE" 2>/dev/null || true)
    rm -f "$_DT_STATE"
    [[ -n "$_dt_result" || "$_migrate_rc" -ne 0 ]] \
      || _warn "downtime-guard: no llegó a ver la fase de RAM; el techo de corte no se ha vigilado en esta migración."
  fi
  _cutover_settle
  _bbr_route_disarm
  if [[ "$_dt_result" == cancel* ]]; then
    _w="Migración cancelada por el techo de corte (${_dt_result#cancel }). A Proxmox se le puede caer el túnel y dejar en ${DST_NODE} otra copia de la VM ${VMID}, parada y con «lock: migrate». Aquí NO se borra nada."
    _warn "${_w} Comprobar, antes de reintentar o de quitarla: (1) 'qm status ${VMID}' en ${SRC_NODE}: running, sin lock y con todos sus discos; (2) Firestore la tiene en ${SRC_NODE}; (3) en ${DST_NODE}, 'qm config ${VMID}' y 'zfs list | grep vm-${VMID}-': parada y sin discos, snapshots ni keep ajenos a este intento. Si algo no cuadra, conservar las dos y escalar."
  fi

  # 6) Verify the migration ACTUALLY landed. `pvesh remote_migrate` exits 0 even
  # when the task ends in "migration finished with problems" (the CLI returns
  # the worker UPID, not the task result), so exit code is not trustworthy.
  # Check ground truth instead: with --delete a successful migration leaves the
  # VM present on dest and gone from source. If it is still on source — _die here
  # (BEFORE MIGRATION_DONE=1) so the existing _rollback re-attaches the
  # hookscript on source and leaves Firestore routing (nodeId/ipv6) untouched.
  # And if it cannot be PROVEN (a node that does not answer is not a node without
  # the VM), nothing else is touched: rc 88.
  _cancelled=0; [[ "$_dt_result" == cancel* ]] && _cancelled=1
  _verdict=$(_migration_verdict "$_cancelled")
  case "$_verdict" in
    "moved "*)
      [[ "$_migrate_rc" -eq 0 ]] || _warn "pvesh remote_migrate devolvió ${_migrate_rc}, pero la VM ${VMID} está solo en el destino (${_verdict#moved }): se completa el traslado." ;;
    "kept "*)
      [[ "$_migrate_rc" -eq 0 ]] || _die "pvesh remote_migrate failed."
      _die "remote_migrate did not complete (${_verdict#kept }) — VM ${VMID} was kept on source ${SRC_NODE}. See the migration log above for the underlying error. Rolling back transient changes; Firestore routing left unchanged." ;;
    *) _uncertain "tras remote_migrate (rc=${_migrate_rc}, cancelada=${_cancelled}), ${_verdict#uncertain }" ;;
  esac
  _ok "remote_migrate command returned."
  if [[ -n "$ONLINE_FLAG" && "${MIGRATE_DOWNTIME:-0}" != "0" ]]; then
    CUT_PROBLEM=$(_cut_problem "$_migrate_log")     # se avisa al FINAL, con la VM ya conciliada
  fi
  # GROUND TRUTH above proved the VM is on dest and GONE from source: the
  # migration is committed and IRREVERSIBLE (remote_migrate --delete removed the
  # source copy). Disarm the source rollback NOW — before the resume wait — so a
  # slow or failed *resume* is fixed forward on dest, never reverted to a source
  # that no longer holds the VM. Reverting routing to the deleted source is the
  # stale-routing bug that stranded VMs 1785/1790/1791 (2026-07-01): each had
  # actually migrated, but a long cutover kept them in `inmigrate` past the old
  # hard 120s gate, so the wrapper "rolled back" and left routing on the source.
  MIGRATION_DONE=1

  # Corte temprano de respaldo: si el vigía no vio el RARP (o no armó), se
  # mueven aquí las rutas y Firestore — aún antes de esperar a `running`, el
  # hookscript y el NAT local, que antes iban primero.
  if [[ -n "$CUT_DIR" ]]; then
    if (( CUT_COMMITTED == 0 )); then
      _cutover_commit respaldo
      [[ -e "$CUT_DIR/commit.done" ]] && { CUT_COMMITTED=1; _warn "Corte hecho por el respaldo, no al reanudar: $(cat "$CUT_DIR/commit.done")"; }
    fi
    _cutover_fs_reap
  fi

  if [[ -n "$ONLINE_FLAG" ]]; then
    # After "migration finished successfully" the dest VM stays in `inmigrate`
    # until QEMU resumes it; on a slow/degraded cutover that can take minutes.
    # Wait generously and nudge a `stopped` VM with `qm start` (see helper). A
    # timeout is now a WARNING + fix-forward, not a rollback — the VM is on dest
    # regardless, and routing is committed to dest below (gated on NAT, not on
    # the guest being up).
    if _ensure_running_dst "$POST_MIGRATE_RUN_TIMEOUT"; then
      RESUMED_AT=$SECONDS; RESUMED_EPOCH=$(date +%s)
      _ok "VM ${VMID} is running on dest ${DST_NODE}."
    else
      _post_run=$(dst_ssh "qm status '${VMID}'" 2>/dev/null | awk -F': ' '/status:/{print $2; exit}' | tr -d '\r' || true)
      _warn "VM ${VMID} landed on dest ${DST_NODE} but is '${_post_run:-unknown}', not 'running', after ${POST_MIGRATE_RUN_TIMEOUT}s (+ cold-start nudge). Migration is COMMITTED (the VM lives on dest); routing will still be pointed at dest below, but the in-guest IPv6 reconfig is skipped while the guest is down. MANUAL: bring VM ${VMID} up on ${DST_NODE}, then re-run 'migrate_vm.sh ${VMID} ${NEW_NODE_NUM}' to finish the in-guest reconfig."
    fi
  fi
  _ok "Verified VM ${VMID} is on dest ${DST_NODE}."

  _vm_on_dst=1; _vm_on_src=0
else
  _info "VM is already on dest — skipping migration; running post-migration sync."
fi

# Belt-and-suspenders: also disarm the rollback for the "already on dest" branch
# (the migrated branch already set MIGRATION_DONE=1 right after the ground-truth
# check, before the resume wait). Past this point any failure is a warning, never
# a source-side rollback.
MIGRATION_DONE=1

# ----- EFI 2023-cert enrollment (opportunistic, offline path only) -------------
# When an OFFLINE-migrated VM is momentarily stopped on dest (before we start it
# for the in-guest reconfig), enroll Microsoft's UEFI 2023 certificates into its
# efidisk if missing. Rationale: the 2011 certs shipped with older VMs have
# expired; an expired cert in `db` still BOOTS fine (UEFI ignores CA expiry at
# verification), but a future bootloader signed only with the 2023 CA would not
# validate. `qm enroll-efi-keys` is idempotent (skips when the ms-cert=2023k
# marker is already present) and requires the VM stopped + no config lock — both
# true here. Best-effort: any failure is a warning, never fatal (the VM boots
# with the old certs regardless). SAFETY: the only hazard is BitLocker (a
# Secure-Boot key change re-seals the TPM → recovery-key prompt), and the fleet
# runs Windows Server WITHOUT the BitLocker feature installed (audited
# 2026-07-04). If BitLocker is ever allowed, gate this on an in-guest check
# performed BEFORE the source shutdown. Toggle with ENROLL_EFI_ON_MIGRATE=0.
ENROLL_EFI_ON_MIGRATE="${ENROLL_EFI_ON_MIGRATE:-1}"
_enroll_efi_dst() {
  [[ "$ENROLL_EFI_ON_MIGRATE" == "1" ]] || return 0
  local _cfg
  _cfg=$(dst_ssh "qm config '${VMID}'" 2>/dev/null || true)
  # Only OVMF VMs with pre-enrolled keys and WITHOUT the 2023 marker qualify.
  grep -q "^efidisk0:.*pre-enrolled-keys=1" <<<"$_cfg" || return 0
  if grep -q "^efidisk0:.*ms-cert=2023" <<<"$_cfg"; then
    return 0  # already enrolled — nothing to do
  fi
  if dst_ssh "qm enroll-efi-keys '${VMID}'" >/dev/null 2>&1; then
    _ok "EFI: enrolled UEFI 2023 certs on dest (was missing)."
  else
    _warn "EFI: enroll-efi-keys failed on dest — VM boots with existing certs; retried on a future controlled shutdown."
  fi
}

# ----- Post-migration sync (always idempotent) ---------------------------------

# If we migrated a stopped VM (offline), start it on dest so the guest agent
# is reachable for the in-guest IPv6 reconfig. We restore "stopped" at the end.
# El invitado ya no se reconfigura al migrar (su IP no depende del nodo), asi
# que una VM parada YA NO SE ENCIENDE: antes habia que arrancarla en destino
# solo para hablarle por el guest agent, con todo el aparato de forzar
# `vm-no-internet` para que ningun MetaTrader abriera operaciones en esa
# ventana. Al desaparecer el motivo, desaparece el riesgo: la VM llega parada y
# se queda parada.
#
# `qm enroll-efi-keys` SI se hace, y precisamente requiere la VM parada.
if (( WAS_STOPPED == 1 )); then
  _enroll_efi_dst
  _info "La VM llego parada: se queda parada (ya no hace falta encenderla)."
fi

DST_STATUS=$(dst_ssh "qm status '${VMID}'" 2>/dev/null | awk -F': ' '/status:/{print $2; exit}' | tr -d '\r' || true)
OSTYPE=$(dst_ssh "qm config '${VMID}'" 2>/dev/null | awk -F': ' '/^ostype:/{print $2; exit}' | tr -d '\r' || true)
_info "Dest VM: status=${DST_STATUS:-unknown} ostype=${OSTYPE:-unknown}"

# In-guest IPv6 reconfig (Windows only, running VM only).
# Gateway is the canonical "<prefix>::1" of the dest /64. We derive it from
# EXPECTED_VM_IPV6 ("<prefix>::<vmid_hex>") rather than DST_IPV6 because
# pve_nodes.json sometimes records the node's host address (::2) which is
# NOT the gateway VMs should use. The PS script is idempotent: Test-Configured
# short-circuits the rewrite, but DHCPv4 is always renewed because the node
# changed and the old lease comes from a different dnsmasq.

# If the memory pre-check auto-aligned the config to the running value, re-apply
# the ORIGINAL (intended) config value on the dest as a pending change — the VM
# keeps running at its current size, and the customer's next own reboot applies
# the standardized value (operator request 2026-07-03: "restaurar la RAM de 60
# por si el cliente decide reiniciar").
if [[ -n "${MEMORY_INTENDED_MB:-}" ]]; then
  if dst_ssh "qm set '${VMID}' --memory '${MEMORY_INTENDED_MB}'" >/dev/null 2>&1; then
    _ok "Intended memory (${MEMORY_INTENDED_MB} MiB) re-applied as PENDING on dest — applies at the guest's next power cycle."
  else
    _warn "Could not re-apply intended memory ${MEMORY_INTENDED_MB} MiB on dest — run: qm set ${VMID} --memory ${MEMORY_INTENDED_MB}"
  fi
fi

# ---- El invitado NO se toca ------------------------------------------------
# Su IPv6 es <IDENT>::<vmid> y su puerta de enlace fe80::1, iguales en TODA la
# flota, asi que una migracion no cambia nada dentro de Windows. Ese era el
# objetivo del proyecto y desde el 16-08-2026 no queda ninguna VM del modelo
# viejo, de modo que el bloque de reconfiguracion por el guest agent
# (PS_RECONFIG, _wait_agent_dst, _verify_dest_ipv6) se ha eliminado: era la
# causa habitual del MIGRATION_DEGRADED y ya no reconfiguraba nada real.
#
# Las rutas de la VM en las DOS bases las mueve solo el disparador de Firestore
# al escribirse `nodeId` mas abajo. Comprobado en la vm1188 (16-08): aparecieron
# en tun-fp235 y tun-hp235 sin intervencion. El aviso que pedia hacerlo a mano
# se ha quitado porque mandaba al operador a repetir algo ya hecho.
_ok "El invitado conserva ${EXPECTED_VM_IPV6}; su red no se toca."

# Hookscript on dest — idempotent (qm set is repeatable).
_info "Attaching hookscript on dest…"
dst_ssh "qm set '${VMID}' --hookscript '${HOOKSCRIPT}'" >/dev/null 2>&1 \
  || _warn "Failed to attach hookscript on dest (manual fix may be needed)."

# connectionUrl is NOT written anymore (legacy field, removed 2026-07-07):
# it stored an ip:port here, and the support agent quoted that stale value to
# a customer. Every consumer (panel/emails/agent) now GENERATES the URL from
# serverType + proxmoxId + location — the python helper below already
# refreshes `location` and `publicIpv4` from the dest node doc.

# Reconcile this BASE's local NAT immediately. We use the explicit-IPv6 path
# (sync <vmid> <ipv6>) so this works WITHOUT Firestore being updated yet —
# Firestore is the very last step, so a Ctrl-C between here and the Firestore
# update doesn't leave the doc claiming the VM lives on a node it isn't on.
#
# `node=<destino>` (01/10/2026): sin él, esta vía releía `nodeId` de Firestore
# para calcular la ruta /128 — y Firestore aún decía el nodo VIEJO, así que la
# ruta de esta BASE se quedaba en el túnel viejo hasta que llegaba el
# disparador (medido: `Sync proxmoxId=243 done` sin mover nada). Un
# sync-base-nat anterior a ese parámetro lo rechaza con rc=2: entonces se
# repite sin él, como antes.
# VPS E: marca persistente de «globo pendiente» ANTES de tocar rutas y Firestore (2.ª revisión del
# PR #291). Si algo corta la ejecución entre aquí y el ajuste del globo, Firestore ya dice el nodo
# nuevo y el reintento sale por SRC_EQ_DST: allí se lee esta marca y se termina el ajuste.
_vm_name=$(dst_ssh "qm config '${VMID}'" 2>/dev/null | sed -n 's/^name:[[:space:]]*//p' | head -1 | tr -d '\r' || true)
if [[ "$_vm_name" == E-* ]]; then _balloon_mark; fi

NAT_OK=0
FS_OK=0
ROUTES_TOUCHED=1
if [[ -x "$SYNC_BASE_NAT" ]]; then
  _info "Reconciling local NAT via $SYNC_BASE_NAT sync ${VMID} ${EXPECTED_VM_IPV6} node=${DST_NODE}…"
  _nat_rc=0
  "$SYNC_BASE_NAT" sync "$VMID" "$EXPECTED_VM_IPV6" "node=${DST_NODE}" >/dev/null 2>&1 || _nat_rc=$?
  if [[ "$_nat_rc" -eq 2 ]]; then
    _info "sync-base-nat sin soporte de node= (rc=2); repito sin él."
    _nat_rc=0
    "$SYNC_BASE_NAT" sync "$VMID" "$EXPECTED_VM_IPV6" >/dev/null 2>&1 || _nat_rc=$?
  fi
  if [[ "$_nat_rc" -eq 0 ]]; then
    _ok "Local NAT reconciled."
    NAT_OK=1
  else
    _warn "$SYNC_BASE_NAT sync ${VMID} ${EXPECTED_VM_IPV6} failed; run it manually."
  fi
  # The peer base is converged by the nat64 Cloud Function reacting to the
  # Firestore update just below (~2 s end-to-end, verified 2026-08-01 across
  # 6 defrag migrations: full map diff identical on both bases) — no push.
else
  _warn "$SYNC_BASE_NAT not executable; skipping local NAT reconcile."
fi


# Firestore: nodeId + ipv6 (ultima ESCRITURA; debajo solo queda comprobar).
# Gated on NAT_OK so
# we don't claim the VM lives on the new node until NAT actually points there.
# If we skip, the doc keeps the old nodeId, signalling
# "in-flux" so a re-run can reconcile.
if (( NAT_OK == 1 )); then
  _info "Updating Firestore servers/{${VMID}}: nodeId=${DST_NODE}, ipv6=${EXPECTED_VM_IPV6}…"
  fs_args=(--vmid "$VMID" --node-id "$DST_NODE" --ipv6 "$EXPECTED_VM_IPV6")
  if _firestore_update_servers "${fs_args[@]}"; then
    _ok "Firestore updated."
    FS_OK=1
  else
    _warn "Firestore update failed. Re-run migrate_vm.sh ${VMID} ${NEW_NODE_NUM} to retry."
  fi
else
  _warn "Skipping Firestore nodeId update (NAT reconcile failed). Re-run migrate_vm.sh ${VMID} ${NEW_NODE_NUM} once $SYNC_BASE_NAT is working."
fi

# (Va DESPUÉS de NAT y Firestore desde el 25/11/2026: lee proxmox_nodes en
# Firestore —hasta 60 s— y en la rama «already on dest» la VM ya corre; las
# rutas del cliente no esperan por el globo.)
# VPS-E balloon adaptation across the EX44<->AX162 boundary (operator,
# 2026-07-03). Dedicated EX44s run the vps-e with balloon == memory (the whole
# box is theirs; no deflation). Shared AX162s pack vps-e with ballooning down
# to the plan's ram_min so KSM/zswap can breathe. Cross-class moves are cold
# (Intel<->AMD and Zen4<->Zen5 block live); with the rtmig cold kit this script
# runs after the VM was started on dest, and `qm set --balloon` with the balloon
# device already on changes the config at once (the reconciler does the rest).
# Same-class moves no-op. VM is a vps-e iff its name is "E-*".
#
# 46 GB, NO 18. Este bloque nacio el 03-07-2026 con ram_min=18 GB, y el
# 25-07-2026 el operador subio ram_min a 46 precisamente porque 18 estaba mal:
# la colocacion reservaba 18 GB para un VPS E cuyo uso real es ~46 (mediana
# medida 41,8 GB, p90 55,5 sobre los 149 vivos), metia un tercero donde no
# cabia y el balloon-reconciler se quedaba sin presupuesto para alimentarlos
# -> cliente estrangulado. La constante se quedo con el valor refutado tres
# semanas despues de refutarlo. Corregida el 22-08-2026 al migrar la vm288,
# que aterrizo con suelo de 18 GB.
#
# El suelo es un MINIMO, no una asignacion: en un nodo sin sobrecomprometer
# dejarlo bajo no quita ni un MB (medido el mismo dia en la vecina vm1704,
# suelo 18 GB y actual=61340). El dano aparece cuando el nodo se llena, que
# es justo cuando el cliente menos puede permitirselo.
# RAM (memory) NO se toca: las E de EX44 conservan sus 60 GB (Iván, 11/11).
# La marca de «globo pendiente» se pone antes del NAT (ver _balloon_mark) y se
# quita aquí cuando el ajuste se ha hecho o no hacía falta; si la ejecución se
# corta en medio, el reintento entra por la rama SRC_EQ_DST y lo termina.
if [[ "${_vm_name:-}" == E-* ]]; then
  if _vpse_balloon_adapt; then _balloon_unmark; fi
fi

# Reloj del invitado (25/11/2026): tras dejar la VM arrancada en destino, en
# caliente o en frío, `w32tm /resync` por el guest agent. Va después de rutas y
# Firestore (no retrasa al cliente) y antes de la sonda RDP y de la comprobación
# de reinicio (el ajuste son segundos; la tolerancia de esa comprobación, 120 s).
if [[ "$DST_STATUS" == "running" && "${OSTYPE:-}" == win* ]]; then
  _guest_time_resync dst_ssh "$( [[ -n "$RESUMED_AT" ]] && echo 1 || echo 0 )"
fi

# Comprobacion de alcance: se llama al RDP (3389) del invitado por su IPv6
# desde la BASE.
#
# VA DESPUES DE ESCRIBIR EN FIRESTORE, Y ESE ORDEN ES TODO EL ASUNTO. La BASE
# llega a cada invitado por una ruta /128 clavada al tunel de su nodo
# (tun-fpNNN), y lo unico que reapunta esa ruta es el disparador de Firestore
# al ver el `nodeId` que se acaba de escribir arriba. Mientras la sonda corria
# ANTES de esa escritura estaba mandando paquetes por el tunel del nodo que la
# VM acababa de abandonar, asi que no podia salir bien nunca: 31/31, 35/35 y
# 39/39 migraciones la "fallaron" el 19, 20 y 21-08-2026, todas con el cliente
# perfectamente conectado. Ademas costaba 420s cada vez — mas de dos horas
# sumadas a cada pasada de defrag, esperando por una ruta que el propio script
# todavia no habia puesto.
#
# Un aviso que salta en el 100% de las pasadas no es un aviso estricto, es un
# aviso mudo: el cliente que SI se queda incomunicado tiene el mismo aspecto
# que los otros treinta. Aqui abajo, cuando avisa, quiere decir algo.
# does not gate Firestore. Skipped for non-Windows guests (3389 is RDP).
if [[ "$DST_STATUS" == "running" && "${OSTYPE:-}" == win* ]] && command -v nc >/dev/null; then
  _info "Probing [${EXPECTED_VM_IPV6}]:${RDP_GUEST_PORT} from BASE (retrying up to ${CONNECTIVITY_TIMEOUT}s)…"
  conn_start=$SECONDS
  conn_rc=1
  while (( SECONDS - conn_start < CONNECTIVITY_TIMEOUT )); do
    if nc -w 5 -6 -z "$EXPECTED_VM_IPV6" "$RDP_GUEST_PORT" >/dev/null 2>&1; then
      _ok "VM reachable on [${EXPECTED_VM_IPV6}]:${RDP_GUEST_PORT} after $((SECONDS - conn_start))s."
      conn_rc=0
      # This probe SETTLES a failed in-guest verification. The verify step only
      # asks the guest agent whether the address is bound; this asks the network
      # whether the customer can actually connect, from the same BASE they come
      # through — strictly stronger evidence, and nothing but the guest itself
      # can be answering on that address. Leaving MIGRATION_DEGRADED set here
      # pages the operator with "the CUSTOMER CANNOT REACH IT" three lines under
      # this success (vm 248, 2026-07-29: red alert, customer perfectly fine),
      # which is exactly how an alert gets trained into noise.
      if (( MIGRATION_DEGRADED == 1 )); then
        MIGRATION_DEGRADED=0
        DEGRADED_REASON=""
        _ok "In-guest verification had failed, but RDP answers on [${EXPECTED_VM_IPV6}] — the address IS bound and serving. Clearing the degraded verdict."
      fi
      break
    fi
    sleep 5
  done
  if (( conn_rc != 0 )); then
    # A silent RDP port only ESCALATES to a hard failure when the in-guest
    # rebind ALSO failed — that pair is the stranded-customer signature. On its
    # own it is not proof of harm: the customer may have RDP disabled
    # (rdpEnabled=false is a normal per-VM setting) or Windows may still be
    # finishing its boot. Failing the run on that would abort defrag passes for
    # healthy migrations and train the operator to ignore the alert, which is
    # worse than the silence we are fixing.
    if (( MIGRATION_DEGRADED == 1 )); then
      DEGRADED_REASON="${DEGRADED_REASON}; RDP also never came up after ${CONNECTIVITY_TIMEOUT}s"
    fi
    _warn "La VM ${VMID} no contesta en [${EXPECTED_VM_IPV6}]:${RDP_GUEST_PORT} tras ${CONNECTIVITY_TIMEOUT}s, con la ruta ya reapuntada a ${DST_NODE}. Por si solo no prueba dano: rdpEnabled=false y un Windows que aun arranca se ven igual que esto. Pero si el cliente dice que no entra, esta es su VM."
  fi
fi

# Routes have now been committed and the connectivity probe has run. A busy
# reconciler may delay restoring its history, but cannot delay customer routing.
if [[ -n "${BALLOON_HISTORY:-}" ]]; then
  if _balloon_state_retry dst_ssh "python3 /usr/local/sbin/neuravps-ram-guard.py import-state '${VMID}' '${DST_NODE}' '${BALLOON_HISTORY}'" >/dev/null; then
    _ok "Balloon working-set history restored with a 24h decay hold."
  else
    _warn "Could not restore balloon history; inspect destination controller state."
  fi
fi

# Cleanup the migration token (only if we created it this run).
_token_cleanup

# Restore original power state: if we started this VM ourselves to apply
# in-guest config, gracefully shut it back down. The hookscript on dest will
# fire post-stop and update Firestore status accordingly.
# (Ya no hay nada que restaurar: la VM parada nunca se enciende, asi que no se
# le fuerza ningun cortafuegos ni hay que apagarla luego. El bloque que hacia
# `qm shutdown` + restaurar `vm-no-internet` se elimino con el encendido.)

# Did Windows survive the live move? (exit 86 below; never a rollback)
if [[ "$DST_STATUS" == "running" ]]; then
  _guest_reboot_postcheck
fi
if (( GUEST_REBOOTED == 1 && MIGRATION_DEGRADED == 1 )); then
  DEGRADED_REASON="${DEGRADED_REASON}; Windows also REBOOTED after the move (${GUEST_REBOOT_DETAIL})"
fi

if (( MIGRATION_DEGRADED == 1 )); then
  # MIGRATION_DONE is already 1, so the EXIT trap only closes SSH — nothing is
  # rolled back and the VM stays where it is. We exit non-zero purely to tell
  # the caller (migrate_vms_batch / neuravps-defrag) that a HUMAN must finish
  # this one, instead of silently counting it as a success.
  _warn "Migration COMMITTED BUT DEGRADED: VMID=${VMID}  ${SRC_NODE} → ${DST_NODE}  ipv6=${EXPECTED_VM_IPV6}"
  # Page the operator through the liveness sweep (ex44_distress pattern).
  # Manual/batch runs create no defrag_runs doc, so before this the ONLY
  # detector was conncheck's hourly sweep — how 854/1023 were caught hours
  # late on 2026-08-01. Best-effort: never mask the _die below.
  python3 - "$VMID" "$DST_NODE" "$DEGRADED_REASON" <<'PYDEG' || true
import os, sys, socket
try:
    import firebase_admin
    from firebase_admin import credentials, firestore
    creds = os.environ.get("FIREBASE_CREDENTIALS_FILE", "/etc/firebase-credentials.json")
    if not firebase_admin._apps:
        firebase_admin.initialize_app(credentials.Certificate(creds))
    db = firestore.client()
    db.collection("migration_degraded").document().set({
        "vmid": int(sys.argv[1]), "dest": sys.argv[2], "reason": sys.argv[3],
        "host": socket.gethostname(), "at": firestore.SERVER_TIMESTAMP,
    })
except Exception as e:  # noqa: BLE001
    sys.stderr.write(f"degraded-page failed: {e}\n")
PYDEG
  _die "MIGRATION_DEGRADED vm=${VMID} dest=${DST_NODE}: ${DEGRADED_REASON}. The VM is running on the destination but the CUSTOMER CANNOT REACH IT. Manual fix: re-run 'migrate_vm.sh ${VMID} ${NEW_NODE_NUM}' (idempotent — it retries the in-guest rebind), or apply the netsh reconfig via 'qm guest exec ${VMID}' once the guest agent answers."
fi

if (( GUEST_REBOOTED == 1 )); then
  # Not _die: that is exit 1, which means "may still be on source". Here the
  # move is COMMITTED (routing + Firestore on dest); callers must not retry.
  _log_to_file ERROR "GUEST_REBOOTED vm=${VMID} ${SRC_NODE} → ${DST_NODE}: exit ${EXIT_GUEST_REBOOTED}"
  _report_guest_rebooted
  printf '❌ %s\n' "GUEST_REBOOTED vm=${VMID}: la VM ya está en el destino ${DST_NODE} (rutas y Firestore apuntan allí), pero Windows se reinició tras la migración en caliente — ${GUEST_REBOOT_DETAIL}. NO reintentar ni devolverla: la migración está hecha. Revisar el registro System del invitado (BugCheck / Kernel-Power 41) y avisar al cliente si perdió trabajo." >&2
  exit "$EXIT_GUEST_REBOOTED"
fi

if [[ -n "$CUT_PROBLEM" ]]; then
  # 87 afirma que todo lo demás quedó bien: solo si se ha comprobado, y la VM se
  # mira OTRA VEZ aquí (la lectura de arriba es de antes de NAT y Firestore).
  _last=$(_vm_probe_sure dst_ssh)
  if (( NAT_OK == 0 || FS_OK == 0 )) || [[ "$_last" != "PRESENT running "* ]]; then
    _uncertain "${CUT_PROBLEM}, y además la conciliación NO está confirmada: la VM llegó a ${DST_NODE} y ahora está «${_last}», rutas de esta base al día: $( ((NAT_OK)) && echo sí || echo NO), Firestore al día: $( ((FS_OK)) && echo sí || echo NO)"
  fi
  # Como el 86: el traslado está HECHO y no se reintenta, pero no es un éxito limpio.
  _log_to_file ERROR "CUT_OVER_CEILING vm=${VMID} ${SRC_NODE} → ${DST_NODE}: ${CUT_PROBLEM}; exit ${EXIT_CUT_OVER}"
  printf '❌ %s\n' "CUT_OVER_CEILING vm=${VMID}: ${CUT_PROBLEM}. La VM ya está en el destino ${DST_NODE}, en marcha, con rutas y Firestore al día. NO reintentar ni devolverla. Comprobar si al cliente se le cortó algo (RDP, bróker)." >&2
  exit "$EXIT_CUT_OVER"
fi

_ok "Migration complete: VMID=${VMID}  ${SRC_NODE} → ${DST_NODE}  ipv6=${EXPECTED_VM_IPV6}"
