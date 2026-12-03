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
#   # is the one named. First the dry run (checks + mapping + approval sha256):
#   curl -fsSL "$U" | bash -s -- 20260518_103000_node1_749_MT-x --into 749 --expect-server <serverId> --dry-run
#   # then the real run with the sha it printed:
#   curl -fsSL "$U" | bash -s -- 20260518_103000_node1_749_MT-x --into 749 --expect-server <serverId> \
#        --expect-sha256 <sha>
#   # New instance (re-opened order): create it by the normal path first, then
#   # restore into it with the backup's identity/specs and its new disks kept aside:
#   curl -fsSL "$U" | bash -s -- <backup> --into <new vmid> --expect-server <new serverId> \
#        --expect-sha256 <sha> --config backup --keep-old-disks pre-restore-<date>
#
# Backup folders are written by NeuraVPS functions/proxmox_client.py::backup_vm_to_storagebox:
#   <STORAGE_BOX_BACKUP_PATH>/<YYYYmmdd_HHMMSS>_<node>_<vmid>_<name>/
#     config.conf
#     firewall.fw           (optional)
#     disk0.stream.zst ... disk{n-1}.stream.zst   (one zfs-send|zstd per disk, in sorted-config-key order)
#
# Since 19/11/2026 backups are written with `zstd -3 --long=30|31` (1-2 GiB
# window, ~13 % smaller). Decompression therefore needs `zstd -d --long=31`
# (decompressing without that flag refuses with "Frame requires too much memory", rc 1) and up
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


# PVE 8 qemu-server keys (qm.conf). Anything else in a backup config is
# refused: the restore would write a config PVE may reject or misread.
KNOWN_KEYS = re.compile(
    r"(acpi|affinity|agent|amd-sev|arch|args|audio0|autostart|balloon|bios|boot|bootdisk|cdrom"
    r"|cicustom|cipassword|citype|ciupgrade|ciuser|cores|cpu|cpulimit|cpuunits|description|efidisk0"
    r"|freeze|hookscript|hostpci\d+|hotplug|hugepages|ide\d+|ipconfig\d+|ivshmem|keephugepages"
    r"|keyboard|kvm|localtime|machine|memory|meta|migrate_downtime|migrate_speed|name|nameserver"
    r"|net\d+|numa|numa\d+|onboot|ostype|parallel\d+|protection|reboot|rng0|sata\d+|scsi\d+|scsihw"
    r"|searchdomain|serial\d+|shares|smbios1|smp|sockets|spice_enhancements|sshkeys|startdate"
    r"|startup|tablet|tags|tdf|tpmstate0|usb\d+|vcpus|vga|virtio\d+|virtiofs\d+|vmgenid"
    r"|vmstatestorage|watchdog)")
# Run-time / snapshot state of the source: never carried into the target.
DROP_NOTE = re.compile(r"unused\d+|vmstate|runningmachine|runningcpu")


def rewrite_keys(config, keymap, name, lock, target_vmid=None):
    """--into --config backup (Codex r8 #2): each disk KEY of the backup gets
    the target's FULL volume id of the same key (storage:volume, never the
    backup's storage prefix), options kept. lock / snapshot keys dropped;
    unusedN / vmstate / runningmachine / runningcpu dropped with a note.
    Codex r9: unknown keys and `template` refused; no value of the result may
    still name a backup volume or vm-<backup vmid>- (unless that is the target)."""
    missing = sorted(set(keymap) - set(config))
    if missing:
        sys.exit(f"backup config lacks disk keys {missing}")
    backup_vols, orig = set(), set()
    for k in keymap:
        vol = config[k].split(",", 1)[0].strip()
        backup_vols.add(vol.split(":", 1)[1] if ":" in vol else vol)
        m = re.search(r"(?<![\w-])vm-(\d+)-disk-\d+", vol)
        if m:
            orig.add(m.group(1))
    orig.discard(str(target_vmid))
    vol_re = re.compile(r"(?<![\w-])(" + "|".join(re.escape(v) for v in sorted(backup_vols)) + r")(?![\w-])")
    orig_re = re.compile(r"(?<![\w-])vm-(" + "|".join(sorted(orig)) + r")-") if orig else None
    out = {}
    for k, v in sorted(config.items()):
        if k in ("parent", "snaptime", "digest", "lock"):
            continue
        if DROP_NOTE.fullmatch(k):
            print(f"NOTE: dropped {k}: {v} (state of the source, not restored)", file=sys.stderr)
            continue
        if k == "template":
            sys.exit(f"the backup config is a TEMPLATE (template: {v}); refusing to turn the target into one")
        if not KNOWN_KEYS.fullmatch(k):
            sys.exit(f"unknown key '{k}' in the backup config; refusing to write it into the target")
        if k in keymap:
            rest = v.split(",", 1)[1] if "," in v else ""
            v = keymap[k] + ("," + rest if rest else "")
        elif vol_re.search(v):
            sys.exit(f"key {k} names a backup volume ({v}); refusing to write it into the target")
        elif orig_re is not None and orig_re.search(v):
            sys.exit(f"key {k} references the source VM ({v}); refusing to write it into the target")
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
        out = rewrite_keys(config, keymap, name, lock, next_vmid)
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
      --expect-sha256 <sha256> [--config keep|backup] [--keep-old-disks <suffix>] [--disks <key>]
  restore_vm_from_backup.sh <same arguments> --continue-locked --dry-run | --expect-sha256 <sha256>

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
  --dry-run             all checks; print the disk mapping, the config --config backup
                        would write and the approval sha256; touch nothing.
  --expect-sha256 <sha> the approval sha256 the dry run printed. It covers the target's
                        config, the mapping key -> storage:volume -> dataset (storage.cfg),
                        the backup config, the stream names, the final config and the
                        fingerprint of every disk the restore does NOT write. The
                        whole plan is recomputed (with the servers doc, the stopped state,
                        snapshots and other guests' references) before EVERY zfs
                        receive/rename and before writing the config: anything changed, abort.
                        (--expect-config-sha256 is gone: it only covered the config.)
  --continue-locked     finish a run that was CUT after writing disks (the VM kept
                        `lock: create` and the state file): same arguments, dry run first;
                        the approval sha is the interrupted run's. Disks it restored are
                        not rewritten. See "Interrupted runs" below.
  --config keep         (default) keep the target's config: its identity (MAC,
                        vmgenid, smbios uuid), specs, firewall. Only disk DATA changes.
  --config backup       after the disks, write the BACKUP's config into the target
                        (specs, CPU, machine, MAC, vmgenid, smbios uuid: the old
                        KEEP_UUIDS relocate), each disk key pointing at the
                        target's dataset of that key, and the target's `name`.
                        The target's firewall file is kept.
  --disks <key>         ONLY for a pre-reinstall safety copy (folder *_reinstall, exactly
                        ONE stream disk0 = the primary disk; EFI and TPM stayed in the VM),
                        and required for it. <key> must be the primary disk of the copy's
                        config (boot order, else first bootable scsi/virtio/sata/ide, as
                        the producer picks it). Only that disk is written; every other
                        disk of the VM, resolved from the CURRENT mapping each time, is
                        fingerprinted (zfs guid + volsize + sha256 of zvols <= 1 GiB) in
                        the dry run and rechecked before each write and at the end; any
                        error reading it refuses (no sha) or stops the run locked.
                        A FULL backup with a missing stream is refused, never --disks.
                        Requires --config keep (the copy's config.conf is post-reinstall).
  --keep-old-disks <suffix>  the name under which the target's current zvols are KEPT
                        (default pre-restore): <dataset>-<suffix>, neuravps:keep set.
                        The old disks are ALWAYS kept (Codex r12): each one is renamed
                        aside and its stream goes into a NEW dataset (zfs receive
                        without -F, which never overwrites nor destroys anything).
                        The dry run checks that every pool holds the disks still to write
                        in full (per disk the largest of the backup's size=, the stream's
                        size on the storage box and the replaced disk's volsize, + 3 %,
                        rounded up); not enough -> refused with the numbers, no sha:
                        free space or escalate. Nor may it leave the pool above 85 %
                        (node_health's critical line: the node's other VMs share it).
                        Checked again by --continue-locked, which also refuses while a
                        pool is above 85 % now. While a receive writes, a guard polls
                        its pool and stops it above 85 % or if the usage cannot be
                        read (fail closed); the estimate of a *_reinstall copy can be
                        low (compressed stream, the new template's size=). After each
                        receive the pool is read ONCE MORE: above 85 % (or unreadable)
                        the disk is NOT verified, the run stops locked with journal
                        phase pool-full (node_health: critical). The receive runs
                        under setpriv --pdeathsig KILL (it dies if this script dies),
                        and while it reads its stream the guard touches the journal
                        (node_health: critical if the flock is held and the journal
                        is untouched >= 1 h).
                        A --disks copy goes only into the VM it was taken from (the
                        vmid of its config's disk) AND the same server: its
                        reinstall_backups record must say serverId = --expect-server
                        (a VMID is reused after a deletion); any other, no record,
                        or Firestore unreadable -> refused (on a node without
                        Firestore: check from the workstation, then
                        COPY_CHECKED=<folder>:<serverId>).
  --node <name>         PVE node name (default: hostname -s / hostname).

Without --disks the backup's disk keys must be EXACTLY the target's (e.g.
efidisk0, scsi0, tpmstate0); each stream goes to the target's dataset of the same key, which
must be one of the target's own (<pool>/vm-<vmid>-disk-N). The dataset is
resolved from the FULL volume id (storage:volume) through /etc/pve/storage.cfg
(zfspool only), never by the volume name alone. The streams on the storage box
must be exactly disk0 .. disk{n-1}.stream.zst. A target with snapshots (PVE or
ZFS) is refused, and a failure to list snapshots refuses too (no approval sha).
The restore NEVER destroys anything (no snapshot, no disk): a name does not
prove who made it. Right after each receive the disk must carry exactly the
snapshot the stream brings (@backup, or @prereinstall for *_reinstall copies);
its guid is recorded in the state, and only then is the disk `verified`
(received != verified); a verified disk whose snapshot guid changed later is
UNSAFE. At the end the NOTE lists what is left on the node (received snapshots,
previous disks; names and sizes) and says that NOTHING is deleted without
escalating: their cleanup is a separate operator task, with no recipe here (the
producer itself rotates @backup). Any other snapshot (another name,
one appearing mid-run, one on a disk whose receive was cut) stops the run with
the VM locked: escalate.
A target volume that any other guest config of the cluster references (every
node, qemu-server and lxc, every section, unusedN included) is refused.
--config backup: the final config is generated and validated in the dry run
(known PVE keys only; template refused; lock/unusedN/vmstate/runningmachine/
runningcpu dropped with a note; no value may still name a backup volume or
vm-<backup vmid>-) and parsed by PVE's own strict parser on the node
(PVE::QemuServer::parse_vm_config), so values like `cores: invalid` are refused.

ONE run per VMID at a time: an flock on /run/lock/neuravps-restore-<vmid>.lock
is held for the whole run (dry runs and --continue-locked included). A second
run while one is alive exits at once and touches nothing.

While it writes (from before the first disk until the config is written) the
VM holds PVE's config lock `lock: create` (like qmrestore): qm start / destroy
/ migrate and another restore refuse. The stopped check runs AFTER taking it.
If the run stops before writing any disk the lock is released; if it stops
after, the VM is LEFT LOCKED so nothing starts a half-restored disk set. The
release before writing happens only if the lock is still this run's (lock
value + its state file); any other lock is never touched.
An ownership / mapping / snapshot / state check that fails (servers doc,
config changed, storage.cfg or pool changed, another guest's reference, a
snapshot, an untouched disk changed or unreadable) is UNSAFE: the VM stays
locked, no command is printed, ESCALATE.
A VM that is already locked is refused, except by --continue-locked.

Interrupted runs: from the lock on, the run keeps its state in
$RESTORE_STATE_DIR/<vmid>.state (default /var/lib/neuravps-restore): per disk
pending / renamed (copy at <dataset>-<suffix>, dataset absent) / receiving /
received / verified, the journal phase (locking: written BEFORE `qm set --lock`,
so there is never a lock without its journal / writing / done-awaiting-start),
and the config phase (--config backup: pending / installing /
installed, the previous config saved as <vmid>.conf.before). If it stops after
writing a disk it prints that table and: (a) finish with --continue-locked,
still locked (a cut after installing the config, e.g. a failed unlock, only
re-verifies and unlocks; a disk left `received` is verified again, never
trusted); (b) ONLY if a FRESH full check (owner, plan, mapping, references,
snapshots) passes when the run stops and the config phase has not started,
the commands back to the old disks, RENAMES ONLY, nothing destroyed (zfs
rename <dataset> <dataset>-restore-aborted-<suffix>; zfs rename
<dataset>-<suffix> <dataset>; qm unlock; rm the state LAST). The parked
*-restore-aborted-* datasets stay (cleanup = a separate task, escalated). A
dataset that exists at the name of a disk whose receive was cut is UNSAFE: the
operator inspects it and renames it aside by hand. A dry run on a VM in that
state prints the same diagnosis.
A finished run leaves its journal as `done-awaiting-start` until the VM is
started: `qm start <vmid> && rm -f <state>`. node_health reads the journals:
one whose run lock is not held (the run died) is critical at once; a run still
alive is critical after 24 h; a restored VM still stopped after 1 h is critical.
A later restore of the same VM replaces a done-awaiting-start journal, and one
of a run that died before taking the lock.

Environment:
  STORAGE_BOX_HOST, STORAGE_BOX_USER, STORAGE_BOX_PORT
  STORAGE_BOX_BACKUP_PATH  (default /home/backups)
  TARGET_CHECKED=<vmid>:<serverId>  ONLY on nodes without Firestore credentials
                        (Kademar): the operator checked the servers doc from the
                        workstation (runbook). The local checks still run every time.

Removed on 03/12/2026 (they chose or re-created a VMID): the positional
[target_vmid], NEW-VM, RELOCATE (KEEP_UUIDS=1), the implicit DATA-RESTORE and
the IN-PLACE restore to a VMID whose VM is gone. See the runbook (NeuraVPS
docs/PREREINSTALL_BACKUP_RESTORE_RUNBOOK.md, "Restoring with restore_vm_from_backup.sh --into").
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
CONTINUE=0
DISKS_ARG=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --list) LIST=1; shift ;;
    --into) INTO="${2:-}"; shift 2 || removed_usage "--into needs a VMID" ;;
    --expect-server) EXPECT_SERVER="${2:-}"; shift 2 || removed_usage "--expect-server needs a serverId" ;;
    --expect-sha256) EXPECT_SHA="${2:-}"; shift 2 || die "--expect-sha256 needs a value" ;;
    --expect-config-sha256) die "--expect-config-sha256 was replaced by --expect-sha256 (03/12/2026, Codex r9): the approval now covers the disk mapping, the backup and the final config too. Re-run --dry-run and pass the 'approval sha256' it prints." ;;
    --continue-locked) CONTINUE=1; shift ;;
    --disks) DISKS_ARG="${2:-}"; shift 2 || die "--disks needs disk keys (e.g. scsi0)" ;;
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
  # ALWAYS kept aside (Codex r12): the target disk is renamed, the stream goes
  # into a NEW dataset with its name, never `receive -F` over a disk
  [[ -n "$KEEP_OLD" ]] || KEEP_OLD="pre-restore"
  # ONE key: the only partial copies are the reinstall safety copies, ONE
  # stream (disk0) = the primary disk; no stream order to guess.
  [[ -z "$DISKS_ARG" || "$DISKS_ARG" =~ ^(scsi|virtio|sata|ide)[0-9]+$ ]] \
    || die "--disks: ONE disk key, the one the partial copy's disk0 stream holds (scsiN, virtioN, sataN, ideN), got: ${DISKS_ARG}"
  if [[ "$DRY_RUN" -eq 0 ]]; then
    [[ "$EXPECT_SHA" =~ ^[0-9a-f]{64}$ ]] \
      || die "Run with --dry-run first and pass the approval sha256 it prints: --expect-sha256 <sha>"
  fi
fi

need_cmd ssh
need_cmd zstd
need_cmd zfs
need_cmd zpool
need_cmd awk
need_cmd sort
need_cmd cut
need_cmd mktemp
need_cmd python3
need_cmd sed
need_cmd head
need_cmd sha256sum
need_cmd flock
need_cmd setpriv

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

# Owner of a pre-reinstall copy (Codex r15): the producer records each copy in
# reinstall_backups with its serverId and remoteFolder. exit 0 = there are
# records for this folder and ALL say the expected serverId; 7 = none, or
# another serverId (message on stderr); 2 = cannot check.
copy_owner_check() {
  python3 - "$@" <<'PY'
import os, sys
try:
    import firebase_admin
    from firebase_admin import credentials, firestore
    folder, expected = sys.argv[1], sys.argv[2]
    cred = os.environ.get("FIREBASE_CREDENTIALS_FILE", "/etc/firebase-credentials.json")
    if not os.path.isfile(cred):
        print(f"no credentials at {cred}", file=sys.stderr)
        sys.exit(2)
    try:
        firebase_admin.get_app()
    except ValueError:
        firebase_admin.initialize_app(credentials.Certificate(cred))
    db = firestore.client()
    owners = sorted({(s.to_dict() or {}).get("serverId") or "?"
                     for s in db.collection("reinstall_backups").where("remoteFolder", "==", folder).stream()})
    if owners != [expected]:
        print(f"reinstall_backups records of {folder}: serverId {owners or 'none'} (expected only {expected})",
              file=sys.stderr)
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
# "key<TAB>storage:volume<TAB>pool/volume<TAB>present|missing", sorted by key.
# Only zfspool storages; the volume must be one of the VM's own
# (vm-<vmid>-disk-N) and the config must not carry snapshot sections. rc 3 +
# message otherwise. A MISSING dataset is reported, not refused: only an
# interrupted run (its state file) may explain it (Codex r9, section D).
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
    out.append((key, volid, ds, "present" if ds in datasets else "missing"))
for row in sorted(out):
    print("\t".join(row))
PY
}

# Codex r9 blocker 2: a target volume that ANY other guest config of the
# cluster (/etc/pve/nodes/*: every node, qemu-server and lxc, every section,
# snapshots and unusedN included) also references is refused: the restore
# would overwrite that guest's disk. Matches the zfspool-resolved dataset and
# the volume name as a whole token (raw /dev/zvol paths, args:, another
# storage with the same name: refused too, on purpose). Unreadable config ->
# cannot verify -> refuse. rc 3 + the references.
foreign_refs() {
  python3 - "$@" <<'PY'
import glob, os, re, sys
vmid, own, scfg = sys.argv[1], sys.argv[2], sys.argv[3]
targets = [a.split("\t") for a in sys.argv[4:]]          # volid<TAB>dataset
tgt_ds = {ds for _v, ds in targets}
leaves = {v.split(":", 1)[1] for v, _ds in targets}
pool, cur = {}, None
for line in open(scfg, encoding="utf-8").read().splitlines():
    if not line.strip() or line.lstrip().startswith("#"):
        continue
    if not line[0].isspace():
        m = re.match(r"^zfspool:\s*(\S+)\s*$", line)
        cur = m.group(1) if m else None
        continue
    parts = line.split(None, 1)
    if cur and len(parts) == 2 and parts[0] == "pool":
        pool[cur] = parts[1].strip()
leaf_re = re.compile(r"(?<![\w-])(" + "|".join(re.escape(l) for l in sorted(leaves)) + r")(?![\w-])")
hits = []
paths = sorted(glob.glob("/etc/pve/nodes/*/qemu-server/*.conf") + glob.glob("/etc/pve/nodes/*/lxc/*.conf"))
for path in paths:
    if os.path.realpath(path) == os.path.realpath(own):
        continue
    try:
        text = open(path, encoding="utf-8", errors="replace").read()
    except OSError as e:
        print(f"cannot read {path} ({e}): cannot verify that no other guest uses the target disks", file=sys.stderr)
        sys.exit(3)
    section = "current"
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("["):
            section = line
            continue
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, val = line.split(":", 1)
        for item in re.split(r"[,\s]+", val.strip()):
            item = item.split("=", 1)[1] if "=" in item else item
            st, _, vol = item.partition(":")
            if (vol and st in pool and f"{pool[st]}/{vol}" in tgt_ds) or leaf_re.search(item):
                hits.append(f"{path} {section} {key.strip()}: {item}")
if hits:
    print("target volume(s) of VM %s are ALSO referenced by other guest configs:" % vmid, file=sys.stderr)
    for h in hits:
        print("  " + h, file=sys.stderr)
    sys.exit(3)
PY
}

CONF_PATH=""
CONF_SHA=""
LOCK_VALUE="create"     # what qmrestore holds while it writes a VM: start/destroy/migrate refuse
LOCK_TAKEN=0
DISKS_TOUCHED=0
INTERRUPTED=0           # the VM holds our lock and our state file: a run that was cut (section D)
UNSAFE=""               # set when ownership/snapshot/state checks fail: keep the lock, no recipe, escalate
STATE_DIR="${RESTORE_STATE_DIR:-/var/lib/neuravps-restore}"
STATE_FILE=""
CONF_BEFORE=""
PLAN=""
CONFIG_STATE="pending"  # --config backup: pending -> installing -> installed (journaled)
PHASE=""                # journal phase (Codex r13): locking -> writing -> done-awaiting-start
CONF0=""                # sha of the target's config (without our lock) the plan approved
STREAM_SNAP=""          # the ONE snapshot the streams carry (producer's name), registered before each receive
declare -a STATE=() OWN=() GUID=() OLDGUID=() UNTOUCHED_KEYS=() UNTOUCHED_DS=()

unsafe() {   # an ownership / snapshot / state check failed: no recipe, keep the lock
  UNSAFE="$1"
  die "$1"
}

# Every check that binds this run to the instance the operator named. Runs
# before the first change, before EVERY zfs receive / rename and before the
# config is written. Never switches mode: anything unexpected aborts, and as
# an ownership/state check it is UNSAFE (lock kept, no recipe, escalate).
assert_target() {
  local where="$1" confs other rc=0 lock_now
  shopt -s nullglob
  confs=(/etc/pve/nodes/*/qemu-server/${VMID}.conf)
  shopt -u nullglob
  [[ -f "$CONF_PATH" ]] || unsafe "[${where}] VM ${VMID} has no config on this node (${CONF_PATH}); refusing"
  for other in "${confs[@]}"; do
    [[ "$other" == "$CONF_PATH" ]] || unsafe "[${where}] VMID ${VMID} also has a config on another node: ${other}"
  done
  lock_now="$(sed -n 's/^lock:[[:space:]]*//p' "$CONF_PATH" | head -n1)"
  if [[ "$LOCK_TAKEN" -eq 0 && -n "$lock_now" ]]; then
    [[ "$INTERRUPTED" -eq 1 && "$lock_now" == "$LOCK_VALUE" ]] \
      || unsafe "[${where}] VM ${VMID} is locked (${lock_now}): another operation (or restore) owns it"
  fi
  local now_sha
  now_sha="$(sha256sum "$CONF_PATH" | cut -d' ' -f1)"
  if [[ -n "$CONF_SHA" && "$now_sha" != "$CONF_SHA" ]]; then
    unsafe "[${where}] config of VM ${VMID} changed (sha256 ${now_sha}, expected ${CONF_SHA}); refusing"
  fi
  if command -v qm >/dev/null 2>&1; then
    grep -q '^status: stopped' <<<"$(qm status "$VMID" 2>/dev/null || true)" \
      || unsafe "[${where}] VM ${VMID} is not STOPPED (qm status). Stop it first; this writes its disks."
  fi
  [[ ! -e "/run/qemu-server/${VMID}.pid" ]] || unsafe "[${where}] VM ${VMID} appears to be running (/run/qemu-server/${VMID}.pid)"
  server_doc_check "$VMID" "$EXPECT_SERVER" "$NODE" || rc=$?
  if [[ "$rc" -eq 7 ]]; then
    unsafe "[${where}] servers doc of VMID ${VMID} is not ${EXPECT_SERVER} (see above); refusing"
  elif [[ "$rc" -ne 0 ]]; then
    [[ "${TARGET_CHECKED:-}" == "${VMID}:${EXPECT_SERVER}" ]] \
      || unsafe "[${where}] cannot read Firestore from this node (Kademar?). Check servers from the workstation (runbook) and re-run with TARGET_CHECKED=${VMID}:${EXPECT_SERVER}"
    echo "[${where}] NOTE: Firestore not readable here; servers doc checked by the operator (TARGET_CHECKED)." >&2
  fi
}

# --- target disks, snapshots, references, final config: the approved plan ---
# resolve_map: TARGET_MAP (4 columns) and the per-key arrays, from the CURRENT
# config, storage.cfg and zfs list.
resolve_map() {
  local zl
  zl="$(zfs list -H -o name 2>/dev/null)" || unsafe "${1:+[$1] }'zfs list' failed"
  [[ -n "$zl" ]] || unsafe "'zfs list' returned nothing"
  printf '%s\n' "$zl" >"$ZFS_LIST_TMP"
  TARGET_MAP="$(target_disk_map "$CONF_PATH" /etc/pve/storage.cfg "$VMID" "$ZFS_LIST_TMP")" \
    || unsafe "${1:+[$1] }cannot resolve the disks of VM ${VMID} (see above); refusing"
  mapfile -t TARGET_KEYS < <(printf '%s\n' "$TARGET_MAP" | sed '/^$/d' | cut -f1)
  mapfile -t TARGET_VOLIDS < <(printf '%s\n' "$TARGET_MAP" | sed '/^$/d' | cut -f2)
  mapfile -t TARGET_DS < <(printf '%s\n' "$TARGET_MAP" | sed '/^$/d' | cut -f3)
  # the identity: the restored keys only, in stream order
  local i k j
  MAP3=""
  for ((i = 0; i < n; i++)); do
    k="${BACKUP_KEYS[i]}"
    for ((j = 0; j < ${#TARGET_KEYS[@]}; j++)); do
      if [[ "${TARGET_KEYS[j]}" == "$k" ]]; then
        MAP3+="${k}"$'\t'"${TARGET_VOLIDS[j]}"$'\t'"${TARGET_DS[j]}"$'\n'
      fi
    done
  done
  return 0
}

ds_exists() { grep -qxF "$1" "$ZFS_LIST_TMP"; }

# PVE size (e.g. 45G, 528K, 1T) -> bytes; empty if none
pve_size_bytes() {
  local v="${1:-}" num unit
  [[ "$v" =~ ^([0-9]+)([KMGT]?)$ ]] || return 0
  num="${BASH_REMATCH[1]}" unit="${BASH_REMATCH[2]}"
  case "$unit" in
    K) echo $((num * 1024)) ;; M) echo $((num * 1048576)) ;;
    G) echo $((num * 1073741824)) ;; T) echo $((num * 1099511627776)) ;; *) echo "$num" ;;
  esac
}

ceil_div() { echo $(( ($1 + $2 - 1) / $2 )); }
gib_of() {   # "<n> GiB" (rounded up) of a zfs property, "? GiB" if unreadable
  local v
  v="$(zfs get -Hp -o value "$2" "$1" 2>/dev/null)" || v=""
  if [[ "$v" =~ ^[0-9]+$ ]]; then echo "$(ceil_div "$v" 1073741824) GiB"; else echo "? GiB"; fi
}
pool_pct() {   # used % of a pool, rounded UP; empty if unreadable
  local psize palloc
  read -r psize palloc < <(zpool list -Hp -o size,alloc "$1" 2>/dev/null) || true
  [[ "${psize:-}" =~ ^[0-9]+$ && "${palloc:-}" =~ ^[0-9]+$ && "$psize" -gt 0 ]] || return 1
  echo "$(ceil_div $(( palloc * 100 )) "$psize") ${psize} ${palloc}"
}

# The old disks are KEPT and the streams go into NEW datasets (Codex r12):
# the pool must hold every disk still to write in full. Estimate per disk =
# the largest of the backup's size=, the stream's size on the storage box and
# the volsize of the disk it replaces, plus 3 %, rounded UP (Codex r13). For a
# *_reinstall copy the config's size= is the NEW template's and the stream is
# compressed, so the estimate can be low: the receive guard below enforces the
# same limit while writing. Checked in fresh runs AND in --continue-locked.
POOL_MAX_PCT=85
check_space() {
  local i ds src parent want vol bsz ssz avail line pool pct psize palloc after
  declare -A need=()
  for ((i = 0; i < n; i++)); do
    case "${STATE[i]}" in pending|renamed|receiving) ;; *) continue ;; esac
    ds="${LOCAL_DATASETS[i]}"
    src="$ds"; [[ "${STATE[i]}" == "pending" ]] || src="${ds}-${KEEP_OLD}"
    parent="${ds%/*}"
    bsz="$(pve_size_bytes "$(sed -nE "s/^${BACKUP_KEYS[i]}:[[:space:]].*(:|,)size=([0-9]+[KMGT]?)(,.*)?\$/\\2/p" "$CONFIG_TMP" | head -n1)")"
    vol="$(zfs get -Hp -o value volsize "$src" 2>/dev/null)" || die "cannot read the volsize of ${src}"
    [[ "$vol" =~ ^[0-9]+$ ]] || die "bad volsize of ${src}: ${vol}"
    ssz="$("${SSH_BASE[@]}" "stat -c %s '${REMOTE_BASE}/disk${i}.stream.zst'" 2>/dev/null | tr -dc '0-9')" || ssz=""
    [[ "$ssz" =~ ^[0-9]+$ ]] || die "cannot read the size of disk${i}.stream.zst on the storage box; refusing"
    want="$vol"
    [[ -z "$bsz" || "$bsz" -le "$want" ]] || want="$bsz"
    [[ "$ssz" -le "$want" ]] || want="$ssz"
    # +3 % for zvol metadata on the new dataset
    need[$parent]=$(( ${need[$parent]:-0} + want + $(ceil_div $(( want * 3 )) 100) ))
  done
  for parent in "${!need[@]}"; do
    avail="$(zfs get -Hp -o value available "$parent" 2>/dev/null)" || die "cannot read the free space of ${parent}"
    [[ "$avail" =~ ^[0-9]+$ ]] || die "bad free space of ${parent}: ${avail}"
    line="space on ${parent}: up to $(ceil_div "${need[$parent]}" 1073741824) GiB needed (the disks still to write, in full; the old ones are kept), $((avail / 1073741824)) GiB available"
    if [[ "$avail" -lt "${need[$parent]}" ]]; then
      die "NOT ENOUGH ${line}. Nothing was done. Free space on that pool or escalate; the restore never overwrites a disk in place."
    fi
    # the other guests of the node share the pool: never leave it above the
    # line node_health pages at (a full pool stalls every VM on the node)
    pool="${parent%%/*}"
    read -r pct psize palloc < <(pool_pct "$pool") || true
    [[ -n "${psize:-}" ]] || die "cannot read the size of pool ${pool}; refusing"
    after="$(ceil_div $(( (palloc + need[$parent]) * 100 )) "$psize")"
    line+="; pool ${pool} ${pct}% -> up to ${after}% after"
    if [[ "$after" -gt "$POOL_MAX_PCT" ]]; then
      die "NOT ENOUGH ${line} (limit ${POOL_MAX_PCT}%, node_health's critical line: the node's other VMs share that pool). Nothing was done. Free space on that pool or escalate."
    fi
    echo "  ${line}"
  done
}

# While a receive writes (Codex r13/r14), every RESTORE_POOL_POLL_S:
#  - its pool above POOL_MAX_PCT (the estimate was low, or other guests grew)
#    -> the receive is killed (rc 3);
#  - the pool's usage cannot be read -> the receive is killed too (rc 4, fail
#    closed);
#  - the receive read more of its stream since the last poll -> the journal is
#    touched, so node_health tells a live restore (journal fresh) from a hung
#    one (flock held, journal untouched >= 1 h).
# A killed receive leaves no dataset; the disk stays `receiving` and
# --continue-locked re-checks space. The receive itself runs under
# `setpriv --pdeathsig KILL`: if this script dies, the receive dies with it.
stop_receive() {   # kill it; return 1 if it had exited 0 on its own anyway
  local st=0
  kill -TERM "$1" 2>/dev/null || true
  wait "$1" 2>/dev/null || st=$?
  [[ "$st" -ne 0 ]]
}
guard_receive() {
  local rpid="$1" pool="$2" pct rest io last=""
  while kill -0 "$rpid" 2>/dev/null; do
    if ! read -r pct rest < <(pool_pct "$pool") || [[ ! "$pct" =~ ^[0-9]+$ ]]; then
      stop_receive "$rpid" || return 0     # it had already finished: the final read decides
      return 4
    fi
    if [[ "$pct" -gt "$POOL_MAX_PCT" ]]; then
      stop_receive "$rpid" || return 0
      GUARD_PCT="$pct"
      return 3
    fi
    io="$(sed -n 's/^rchar: //p' "/proc/${rpid}/io" 2>/dev/null)" || io=""
    if [[ -n "$io" && "$io" != "$last" ]]; then
      touch "$STATE_FILE" 2>/dev/null || true
      last="$io"
    fi
    sleep "${RESTORE_POOL_POLL_S:-2}"
  done
  wait "$rpid"
}

# The pool must be at or under POOL_MAX_PCT NOW (Codex r14): after each
# receive, before its disk is accepted, and before a resume writes anything.
# Unreadable = refused.
pool_ok_now() {
  local pool="$1" pct rest
  read -r pct rest < <(pool_pct "$pool") || pct=""
  POOL_NOW="${pct:-unreadable}"
  [[ "$pct" =~ ^[0-9]+$ && "$pct" -le "$POOL_MAX_PCT" ]]
}

# The primary disk key of a PVE config, as the reinstall producer picks it.
primary_disk_key() {
  python3 - "$1" <<'PY'
import re, sys
conf = {}
for line in open(sys.argv[1]):
    if line.startswith('['):
        break
    m = re.match(r'^([a-z][a-z0-9_-]*):\s*(.*)$', line.rstrip('\n'))
    if m:
        conf[m.group(1)] = m.group(2)
def bootable(k, v):
    if not (isinstance(v, str) and re.match(r'^(scsi|virtio|sata|ide)\d+$', k)):
        return False
    first = v.split(',', 1)[0].strip().lower()
    return first not in ('', 'none') and 'media=cdrom' not in v.lower() and 'cloudinit' not in first
m = re.search(r'(?:^|,)order=([^,]+)', conf.get('boot', ''))
for k in (m.group(1).split(';') if m else []):
    if bootable(k.strip(), conf.get(k.strip())):
        print(k.strip()); sys.exit(0)
for k in sorted(conf):
    if bootable(k, conf[k]):
        print(k); sys.exit(0)
sys.exit(1)
PY
}

# snapshot names (the part after @) of one EXISTING dataset; a zfs error stops
# the run (Codex r10: an error here must never read as "no snapshots").
ds_snaps() {
  local out l
  out="$(zfs list -H -o name -t snapshot -r "$1" 2>&1)" \
    || unsafe "cannot list the snapshots of $1 (${out}); refusing"
  while IFS= read -r l; do
    l="${l//[$'\r']}"
    [[ "$l" == "$1@"* ]] && printf '%s\n' "${l#"$1@"}"
  done <<<"$out"
  return 0
}

# Fingerprint of a disk the restore must NOT touch (Codex r11): zfs guid and
# volsize, plus the content sha256 when it is small (EFI vars, TPM state).
# `written`/`used` are left out: a host snapshot changes them without touching
# the content. Fails CLOSED: any error -> non-zero, never an empty digest.
ds_digest() {
  local ds="$1" props size dev h
  props="$(zfs get -Hp -o value guid,volsize "$ds" 2>&1)" \
    || { echo "cannot read the zfs properties of ${ds}: ${props}" >&2; return 1; }
  props="$(paste -sd/ - <<<"$props")"
  [[ "$props" =~ ^[0-9]+/[0-9]+$ ]] || { echo "unexpected zfs properties of ${ds}: ${props}" >&2; return 1; }
  size="${props#*/}"
  if [[ "$size" -le 1073741824 ]]; then
    dev="${RESTORE_ZVOL_DEV_ROOT:-/dev/zvol}/${ds}"
    h="$(sha256sum "$dev" 2>&1)" || { echo "cannot read ${dev}: ${h}" >&2; return 1; }
    h="${h%% *}"
    [[ "$h" =~ ^[0-9a-f]{64}$ ]] || { echo "bad sha256 of ${dev}" >&2; return 1; }
    props+="/sha256=${h}"
  fi
  printf '%s\n' "$props"
}

# The disks of the VM this restore does NOT write, resolved from the CURRENT
# mapping every time (a pool/path change shows up as a different line), with
# their fingerprints. Non-zero on any error.
untouched_digests() {
  local j i k sel d out=""
  for ((j = 0; j < ${#TARGET_KEYS[@]}; j++)); do
    k="${TARGET_KEYS[j]}" sel=0
    for ((i = 0; i < n; i++)); do
      if [[ "${BACKUP_KEYS[i]}" == "$k" ]]; then sel=1; fi
    done
    [[ "$sel" -eq 0 ]] || continue
    d="$(ds_digest "${TARGET_DS[j]}")" || return 1
    out+="${k}"$'\t'"${TARGET_VOLIDS[j]}"$'\t'"${TARGET_DS[j]}"$'\t'"${d}"$'\n'
  done
  printf '%s' "$out"
}

# PVE's own parser, strict: the VALUES of the config --config backup writes
# (Codex r10: cores: invalid passed the key check). Like cluster.fw.
pve_validate_conf() {
  local out
  out="$(perl -MPVE::QemuServer -e '
    my ($f, $vmid) = @ARGV;
    open(my $h, "<", $f) or die "$f: $!\n";
    local $/; my $raw = <$h>;
    PVE::QemuServer::parse_vm_config("/qemu-server/$vmid.conf", $raw, 1);
    print "ok\n";' "$1" "$VMID" 2>&1)" && [[ "$out" == *ok* ]] && return 0
  echo "PVE parser (PVE::QemuServer::parse_vm_config, strict) refuses the final config: ${out}" >&2
  return 1
}

# The config --config backup writes (without the lock line): generated and
# validated in the dry run, part of the approved sha, regenerated and compared
# before every disk and before it is written.
gen_final() {
  local tk err i
  tk="$(mktemp)"
  for ((i = 0; i < n; i++)); do
    printf '@%s\t%s\n' "${BACKUP_KEYS[i]}" "${TARGET_VOLIDS_SEL[i]}" >>"$tk"
  done
  cp "$CONFIG_TMP" "$FINAL_TMP"
  TARGET_NAME="$(sed -nE 's/^name:[[:space:]]*//p' "$CONF_PATH" | head -n1)"
  if ! err="$(rewrite_backup_vm_config "$FINAL_TMP" "$VMID" "$TARGET_NAME" "$tk" 0 "" 2>&1)"; then
    rm -f "$tk"
    printf '%s\n' "$err" >&2
    return 1
  fi
  rm -f "$tk"
  FINAL_NOTES="$err"
  pve_validate_conf "$FINAL_TMP"
}

# The target's config as the plan sees it: without our lock line; once the
# journaled config phase has installed the final config, the approved one.
conf_id() {
  local cur
  cur="$(grep -vx "lock: ${LOCK_VALUE}" "$CONF_PATH" | sha256sum | cut -d' ' -f1)"
  if [[ "$CONFIG_STATE" != "pending" && -n "$CONF0" && "$CONFIG_MODE" == "backup" \
        && "$cur" == "$(sha256sum <"$FINAL_TMP" | cut -d' ' -f1)" ]]; then
    echo "$CONF0"
  else
    echo "$cur"
  fi
}

compute_plan() {
  {
    printf 'vmid %s\nserver %s\nfolder %s\nmode %s\nkeep %s\ndisks %s\nsnap %s\n' \
      "$VMID" "$EXPECT_SERVER" "$ARG_FOLDER" "$CONFIG_MODE" "${KEEP_OLD:--}" "${DISKS_ARG:--}" "$STREAM_SNAP"
    printf 'conf %s\n' "$(conf_id)"
    printf 'backup %s\n' "$(sha256sum <"$CONFIG_TMP" | cut -d' ' -f1)"
    printf 'streams %s\n' "$(echo $WANT_STREAMS)"
    printf '%s' "$MAP3"
    printf 'untouched\n%s\n' "$UNTOUCHED_NOW"
    if [[ "$CONFIG_MODE" == "backup" ]]; then
      echo "final"
      cat "$FINAL_TMP"
    fi
  } | sha256sum | cut -d' ' -f1
}

# Every dataset is where the state says (pending/received: present; renamed:
# absent), carries no snapshot but the one its own receive registered, and no
# other guest references it. Failures are UNSAFE: no recipe, keep the lock.
check_disks() {
  local where="$1" i ds snap snaps bad=""
  for ((i = 0; i < n; i++)); do
    ds="${LOCAL_DATASETS[i]}"
    case "${STATE[i]}" in
      pending|received|verified) ds_exists "$ds" || unsafe "[${where}] ${ds} (${BACKUP_KEYS[i]}) does not exist$(kept_hint "$ds")" ;;
      renamed) ! ds_exists "$ds" || unsafe "[${where}] ${ds} exists but the run had renamed it away: inspect it by hand" ;;
      receiving) ! ds_exists "$ds" || unsafe "[${where}] ${ds} exists although its receive was cut: nobody can tell what it holds; inspect it by hand" ;;
    esac
    ds_exists "$ds" || continue
    snaps="$(ds_snaps "$ds")" || unsafe "[${where}] cannot list the snapshots of ${ds}; refusing"
    while IFS= read -r snap; do
      [[ -z "$snap" ]] && continue
      # the one its receive left (verified right after that receive)
      [[ ( "${STATE[i]}" == "received" || "${STATE[i]}" == "verified" ) && -n "${OWN[i]}" && "$snap" == "${OWN[i]}" ]] \
        || bad+=" ${ds}@${snap}"
    done <<<"$snaps"
    if [[ "${STATE[i]}" == "verified" ]]; then
      local g
      g="$(zfs get -Hp -o value guid "${ds}@${OWN[i]}" 2>/dev/null)" || g=""
      [[ -n "${GUID[i]}" && "$g" == "${GUID[i]}" ]] \
        || unsafe "[${where}] ${ds}@${OWN[i]} is not the snapshot this run received (guid ${g:-none}, recorded ${GUID[i]:-none})"
    fi
  done
  [[ -z "$bad" ]] || unsafe "[${where}] ZFS snapshots on the target disks:${bad}. This restore never destroys a snapshot and gives no recipe for it: escalate (their cleanup is a separate operator task)."
  local -a pairs=()
  for ((i = 0; i < n; i++)); do pairs+=("${TARGET_VOLIDS_SEL[i]}"$'\t'"${LOCAL_DATASETS[i]}"); done
  foreign_refs "$VMID" "$CONF_PATH" /etc/pve/storage.cfg "${pairs[@]}" \
    || unsafe "[${where}] a target volume of VM ${VMID} belongs to another guest too (see above); refusing"
}

kept_hint() {
  local copies
  copies="$(grep -F "${1}-" "$ZFS_LIST_TMP" | grep -v '@' | sed -n "s#^#  #p" || true)"
  if [[ -n "$copies" ]]; then
    printf '\n  copies with that prefix (--keep-old-disks?):\n%s\n  An interrupted restore leaves its state in %s; none here.' "$copies" "$STATE_FILE"
  fi
}

# Recheck the WHOLE approved plan: mapping (storage -> dataset), config
# without our lock, backup config, streams, untouched disks, final config.
# Then the disks.
assert_plan() {
  local where="$1"
  resolve_map "$where"
  sel_volids
  [[ "$MAP3" == "$APPROVED_MAP3" ]] \
    || unsafe "[${where}] disk mapping of VM ${VMID} changed (storage.cfg or config):"$'\n'"${MAP3}"$'\n'"approved:"$'\n'"${APPROVED_MAP3}"
  UNTOUCHED_NOW="$(untouched_digests)" || unsafe "[${where}] cannot fingerprint the disks this restore does not write"
  [[ "$UNTOUCHED_NOW" == "$UNTOUCHED0" ]] \
    || unsafe "[${where}] a disk this restore does not write CHANGED:"$'\n'"${UNTOUCHED_NOW}"$'\n'"approved:"$'\n'"${UNTOUCHED0}"
  if [[ "$CONFIG_MODE" == "backup" ]]; then
    gen_final || unsafe "[${where}] the backup config no longer validates for VM ${VMID}"
  fi
  [[ "$(compute_plan)" == "$PLAN" ]] || unsafe "[${where}] the approved plan of VM ${VMID} changed; refusing"
  check_disks "$where"
}

# target volids of the restored keys, in stream order
sel_volids() {
  local i j
  TARGET_VOLIDS_SEL=()
  for ((i = 0; i < n; i++)); do
    for ((j = 0; j < ${#TARGET_KEYS[@]}; j++)); do
      if [[ "${TARGET_KEYS[j]}" == "${BACKUP_KEYS[i]}" ]]; then
        TARGET_VOLIDS_SEL[i]="${TARGET_VOLIDS[j]}"
      fi
    done
  done
  return 0
}

# --- state of a run: survives a cut (kill, reboot, ssh drop) -----------------
state_write() {
  local tmp="${STATE_FILE}.tmp.$$" i
  mkdir -p "$STATE_DIR" || die "cannot create ${STATE_DIR}"
  {
    printf 'phase\t%s\nvmid\t%s\nserver\t%s\nfolder\t%s\nmode\t%s\nkeep\t%s\ndisks\t%s\nplan\t%s\nconf0\t%s\nconfig\t%s\nsnap\t%s\n' \
      "$PHASE" "$VMID" "$EXPECT_SERVER" "$ARG_FOLDER" "$CONFIG_MODE" "${KEEP_OLD:--}" "${DISKS_ARG:--}" "$PLAN" "$CONF0" "$CONFIG_STATE" "$STREAM_SNAP"
    for ((i = 0; i < n; i++)); do
      printf 'disk\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$i" "${BACKUP_KEYS[i]}" "${LOCAL_DATASETS[i]}" "${STATE[i]}" \
        "${OWN[i]:--}" "${GUID[i]:--}" "${OLDGUID[i]:--}"
    done
  } >"$tmp" || die "cannot write ${tmp}"
  mv -f "$tmp" "$STATE_FILE" || die "cannot write ${STATE_FILE}"
  sync "$STATE_FILE" 2>/dev/null || sync
}

state_load() {
  local tag a b c d e f g
  S_VMID="" S_SERVER="" S_FOLDER="" S_MODE="" S_KEEP="" S_DISKS="" S_PLAN="" S_SNAP=""
  S_KEYS=() S_DSL=() STATE=() OWN=() GUID=() OLDGUID=()
  while IFS=$'\t' read -r tag a b c d e f g; do
    case "$tag" in
      phase) PHASE="$a" ;;
      vmid) S_VMID="$a" ;; server) S_SERVER="$a" ;; folder) S_FOLDER="$a" ;;
      mode) S_MODE="$a" ;; keep) S_KEEP="$a" ;; disks) S_DISKS="$a" ;; plan) S_PLAN="$a" ;;
      conf0) CONF0="$a" ;; config) CONFIG_STATE="$a" ;; snap) S_SNAP="$a" ;;
      disk) S_KEYS[a]="$b"; S_DSL[a]="$c"; STATE[a]="$d"; OWN[a]="${e/#-/}"
            GUID[a]="${f/#-/}"; OLDGUID[a]="${g/#-/}" ;;
    esac
  done <"$STATE_FILE"
  [[ "$S_VMID" == "$VMID" && "$S_SERVER" == "$EXPECT_SERVER" && "$S_FOLDER" == "$ARG_FOLDER" \
     && "$S_MODE" == "$CONFIG_MODE" && "$S_KEEP" == "${KEEP_OLD:--}" && "$S_DISKS" == "${DISKS_ARG:--}" ]] \
    || die "VM ${VMID} holds the state of ANOTHER interrupted restore (${STATE_FILE}: ${S_FOLDER} into ${S_VMID}, servers/${S_SERVER}, --config ${S_MODE}, keep ${S_KEEP}, disks ${S_DISKS}). Continue it with exactly those arguments (runbook D)."
}

state_table() {
  local i ds copy
  echo "  disk  key        dataset                                   state     now"
  for ((i = 0; i < n; i++)); do
    ds="${LOCAL_DATASETS[i]}"
    copy="  copy ${ds}-${KEEP_OLD}: $(ds_exists "${ds}-${KEEP_OLD}" && echo present || echo absent)"
    printf '  %-5s %-10s %-41s %-9s %s%s\n' "disk${i}" "${BACKUP_KEYS[i]}" "$ds" "${STATE[i]}" \
      "$(ds_exists "$ds" && echo present || echo ABSENT)" "$copy"
  done
  [[ "$CONFIG_MODE" != "backup" ]] || echo "  config (--config backup): ${CONFIG_STATE}"
}

# The way back for an interrupted run, from its state (never a fixed pool).
print_left_snaps() {
  [[ -n "${LEFT_SNAPS:-}" ]] || return 0
  echo "NOTE: nothing was destroyed. Left on this node:"
  printf '%s' "$LEFT_SNAPS"
  echo "      Do NOT delete any of them without escalating: their cleanup is a separate"
  echo "      operator task (runbook), never part of this restore."
}

# Right after a receive (or when resuming a received disk): the disk must
# carry exactly the snapshot the stream brings; its guid is recorded, then the
# disk is `verified` (Codex r12: received != verified).
verify_disk() {
  local i="$1" ds="${LOCAL_DATASETS[$1]}" snaps g
  snaps="$(ds_snaps "$ds")" || unsafe "cannot list the snapshots of ${ds}; refusing"
  [[ "$snaps" == "${OWN[i]}" ]] \
    || unsafe "[disk${i}] ${ds} carries snapshot(s) '$(tr '\n' ' ' <<<"$snaps" | sed 's/ $//')', not exactly the expected @${OWN[i]}"
  g="$(zfs get -Hp -o value guid "${ds}@${OWN[i]}" 2>/dev/null)" || g=""
  [[ "$g" =~ ^[0-9]+$ ]] || unsafe "[disk${i}] cannot read the guid of ${ds}@${OWN[i]}"
  GUID[i]="$g"
  STATE[i]="verified"
  state_write
}

# The whole check, read only, in a subshell: owner, config, plan, mapping,
# untouched disks, references, snapshots. Success = nothing unexpected.
safe_now() {
  ( assert_target "recovery-check" && assert_plan "recovery-check" ) >&2
}

# Recovery commands (renames only, nothing destroyed) only when a FRESH full
# check passes and the config phase has not started.
print_recovery() {
  local i ds cmds="" touched=""
  echo "State of the restore of VM ${VMID} (${STATE_FILE}):" >&2
  state_table >&2
  if [[ -z "$UNSAFE" ]] && ! safe_now; then
    UNSAFE="the full check of owner, plan, mapping, references and snapshots no longer passes (see above)"
  fi
  if [[ -n "$UNSAFE" ]]; then
    echo "The VM stays LOCKED (${LOCK_VALUE}). A safety check failed: ${UNSAFE}" >&2
    echo "Do NOT run any command on its disks, do NOT unlock it: ESCALATE (runbook D)." >&2
    return 0
  fi
  echo "The VM stays LOCKED (${LOCK_VALUE}) until its disk set is consistent again. Either:" >&2
  echo "  a) FINISH it, still locked (disks already restored are not rewritten):" >&2
  echo "       $0 ${ARG_FOLDER} --into ${VMID} --expect-server ${EXPECT_SERVER} --config ${CONFIG_MODE}${KEEP_OLD:+ --keep-old-disks ${KEEP_OLD}}${DISKS_ARG:+ --disks ${DISKS_ARG}} --continue-locked --dry-run" >&2
  echo "       then the same with --continue-locked --expect-sha256 ${PLAN:-<the approval sha>}" >&2
  if [[ "$CONFIG_STATE" != "pending" ]]; then
    echo "  b) no roll back: the config phase started (${CONFIG_STATE}; previous config kept in ${CONF_BEFORE})." >&2
    echo "     Finish (a) or ESCALATE. Do not unlock." >&2
    return 0
  fi
  # nothing is destroyed (Codex r12): what was received goes aside under
  # another name, the kept disk comes back to its name
  for ((i = 0; i < n; i++)); do
    [[ "${STATE[i]}" == "pending" ]] && continue
    ds="${LOCAL_DATASETS[i]}"
    if ds_exists "$ds"; then
      cmds+="       zfs rename ${ds} ${ds}-restore-aborted-${KEEP_OLD}"$'\n'
    fi
    cmds+="       zfs rename ${ds}-${KEEP_OLD} ${ds}"$'\n'
  done
  echo "  b) BACK to the disks it had before, renames only, nothing destroyed (in this order," >&2
  echo "     VM still locked; a rename that fails = stop and escalate):" >&2
  printf '%s' "$cmds" >&2
  echo "       qm unlock ${VMID}      # once the commands above succeeded" >&2
  echo "       rm ${STATE_FILE}       # LAST: never a lock without its journal" >&2
  echo "     The *-restore-aborted-${KEEP_OLD} datasets stay; clean them up later, by guid (runbook D)." >&2
}

# --- backup ------------------------------------------------------------------
if [[ "$ARG_FOLDER" == /* ]]; then
  REMOTE_BASE="${ARG_FOLDER%/}"
else
  REMOTE_BASE="${BACKUP_ROOT}/${ARG_FOLDER%/}"
fi
REMOTE_CONFIG="${REMOTE_BASE}/config.conf"
# The producers' snapshot names: backup_vm_to_storagebox -> @backup,
# reinstall safety copies (folder *_reinstall) -> @prereinstall.
if [[ "${ARG_FOLDER%/}" == *_reinstall ]]; then STREAM_SNAP="prereinstall"; else STREAM_SNAP="backup"; fi

NODE="$(resolve_pve_node_name "$ARG_NODE")"
CONF_PATH="/etc/pve/nodes/${NODE}/qemu-server/${VMID}.conf"
STATE_FILE="${STATE_DIR}/${VMID}.state"
CONF_BEFORE="${STATE_DIR}/${VMID}.conf.before"
echo "Proxmox node: ${NODE} | target VM ${VMID} (${CONF_PATH}) | servers/${EXPECT_SERVER}"

# ONE restore per VMID at a time, across processes (Codex r10): held for the
# whole run (inherited by the receive pipeline), dry runs and
# --continue-locked included. A second run while one is alive touches nothing.
LOCK_DIR="${RESTORE_LOCK_DIR:-/run/lock}"
mkdir -p "$LOCK_DIR" || die "cannot create ${LOCK_DIR}"
exec 8>"${LOCK_DIR}/neuravps-restore-${VMID}.lock" || die "cannot open the run lock of VM ${VMID}"
flock -n 8 || die "another restore of VM ${VMID} is RUNNING right now (${LOCK_DIR}/neuravps-restore-${VMID}.lock). Touch nothing: let it finish, or escalate."

CONFIG_TMP="$(mktemp)"
FINAL_TMP="$(mktemp)"
ZFS_LIST_TMP="$(mktemp)"
on_exit() {
  local rc=$? lock_now
  trap - EXIT
  if [[ "$LOCK_TAKEN" -eq 1 ]]; then
    if [[ "$DISKS_TOUCHED" -eq 0 ]]; then
      # nothing written: release the lock, but ONLY if it is still ours (Codex
      # r11): our lock value AND our state file with this run's plan
      lock_now="$(sed -n 's/^lock:[[:space:]]*//p' "$CONF_PATH" 2>/dev/null | head -n1 || true)"
      if [[ "$lock_now" == "$LOCK_VALUE" && -f "$STATE_FILE" ]] && grep -qxF "plan"$'\t'"${PLAN}" "$STATE_FILE"; then
        if qm unlock "$VMID" >/dev/null 2>&1; then         # unlock first: never a lock without journal
          rm -f "$STATE_FILE"
          echo "Lock of VM ${VMID} released (nothing was written)." >&2
        else
          echo "WARNING: could not unlock VM ${VMID}: run 'qm unlock ${VMID}', THEN 'rm ${STATE_FILE}'" >&2
        fi
      else
        echo "The lock of VM ${VMID} is not this run's any more (lock: ${lock_now:-none}): NOT touched." >&2
        echo "Do not unlock it: ESCALATE." >&2
      fi
      [[ -z "$UNSAFE" ]] || echo "A safety check failed (${UNSAFE}): ESCALATE before any new attempt." >&2
    else
      echo "ATTENTION: restore of VM ${VMID} stopped (rc ${rc}). The VM is LEFT LOCKED" >&2
      echo "           (${LOCK_VALUE}) so nothing starts a half-restored or unverified disk set." >&2
      zfs list -H -o name >"$ZFS_LIST_TMP" 2>/dev/null || true
      print_recovery
    fi
  fi
  rm -f "$CONFIG_TMP" "$FINAL_TMP" "$ZFS_LIST_TMP"
  exit "$rc"
}
trap on_exit EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP

# An interrupted run of THIS script: our lock + our state file (section D).
LOCK_NOW="$(sed -n 's/^lock:[[:space:]]*//p' "$CONF_PATH" 2>/dev/null | head -n1 || true)"
if [[ -f "$STATE_FILE" ]]; then
  PEEK_PHASE="$(sed -n 's/^phase\t//p' "$STATE_FILE" | head -n1)"
  if [[ -z "$LOCK_NOW" && "$PEEK_PHASE" == "done-awaiting-start" ]]; then
    echo "NOTE: ${STATE_FILE} is the journal of a FINISHED restore awaiting its first start; this run replaces it."
  elif [[ -z "$LOCK_NOW" && "$PEEK_PHASE" == "locking" ]]; then
    echo "NOTE: ${STATE_FILE} is from a run that died BEFORE locking the VM (nothing was written); this run replaces it."
  else
    [[ "$LOCK_NOW" == "$LOCK_VALUE" ]] \
      || die "${STATE_FILE} exists but VM ${VMID} is not locked by a restore (lock: ${LOCK_NOW:-none}): stale state of an interrupted run. Check its disks (runbook D) and escalate."
    state_load
    INTERRUPTED=1
  fi
fi
if [[ "$INTERRUPTED" -eq 0 && "$CONTINUE" -eq 1 ]]; then
  die "--continue-locked: no state of an interrupted restore of VM ${VMID} (${STATE_FILE})"
fi

# Checks BEFORE fetching anything: no valid target -> nothing happens.
assert_target "start"
CONF_SHA="$(sha256sum "$CONF_PATH" | cut -d' ' -f1)"

echo "Fetching backup config: ${REMOTE_CONFIG}"
"${SSH_BASE[@]}" "cat '$REMOTE_CONFIG'" >"$CONFIG_TMP" \
  || die "Failed to fetch backup config (is '${ARG_FOLDER}' a valid backup folder? try --list)"
[[ -s "$CONFIG_TMP" ]] || die "Empty backup config: ${REMOTE_CONFIG}"

mapfile -t ALL_BACKUP_TOKENS < <(pve_sorted_disk_tokens "$CONFIG_TMP")
mapfile -t ALL_BACKUP_KEYS < <(pve_sorted_disk_keys "$CONFIG_TMP")
[[ "${#ALL_BACKUP_KEYS[@]}" -gt 0 ]] || die "No disk tokens in backup config (scsi|virtio|sata|ide|efidisk0|tpmstate0)"

# Which disks the copy holds. A full backup: one stream per disk key of its
# config. A partial copy (the reinstall safety copy: ONE stream, the primary
# disk; EFI/TPM stay in the VM): the operator names that ONE key with --disks,
# disk0 is written into it, the other disks are not touched and are
# fingerprinted before and after (Codex r10, VM749).
IS_REINSTALL_COPY=0
[[ "${ARG_FOLDER%/}" != *_reinstall ]] || IS_REINSTALL_COPY=1
if [[ -n "$DISKS_ARG" ]]; then
  # ONLY the reinstall producer's copies (Codex r11: a truncated FULL backup
  # whose disk0 is EFI must never pass as "the primary disk")
  [[ "$IS_REINSTALL_COPY" -eq 1 ]] \
    || die "--disks is only for a pre-reinstall safety copy (folder *_reinstall, ONE stream). ${ARG_FOLDER} is a full backup: it must hold one stream per disk key; a missing stream means the backup is incomplete, not partial."
  [[ "$CONFIG_MODE" == "keep" ]] \
    || die "--disks restores only some disks: --config backup is refused with it (a partial copy's config.conf is not the VM's)"
  mapfile -t BACKUP_KEYS < <(tr ',' '\n' <<<"$DISKS_ARG" | sed '/^$/d' | LC_ALL=C sort -u)
  BACKUP_TOKENS=()
  for k in "${BACKUP_KEYS[@]}"; do
    found=""
    for ((j = 0; j < ${#ALL_BACKUP_KEYS[@]}; j++)); do
      if [[ "${ALL_BACKUP_KEYS[j]}" == "$k" ]]; then found="${ALL_BACKUP_TOKENS[j]}"; fi
    done
    [[ -n "$found" ]] || die "--disks ${k}: the backup config has no such disk key (has: ${ALL_BACKUP_KEYS[*]})"
    BACKUP_TOKENS+=("$found")
  done
  # the producer streams the PRIMARY disk (boot order, else first bootable
  # scsi/virtio/sata/ide in sorted order, proxmox_client._find_primary_disk_key);
  # the key named must be that one in the copy's config
  primary="$(primary_disk_key "$CONFIG_TMP")" || die "cannot work out the primary disk of the copy's config"
  [[ "${BACKUP_KEYS[0]}" == "$primary" ]] \
    || die "--disks ${BACKUP_KEYS[0]}: the reinstall copy holds the PRIMARY disk, which in its config is '${primary}'. Refusing."
else
  [[ "$IS_REINSTALL_COPY" -eq 0 ]] \
    || die "${ARG_FOLDER} is a pre-reinstall safety copy (ONE stream: the primary disk; EFI/TPM stayed in the VM). Name that disk with --disks (e.g. --disks scsi0); see runbook E."
  BACKUP_KEYS=("${ALL_BACKUP_KEYS[@]}")
  BACKUP_TOKENS=("${ALL_BACKUP_TOKENS[@]}")
fi
n="${#BACKUP_KEYS[@]}"

# The stream NAMES, not just their count (Codex r8 #4): disk0 .. disk{n-1}, exactly.
REMOTE_LIST="$("${SSH_BASE[@]}" "ls -1 '${REMOTE_BASE}'/ 2>/dev/null" || true)"
GOT_STREAMS="$(printf '%s\n' "$REMOTE_LIST" | sed 's#.*/##' | grep '^disk.*\.stream\.zst$' | LC_ALL=C sort || true)"
WANT_STREAMS="$(for ((i = 0; i < n; i++)); do echo "disk${i}.stream.zst"; done | LC_ALL=C sort)"
if [[ "$GOT_STREAMS" != "$WANT_STREAMS" ]]; then
  die "Streams on the storage box [$(echo $GOT_STREAMS)] are not exactly [$(echo $WANT_STREAMS)] for the ${n} disk(s) to restore. Backup incomplete or mismatched."
fi

ORIG_VMID="$(sed -nE 's/.*vm-([0-9]+)-disk-[0-9]+.*/\1/p' <<<"${BACKUP_TOKENS[0]}" | head -n1)"
# A partial copy goes back ONLY into the VM it was taken from (Codex r14): its
# disk0 is that VM's primary disk and the EFI/TPM it pairs with stayed there.
# Another VM's copy into this one is a different operation: escalate.
if [[ -n "$DISKS_ARG" && "$ORIG_VMID" != "$VMID" ]]; then
  die "--disks: this pre-reinstall copy is of VM ${ORIG_VMID:-?} (its config holds ${BACKUP_TOKENS[0]}), not of VM ${VMID}. A partial copy is restored only into its own VM. Nothing was done: ESCALATE (runbook E)."
fi
# ... and of the same SERVER (Codex r15): a VMID is reused after a deletion,
# so an old copy of "749" may belong to another customer's instance.
if [[ -n "$DISKS_ARG" ]]; then
  rc=0
  COPY_FOLDER="${ARG_FOLDER%/}"
  COPY_FOLDER="${COPY_FOLDER##*/}"     # the producer's remoteFolder is the bare name (Codex r16: an absolute path too)
  copy_owner_check "$COPY_FOLDER" "$EXPECT_SERVER" || rc=$?
  if [[ "$rc" -eq 7 ]]; then
    die "--disks: this pre-reinstall copy does not belong to servers/${EXPECT_SERVER} (see above): the VMID may have been reused by a new instance. Nothing was done: ESCALATE (runbook E)."
  elif [[ "$rc" -ne 0 ]]; then
    [[ "${COPY_CHECKED:-}" == "${COPY_FOLDER}:${EXPECT_SERVER}" ]] \
      || die "--disks: cannot read reinstall_backups from this node (Kademar?), so the owner of the copy is unknown. Nothing was done. Check from the workstation that its record says serverId ${EXPECT_SERVER} (runbook E) and re-run with COPY_CHECKED=${COPY_FOLDER}:${EXPECT_SERVER}"
    echo "NOTE: Firestore not readable here; the copy's owner was checked by the operator (COPY_CHECKED)." >&2
  fi
fi

# --- mapping: backup disk key -> the target's dataset of the same key ---------
resolve_map ""
if [[ -n "$DISKS_ARG" ]]; then
  for k in "${BACKUP_KEYS[@]}"; do
    printf '%s\n' "${TARGET_KEYS[@]}" | grep -qxF "$k" \
      || die "--disks ${k}: VM ${VMID} has no such disk (has: ${TARGET_KEYS[*]})"
  done
else
  [[ "${TARGET_KEYS[*]}" == "${BACKUP_KEYS[*]}" ]] \
    || die "Disk keys differ: backup [${BACKUP_KEYS[*]}] vs VM ${VMID} [${TARGET_KEYS[*]}]. Refusing (see the runbook for partial restores)."
fi
sel_volids
LOCAL_DATASETS=()
UNTOUCHED_KEYS=() UNTOUCHED_DS=()
for ((j = 0; j < ${#TARGET_KEYS[@]}; j++)); do
  if printf '%s\n' "${BACKUP_KEYS[@]}" | grep -qxF "${TARGET_KEYS[j]}"; then
    for ((i = 0; i < n; i++)); do
      if [[ "${BACKUP_KEYS[i]}" == "${TARGET_KEYS[j]}" ]]; then LOCAL_DATASETS[i]="${TARGET_DS[j]}"; fi
    done
  else
    UNTOUCHED_KEYS+=("${TARGET_KEYS[j]}")
    UNTOUCHED_DS+=("${TARGET_DS[j]}")
  fi
done
APPROVED_MAP3="$MAP3"
declare -A SEEN_DS=()
for ds in "${TARGET_DS[@]}"; do
  [[ -z "${SEEN_DS[$ds]:-}" ]] || die "two disk keys of VM ${VMID} point at ${ds}; refusing"
  SEEN_DS[$ds]=1
done

if [[ "$INTERRUPTED" -eq 1 ]]; then
  [[ "${S_KEYS[*]}" == "${BACKUP_KEYS[*]}" && "${S_DSL[*]}" == "${LOCAL_DATASETS[*]}" && "$S_SNAP" == "$STREAM_SNAP" ]] \
    || unsafe "the state in ${STATE_FILE} is for disks [${S_KEYS[*]}] -> [${S_DSL[*]}], not [${BACKUP_KEYS[*]}] -> [${LOCAL_DATASETS[*]}]; inspect by hand"
  # A cut between a step and its state line: reconcile with what exists.
  for ((i = 0; i < n; i++)); do
    ds="${LOCAL_DATASETS[i]}"
    if [[ "${STATE[i]}" == "pending" ]] && ! ds_exists "$ds" && ds_exists "${ds}-${KEEP_OLD}"; then
      STATE[i]="renamed"
    fi
    if [[ "${STATE[i]}" != "pending" ]] && ! ds_exists "${ds}-${KEEP_OLD}"; then
      unsafe "${ds}: state ${STATE[i]} but its copy ${ds}-${KEEP_OLD} is gone; inspect by hand"
    fi
  done
  check_space                     # Codex r13: the pool may have grown since the cut
  declare -A SEEN_POOL=()
  for ((i = 0; i < n; i++)); do      # Codex r14: never resume with a pool above the line
    pool="${LOCAL_DATASETS[i]%%/*}"
    [[ -z "${SEEN_POOL[$pool]:-}" ]] || continue
    SEEN_POOL[$pool]=1
    pool_ok_now "$pool" \
      || die "pool ${pool} is at ${POOL_NOW}% (limit ${POOL_MAX_PCT}%): the interrupted restore of VM ${VMID} is not resumed. Free space on that pool, then --continue-locked again."
  done
else
  CONF0="$(conf_id)"
  for ((i = 0; i < n; i++)); do
    STATE[i]="pending"
    OWN[i]="" GUID[i]="" OLDGUID[i]=""
    ds="${LOCAL_DATASETS[i]}"
    if ds_exists "${ds}-${KEEP_OLD}"; then
      die "${ds}-${KEEP_OLD} already exists (the previous disk is kept under that name): pass another --keep-old-disks <suffix>"
    fi
    if ds_exists "${ds}-restore-aborted-${KEEP_OLD}"; then
      die "${ds}-restore-aborted-${KEEP_OLD} already exists (a roll back would park the received disk there): pass another --keep-old-disks <suffix>"
    fi
  done
  check_space
fi

if [[ "$CONFIG_MODE" == "backup" ]]; then
  gen_final || die "the backup config cannot be written into VM ${VMID} (see above); refusing"
fi
if [[ "$INTERRUPTED" -eq 1 && "$CONFIG_STATE" != "pending" ]]; then
  # the config phase began: the config is either still the approved one or
  # exactly the final one; anything else -> unsafe
  cur="$(grep -vx "lock: ${LOCK_VALUE}" "$CONF_PATH" | sha256sum | cut -d' ' -f1)"
  if [[ "$cur" == "$CONF0" ]]; then
    CONFIG_STATE="pending"
  elif [[ "$cur" != "$(sha256sum <"$FINAL_TMP" | cut -d' ' -f1)" ]]; then
    unsafe "the config of VM ${VMID} is neither the approved one nor the final one after a cut in the config phase"
  fi
fi
UNTOUCHED_NOW="$(untouched_digests)" || unsafe "cannot fingerprint the disks this restore does not write"
UNTOUCHED0="$UNTOUCHED_NOW"
PLAN="$(compute_plan)"

echo "Backup VM ${ORIG_VMID:-?} -> VM ${VMID} | ${n} disk(s) | config: ${CONFIG_MODE}${KEEP_OLD:+ | old disks kept as *-${KEEP_OLD}} | stream snapshot @${STREAM_SNAP}"
for ((i = 0; i < n; i++)); do
  echo "  ${BACKUP_KEYS[i]}: backup disk${i} (${BACKUP_TOKENS[i]}) -> ${TARGET_VOLIDS_SEL[i]} (${LOCAL_DATASETS[i]})"
done
for ((i = 0; i < ${#UNTOUCHED_DS[@]}; i++)); do
  echo "  ${UNTOUCHED_KEYS[i]}: NOT in the copy, left untouched (${UNTOUCHED_DS[i]}), fingerprint checked before unlocking"
done

if [[ "$INTERRUPTED" -eq 1 ]]; then
  echo "VM ${VMID} is LOCKED by an INTERRUPTED restore of this backup (${STATE_FILE})."
  [[ "$PLAN" == "$S_PLAN" ]] \
    || unsafe "the plan is not the one the interrupted run approved (sha256 ${PLAN}, state ${S_PLAN}): config, storage.cfg, backup or an untouched disk changed. Inspect by hand."
  # safety first: references and snapshots, before any recipe is shown
  ( check_disks "diagnosis" ) || UNSAFE="${UNSAFE:-a safety check failed in the diagnosis (see above)}"
  if [[ "$CONTINUE" -eq 0 || -n "$UNSAFE" ]]; then
    zfs list -H -o name >"$ZFS_LIST_TMP" 2>/dev/null || true
    print_recovery
    die "VM ${VMID} is locked by an interrupted restore: ${UNSAFE:+ESCALATE (${UNSAFE}); }otherwise finish it (--continue-locked) or roll it back (above)"
  fi
  state_table
fi
check_disks "plan"
if [[ "$CONFIG_MODE" == "backup" ]]; then
  echo "Config that will be written (--config backup, validated by PVE's parser):"
  sed -E 's/^(cipassword|sshkeys): .*/\1: <hidden>/; s/^/  | /' "$FINAL_TMP"
  [[ -z "${FINAL_NOTES:-}" ]] || printf '%s\n' "$FINAL_NOTES"
fi
echo "approval sha256: ${PLAN}"
if [[ "$DRY_RUN" -eq 1 ]]; then
  if [[ "$INTERRUPTED" -eq 1 ]]; then
    echo "DRY RUN: nothing touched. To finish it, re-run with: --continue-locked --expect-sha256 ${PLAN}"
  else
    echo "DRY RUN: nothing touched. To restore, re-run with: --expect-sha256 ${PLAN}"
  fi
  exit 0
fi
[[ "$PLAN" == "$EXPECT_SHA" ]] \
  || die "plan of VM ${VMID} is not the one you checked (approval sha256 ${PLAN}, expected ${EXPECT_SHA}). Re-run --dry-run."

# --- lock (Codex r8 #1) ---------------------------------------------------------
# PVE's own config lock from here until the config is written: while it is
# held, qm start / destroy / migrate and another restore refuse. It is taken
# on the checked config (sha) and the locked config must be exactly that one
# plus the lock line; the stopped check runs AFTER it (assert_target "locked").
if [[ "$INTERRUPTED" -eq 1 ]]; then
  LOCK_TAKEN=1          # the interrupted run's lock: kept, never released in between
  DISKS_TOUCHED=1
  [[ "$PHASE" == "done-awaiting-start" ]] || PHASE="writing"
else
  PHASE="locking"
  state_write                  # BEFORE the lock (Codex r13): there is never a lock without its journal
  if ! qm set "$VMID" --lock "$LOCK_VALUE" >/dev/null; then
    if grep -qx "lock: ${LOCK_VALUE}" "$CONF_PATH" 2>/dev/null; then
      die "qm set --lock failed but VM ${VMID} shows lock: ${LOCK_VALUE}: journal ${STATE_FILE} kept; do not unlock, escalate (runbook D)"
    fi
    rm -f "$STATE_FILE"
    die "could not lock VM ${VMID} (qm set --lock ${LOCK_VALUE}): another operation owns it?"
  fi
  LOCK_TAKEN=1
  PHASE="writing"
  state_write                  # our lock + this journal: what proves the lock is ours
  grep -qx "lock: ${LOCK_VALUE}" "$CONF_PATH" || die "VM ${VMID} lock not visible in ${CONF_PATH}"
  [[ "$(grep -vx "lock: ${LOCK_VALUE}" "$CONF_PATH" | sha256sum | cut -d' ' -f1)" == "$CONF_SHA" ]] \
    || die "config of VM ${VMID} changed while taking the lock; refusing"
  CONF_SHA="$(sha256sum "$CONF_PATH" | cut -d' ' -f1)"      # the locked config, rechecked from now on
fi
assert_target "locked"
assert_plan "locked"

# --- disks -------------------------------------------------------------------
for ((i = 0; i < n; i++)); do
  local_ds="${LOCAL_DATASETS[i]}"
  remote_file="${REMOTE_BASE}/disk${i}.stream.zst"
  assert_target "disk${i}"
  assert_plan "disk${i}"
  if [[ "${STATE[i]}" == "verified" ]]; then
    echo "[${i}/$((n - 1))] ${local_ds}: already restored and verified by the interrupted run, not rewritten"
    continue
  fi
  if [[ "${STATE[i]}" == "received" ]]; then
    echo "[${i}/$((n - 1))] ${local_ds}: received by the interrupted run but NOT verified: verifying"
    verify_disk "$i"
    continue
  fi
  echo "[${i}/$((n - 1))] ${remote_file} -> ${local_ds}"
  DISKS_TOUCHED=1
  if [[ "${STATE[i]}" == "pending" ]]; then
    OLDGUID[i]="$(zfs get -Hp -o value guid "$local_ds" 2>/dev/null)" || die "cannot read the guid of ${local_ds}"
    zfs rename "$local_ds" "${local_ds}-${KEEP_OLD}" || die "zfs rename ${local_ds} failed"
    STATE[i]="renamed"
    state_write
    zfs set "neuravps:keep=restore_vm_from_backup ${ARG_FOLDER##*/} $(date -u +%FT%TZ)" "${local_ds}-${KEEP_OLD}" || true
    echo "  previous disk kept as ${local_ds}-${KEEP_OLD}"
  fi
  # the WHOLE check again right before writing (Codex r11): owner, config,
  # stopped, plan, storage.cfg, mapping, untouched disks, references,
  # snapshots. A snapshot on a disk being re-received is never destroyed.
  assert_target "pre-receive disk${i}"
  assert_plan "pre-receive disk${i}"
  OWN[i]="$STREAM_SNAP"             # registered BEFORE the receive creates it
  STATE[i]="receiving"
  state_write

  "${SSH_BASE[@]}" "dd if='${remote_file}' bs=4M" \
    | zstd -d --long=31 \
    | setpriv --pdeathsig KILL zfs receive "$local_ds" &
  rc=0
  guard_receive "$!" "${local_ds%%/*}" || rc=$?
  if [[ "$rc" -eq 3 ]]; then
    PHASE="pool-full"
    state_write
    die "[disk${i}] receive into ${local_ds} STOPPED: pool ${local_ds%%/*} reached ${GUARD_PCT}% (limit ${POOL_MAX_PCT}%). Free space on it, then --continue-locked (it re-checks the space)."
  fi
  if [[ "$rc" -eq 4 ]]; then
    PHASE="pool-full"
    state_write
    die "[disk${i}] receive into ${local_ds} STOPPED: the usage of pool ${local_ds%%/*} could not be read (fail closed). Check 'zpool list ${local_ds%%/*}', then --continue-locked (it re-checks the space)."
  fi
  [[ "$rc" -eq 0 ]] || die "[disk${i}] receive into ${local_ds} failed"

  STATE[i]="received"
  state_write
  # the FINAL read (Codex r14): a receive that ended above the line is not
  # accepted (not verified, the VM stays locked, journal phase pool-full,
  # which node_health reports as critical)
  if ! pool_ok_now "${local_ds%%/*}"; then
    PHASE="pool-full"
    state_write
    die "[disk${i}] received into ${local_ds}, but pool ${local_ds%%/*} is now at ${POOL_NOW}% (limit ${POOL_MAX_PCT}%): the disk is NOT accepted and the VM stays locked. Free space on that pool (other guests share it), then --continue-locked (it re-checks the pool before verifying)."
  fi
  zfs set refreservation=none "$local_ds" || true
  verify_disk "$i"
done

# Everything written and verified: the whole plan once more.
assert_target "verify"
assert_plan "verify"

# What the restore leaves on the node (Codex r13): names and sizes only. A
# name does not prove who made a snapshot (the producer rotates @backup), so
# nothing here comes with a deletion recipe.
LEFT_SNAPS=""
for ((i = 0; i < n; i++)); do
  ds="${LOCAL_DATASETS[i]}"
  [[ -z "${OWN[i]}" ]] || LEFT_SNAPS+="    snapshot ${ds}@${OWN[i]}  ($(gib_of "${ds}@${OWN[i]}" used) used)"$'\n'
  if ds_exists "${ds}-${KEEP_OLD}" || [[ -n "${OLDGUID[i]}" ]]; then
    LEFT_SNAPS+="    previous disk ${ds}-${KEEP_OLD}  ($(gib_of "${ds}-${KEEP_OLD}" volsize) volsize, $(gib_of "${ds}-${KEEP_OLD}" used) used)"$'\n'
  fi
done

if [[ "$CONFIG_MODE" == "keep" ]]; then
  assert_target "config"
  PHASE="done-awaiting-start"
  state_write                    # kept until the VM is started (node_health: critical if stopped > 1 h)
  qm unlock "$VMID" || die "disks restored but 'qm unlock ${VMID}' failed: finish with --continue-locked"
  LOCK_TAKEN=0
  echo "Disk data restored into VM ${VMID}. Config left untouched: ${CONF_PATH}"
  print_left_snaps
  echo "NOTE: zvol sizes now match the backup; the config's disk 'size=' is only metadata."
  echo "      Grow later with 'qm disk resize' if needed."
else
  assert_target "config"
  assert_plan "config"             # regenerates the final config: identical to the approved one
  if [[ "$CONFIG_STATE" == "pending" ]]; then
    # the VM's own config, without the restore's lock line
    grep -vx "lock: ${LOCK_VALUE}" "$CONF_PATH" >"$CONF_BEFORE" || die "cannot keep the previous config in ${CONF_BEFORE}"
    CONFIG_STATE="installing"
    state_write
    printf 'lock: %s\n' "$LOCK_VALUE" >>"$FINAL_TMP"
    install_pve_cfg_file "$FINAL_TMP" "$CONF_PATH"     # still carries the lock
    CONF_SHA="$(sha256sum "$CONF_PATH" | cut -d' ' -f1)"  # the installed one, from now on
    CONFIG_STATE="installed"
    state_write
  else
    echo "Config already installed by the interrupted run: only the unlock is left."
  fi
  PHASE="done-awaiting-start"
  state_write                    # kept until the VM is started (node_health: critical if stopped > 1 h)
  qm unlock "$VMID" || die "config written but 'qm unlock ${VMID}' failed: finish with --continue-locked"
  LOCK_TAKEN=0
  kept="${RESTORE_KEEP_DIR:-/root}/restore-${VMID}-$(date -u +%Y%m%dT%H%M%SZ).conf.before"
  if mv "$CONF_BEFORE" "$kept" 2>/dev/null; then
    echo "Previous config of VM ${VMID} kept in ${kept}"
  else
    echo "WARNING: could not move ${CONF_BEFORE} to ${kept}; it stays where it is" >&2
  fi
  echo "Wrote the backup's config into VM ${VMID} (identity and specs of the backup, name kept): ${CONF_PATH}"
  print_left_snaps
fi

echo "Restore finished (into). VMID=${VMID} server=${EXPECT_SERVER} config=${CONFIG_MODE}"
echo "VM left STOPPED. Start it when ready, and only then remove the journal:"
echo "  qm start ${VMID} && rm -f ${STATE_FILE}"
echo "Until it runs, node_health reports VM ${VMID} as restored-but-stopped (critical after 1 h)."
