#!/usr/bin/env bash
# curl | bash -s feeds the script on stdin (fd 0). Re-exec from a temp file so ssh never reads the script stream.
if [[ ! -t 0 ]] && [[ -z "${BASH_SOURCE[0]:-}" ]]; then
  _restore_tmp="$(mktemp)"
  if ! cat >"$_restore_tmp"; then
    echo "ERROR: failed to read script from stdin" >&2
    exit 1
  fi
  if [[ ! -s "$_restore_tmp" ]]; then
    echo "ERROR: empty script from stdin" >&2
    exit 1
  fi
  exec bash "$_restore_tmp" "$@" </dev/null
fi
set -euo pipefail

# --- Run from curl (on the Proxmox node, as root) ---
# The block at the top re-executes the script from a temp file when stdin is a pipe
# (e.g. curl), so ssh/zstd/zfs still see a normal script file.
#
# You MUST pipe curl into bash: curl ... | bash -s -- args
#
# Examples (cache-bust the raw URL so you always get the latest revision):
#   U="https://raw.githubusercontent.com/NeuraVPS/hetzner-proxmox-provisioning/refs/heads/master/scripts/restore_vm_from_backup.sh?t=$(date +%s)"
#   # List available backups on the storage box:
#   curl -fsSL "$U" | bash -s -- --list
#
#   # ONE write mode (03/12/2026): INTO an existing, STOPPED VM whose servers doc
#   # is the one named. First the dry run (checks + mapping + config sha256):
#   curl -fsSL "$U" | bash -s -- 20260518_103000_node1_749_MT-x --into 749 --expect-server <serverId> --dry-run
#   # then the real run with the sha it printed:
#   curl -fsSL "$U" | bash -s -- 20260518_103000_node1_749_MT-x --into 749 --expect-server <serverId> \
#        --expect-config-sha256 <sha>
#   # New instance (re-opened order): create it by the normal path first, then
#   # restore into it with the backup's identity/specs and its new disks kept aside:
#   curl -fsSL "$U" | bash -s -- <backup> --into <new vmid> --expect-server <new serverId> \
#        --expect-config-sha256 <sha> --config backup --keep-old-disks pre-restore-<date>
#
# Backup folders are written by NeuraVPS functions/proxmox_client.py::backup_vm_to_storagebox:
#   <STORAGE_BOX_BACKUP_PATH>/<YYYYmmdd_HHMMSS>_<node>_<vmid>_<name>/
#     config.conf
#     firewall.fw           (optional)
#     disk0.stream.zst ... disk{n-1}.stream.zst   (one zfs-send|zstd per disk, in sorted-config-key order)
#
# Since 19/11/2026 backups are written with `zstd -3 --long=30|31` (1-2 GiB
# window, ~13 % smaller). Decompression therefore needs `zstd -d --long=31`
# (plain `zstd -d` refuses with "Frame requires too much memory", rc 1) and up
# to ~2 GiB of RAM on the restoring node. Older backups decompress identically.

die() {
  echo "ERROR: $*" >&2
  exit 1
}

need_cmd() {
  command -v "$1" >/dev/null 2>&1 || die "Missing required command: $1"
}

# [node] must match a directory under /etc/pve/nodes/ (often hostname -s, not FQDN).
resolve_pve_node_name() {
  local want="${1:-}"
  if [[ -n "$want" ]]; then
    if [[ -d "/etc/pve/nodes/${want}/qemu-server" ]] || [[ -d "/etc/pve/nodes/${want}" ]]; then
      echo "$want"
      return
    fi
    die "No /etc/pve/nodes/${want}/ on this host — use the cluster node name (ls /etc/pve/nodes/)"
  fi
  local c
  for c in "$(hostname -s 2>/dev/null)" "$(hostname 2>/dev/null)"; do
    [[ -z "$c" ]] && continue
    if [[ -d "/etc/pve/nodes/${c}/qemu-server" ]]; then
      echo "$c"
      return
    fi
  done
  die "Could not find local node under /etc/pve/nodes/*/qemu-server (try: $0 ... <node>). hostname -s=$(hostname -s 2>/dev/null) hostname=$(hostname 2>/dev/null)"
}

# pmxcfs: write via tmp + mv; mode/group like other *.conf on PVE (root:www-data 0640).
install_pve_cfg_file() {
  local src="$1" dst="$2"
  local dir tmp
  dir="$(dirname "$dst")"
  mkdir -p "$dir" || die "mkdir -p $dir failed"
  tmp="${dst}.tmp.${PPID}.$$"
  cp -- "$src" "$tmp" || die "cp to $tmp failed"
  chmod 0640 "$tmp" || true
  if getent group www-data >/dev/null 2>&1; then
    chgrp www-data "$tmp" 2>/dev/null || true
  else
    chmod 0644 "$tmp" || true
  fi
  mv -f -- "$tmp" "$dst" || die "mv to $dst failed (pmxcfs full?)"
  [[ -f "$dst" ]] || die "Config file missing after write: $dst"
}

# Same as proxmox_client._parse_vm_config_disk_tokens: one volume leaf per disk key,
# sorted by config key. NOTE: backup_vm_to_storagebox streams one disk{i}.stream.zst
# per token in this exact order WITHOUT deduping, so we must NOT dedupe here either.
# Emit "diskkey<TAB>volumeleaf" lines, sorted by config key (the order
# backup_vm_to_storagebox numbers disk{i}.stream.zst in).
_pve_sorted_disk_kv() {
  local f="$1"
  LC_ALL=C awk '
    function is_disk_key(k) {
      if (k == "efidisk0" || k == "tpmstate0") return 1
      return (match(k, /^(scsi|virtio|sata|ide)[0-9]+$/))
    }
    {
      line = $0
      sub(/\r$/, "", line)
      if (line ~ /^\[/) exit          # snapshot sections: not the current config
      if (line ~ /^[[:space:]]*$/ || line ~ /^#/) next
      p = index(line, ":")
      if (p == 0) next
      key = substr(line, 1, p - 1)
      if (!is_disk_key(key)) next
      val = substr(line, p + 1)
      gsub(/^[[:space:]]+/, "", val)
      sub(/,.*/, "", val)
      gsub(/^[[:space:]]+|[[:space:]]+$/, "", val)
      if (index(val, ":") > 0) {
        q = index(val, ":")
        val = substr(val, q + 1)
      }
      gsub(/^[[:space:]]+|[[:space:]]+$/, "", val)
      if (val != "") print key "\t" val
    }
  ' "$f" | LC_ALL=C sort -t $'\t' -k1,1
}

pve_sorted_disk_tokens() { _pve_sorted_disk_kv "$1" | cut -f2; }
pve_sorted_disk_keys() { _pve_sorted_disk_kv "$1" | cut -f1; }

# Rewrite the backed-up VM config for the target VMID.
# regenerate_uuids=1 -> new vmgenid + smbios1 uuid (NEW-VM restore, like a clone).
# regenerate_uuids=0 -> keep uuids/mac (IN-PLACE restore: it is the same VM).
# Tokens passed as a file: a heredoc would occupy stdin (cannot pipe tokens into python -).
rewrite_backup_vm_config() {
  local config_path="$1"
  local next_vmid="$2"
  local vm_name="$3"
  local tokens_file="$4"
  local regenerate_uuids="$5"
  local lock_value="${6:-}"
  [[ -s "$tokens_file" ]] || die "tokens file missing or empty: $tokens_file"
  python3 - "$config_path" "$next_vmid" "$vm_name" "$tokens_file" "$regenerate_uuids" "$lock_value" <<'PY'
import re, sys, uuid


def parse_conf(text: str) -> dict:
    result = {}
    for line in text.strip().splitlines():
        line = line.strip()
        if line.startswith("["):
            break  # snapshot sections: not the current config
        if not line or line.startswith("#") or ":" not in line:
            continue
        idx = line.index(":")
        key = line[:idx].strip()
        value = line[idx + 1:].strip()
        if key:
            result[key] = value
    return result


def rewrite(config, remote_vmid, next_vmid, name, token_to_local_leaf, regen):
    rewritten = {}
    # ONE pass, whole tokens only. Chained str.replace swapped disks on an
    # in-place restore (19/11/2026, lab VM1517): the usual layout is
    # efidisk0=vm-X-disk-1, scsi0=vm-X-disk-0, so "disk-1 -> disk-0" followed
    # by "disk-0 -> disk-1" left efidisk0 AND scsi0 on the SAME zvol, and OVMF
    # then wrote its EFI vars over the Windows disk. Also "vm-X-disk-1" must
    # not match inside "vm-X-disk-10".
    token_re = None
    if token_to_local_leaf:
        alternation = "|".join(re.escape(t) for t in
                                sorted(token_to_local_leaf, key=len, reverse=True))
        token_re = re.compile(r"(?<![\w-])(" + alternation + r")(?![\w-])")
    for k, v in sorted(config.items()):
        # digest: PVE's config checksum, returned by the API and serialized
        # into backups; not a valid key in a .conf ("unknown setting 'digest'").
        if k in ("parent", "snaptime", "digest"):
            continue
        if token_re is not None:
            v = token_re.sub(lambda m: token_to_local_leaf[m.group(1)], v)
        else:
            v = v.replace(f"vm-{remote_vmid}-disk-", f"vm-{next_vmid}-disk-")
        if k == "name" and name:
            v = name
        rewritten[k] = v
    if regen:
        if "vmgenid" in rewritten:
            rewritten["vmgenid"] = str(uuid.uuid4())
        if "smbios1" in rewritten:
            old = rewritten["smbios1"]
            nu = str(uuid.uuid4())
            if "uuid=" in old:
                rewritten["smbios1"] = re.sub(r"uuid=[^,\s]+", f"uuid={nu}", old)
            else:
                rewritten["smbios1"] = f"{old},uuid={nu}".lstrip(",")
    lines = [f"{k}: {v}" for k, v in sorted(rewritten.items())]
    return "\n".join(lines) + "\n"


def rewrite_keys(config, keymap, name, lock):
    """--into --config backup (Codex r8 #2): each disk KEY of the backup gets
    the target's FULL volume id of the same key (storage:volume, never the
    backup's storage prefix), options kept. lock / unusedN / snapshot keys
    dropped; any other key still naming a backup volume -> refuse."""
    missing = sorted(set(keymap) - set(config))
    if missing:
        sys.exit(f"backup config lacks disk keys {missing}")
    backup_vols = set()
    for k in keymap:
        vol = config[k].split(",", 1)[0].strip()
        backup_vols.add(vol.split(":", 1)[1] if ":" in vol else vol)
    vol_re = re.compile(r"(?<![\w-])(" + "|".join(re.escape(v) for v in sorted(backup_vols)) + r")(?![\w-])")
    out = {}
    for k, v in sorted(config.items()):
        if k in ("parent", "snaptime", "digest", "lock") or re.fullmatch(r"unused\d+", k):
            if re.fullmatch(r"unused\d+", k):
                print(f"NOTE: dropped {k}: {v} (a backup volume, not restored)", file=sys.stderr)
            continue
        if k in keymap:
            rest = v.split(",", 1)[1] if "," in v else ""
            v = keymap[k] + ("," + rest if rest else "")
        elif vol_re.search(v):
            sys.exit(f"key {k} names a backup volume ({v}); refusing to write it into the target")
        if k == "name" and name:
            v = name
        out[k] = v
    if lock:
        out["lock"] = lock
    return "\n".join(f"{k}: {v}" for k, v in sorted(out.items())) + "\n"


def main() -> None:
    config_path = sys.argv[1]
    next_vmid = int(sys.argv[2])
    name = sys.argv[3]
    tokens_path = sys.argv[4]
    regen = sys.argv[5] == "1"
    with open(tokens_path, encoding="utf-8") as tf:
        lines = [ln.rstrip("\n") for ln in tf if ln.strip()]
    if not lines:
        print("no disk tokens in file", tokens_path, file=sys.stderr)
        sys.exit(1)
    text = open(config_path, encoding="utf-8").read()
    config = parse_conf(text)
    if all(ln.startswith("@") and "\t" in ln for ln in lines):
        keymap = {a[1:].strip(): b.strip() for a, b in (ln.split("\t", 1) for ln in lines)}
        lock = sys.argv[6] if len(sys.argv) > 6 else ""
        out = rewrite_keys(config, keymap, name, lock)
        open(config_path, "w", encoding="utf-8").write(out)
        return
    if all("\t" in ln for ln in lines):
        # explicit "<backup token>\t<target volume leaf>" per disk key (--into
        # --config backup: each backup disk lands in the target's dataset of
        # the SAME key)
        pairs = [ln.split("\t", 1) for ln in lines]
        token_to_local = {a.strip(): b.strip() for a, b in pairs}
        tokens = [a.strip() for a, _b in pairs]
    else:
        tokens = [ln.strip() for ln in lines]
        token_to_local = {t: f"vm-{next_vmid}-disk-{i}" for i, t in enumerate(tokens)}
    first = tokens[0]
    m = re.match(r"vm-(\d+)-disk-\d+", first)
    remote_vmid = int(m.group(1)) if m else 100
    out = rewrite(config, remote_vmid, next_vmid, name, token_to_local, regen)
    open(config_path, "w", encoding="utf-8").write(out)


if __name__ == "__main__":
    main()
PY
}

usage() {
  cat <<'EOF'
Restore a storage-box backup (folders written by
proxmox_client.py::backup_vm_to_storagebox) INTO an existing VM.

Usage:
  restore_vm_from_backup.sh --list
  restore_vm_from_backup.sh <backup_folder> --into <vmid> --expect-server <serverId> --dry-run
  restore_vm_from_backup.sh <backup_folder> --into <vmid> --expect-server <serverId> \
      --expect-config-sha256 <sha256> [--config keep|backup] [--keep-old-disks <suffix>]

There is ONE way to write disks (03/12/2026, Codex r7): INTO an instance that
already exists, with its servers doc and the VMID the allocator gave it. This
script never chooses nor creates a VMID.
  - Same VM (e.g. a failed reinstall, a recovery after an error): stop it and
    restore into its own VMID.
  - A NEW instance (re-opened order, a VM that was deleted): create it first by
    the normal path (create_vm admin / the order flow), then restore into it.

  <backup_folder>       folder under $STORAGE_BOX_BACKUP_PATH (default /home/backups),
                        or an absolute path on the storage box.
  --into <vmid>         target VM. Its config must exist on THIS node and it must be STOPPED.
  --expect-server <id>  the servers doc that owns that VMID: exactly ONE doc with
                        proxmoxId == vmid (int or text), that id, without
                        deletionStatus, nodeId == this node.
  --dry-run             all checks, print the disk mapping and the config sha256; touch nothing.
  --expect-config-sha256 <sha>  the sha256 the dry run printed. Rechecked (with the
                        servers doc and the stopped state) before EVERY zfs receive and
                        before writing the config: if anything changed, abort.
  --config keep         (default) keep the target's config: its identity (MAC,
                        vmgenid, smbios uuid), specs, firewall. Only disk DATA changes.
  --config backup       after the disks, write the BACKUP's config into the target
                        (specs, CPU, machine, MAC, vmgenid, smbios uuid: the old
                        KEEP_UUIDS relocate), each disk key pointing at the
                        target's dataset of that key, and the target's `name`.
                        The target's firewall file is kept.
  --keep-old-disks <suffix>  keep the target's current zvols as
                        <dataset>-<suffix> (neuravps:keep set) instead of overwriting them.
  --node <name>         PVE node name (default: hostname -s / hostname).

The backup's disk keys must be EXACTLY the target's (e.g. efidisk0, scsi0,
tpmstate0); each stream goes to the target's dataset of the same key, which
must be one of the target's own (<pool>/vm-<vmid>-disk-N). The dataset is
resolved from the FULL volume id (storage:volume) through /etc/pve/storage.cfg
(zfspool only), never by the volume name alone. The streams on the storage box
must be exactly disk0 .. disk{n-1}.stream.zst. A target with snapshots is refused.

While it writes (from before the first disk until the config is written) the
VM holds PVE's config lock `lock: create` (like qmrestore): qm start / destroy
/ migrate and another restore refuse. The stopped check runs AFTER taking it.
If the run stops before writing any disk the lock is released; if it stops
after, the VM is LEFT LOCKED so nothing starts a half-restored disk set
(check, re-run, or `qm unlock <vmid>`). A VM that is already locked is refused.

Environment:
  STORAGE_BOX_HOST, STORAGE_BOX_USER, STORAGE_BOX_PORT
  STORAGE_BOX_BACKUP_PATH  (default /home/backups)
  TARGET_CHECKED=<vmid>:<serverId>  ONLY on nodes without Firestore credentials
                        (Kademar): the operator checked the servers doc from the
                        workstation (runbook). The local checks still run every time.

Removed on 03/12/2026 (they chose or re-created a VMID): the positional
[target_vmid], NEW-VM, RELOCATE (KEEP_UUIDS=1), the implicit DATA-RESTORE and
the IN-PLACE restore to a VMID whose VM is gone. See the runbook (NeuraVPS
docs/PREREINSTALL_BACKUP_RESTORE_RUNBOOK.md, "Restoring a full backup").
EOF
}

removed_usage() {
  echo "ERROR: $*" >&2
  echo "       Since 03/12/2026 this script only restores INTO an existing VM:" >&2
  echo "         $0 <backup_folder> --into <vmid> --expect-server <serverId> --dry-run" >&2
  echo "       New instance? Create it first (create_vm admin / order flow), then restore into it." >&2
  echo "       Backup identity and specs (old KEEP_UUIDS=1): add --config backup. See --help." >&2
  exit 1
}

[[ "${1:-}" == "-h" || "${1:-}" == "--help" ]] && {
  usage
  exit 0
}

DEFAULT_STORAGE_BOX_HOST="u560363.your-storagebox.de"
DEFAULT_STORAGE_BOX_USER="u560363"
DEFAULT_STORAGE_BOX_PORT="23"
DEFAULT_STORAGE_BOX_BACKUP_PATH="/home/backups"

STORAGE_BOX_HOST="${STORAGE_BOX_HOST:-$DEFAULT_STORAGE_BOX_HOST}"
STORAGE_BOX_USER="${STORAGE_BOX_USER:-$DEFAULT_STORAGE_BOX_USER}"
STORAGE_BOX_PORT="${STORAGE_BOX_PORT:-$DEFAULT_STORAGE_BOX_PORT}"
STORAGE_BOX_BACKUP_PATH="${STORAGE_BOX_BACKUP_PATH:-$DEFAULT_STORAGE_BOX_BACKUP_PATH}"

[[ -n "$STORAGE_BOX_HOST" && -n "$STORAGE_BOX_USER" ]] || die "STORAGE_BOX_HOST and STORAGE_BOX_USER are required"

# --- arguments (parsed before anything touches the node) -------------------
ARG_FOLDER=""
INTO=""
EXPECT_SERVER=""
EXPECT_SHA=""
DRY_RUN=0
CONFIG_MODE="keep"
KEEP_OLD=""
ARG_NODE=""
LIST=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --list) LIST=1; shift ;;
    --into) INTO="${2:-}"; shift 2 || removed_usage "--into needs a VMID" ;;
    --expect-server) EXPECT_SERVER="${2:-}"; shift 2 || removed_usage "--expect-server needs a serverId" ;;
    --expect-config-sha256) EXPECT_SHA="${2:-}"; shift 2 || die "--expect-config-sha256 needs a value" ;;
    --dry-run) DRY_RUN=1; shift ;;
    --config) CONFIG_MODE="${2:-}"; shift 2 || die "--config needs keep|backup" ;;
    --keep-old-disks) KEEP_OLD="${2:-}"; shift 2 || die "--keep-old-disks needs a suffix" ;;
    --node) ARG_NODE="${2:-}"; shift 2 || die "--node needs a name" ;;
    -*) die "Unknown option: $1 (see --help)" ;;
    *)
      if [[ -z "$ARG_FOLDER" ]]; then
        ARG_FOLDER="$1"
      else
        removed_usage "positional target VMID / node ('$1') no longer exists (it picked NEW-VM/RELOCATE/IN-PLACE by itself)"
      fi
      shift ;;
  esac
done

if [[ "$LIST" -eq 0 ]]; then
  [[ -n "$ARG_FOLDER" ]] || { usage; die "Missing <backup_folder> (use --list to see available backups)"; }
  [[ -z "${KEEP_UUIDS:-}" ]] || removed_usage "KEEP_UUIDS is gone (RELOCATE created a VMID); use --config backup on an existing VM"
  [[ -z "${VM_NAME:-}" ]] || removed_usage "VM_NAME is gone: the target keeps its own name"
  [[ -n "$INTO" ]] || removed_usage "--into <vmid> is required"
  [[ "$INTO" =~ ^[0-9]+$ ]] || die "--into must be digits, got: ${INTO}"
  VMID=$((10#$INTO))
  [[ "$VMID" -ge 100 && "$VMID" -le 999999999 ]] || die "--into VMID out of range: ${VMID}"
  [[ "$EXPECT_SERVER" =~ ^[A-Za-z0-9_-]{6,128}$ ]] || removed_usage "--expect-server <serverId> is required (the servers doc of VMID ${VMID})"
  [[ "$CONFIG_MODE" == "keep" || "$CONFIG_MODE" == "backup" ]] || die "--config must be keep or backup"
  [[ -z "$KEEP_OLD" || "$KEEP_OLD" =~ ^[A-Za-z0-9._-]{1,64}$ ]] || die "--keep-old-disks suffix: letters, digits, . _ - only"
  if [[ "$DRY_RUN" -eq 0 ]]; then
    [[ "$EXPECT_SHA" =~ ^[0-9a-f]{64}$ ]] \
      || die "Run with --dry-run first and pass the config sha256 it prints: --expect-config-sha256 <sha>"
  fi
fi

need_cmd ssh
need_cmd zstd
need_cmd zfs
need_cmd awk
need_cmd sort
need_cmd cut
need_cmd mktemp
need_cmd python3
need_cmd sed
need_cmd head
need_cmd sha256sum

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
  die "Run as root on a Proxmox node"
fi

SSH_BASE=(
  ssh
  -n
  -p "$STORAGE_BOX_PORT"
  -o StrictHostKeyChecking=no
  -o UserKnownHostsFile=/dev/null
  "${STORAGE_BOX_USER}@${STORAGE_BOX_HOST}"
)

BACKUP_ROOT="${STORAGE_BOX_BACKUP_PATH%/}"

if [[ "$LIST" -eq 1 ]]; then
  echo "Backups under ${STORAGE_BOX_USER}@${STORAGE_BOX_HOST}:${BACKUP_ROOT}"
  "${SSH_BASE[@]}" "ls -1 '${BACKUP_ROOT}' 2>/dev/null" \
    || die "Could not list ${BACKUP_ROOT} on the storage box"
  exit 0
fi

# --- target guard ------------------------------------------------------------
# servers doc check: exit 0 = exactly one doc for the VMID, the expected id,
# alive, on this node; 7 = anything else (message on stderr); 2 = cannot check
# (no credentials, Firestore down).
server_doc_check() {
  python3 - "$@" <<'PY'
import os, sys
try:
    import firebase_admin
    from firebase_admin import credentials, firestore
    vmid, expected, node = int(sys.argv[1]), sys.argv[2], sys.argv[3]
    cred = os.environ.get("FIREBASE_CREDENTIALS_FILE", "/etc/firebase-credentials.json")
    if not os.path.isfile(cred):
        print(f"no credentials at {cred}", file=sys.stderr)
        sys.exit(2)
    try:
        firebase_admin.get_app()
    except ValueError:
        firebase_admin.initialize_app(credentials.Certificate(cred))
    db = firestore.client()
    # ONE query for both types (Codex r8 #3): two queries could each miss a
    # doc whose proxmoxId flipped between int and text in between.
    seen = {}
    for snap in db.collection("servers").where("proxmoxId", "in", [vmid, str(vmid)]).stream():
        seen[snap.id] = snap.to_dict() or {}
    if list(seen) != [expected]:
        print(f"servers docs with proxmoxId {vmid}: {sorted(seen) or 'none'} (expected only {expected})",
              file=sys.stderr)
        sys.exit(7)
    d = seen[expected]
    if d.get("deletionStatus"):
        print(f"servers/{expected} has deletionStatus={d.get('deletionStatus')!r}", file=sys.stderr)
        sys.exit(7)
    if d.get("nodeId") != node:
        print(f"servers/{expected} is on node {d.get('nodeId')!r}, not {node!r}", file=sys.stderr)
        sys.exit(7)
    sys.exit(0)
except SystemExit:
    raise
except Exception as e:  # noqa: BLE001
    print(f"Firestore check failed: {e!r}", file=sys.stderr)
    sys.exit(2)
PY
}

# Target disks by key, resolved through /etc/pve/storage.cfg (Codex r8 #2):
# "key<TAB>storage:volume<TAB>pool/volume", sorted by key. Only zfspool
# storages; the dataset must exist, be one of the VM's own (vm-<vmid>-disk-N)
# and the config must not carry snapshot sections. rc 3 + message otherwise.
target_disk_map() {
  python3 - "$@" <<'PY'
import re, sys
conf, scfg, vmid, zfs_list = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
def die(msg):
    print(msg, file=sys.stderr); sys.exit(3)
datasets = {l.strip() for l in open(zfs_list, encoding="utf-8") if l.strip()}
stype, pool, cur = {}, {}, None
try:
    lines = open(scfg, encoding="utf-8").read().splitlines()
except OSError as e:
    die(f"cannot read {scfg}: {e}")
for line in lines:
    if not line.strip() or line.lstrip().startswith("#"):
        continue
    if not line[0].isspace():
        m = re.match(r"^([a-z0-9]+):\s*(\S+)\s*$", line)
        cur = m.group(2) if m else None
        if m:
            stype[cur] = m.group(1)
        continue
    parts = line.split(None, 1)
    if cur and len(parts) == 2 and parts[0] == "pool":
        pool[cur] = parts[1].strip()
out = []
for raw in open(conf, encoding="utf-8").read().splitlines():
    line = raw.rstrip("\r")
    if line.startswith("["):
        die(f"VM {vmid} has snapshots ({line}); remove them first (qm delsnapshot), this rewrites its disks")
    if ":" not in line or line.startswith("#"):
        continue
    key, val = line.split(":", 1)
    key = key.strip()
    if not (key in ("efidisk0", "tpmstate0") or re.fullmatch(r"(scsi|virtio|sata|ide)\d+", key)):
        continue
    volid = val.strip().split(",", 1)[0].strip()
    if ":" not in volid:
        continue  # e.g. ide2: none,media=cdrom
    storage, volume = volid.split(":", 1)
    if stype.get(storage) is None:
        die(f"{key}: storage '{storage}' of {volid} is not in {scfg}")
    if stype[storage] != "zfspool" or not pool.get(storage):
        if "media=cdrom" in val:
            continue
        die(f"{key}: storage '{storage}' is '{stype[storage]}', not a zfspool with a pool; refusing")
    if not re.fullmatch(rf"vm-{vmid}-disk-\d+", volume):
        die(f"{key} of VM {vmid} is '{volid}', not one of its own volumes (vm-{vmid}-disk-N); refusing")
    ds = f"{pool[storage]}/{volume}"
    if ds not in datasets:
        die(f"{key}: {volid} -> {ds} does not exist (zfs list)")
    out.append((key, volid, ds))
for key, volid, ds in sorted(out):
    print(f"{key}\t{volid}\t{ds}")
PY
}

CONF_PATH=""
CONF_SHA=""
LOCK_VALUE="create"     # what qmrestore holds while it writes a VM: start/destroy/migrate refuse
LOCK_TAKEN=0
DISKS_TOUCHED=0

# Every check that binds this run to the instance the operator named. Runs
# before the first change, before EVERY zfs receive / rename and before the
# config is written. Never switches mode: anything unexpected aborts.
assert_target() {
  local where="$1" confs other rc=0
  shopt -s nullglob
  confs=(/etc/pve/nodes/*/qemu-server/${VMID}.conf)
  shopt -u nullglob
  [[ -f "$CONF_PATH" ]] || die "[${where}] VM ${VMID} has no config on this node (${CONF_PATH}); refusing"
  for other in "${confs[@]}"; do
    [[ "$other" == "$CONF_PATH" ]] || die "[${where}] VMID ${VMID} also has a config on another node: ${other}"
  done
  if [[ "$LOCK_TAKEN" -eq 0 ]] && grep -q '^lock:' "$CONF_PATH"; then
    die "[${where}] VM ${VMID} is locked ($(sed -n 's/^lock:[[:space:]]*//p' "$CONF_PATH" | head -n1)): another operation (or restore) owns it"
  fi
  local now_sha
  now_sha="$(sha256sum "$CONF_PATH" | cut -d' ' -f1)"
  if [[ -n "$CONF_SHA" && "$now_sha" != "$CONF_SHA" ]]; then
    die "[${where}] config of VM ${VMID} changed (sha256 ${now_sha}, expected ${CONF_SHA}); refusing"
  fi
  if command -v qm >/dev/null 2>&1; then
    grep -q '^status: stopped' <<<"$(qm status "$VMID" 2>/dev/null || true)" \
      || die "[${where}] VM ${VMID} is not STOPPED (qm status). Stop it first; this writes its disks."
  fi
  [[ ! -e "/run/qemu-server/${VMID}.pid" ]] || die "[${where}] VM ${VMID} appears to be running (/run/qemu-server/${VMID}.pid)"
  server_doc_check "$VMID" "$EXPECT_SERVER" "$NODE" || rc=$?
  if [[ "$rc" -eq 7 ]]; then
    die "[${where}] servers doc of VMID ${VMID} is not ${EXPECT_SERVER} (see above); refusing"
  elif [[ "$rc" -ne 0 ]]; then
    [[ "${TARGET_CHECKED:-}" == "${VMID}:${EXPECT_SERVER}" ]] \
      || die "[${where}] cannot read Firestore from this node (Kademar?). Check servers from the workstation (runbook) and re-run with TARGET_CHECKED=${VMID}:${EXPECT_SERVER}"
    echo "[${where}] NOTE: Firestore not readable here; servers doc checked by the operator (TARGET_CHECKED)." >&2
  fi
}

# --- backup ------------------------------------------------------------------
if [[ "$ARG_FOLDER" == /* ]]; then
  REMOTE_BASE="${ARG_FOLDER%/}"
else
  REMOTE_BASE="${BACKUP_ROOT}/${ARG_FOLDER%/}"
fi
REMOTE_CONFIG="${REMOTE_BASE}/config.conf"

NODE="$(resolve_pve_node_name "$ARG_NODE")"
CONF_PATH="/etc/pve/nodes/${NODE}/qemu-server/${VMID}.conf"
echo "Proxmox node: ${NODE} | target VM ${VMID} (${CONF_PATH}) | servers/${EXPECT_SERVER}"

CONFIG_TMP="$(mktemp)"
TOKENS_TMP=""
ZFS_LIST_TMP="$(mktemp)"
on_exit() {
  local rc=$?
  rm -f "$CONFIG_TMP" "${TOKENS_TMP:-}" "$ZFS_LIST_TMP"
  if [[ "$LOCK_TAKEN" -eq 1 ]]; then
    if [[ "$DISKS_TOUCHED" -eq 0 ]]; then
      qm unlock "$VMID" >/dev/null 2>&1 && echo "Lock of VM ${VMID} released (nothing was written)." >&2 \
        || echo "WARNING: could not unlock VM ${VMID}: run 'qm unlock ${VMID}'" >&2
    else
      echo "ATTENTION: restore of VM ${VMID} stopped after writing disks (rc ${rc}). The VM is LEFT LOCKED" >&2
      echo "           (${LOCK_VALUE}) so nothing starts a half-restored disk set. Check, re-run the restore," >&2
      echo "           or 'qm unlock ${VMID}' once it is consistent. Kept disks: zfs list | grep ${VMID}" >&2
    fi
  fi
  exit "$rc"
}
trap on_exit EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP

# Checks BEFORE fetching anything: no valid target -> nothing happens.
assert_target "start"
CUR_SHA="$(sha256sum "$CONF_PATH" | cut -d' ' -f1)"
if [[ "$DRY_RUN" -eq 0 && "$CUR_SHA" != "$EXPECT_SHA" ]]; then
  die "config of VM ${VMID} is not the one you checked (sha256 ${CUR_SHA}, expected ${EXPECT_SHA}). Re-run --dry-run."
fi
CONF_SHA="$CUR_SHA"

echo "Fetching backup config: ${REMOTE_CONFIG}"
"${SSH_BASE[@]}" "cat '$REMOTE_CONFIG'" >"$CONFIG_TMP" \
  || die "Failed to fetch backup config (is '${ARG_FOLDER}' a valid backup folder? try --list)"
[[ -s "$CONFIG_TMP" ]] || die "Empty backup config: ${REMOTE_CONFIG}"

mapfile -t BACKUP_TOKENS < <(pve_sorted_disk_tokens "$CONFIG_TMP")
mapfile -t BACKUP_KEYS < <(pve_sorted_disk_keys "$CONFIG_TMP")
n="${#BACKUP_TOKENS[@]}"
[[ "$n" -gt 0 ]] || die "No disk tokens in backup config (scsi|virtio|sata|ide|efidisk0|tpmstate0)"

# The stream NAMES, not just their count (Codex r8 #4): disk0 .. disk{n-1}, exactly.
REMOTE_LIST="$("${SSH_BASE[@]}" "ls -1 '${REMOTE_BASE}'/ 2>/dev/null" || true)"
GOT_STREAMS="$(printf '%s\n' "$REMOTE_LIST" | sed 's#.*/##' | grep '^disk.*\.stream\.zst$' | LC_ALL=C sort || true)"
WANT_STREAMS="$(for ((i = 0; i < n; i++)); do echo "disk${i}.stream.zst"; done | LC_ALL=C sort)"
[[ "$GOT_STREAMS" == "$WANT_STREAMS" ]] \
  || die "Streams on the storage box [$(echo $GOT_STREAMS)] are not exactly [$(echo $WANT_STREAMS)] for the ${n} disk(s) of the backup config. Backup incomplete or mismatched."

ORIG_VMID="$(sed -nE 's/.*vm-([0-9]+)-disk-[0-9]+.*/\1/p' <<<"${BACKUP_TOKENS[0]}" | head -n1)"

# --- mapping: backup disk key -> the target's dataset of the same key ---------
ZFS_LIST="$(zfs list -H -o name 2>/dev/null || true)"
[[ -n "$ZFS_LIST" ]] || die "'zfs list' returned nothing"
printf '%s\n' "$ZFS_LIST" >"$ZFS_LIST_TMP"
TARGET_MAP="$(target_disk_map "$CONF_PATH" /etc/pve/storage.cfg "$VMID" "$ZFS_LIST_TMP")" \
  || die "cannot resolve the disks of VM ${VMID} (see above); refusing"
mapfile -t TARGET_KEYS < <(printf '%s\n' "$TARGET_MAP" | sed '/^$/d' | cut -f1)
mapfile -t TARGET_VOLIDS < <(printf '%s\n' "$TARGET_MAP" | sed '/^$/d' | cut -f2)
mapfile -t TARGET_DS < <(printf '%s\n' "$TARGET_MAP" | sed '/^$/d' | cut -f3)
[[ "${TARGET_KEYS[*]}" == "${BACKUP_KEYS[*]}" ]] \
  || die "Disk keys differ: backup [${BACKUP_KEYS[*]}] vs VM ${VMID} [${TARGET_KEYS[*]}]. Refusing (see the runbook for partial restores)."
LOCAL_DATASETS=()
declare -A SEEN_DS=()
for ((i = 0; i < n; i++)); do
  ds="${TARGET_DS[i]}"
  [[ -z "${SEEN_DS[$ds]:-}" ]] || die "two disk keys of VM ${VMID} point at ${ds}; refusing"
  SEEN_DS[$ds]=1
  if [[ -n "$KEEP_OLD" ]] && grep -qxF "${ds}-${KEEP_OLD}" <<<"$ZFS_LIST"; then
    die "${ds}-${KEEP_OLD} already exists (--keep-old-disks): choose another suffix"
  fi
  LOCAL_DATASETS+=("$ds")
done

echo "Backup VM ${ORIG_VMID:-?} -> VM ${VMID} | ${n} disk(s) | config: ${CONFIG_MODE}${KEEP_OLD:+ | old disks kept as *-${KEEP_OLD}}"
for ((i = 0; i < n; i++)); do
  echo "  ${BACKUP_KEYS[i]}: backup disk${i} (${BACKUP_TOKENS[i]}) -> ${TARGET_VOLIDS[i]} (${LOCAL_DATASETS[i]})"
done
echo "config sha256: ${CONF_SHA}"
if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "DRY RUN: nothing touched. To restore, re-run with: --expect-config-sha256 ${CONF_SHA}"
  exit 0
fi

# --- lock (Codex r8 #1) ---------------------------------------------------------
# PVE's own config lock from here until the config is written: while it is
# held, qm start / destroy / migrate and another restore refuse. It is taken
# on the checked config (sha) and the locked config must be exactly that one
# plus the lock line; the stopped check runs AFTER it (assert_target "locked").
qm set "$VMID" --lock "$LOCK_VALUE" >/dev/null \
  || die "could not lock VM ${VMID} (qm set --lock ${LOCK_VALUE}): another operation owns it?"
LOCK_TAKEN=1
grep -qx "lock: ${LOCK_VALUE}" "$CONF_PATH" || die "VM ${VMID} lock not visible in ${CONF_PATH}"
[[ "$(grep -vx "lock: ${LOCK_VALUE}" "$CONF_PATH" | sha256sum | cut -d' ' -f1)" == "$CONF_SHA" ]] \
  || die "config of VM ${VMID} changed while taking the lock; refusing"
CONF_SHA="$(sha256sum "$CONF_PATH" | cut -d' ' -f1)"      # the locked config, rechecked from now on
assert_target "locked"

# --- disks -------------------------------------------------------------------
for ((i = 0; i < n; i++)); do
  local_ds="${LOCAL_DATASETS[i]}"
  remote_file="${REMOTE_BASE}/disk${i}.stream.zst"
  assert_target "disk${i}"
  echo "[${i}/$((n - 1))] ${remote_file} -> ${local_ds}"
  DISKS_TOUCHED=1
  if [[ -n "$KEEP_OLD" ]]; then
    zfs rename "$local_ds" "${local_ds}-${KEEP_OLD}" || die "zfs rename ${local_ds} failed"
    zfs set "neuravps:keep=restore_vm_from_backup ${ARG_FOLDER##*/} $(date -u +%FT%TZ)" "${local_ds}-${KEEP_OLD}" || true
    echo "  previous disk kept as ${local_ds}-${KEEP_OLD}"
  else
    # Destroy snapshots on the target so zfs receive -F can replace the dataset.
    while IFS= read -r snap; do
      snap="${snap//[$'\r']}"
      [[ -z "$snap" || "$snap" != *"@"* ]] && continue
      zfs destroy "$snap" || true
    done < <(zfs list -H -o name -t snapshot -S creation -r "$local_ds" 2>/dev/null || true)
  fi

  "${SSH_BASE[@]}" "dd if='${remote_file}' bs=4M" \
    | zstd -d --long=31 \
    | zfs receive -F "$local_ds"

  zfs set refreservation=none "$local_ds" || true
done

# Destroy the @backup snapshot carried in the received stream, if present.
for ((i = 0; i < n; i++)); do
  local_ds="${LOCAL_DATASETS[i]}"
  while IFS= read -r snap; do
    snap="${snap//[$'\r']}"
    [[ -z "$snap" || "$snap" != *"@"* ]] && continue
    zfs destroy "$snap" || true
  done < <(zfs list -H -o name -t snapshot -S creation -r "$local_ds" 2>/dev/null || true)
done

if [[ "$CONFIG_MODE" == "keep" ]]; then
  assert_target "config"
  qm unlock "$VMID" || die "disks restored but 'qm unlock ${VMID}' failed: unlock it by hand"
  LOCK_TAKEN=0
  echo "Disk data restored into VM ${VMID}. Config left untouched: ${CONF_PATH}"
  echo "NOTE: zvol sizes now match the backup; the config's disk 'size=' is only metadata."
  echo "      Grow later with 'qm disk resize' if needed."
else
  # each backup disk key -> the target's FULL volume id of that key
  TOKENS_TMP="$(mktemp)"
  for ((i = 0; i < n; i++)); do
    printf '@%s\t%s\n' "${BACKUP_KEYS[i]}" "${TARGET_VOLIDS[i]}" >>"$TOKENS_TMP"
  done
  TARGET_NAME="$(sed -nE 's/^name:[[:space:]]*//p' "$CONF_PATH" | head -n1)"
  rewrite_backup_vm_config "$CONFIG_TMP" "$VMID" "$TARGET_NAME" "$TOKENS_TMP" 0 "$LOCK_VALUE" \
    || die "rewrite_backup_vm_config (python3) failed — config NOT written (disks are restored)"
  [[ -s "$CONFIG_TMP" ]] || die "Rewrite left an empty config — config NOT written (disks are restored)"
  assert_target "config"
  cp -p "$CONF_PATH" "/root/restore-${VMID}-$(date -u +%Y%m%dT%H%M%SZ).conf.before" || true
  install_pve_cfg_file "$CONFIG_TMP" "$CONF_PATH"     # still carries the lock
  qm unlock "$VMID" || die "config written but 'qm unlock ${VMID}' failed: unlock it by hand"
  LOCK_TAKEN=0
  echo "Wrote the backup's config into VM ${VMID} (identity and specs of the backup, name kept): ${CONF_PATH}"
fi

echo "Restore finished (into). VMID=${VMID} server=${EXPECT_SERVER} config=${CONFIG_MODE}"
echo "VM left STOPPED. Start it when ready: qm start ${VMID}"
