"""restore_vm_from_backup.sh: ONE write mode, INTO an existing VM (03/12/2026,
Codex r7 + coordinator; r8: PVE lock, storage.cfg, one query, exact streams).

The script never chooses nor creates a VMID: `--into <vmid> --expect-server
<serverId>` names the instance, `--dry-run` shows the mapping and the config
sha256, and the real run (`--expect-sha256`) rechecks the servers doc,
the config and the stopped state before EVERY zfs receive/rename and before
writing the config. It never switches mode. The old forms (positional VMID,
NEW-VM, RELOCATE/KEEP_UUIDS, implicit DATA-RESTORE, IN-PLACE to a VM that is
gone) abort with the new procedure.

The REAL script runs inside `unshare -rm` (user + mount namespace: /etc on an
overlay with /etc/pve of the test, /run on tmpfs) with fakes for ssh (the
storage box is a local directory), zstd, zfs, qm and hostname, and a fake
`firebase_admin` on PYTHONPATH (servers docs in a JSON file, re-read on every
call so a test can change them mid-run).
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "restore_vm_from_backup.sh"
NODE = "0000242-AX102-3-LTD"
SID = "srvNEW777abcdef"
FOLDER = "20261126_060953_0000050-AX102_500_MT-x"

TARGET_CONF = textwrap.dedent("""\
    boot: order=scsi0
    cores: 2
    efidisk0: local-zfs:vm-777-disk-0,efitype=4m,size=1M
    memory: 4096
    name: MT-new
    net0: virtio=BC:24:11:AA:AA:AA,bridge=vmbr0
    scsi0: local-zfs:vm-777-disk-1,cache=writeback,discard=on,size=45G
    smbios1: uuid=aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa
    tpmstate0: local-zfs:vm-777-disk-2,size=4M,version=v2.0
    vmgenid: aaaaaaaa-0000-0000-0000-000000000000
    """)
# sorted keys efidisk0, scsi0, tpmstate0 -> streams disk0 (vm-500-disk-1),
# disk1 (vm-500-disk-0), disk2 (vm-500-disk-2)
BACKUP_CONF = textwrap.dedent("""\
    boot: order=scsi0
    cores: 4
    digest: 0123456789abcdef
    efidisk0: local-zfs:vm-500-disk-1,efitype=4m,size=1M
    memory: 8192
    name: MT-old
    net0: virtio=BC:24:11:BB:BB:BB,bridge=vmbr0
    scsi0: local-zfs:vm-500-disk-0,cache=writeback,discard=on,size=45G
    smbios1: uuid=bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb
    tpmstate0: local-zfs:vm-500-disk-2,size=4M,version=v2.0
    vmgenid: bbbbbbbb-0000-0000-0000-000000000000
    """)
STREAMS = ["EFI-of-500", "WINDOWS-of-500", "TPM-of-500"]

FAKE_FIREBASE = '''
import json, os
class _Snap:
    def __init__(self, i, d): self.id, self._d = i, d
    def to_dict(self): return dict(self._d)
class _Q:
    def __init__(self, field, op, value, coll="servers"):
        self.field, self.op, self.value, self.coll = field, op, value, coll
    def stream(self):
        if os.environ.get("FAKE_FS_FAIL"): raise RuntimeError("unavailable")
        with open(os.environ["FAKE_FS_LOG"], "a") as log:
            log.write(json.dumps([self.field, self.op, self.value]) + "\\n")
        docs = json.load(open(os.environ["FAKE_SERVERS" if self.coll == "servers" else "FAKE_REINSTALL_BACKUPS"]))
        if self.op == "==":
            out = [_Snap(i, d) for i, d in docs if d.get(self.field) == self.value]
        else:
            out = [_Snap(i, d) for i, d in docs if d.get(self.field) in self.value]
        flip = os.environ.get("FAKE_FLIP")      # docs change right after this query
        if flip and os.path.exists(flip):
            os.replace(flip, os.environ["FAKE_SERVERS"])
        return out
class _Coll:
    def __init__(self, name):
        assert name in ("servers", "reinstall_backups"), name; self.name = name
    def where(self, field, op, value):
        assert op in ("==", "in"), op; return _Q(field, op, value, self.name)
class _Client:
    def collection(self, name): return _Coll(name)
class firestore:
    @staticmethod
    def client(): return _Client()
class credentials:
    @staticmethod
    def Certificate(path): return path
_apps = []
def get_app():
    if not _apps: raise ValueError("no app")
def initialize_app(c): _apps.append(c)
'''

FAKE_ZFS = r'''#!/usr/bin/env bash
# datasets = files under $ZROOT, snapshots = files under $ZSNAP (name with
# / -> %); every call logged. Hooks see SCRIPT_PID (the restore) and a failing
# hook fails the zfs call.
echo "zfs $*" >>"$ZLOG"
export SCRIPT_PID=$PPID
f() { mkdir -p "$(dirname "$ZROOT/$1")"; echo "$ZROOT/$1"; }
sn() { echo "$ZSNAP/${1//\//%}"; }
hook() { local h="$1"; [[ -z "${!h:-}" ]] || bash -c "${!h}" || exit 1; }
case "$1" in
  list)
    if [[ " $* " == *" -t snapshot "* ]]; then
      [[ -n "${FAKE_ON_SNAPLIST:-}" ]] && bash -c "$FAKE_ON_SNAPLIST"
      [[ -n "${FAKE_SNAPLIST_FAIL:-}" ]] && { echo "cannot iterate snapshots" >&2; exit 1; }
      ds="${@: -1}"
      for x in "$ZSNAP"/*; do
        [[ -e "$x" ]] || continue
        b="$(basename "$x" | tr '%' '/')"; [[ "$b" == "$ds@"* ]] && echo "$b"
      done
      exit 0
    fi
    [[ -n "${FAKE_ZFS_LIST_FAIL:-}" ]] && { echo "zfs list failed" >&2; exit 1; }
    (cd "$ZROOT" && find . -type f | sed 's#^\./##' | sort) ;;
  receive)
    ds="${@: -1}"
    hook "FAKE_BEFORE_RECEIVE_$(grep -c '^zfs receive' "$ZLOG")"
    if [[ " $* " != *" -F "* && -e "$ZROOT/$ds" ]]; then     # like zfs: no -F, no existing destination
      echo "cannot receive new filesystem stream: destination '$ds' exists" >&2; cat >/dev/null; exit 1
    fi
    for x in "$(sn "$ds@")"*; do         # like zfs: a full stream never replaces a dataset with snapshots
      [[ -e "$x" ]] && { echo "cannot receive: destination has snapshots" >&2; cat >/dev/null; exit 1; }
    done
    if [[ -n "${FAKE_RECEIVE_DRIP:-}" ]]; then        # read the stream slowly, in THIS process
      while IFS= read -r -n1 c; do printf '%s' "$c"; sleep 0.05; done >"$(f "$ds")"
    else
      cat >"$(f "$ds")"
    fi
    snap="${FAKE_STREAM_SNAP-backup}"; [[ -z "$snap" ]] || : >"$(sn "$ds@$snap")"
    hook "FAKE_AFTER_RECEIVE_$(grep -c '^zfs receive' "$ZLOG")"
    exit 0 ;;
  rename) mv "$(f "$2")" "$(f "$3")"
    for x in "$(sn "$2@")"*; do                   # like zfs: snapshots follow the dataset
      [[ -e "$x" ]] && mv "$x" "$(sn "$3@")${x#"$(sn "$2@")"}"
    done
    hook "FAKE_AFTER_RENAME_$(grep -c '^zfs rename' "$ZLOG")"
    exit 0 ;;
  destroy)
    t="${@: -1}"
    if [[ "$t" == *@* ]]; then [[ -e "$(sn "$t")" ]] && rm -f "$(sn "$t")" || exit 1
    else rm -f "$(f "$t")" "$(sn "$t@")"*; fi
    exit 0 ;;
  get)   # -Hp -o value <props> <ds>: guid = inode, written = md5(mtime), volsize/used = size
    t="${@: -1}"; props="${@: -2:1}"
    if [[ "$props" == available ]]; then echo "${FAKE_AVAIL:-10995116277760}"; exit 0; fi
    if [[ "$t" == *@* ]]; then                     # a snapshot: guid = inode of its file, used = 0
      [[ -e "$(sn "$t")" ]] || { echo "dataset does not exist" >&2; exit 1; }
      for prop in ${props//,/ }; do
        case "$prop" in guid) stat -c '%i' "$(sn "$t")" ;; *) echo 0 ;; esac
      done
      exit 0
    fi
    p="$ZROOT/$t"; [[ -f "$p" ]] || { echo "dataset does not exist" >&2; exit 1; }
    [[ -z "${FAKE_ZFS_GET_FAIL:-}" ]] || { echo "zfs get failed" >&2; exit 1; }
    [[ -z "${FAKE_ZFS_GET_FAIL_FILE:-}" || ! -e "$FAKE_ZFS_GET_FAIL_FILE" ]] || { echo "zfs get failed" >&2; exit 1; }
    for prop in ${props//,/ }; do
      case "$prop" in
        guid) stat -c '%i' "$p" ;;
        written) stat -c '%Y' "$p" | md5sum | cut -c1-12 ;;
        used|volsize) stat -c '%s' "$p" ;;
      esac
    done ;;
  set) exit 0 ;;
esac
'''

# PVE's config lock, like qm: set --lock refuses a locked VM, start/destroy
# refuse while locked, unlock removes it. Logged into $ZLOG (one timeline).
FAKE_ZPOOL = r'''#!/usr/bin/env bash
# zpool list -Hp -o size,alloc <pool>
[[ "$1 $2 $3 $4" == "list -Hp -o size,alloc" ]] || { echo "fake zpool: $*" >&2; exit 2; }
alloc="${FAKE_POOL_ALLOC:-1099511627776}"
[[ -z "${FAKE_POOL_ALLOC_FILE:-}" || ! -s "$FAKE_POOL_ALLOC_FILE" ]] || alloc="$(cat "$FAKE_POOL_ALLOC_FILE")"
printf '%s\t%s\n' "${FAKE_POOL_SIZE:-10995116277760}" "$alloc"
'''

FAKE_QM = r'''#!/usr/bin/env bash
echo "qm $*" >>"$ZLOG"
export SCRIPT_PID=$PPID
conf() { ls /etc/pve/nodes/*/qemu-server/"$1".conf 2>/dev/null | head -n1; }
case "$1" in
  status) cat "$QMSTATUS" ;;
  set)
    c="$(conf "$2")"; [[ "$3" == "--lock" && -n "$c" ]] || exit 2
    if grep -q '^lock:' "$c"; then echo "VM $2 is locked ($(sed -n 's/^lock: //p' "$c"))" >&2; exit 2; fi
    echo "lock: $4" >>"$c"
    [[ -z "${FAKE_AFTER_LOCK:-}" ]] || bash -c "$FAKE_AFTER_LOCK"
    [[ -n "${FAKE_RUNNING_AFTER_LOCK:-}" ]] && echo "status: running" >"$QMSTATUS"
    exit 0 ;;
  unlock) [[ -z "${FAKE_UNLOCK_FAIL:-}" ]] || { echo "unlock failed" >&2; exit 1; }
    c="$(conf "$2")"; sed -i '/^lock:/d' "$c" ;;
  start|destroy)
    c="$(conf "$2")"
    if grep -q '^lock:' "$c"; then echo "VM $2 is locked" >&2; exit 2; fi
    [[ "$1" == start ]] && echo "status: running" >"$QMSTATUS"; exit 0 ;;
esac
'''

FAKE_PVE_QEMUSERVER = r'''package PVE::QemuServer;
use strict; use warnings;
# Minimal stand-in for PVE's strict parser: integer keys and unknown keys die.
my %int = map { $_ => 1 } qw(cores sockets memory balloon vcpus cpuunits);
my $known = qr/^(?:acpi|agent|balloon|bios|boot|cores|cpu|efidisk0|machine|memory|name|net\d+|numa|onboot|ostype|scsi\d+|scsihw|smbios1|sockets|tpmstate0|vga|virtio\d+|virtiofs\d+|vmgenid|args|hookscript|description|tags)$/;
sub parse_vm_config {
    my ($filename, $raw, $strict) = @_;
    $filename =~ m!/qemu-server/(\d+)\.conf$! or die "got strange filename '$filename'\n";
    my $vmid = $1;
    for my $line (split /\n/, $raw) {
        next if $line =~ /^\s*(?:#|$)/;
        last if $line =~ /^\[/;
        my ($k, $v) = $line =~ /^([a-z][a-z0-9_-]*):\s*(.*)$/ or die "vm $vmid - unable to parse config: $line\n";
        die "vm $vmid - unable to parse value of '$k' - unknown setting '$k'\n" if $strict && $k !~ $known;
        die "vm $vmid - unable to parse value of '$k' - type check ('integer') failed - got '$v'\n"
            if $strict && $int{$k} && $v !~ /^\d+$/;
    }
    return {};
}
1;
'''

STORAGE_CFG = textwrap.dedent("""\
    dir: local
    \tpath /var/lib/vz
    \tcontent iso,vztmpl,backup

    zfspool: local-zfs
    \tpool rpool/data
    \tsparse 1
    \tcontent images,rootdir
    """)


class Sandbox:
    def __init__(self, tc):
        self.tc = tc
        self.t = Path(tempfile.mkdtemp(prefix="restore-into."))
        tc.addCleanup(self._cleanup)
        for d in ("bin", "box", "zroot", "zsnap", "state", "keep", "fakepy/firebase_admin", "perl/PVE", "pve", "up", "wk"):
            (self.t / d).mkdir(parents=True)
        (self.t / "fakepy/firebase_admin/__init__.py").write_text(FAKE_FIREBASE)
        (self.t / "perl/PVE/QemuServer.pm").write_text(FAKE_PVE_QEMUSERVER)
        (self.t / "cred.json").write_text("{}")
        self._bin("ssh", 'cmd="${@: -1}"; cmd="${cmd//\\/home\\/backups/$BOX}"; eval "$cmd"')
        self._bin("zstd", "cat")
        self._bin("hostname", f'echo {NODE}')
        for name, body in (("zfs", FAKE_ZFS), ("qm", FAKE_QM), ("zpool", FAKE_ZPOOL)):
            (self.t / "bin" / name).write_text(body)
            (self.t / "bin" / name).chmod(0o755)
        (self.t / "pve/storage.cfg").write_text(STORAGE_CFG)
        (self.t / "qmstatus").write_text("status: stopped\n")
        self.servers = [[SID, {"proxmoxId": 777, "nodeId": NODE}]]
        self.backup(FOLDER, BACKUP_CONF, STREAMS)
        self.vm(777, TARGET_CONF, {"vm-777-disk-0": "EFI-new", "vm-777-disk-1": "WIN-new",
                                   "vm-777-disk-2": "TPM-new"})

    def _cleanup(self):
        # overlayfs leaves its workdir (wk/work) mode 000: rmtree alone left
        # every sandbox behind in /tmp
        subprocess.run(["chmod", "-R", "u+rwx", str(self.t)], capture_output=True)
        shutil.rmtree(self.t, True)

    def _bin(self, name, body):
        p = self.t / "bin" / name
        p.write_text(f"#!/usr/bin/env bash\n{body}\n")
        p.chmod(0o755)

    def backup(self, folder, conf, streams):
        d = self.t / "box" / folder
        d.mkdir(parents=True, exist_ok=True)
        (d / "config.conf").write_text(conf)
        for i, s in enumerate(streams):
            (d / f"disk{i}.stream.zst").write_text(s)

    def vm(self, vmid, conf, disks):
        qdir = self.t / "pve/nodes" / NODE / "qemu-server"
        qdir.mkdir(parents=True, exist_ok=True)
        (qdir / f"{vmid}.conf").write_text(conf)
        for leaf, content in disks.items():
            self.ds(f"rpool/data/{leaf}").write_text(content)

    def conf(self, vmid=777):
        return (self.t / "pve/nodes" / NODE / "qemu-server" / f"{vmid}.conf").read_text()

    def ds_full(self, name):
        return self.ds(name)

    def ds(self, name):
        p = self.t / "zroot" / name
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    def snap(self, name):
        return self.t / "zsnap" / name.replace("/", "%")

    def snaps(self):
        return sorted(p.name.replace("%", "/") for p in (self.t / "zsnap").iterdir())

    def state(self, vmid=777):
        return self.t / "state" / f"{vmid}.state"

    def zlog(self):
        p = self.t / "zfs.log"
        return p.read_text().splitlines() if p.exists() else []

    def writes(self):
        return [l for l in self.zlog() if l.split()[1] in ("receive", "rename", "destroy", "set")]

    def run(self, *args, env=None):
        (self.t / "servers.json").write_text(json.dumps(self.servers))
        (self.t / "reinstall_backups.json").write_text(json.dumps(getattr(self, "reinstall_backups", [])))
        inner = (
            f"mount -t overlay overlay -o lowerdir=/etc,upperdir={self.t}/up,workdir={self.t}/wk /etc"
            f" && mount --bind {self.t}/pve /etc/pve 2>/dev/null"
            f" || {{ mkdir -p /etc/pve && mount --bind {self.t}/pve /etc/pve; }}; "
            "mount -t tmpfs tmpfs /run && mkdir -p /run/qemu-server"
            + (" && touch /run/qemu-server/777.pid" if (env or {}).get("PIDFILE") else "")
            + (f' && exec bash -c "$1"' if (env or {}).get("SHELLCMD") else f' && exec bash {SCRIPT} "$@"'))
        e = dict(os.environ, PATH=f"{self.t}/bin:{os.environ['PATH']}", BOX=str(self.t / "box"),
                 ZROOT=str(self.t / "zroot"), ZSNAP=str(self.t / "zsnap"), ZLOG=str(self.t / "zfs.log"),
                 RESTORE_STATE_DIR=str(self.t / "state"), PERL5LIB=str(self.t / "perl"),
                 RESTORE_LOCK_DIR=str(self.t / "lock"), RESTORE_KEEP_DIR=str(self.t / "keep"), RESTORE_POOL_POLL_S="0.05",
                 RESTORE_ZVOL_DEV_ROOT=str(self.t / "zroot"),
                 QMSTATUS=str(self.t / "qmstatus"), PYTHONPATH=str(self.t / "fakepy"),
                 FAKE_SERVERS=str(self.t / "servers.json"), FAKE_FS_LOG=str(self.t / "fs.log"),
                 FAKE_REINSTALL_BACKUPS=str(self.t / "reinstall_backups.json"),
                 FIREBASE_CREDENTIALS_FILE=str(self.t / "cred.json"))
        e.pop("KEEP_UUIDS", None)
        e.pop("VM_NAME", None)
        e.update({k: v for k, v in (env or {}).items() if k not in ("PIDFILE", "SHELLCMD")})
        return subprocess.run(["unshare", "-rm", "bash", "-c", inner, "restore", *args],
                              env=e, capture_output=True, text=True, timeout=120)

    def sh(self, cmd):
        """run a shell command (an operator's recipe) inside the sandbox"""
        return self.run(cmd, env={"SHELLCMD": "1"})

    def sha(self, *extra, vmid=777):
        # the approval covers --config and --keep-old-disks too: dry run with the same options
        r = self.run(FOLDER, "--into", str(vmid), "--expect-server", SID, *extra, "--dry-run")
        self.tc.assertEqual(r.returncode, 0, r.stderr)
        return re.search(r"approval sha256: ([0-9a-f]{64})", r.stdout).group(1)


def into(*extra):
    return [FOLDER, "--into", "777", "--expect-server", SID, *extra]


class DryRunAndInto(unittest.TestCase):
    def test_dry_run_maps_by_key_and_touches_nothing(self):
        s = Sandbox(self)
        r = s.run(*into("--dry-run"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("efidisk0: backup disk0 (vm-500-disk-1) -> local-zfs:vm-777-disk-0 "
                      "(rpool/data/vm-777-disk-0)", r.stdout)
        self.assertIn("scsi0: backup disk1 (vm-500-disk-0) -> local-zfs:vm-777-disk-1 "
                      "(rpool/data/vm-777-disk-1)", r.stdout)
        self.assertNotIn("lock:", s.conf())
        self.assertEqual(s.writes(), [])

    def test_real_run_needs_the_sha_of_the_checked_config(self):
        s = Sandbox(self)
        r = s.run(*into())
        self.assertEqual(r.returncode, 1)
        self.assertIn("--dry-run first", r.stderr)
        r = s.run(*into("--expect-sha256", "0" * 64))
        self.assertEqual(r.returncode, 1)
        self.assertIn("not the one you checked", r.stderr)
        self.assertEqual(s.writes(), [])

    def test_keep_config_writes_each_stream_into_the_same_key(self):
        s = Sandbox(self)
        r = s.run(*into("--expect-sha256", s.sha()))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(s.ds("rpool/data/vm-777-disk-0").read_text(), "EFI-of-500")
        self.assertEqual(s.ds("rpool/data/vm-777-disk-1").read_text(), "WINDOWS-of-500")
        self.assertEqual(s.ds("rpool/data/vm-777-disk-2").read_text(), "TPM-of-500")
        self.assertEqual(s.conf(), TARGET_CONF)

    def test_full_three_stream_backup_into_its_own_vmid(self):
        # a FULL backup (3 streams) restored into the VM's own VMID. NOT the
        # VM749 case: that was a reinstall copy with ONE stream, see
        # CodexR10.test_vm749_partial_copy_writes_only_scsi0
        s = Sandbox(self)
        own = TARGET_CONF.replace("777", "749").replace("MT-new", "MT-customer")
        s.vm(749, own, {"vm-749-disk-0": "e", "vm-749-disk-1": "w", "vm-749-disk-2": "t"})
        folder = "20261118_120000_0000240-AX102_749_MT-customer"
        s.backup(folder, BACKUP_CONF.replace("500", "749"), ["E749", "W749", "T749"])
        s.servers = [["srv749customer", {"proxmoxId": 749, "nodeId": NODE}]]
        base = [folder, "--into", "749", "--expect-server", "srv749customer"]
        r = s.run(*base, "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        sha = re.search(r"approval sha256: ([0-9a-f]{64})", r.stdout).group(1)
        r = s.run(*base, "--expect-sha256", sha)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(s.ds("rpool/data/vm-749-disk-1").read_text(), "W749")
        self.assertEqual(s.conf(749), own)

    def test_config_backup_is_the_old_relocate_onto_the_new_instance(self):
        s = Sandbox(self)
        opts = ("--config", "backup", "--keep-old-disks", "pre-restore-20261203")
        r = s.run(*into("--expect-sha256", s.sha(*opts), *opts))
        self.assertEqual(r.returncode, 0, r.stderr)
        conf = dict(l.split(": ", 1) for l in s.conf().splitlines())
        self.assertEqual(conf["net0"], "virtio=BC:24:11:BB:BB:BB,bridge=vmbr0")      # backup identity
        self.assertEqual(conf["vmgenid"], "bbbbbbbb-0000-0000-0000-000000000000")
        self.assertEqual(conf["cores"], "4")                                           # backup specs
        self.assertEqual(conf["name"], "MT-new")                                       # target's name
        self.assertTrue(conf["efidisk0"].startswith("local-zfs:vm-777-disk-0,"))      # same key
        self.assertTrue(conf["scsi0"].startswith("local-zfs:vm-777-disk-1,"))
        self.assertTrue(conf["tpmstate0"].startswith("local-zfs:vm-777-disk-2,"))
        self.assertNotIn("digest", conf)
        self.assertEqual(s.ds("rpool/data/vm-777-disk-1").read_text(), "WINDOWS-of-500")
        self.assertEqual(s.ds("rpool/data/vm-777-disk-1-pre-restore-20261203").read_text(), "WIN-new")


class Guard(unittest.TestCase):
    """No valid target -> abort before touching disks; anything changing
    mid-run -> abort before the next write; never another mode."""

    def _refused(self, s, *args, env=None, msg=""):
        r = s.run(*args, env=env)
        self.assertNotEqual(r.returncode, 0, r.stdout)
        self.assertIn(msg, r.stderr)
        self.assertEqual([l for l in s.writes() if " receive " in f" {l} " or "rename" in l], [])
        return r

    def test_servers_doc_must_be_exactly_the_expected_one(self):
        cases = {
            "none": ([], "none"),
            "other id": ([["srvOTHER123", {"proxmoxId": 777, "nodeId": NODE}]], "expected only"),
            # the alta already assigned 777 to another job (Codex r7 #1)
            "two docs": ([[SID, {"proxmoxId": 777, "nodeId": NODE}],
                          ["srvALTA9999", {"proxmoxId": "777", "nodeId": NODE}]], "expected only"),
            "deleting": ([[SID, {"proxmoxId": 777, "nodeId": NODE, "deletionStatus": "deleting"}]],
                         "deletionStatus"),
            "other node": ([[SID, {"proxmoxId": 777, "nodeId": "0000239-AX162-2-LTD"}]], "not '"),
        }
        for name, (servers, msg) in cases.items():
            with self.subTest(name):
                s = Sandbox(self)
                s.servers = servers
                self._refused(s, *into("--dry-run"), msg=msg)
                self._refused(s, *into("--expect-sha256", "a" * 64), msg=msg)

    def test_vm_must_exist_here_and_be_stopped(self):
        s = Sandbox(self)
        self._refused(s, FOLDER, "--into", "778", "--expect-server", SID, "--dry-run", msg="no config")
        s = Sandbox(self)
        sha = s.sha()
        (s.t / "qmstatus").write_text("status: running\n")
        self._refused(s, *into("--expect-sha256", sha), msg="not STOPPED")
        (s.t / "qmstatus").write_text("status: stopped\n")
        self._refused(s, *into("--expect-sha256", sha), env={"PIDFILE": "1"}, msg="appears to be running")

    def test_servers_doc_changing_mid_run_stops_before_the_next_disk(self):
        s = Sandbox(self)
        sha = s.sha()
        other = json.dumps([["srvALTA9999", {"proxmoxId": 777, "nodeId": NODE}]])
        r = s.run(*into("--expect-sha256", sha),
                  env={"FAKE_AFTER_RECEIVE_1": f"echo '{other}' > {s.t}/servers.json"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("[disk1] servers doc", r.stderr)
        self.assertEqual(len([l for l in s.zlog() if l.startswith("zfs receive")]), 1)

    def test_config_appearing_or_changing_mid_run_stops(self):
        s = Sandbox(self)
        sha = s.sha("--config", "backup")
        conf = s.t / "pve/nodes" / NODE / "qemu-server/777.conf"
        r = s.run(*into("--expect-sha256", sha, "--config", "backup"),
                  env={"FAKE_AFTER_RECEIVE_2": f"echo 'cores: 9' >> {conf}"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("[disk2] config of VM 777 changed", r.stderr)
        self.assertEqual(len([l for l in s.zlog() if l.startswith("zfs receive")]), 2)
        self.assertIn("cores: 9", s.conf())               # the backup config was NOT written

    def test_disk_layout_and_ownership(self):
        s = Sandbox(self)
        two = "20261126_060953_0000050-AX102_500_MT-two-disks"
        s.backup(two, BACKUP_CONF.replace("tpmstate0: local-zfs:vm-500-disk-2,size=4M,version=v2.0\n", ""),
                 STREAMS[:2])
        self._refused(s, two, "--into", "777", "--expect-server", SID, "--dry-run", msg="Disk keys differ")
        s = Sandbox(self)
        s.vm(777, TARGET_CONF.replace("vm-777-disk-1", "vm-900-disk-1"), {"vm-900-disk-1": "x"})
        self._refused(s, *into("--dry-run"), msg="not one of its own volumes")

    def test_kademar_without_credentials(self):
        s = Sandbox(self)
        env = {"FIREBASE_CREDENTIALS_FILE": "/nonexistent"}
        self._refused(s, *into("--dry-run"), env=env, msg="TARGET_CHECKED=777:" + SID)
        env["TARGET_CHECKED"] = f"777:{SID}"
        r = s.run(*into("--dry-run"), env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        sha = re.search(r"approval sha256: ([0-9a-f]{64})", r.stdout).group(1)
        (s.t / "qmstatus").write_text("status: running\n")          # local checks still run
        self._refused(s, *into("--expect-sha256", sha), env=env, msg="not STOPPED")


class CodexR8(unittest.TestCase):
    """Codex r8 reproductions: PVE lock for the whole run (stopped check after
    it), full volume ids through storage.cfg, ONE servers query, exact stream
    names."""

    def _no_disk_writes(self, s):
        self.assertEqual([l for l in s.zlog() if l.startswith(("zfs receive", "zfs rename"))], [])

    def test_lock_spans_first_disk_to_end_and_blocks_start_and_destroy(self):
        # the VM "flips to running" while the snapshots are enumerated: with the
        # lock, qm start / destroy refuse (they would have succeeded before)
        for extra in ((), ("--config", "backup")):
            with self.subTest(extra=extra):
                s = Sandbox(self)
                conf = s.t / "pve/nodes" / NODE / "qemu-server/777.conf"
                hook = (f"grep -q '^lock:' {conf} || exit 0; "
                        f"qm start 777 || echo REFUSED >>{s.t}/hook.log; qm destroy 777 || echo REFUSED >>{s.t}/hook.log")
                r = s.run(*into("--expect-sha256", s.sha(*extra), *extra), env={"FAKE_ON_SNAPLIST": hook})
                self.assertEqual(r.returncode, 0, r.stderr)
                hooks = (s.t / "hook.log").read_text().split()
                self.assertTrue(hooks and set(hooks) == {"REFUSED"}, hooks)
                self.assertEqual((s.t / "qmstatus").read_text(), "status: stopped\n")
                log = s.zlog()
                lock = log.index("qm set 777 --lock create")
                unlock = log.index("qm unlock 777")
                recv = [i for i, l in enumerate(log) if l.startswith("zfs receive")]
                self.assertTrue(lock < recv[0] and recv[-1] < unlock, log)
                self.assertNotIn("lock:", s.conf())

    def test_start_between_rename_and_receive_is_refused(self):
        s = Sandbox(self)
        r = s.run(*into("--expect-sha256", s.sha("--keep-old-disks", "pre-r8"), "--keep-old-disks", "pre-r8"),
                  env={"FAKE_AFTER_RENAME_1": f"qm start 777 || echo REFUSED >>{s.t}/hook.log"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((s.t / "hook.log").read_text(), "REFUSED\n")
        self.assertEqual((s.t / "qmstatus").read_text(), "status: stopped\n")

    def test_stopped_is_checked_after_taking_the_lock(self):
        s = Sandbox(self)
        r = s.run(*into("--expect-sha256", s.sha()), env={"FAKE_RUNNING_AFTER_LOCK": "1"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("[locked] VM 777 is not STOPPED", r.stderr)
        self._no_disk_writes(s)
        self.assertIn("qm unlock 777", s.zlog())               # nothing written: lock released
        self.assertNotIn("lock:", s.conf())

    def test_a_locked_vm_is_refused_and_its_lock_left_alone(self):
        s = Sandbox(self)
        sha = s.sha()
        conf = s.t / "pve/nodes" / NODE / "qemu-server/777.conf"
        conf.write_text(conf.read_text() + "lock: create\n")   # another restore owns it
        for args in (into("--dry-run"), into("--expect-sha256", sha)):
            r = s.run(*args)
            self.assertEqual(r.returncode, 1)
            self.assertIn("VM 777 is locked (create)", r.stderr)
        self._no_disk_writes(s)
        self.assertNotIn("qm unlock 777", s.zlog())
        self.assertIn("lock: create", s.conf())

    def test_failure_after_writing_a_disk_leaves_the_vm_locked(self):
        s = Sandbox(self)
        other = json.dumps([["srvALTA9999", {"proxmoxId": 777, "nodeId": NODE}]])
        r = s.run(*into("--expect-sha256", s.sha()),
                  env={"FAKE_AFTER_RECEIVE_1": f"echo '{other}' > {s.t}/servers.json"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("LEFT LOCKED", r.stderr)
        self.assertIn("lock: create", s.conf())
        self.assertNotIn("qm unlock 777", s.zlog())

    def test_volume_resolved_through_storage_cfg_not_by_leaf(self):
        # two pools with the same leaf: the old leaf match took the first in
        # `zfs list` (rpool/data) for a disk on tank-zfs
        s = Sandbox(self)
        (s.t / "pve/storage.cfg").write_text(STORAGE_CFG + "\nzfspool: tank-zfs\n\tpool tank/vms\n\tcontent images\n")
        s.vm(777, TARGET_CONF.replace("local-zfs:vm-777-disk-1", "tank-zfs:vm-777-disk-1"), {})
        s.ds_full("tank/vms/vm-777-disk-1").write_text("WIN-on-tank")
        r = s.run(*into("--dry-run", "--config", "backup"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("-> tank-zfs:vm-777-disk-1 (tank/vms/vm-777-disk-1)", r.stdout)
        sha = re.search(r"approval sha256: ([0-9a-f]{64})", r.stdout).group(1)
        r = s.run(*into("--expect-sha256", sha, "--config", "backup"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(s.ds_full("tank/vms/vm-777-disk-1").read_text(), "WINDOWS-of-500")
        self.assertEqual(s.ds("rpool/data/vm-777-disk-1").read_text(), "WIN-new")   # untouched
        conf = dict(l.split(": ", 1) for l in s.conf().splitlines())
        self.assertTrue(conf["scsi0"].startswith("tank-zfs:vm-777-disk-1,"), conf["scsi0"])

    def test_config_backup_never_keeps_the_backup_storage_prefix(self):
        s = Sandbox(self)
        folder = "20261126_060953_0000050-AX102_500_MT-oldpool"
        conf = (BACKUP_CONF.replace("local-zfs:", "old-zfs:")
                + "unused0: old-zfs:vm-500-disk-3\nlock: backup\n")
        s.backup(folder, conf, STREAMS)
        base = [folder, "--into", "777", "--expect-server", SID]
        r = s.run(*base, "--dry-run", "--config", "backup")
        self.assertEqual(r.returncode, 0, r.stderr)
        sha = re.search(r"approval sha256: ([0-9a-f]{64})", r.stdout).group(1)
        r = s.run(*base, "--expect-sha256", sha, "--config", "backup")
        self.assertEqual(r.returncode, 0, r.stderr)
        out = s.conf()
        self.assertNotIn("old-zfs", out)
        self.assertNotIn("unused0", out)
        self.assertNotIn("lock:", out)
        conf = dict(l.split(": ", 1) for l in out.splitlines())
        self.assertEqual(conf["efidisk0"], "local-zfs:vm-777-disk-0,efitype=4m,size=1M")
        self.assertEqual(conf["scsi0"], "local-zfs:vm-777-disk-1,cache=writeback,discard=on,size=45G")
        self.assertEqual(conf["tpmstate0"], "local-zfs:vm-777-disk-2,size=4M,version=v2.0")
        # another key still naming a backup volume -> refuse to write the config
        s = Sandbox(self)
        s.backup(folder, BACKUP_CONF + "virtiofs0: vm-500-disk-0\n", STREAMS)
        r = s.run(*base, "--dry-run", "--config", "backup")      # Codex r9: refused in the dry run
        self.assertEqual(r.returncode, 1)
        self.assertIn("names a backup volume", r.stderr)
        self.assertNotIn("approval sha256", r.stdout)
        self.assertEqual(s.conf(), TARGET_CONF)
        self.assertEqual(s.writes(), [])

    def test_refuses_non_zfspool_storage_and_snapshots(self):
        s = Sandbox(self)
        s.vm(777, TARGET_CONF.replace("local-zfs:vm-777-disk-1", "local:vm-777-disk-1"), {})
        r = s.run(*into("--dry-run"))
        self.assertEqual(r.returncode, 1)
        self.assertIn("not a zfspool", r.stderr)
        s = Sandbox(self)
        s.vm(777, TARGET_CONF + "\n[pre-update]\nscsi0: local-zfs:vm-777-disk-1,size=45G\nsnaptime: 1\n", {})
        r = s.run(*into("--dry-run"))
        self.assertEqual(r.returncode, 1)
        self.assertIn("has snapshots", r.stderr)

    def test_one_servers_query_sees_a_doc_whose_type_flips(self):
        # B is text "777" at the int query and int at the text query: two
        # queries missed it; one `in` query sees both docs
        s = Sandbox(self)
        s.servers = [[SID, {"proxmoxId": 777, "nodeId": NODE}],
                     ["srvALTA9999", {"proxmoxId": "777", "nodeId": NODE}]]
        flipped = s.t / "flip.json"
        flipped.write_text(json.dumps([[SID, {"proxmoxId": 777, "nodeId": NODE}],
                                       ["srvALTA9999", {"proxmoxId": 777, "nodeId": NODE}]]))
        r = s.run(*into("--dry-run"), env={"FAKE_FLIP": str(flipped)})
        self.assertEqual(r.returncode, 1)
        self.assertIn("expected only", r.stderr)
        queries = [json.loads(l) for l in (s.t / "fs.log").read_text().splitlines()]
        self.assertEqual(queries, [["proxmoxId", "in", [777, "777"]]])

    def test_stream_names_must_be_exactly_disk0_to_n_minus_1(self):
        s = Sandbox(self)
        d = s.t / "box" / FOLDER
        (d / "disk1.stream.zst").rename(d / "disk3.stream.zst")        # 0, 2, 3
        import hashlib
        sha = hashlib.sha256(s.conf().encode()).hexdigest()
        for args in (into("--dry-run"), into("--expect-sha256", sha)):
            r = s.run(*args)
            self.assertEqual(r.returncode, 1)
            self.assertIn("are not exactly", r.stderr)
        self._no_disk_writes(s)


class CodexR9(unittest.TestCase):
    """Codex r9: other guests' references, the mapping in the approved sha,
    ZFS snapshots, the final config validated in the dry run, and a run cut
    between steps (state file, exact recipe, --continue-locked)."""

    def _no_disk_writes(self, s):
        self.assertEqual([l for l in s.zlog() if l.startswith(("zfs receive", "zfs rename", "zfs destroy"))], [])

    # -- blocker 2 -------------------------------------------------------------
    def test_a_volume_referenced_by_another_guest_is_refused(self):
        other_node = "0000239-AX162-2-LTD"
        cases = {
            "other vm, same node": (NODE, "qemu-server/900.conf", "scsi1: local-zfs:vm-777-disk-1,size=45G\n"),
            "other node": (other_node, "qemu-server/901.conf", "virtio0: local-zfs:vm-777-disk-0\n"),
            "snapshot section": (NODE, "qemu-server/902.conf",
                                 "cores: 1\n\n[pre]\nscsi0: local-zfs:vm-777-disk-2,size=4M\n"),
            "unused": (NODE, "qemu-server/903.conf", "unused0: local-zfs:vm-777-disk-1\n"),
            "lxc mount point": (NODE, "lxc/904.conf", "mp0: local-zfs:vm-777-disk-1,mp=/data\n"),
            "raw zvol in args": (NODE, "qemu-server/905.conf",
                                 "args: -drive file=/dev/zvol/rpool/data/vm-777-disk-1,if=none\n"),
        }
        for name, (node, rel, conf) in cases.items():
            with self.subTest(name):
                s = Sandbox(self)
                sha = s.sha()
                path = s.t / "pve/nodes" / node / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(conf)
                for args in (into("--dry-run"), into("--expect-sha256", sha)):
                    r = s.run(*args)
                    self.assertEqual(r.returncode, 1, r.stdout)
                    self.assertIn("ALSO referenced by other guest configs", r.stderr)
                    self.assertIn(str(path).replace(str(s.t / "pve"), "/etc/pve"), r.stderr)
                self._no_disk_writes(s)
        # vm-777-disk-10 of another guest is not vm-777-disk-1
        s = Sandbox(self)
        (s.t / "pve/nodes" / NODE / "qemu-server/906.conf").write_text("scsi1: local-zfs:vm-777-disk-10\n")
        self.assertEqual(s.run(*into("--dry-run")).returncode, 0)

    def test_a_reference_appearing_mid_run_stops_before_the_next_disk(self):
        s = Sandbox(self)
        other = s.t / "pve/nodes" / NODE / "qemu-server/900.conf"
        r = s.run(*into("--expect-sha256", s.sha()),
                  env={"FAKE_AFTER_RECEIVE_1": f"echo 'scsi1: local-zfs:vm-777-disk-2' > {other}"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("[disk1] a target volume of VM 777 belongs to another guest", r.stderr)
        self.assertEqual(len([l for l in s.zlog() if l.startswith("zfs receive")]), 1)
        self.assertIn("LEFT LOCKED", r.stderr)

    # -- the mapping is part of the approval ------------------------------------
    def test_storage_mapping_is_in_the_approved_sha(self):
        s = Sandbox(self)
        sha = s.sha()
        for leaf in ("vm-777-disk-0", "vm-777-disk-1", "vm-777-disk-2"):
            s.ds_full(f"tank/vms/{leaf}").write_text("other pool")
        (s.t / "pve/storage.cfg").write_text(STORAGE_CFG.replace("pool rpool/data", "pool tank/vms"))
        r = s.run(*into("--expect-sha256", sha))
        self.assertEqual(r.returncode, 1)
        self.assertIn("is not the one you checked", r.stderr)
        self._no_disk_writes(s)
        # same change while it runs: refused before the next disk
        s = Sandbox(self)
        for leaf in ("vm-777-disk-0", "vm-777-disk-1", "vm-777-disk-2"):
            s.ds_full(f"tank/vms/{leaf}").write_text("other pool")
        swap = STORAGE_CFG.replace("pool rpool/data", "pool tank/vms")
        r = s.run(*into("--expect-sha256", s.sha()),
                  env={"FAKE_AFTER_RECEIVE_1": f"printf '%s' '{swap}' > {s.t}/pve/storage.cfg"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("[disk1] disk mapping of VM 777 changed", r.stderr)
        self.assertEqual(s.ds_full("tank/vms/vm-777-disk-1").read_text(), "other pool")

    def test_old_sha_flag_explains_the_new_one(self):
        s = Sandbox(self)
        r = s.run(*into("--expect-config-sha256", "a" * 64))
        self.assertEqual(r.returncode, 1)
        self.assertIn("replaced by --expect-sha256", r.stderr)
        self.assertEqual(s.zlog(), [])

    # -- ZFS snapshots ----------------------------------------------------------
    def test_zfs_snapshots_are_refused_never_destroyed(self):
        s = Sandbox(self)
        sha = s.sha()
        s.snap("rpool/data/vm-777-disk-1@before-update").write_text("")
        for args in (into("--dry-run"), into("--expect-sha256", sha)):
            r = s.run(*args)
            self.assertEqual(r.returncode, 1)
            self.assertIn("ZFS snapshots on the target disks: rpool/data/vm-777-disk-1@before-update", r.stderr)
        self._no_disk_writes(s)
        self.assertIn("rpool/data/vm-777-disk-1@before-update", s.snaps())
        # one appearing on a disk not yet written: refused before writing it
        s = Sandbox(self)
        r = s.run(*into("--expect-sha256", s.sha()),
                  env={"FAKE_AFTER_RECEIVE_1": f": > {s.snap('rpool/data/vm-777-disk-2@x')}"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("[disk1] ZFS snapshots on the target disks: rpool/data/vm-777-disk-2@x", r.stderr)
        self.assertIn("rpool/data/vm-777-disk-2@x", s.snaps())

    def test_snapshots_the_streams_brought_are_left_and_listed_never_destroyed(self):
        # Codex r11: a name does not prove who made a snapshot: never destroyed
        s = Sandbox(self)
        r = s.run(*into("--expect-sha256", s.sha()))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(s.snaps(), [f"rpool/data/vm-777-disk-{i}@backup" for i in (0, 1, 2)])
        self.assertEqual([l for l in s.zlog() if l.startswith("zfs destroy")], [])
        # Codex r13: the NOTE says what is left (names, sizes) and gives NO deletion recipe
        note = r.stdout.split("NOTE: nothing was destroyed. Left on this node:")[1]
        for i in (0, 1, 2):
            self.assertIn(f"snapshot rpool/data/vm-777-disk-{i}@backup  (0 GiB used)", note)
            self.assertRegex(note, rf"previous disk rpool/data/vm-777-disk-{i}-pre-restore  \(\d+ GiB volsize, \d+ GiB used\)")
        self.assertIn("Do NOT delete any of them without escalating", note)
        self.assertNotIn("destroy", note)
        self.assertNotIn("guid", note)
        # a stream carrying another snapshot name: stops right after that receive,
        # destroys nothing, keeps the lock and prints no destructive recipe
        s = Sandbox(self)
        r = s.run(*into("--expect-sha256", s.sha()), env={"FAKE_STREAM_SNAP": "weekly"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("[disk0] rpool/data/vm-777-disk-0 carries snapshot(s) 'weekly', not exactly the expected @backup", r.stderr)
        self.assertIn("do NOT unlock it: ESCALATE", r.stderr)
        self.assertNotIn("zfs rename", r.stderr)
        self.assertIn("lock: create", s.conf())
        self.assertEqual(s.snaps(), ["rpool/data/vm-777-disk-0@weekly"])
        self.assertEqual([l for l in s.zlog() if l.startswith("zfs destroy")], [])
        self.assertEqual(len([l for l in s.zlog() if l.startswith("zfs receive")]), 1)

    # -- --config backup validated in the dry run -------------------------------
    def test_final_config_is_validated_shown_and_approved_in_the_dry_run(self):
        folder = "20261126_060953_0000050-AX102_500_MT-check"
        base = [folder, "--into", "777", "--expect-server", SID, "--config", "backup"]
        for extra, msg in (("foo: bar\n", "unknown key 'foo'"),
                           ("template: 1\n", "is a TEMPLATE"),
                           ("args: -drive file=/dev/zvol/rpool/data/vm-500-disk-7\n",
                            "references the source VM")):
            with self.subTest(msg):
                s = Sandbox(self)
                s.backup(folder, BACKUP_CONF + extra, STREAMS)
                r = s.run(*base, "--dry-run")
                self.assertEqual(r.returncode, 1)
                self.assertIn(msg, r.stderr)
                self.assertNotIn("approval sha256", r.stdout)
        s = Sandbox(self)
        s.backup(folder, BACKUP_CONF + "vmstate: local-zfs:vm-500-state-suspend-2026\nrunningmachine: pc-q35-9.0\n",
                 STREAMS)
        r = s.run(*base, "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("NOTE: dropped vmstate", r.stdout)
        self.assertIn("NOTE: dropped runningmachine", r.stdout)
        shown = [l[4:] for l in r.stdout.splitlines() if l.startswith("  | ")]
        sha = re.search(r"approval sha256: ([0-9a-f]{64})", r.stdout).group(1)
        # the keep-mode sha does not approve --config backup
        keep = s.run(folder, "--into", "777", "--expect-server", SID, "--dry-run")
        keep_sha = re.search(r"approval sha256: ([0-9a-f]{64})", keep.stdout).group(1)
        self.assertNotEqual(keep_sha, sha)
        r = s.run(*base, "--expect-sha256", keep_sha)
        self.assertEqual(r.returncode, 1)
        self.assertIn("is not the one you checked", r.stderr)
        self._no_disk_writes(s)
        r = s.run(*base, "--expect-sha256", sha)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(s.conf().splitlines(), shown)            # written == shown in the dry run
        self.assertNotIn("vmstate", s.conf())

    # -- section D: a run cut between steps -------------------------------------
    def test_cut_between_rename_and_receive_then_finish_locked(self):
        s = Sandbox(self)
        opts = ("--keep-old-disks", "pre-r9")
        sha = s.sha(*opts)
        r = s.run(*into("--expect-sha256", sha, *opts), env={"FAKE_AFTER_RENAME_2": "kill -9 $SCRIPT_PID"})
        self.assertEqual(r.returncode, -9)
        self.assertIn("lock: create", s.conf())
        self.assertTrue(s.state().exists())
        self.assertFalse(s.ds("rpool/data/vm-777-disk-1").exists())          # renamed away, not received
        self.assertEqual(s.ds("rpool/data/vm-777-disk-1-pre-r9").read_text(), "WIN-new")
        r = s.sh("qm start 777")
        self.assertNotEqual(r.returncode, 0)                                 # still locked
        # a plain dry run diagnoses it (exact datasets) and refuses
        r = s.run(*into("--dry-run", *opts))
        self.assertEqual(r.returncode, 1)
        self.assertIn("LOCKED by an INTERRUPTED restore", r.stdout)
        self.assertRegex(r.stderr, r"disk1 +scsi0 +rpool/data/vm-777-disk-1 +renamed +ABSENT +copy rpool/data/vm-777-disk-1-pre-r9: present")
        self.assertIn("zfs rename rpool/data/vm-777-disk-1-pre-r9 rpool/data/vm-777-disk-1", r.stderr)
        self.assertIn("--continue-locked --expect-sha256 " + sha, r.stderr)
        # continue: same sha, still locked, disk0 not rewritten
        r = s.run(*into("--dry-run", "--continue-locked", *opts))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("approval sha256: " + sha, r.stdout)
        before = len([l for l in s.zlog() if l.startswith("zfs receive")])
        r = s.run(*into("--continue-locked", "--expect-sha256", sha, *opts))
        self.assertEqual(r.returncode, 0, r.stderr)
        recv = [l for l in s.zlog() if l.startswith("zfs receive")][before:]
        self.assertEqual(recv, ["zfs receive rpool/data/vm-777-disk-1", "zfs receive rpool/data/vm-777-disk-2"])
        self.assertNotIn("qm set 777 --lock create", s.zlog()[-20:])
        for i, want in enumerate(STREAMS):
            self.assertEqual(s.ds(f"rpool/data/vm-777-disk-{i}").read_text(), want)
        self.assertEqual(s.ds("rpool/data/vm-777-disk-1-pre-r9").read_text(), "WIN-new")
        self.assertNotIn("lock:", s.conf())
        self.assertTrue(s.state().read_text().startswith("phase\tdone-awaiting-start\n"))   # kept until the VM starts
        self.assertEqual(s.snaps(), [f"rpool/data/vm-777-disk-{i}@backup" for i in (0, 1, 2)])

    def test_cut_after_a_receive_without_copies_then_finish_locked(self):
        s = Sandbox(self)
        sha = s.sha("--config", "backup")
        r = s.run(*into("--expect-sha256", sha, "--config", "backup"),
                  env={"FAKE_AFTER_RECEIVE_2": "kill -9 $SCRIPT_PID"})
        self.assertEqual(r.returncode, -9)
        st = s.state().read_text()
        self.assertIn("disk\t1\tscsi0\trpool/data/vm-777-disk-1\treceiving\tbackup", st)   # registered before the receive; cut before "received"
        # the receive had finished: a NEW dataset exists at the name of a disk
        # still "receiving" -> nobody can tell what it holds: escalate
        r = s.run(*into("--dry-run", "--config", "backup"))
        self.assertEqual(r.returncode, 1)
        self.assertIn("rpool/data/vm-777-disk-1 exists although its receive was cut", r.stderr)
        self.assertIn("do NOT unlock it: ESCALATE", r.stderr)
        self.assertNotIn("qm unlock 777", r.stderr)
        r = s.run(*into("--continue-locked", "--expect-sha256", sha, "--config", "backup"))
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("zfs destroy", "\n".join(s.zlog()))
        # the operator inspects it and moves it aside by hand (nothing destroyed); then it finishes
        self.assertEqual(s.sh("zfs rename rpool/data/vm-777-disk-1 rpool/data/vm-777-disk-1-cut").returncode, 0)
        r = s.run(*into("--continue-locked", "--expect-sha256", sha, "--config", "backup"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(s.ds("rpool/data/vm-777-disk-1").read_text(), "WINDOWS-of-500")
        conf = dict(l.split(": ", 1) for l in s.conf().splitlines())
        self.assertEqual(conf["cores"], "4")
        self.assertNotIn("lock", conf)
        self.assertTrue(s.state().read_text().startswith("phase\tdone-awaiting-start\n"))   # kept until the VM starts

    def test_rollback_recipe_restores_the_previous_set_on_its_exact_pool(self):
        s = Sandbox(self)
        (s.t / "pve/storage.cfg").write_text(STORAGE_CFG + "\nzfspool: tank-zfs\n\tpool tank/vms\n\tcontent images\n")
        s.vm(777, TARGET_CONF.replace("local-zfs:vm-777-disk-1", "tank-zfs:vm-777-disk-1"), {})
        s.ds_full("tank/vms/vm-777-disk-1").write_text("WIN-on-tank")
        s.ds("rpool/data/vm-777-disk-1").unlink()
        opts = ("--keep-old-disks", "pre-r9")
        sha = s.sha(*opts)
        # a receive that FAILS (not a safety check): the only case with a recipe
        # (like zfs: a failed receive leaves no snapshot)
        failed = f"rm -f {s.snap('tank/vms/vm-777-disk-1@backup')} {s.ds_full('tank/vms/vm-777-disk-1')}; exit 1"
        r = s.run(*into("--expect-sha256", sha, *opts), env={"FAKE_AFTER_RECEIVE_2": failed})
        self.assertEqual(r.returncode, 1)
        self.assertIn("[disk1] receive into tank/vms/vm-777-disk-1 failed", r.stderr)
        cmds = [l.split("#")[0].strip() for l in r.stderr.splitlines()
                if l.startswith("       ") and l.strip().startswith(("zfs ", "rm ", "qm unlock"))]
        self.assertEqual(cmds, [
            "zfs rename rpool/data/vm-777-disk-0 rpool/data/vm-777-disk-0-restore-aborted-pre-r9",
            "zfs rename rpool/data/vm-777-disk-0-pre-r9 rpool/data/vm-777-disk-0",
            "zfs rename tank/vms/vm-777-disk-1-pre-r9 tank/vms/vm-777-disk-1",
            "qm unlock 777", f"rm {s.state()}"])
        self.assertNotIn("destroy", r.stderr.replace("nothing destroyed", ""))
        # Codex r12: a support snapshot (@sup-*) made AFTER the diagnosis survives the recipe
        sup = s.snap("rpool/data/vm-777-disk-0@sup-20261203-1")
        sup.write_text("")
        r = s.sh(" && ".join(cmds))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(s.ds("rpool/data/vm-777-disk-0").read_text(), "EFI-new")
        self.assertEqual(s.ds_full("tank/vms/vm-777-disk-1").read_text(), "WIN-on-tank")
        self.assertEqual(s.ds("rpool/data/vm-777-disk-2").read_text(), "TPM-new")
        self.assertEqual(s.conf(), TARGET_CONF.replace("local-zfs:vm-777-disk-1", "tank-zfs:vm-777-disk-1"))
        self.assertEqual(s.ds("rpool/data/vm-777-disk-0-restore-aborted-pre-r9").read_text(), "EFI-of-500")
        self.assertEqual(s.snaps(), ["rpool/data/vm-777-disk-0-restore-aborted-pre-r9@backup",
                                     "rpool/data/vm-777-disk-0-restore-aborted-pre-r9@sup-20261203-1"])
        self.assertEqual([l for l in s.zlog() if l.startswith("zfs destroy")], [])

    def test_continue_needs_the_state_of_the_same_run(self):
        s = Sandbox(self)
        r = s.run(*into("--continue-locked", "--dry-run"))
        self.assertEqual(r.returncode, 1)
        self.assertIn("no state of an interrupted restore", r.stderr)
        sha = s.sha()
        s.run(*into("--expect-sha256", sha), env={"FAKE_AFTER_RECEIVE_1": "kill -9 $SCRIPT_PID"})
        self.assertTrue(s.state().exists())
        r = s.run(*into("--continue-locked", "--dry-run", "--config", "backup"))      # other arguments
        self.assertEqual(r.returncode, 1)
        self.assertIn("ANOTHER interrupted restore", r.stderr)
        # state without our lock: stale, refused (never adopted)
        s.sh("qm unlock 777")
        r = s.run(*into("--dry-run"))
        self.assertEqual(r.returncode, 1)
        self.assertIn("stale state of an interrupted run", r.stderr)


VM749_FOLDER = "20261118_135430_0000240-AX102-3-LTD_749_PLUS-ivan-neuravps-com_reinstall"
# work/ivan749-restore-20261118/report.md: scsi0 = vm-749-disk-0 (90G), EFI and
# TPM = disk-1 / disk-2, NOT in the copy; ONE stream disk0 = scsi0; the copy's
# config.conf is the post-reinstall config; snapshot @prereinstall.
VM749_CONF = textwrap.dedent("""\
    agent: 1
    boot: order=scsi0
    cores: 2
    efidisk0: local-zfs:vm-749-disk-1,efitype=4m,pre-enrolled-keys=1,size=1M
    memory: 6144
    name: PLUS-ivan-neuravps-com
    net0: virtio=BC:24:11:74:90:01,bridge=vmbr0
    scsi0: local-zfs:vm-749-disk-0,cache=writeback,discard=on,iothread=1,size=90G
    smbios1: uuid=74900000-0000-0000-0000-000000000749
    tpmstate0: local-zfs:vm-749-disk-2,size=4M,version=v2.0
    vmgenid: 74900000-1111-0000-0000-000000000749
    """)
SID749 = "srv749ivanplus"


class CodexR10(unittest.TestCase):
    """Codex r10: flock per VMID, only the snapshot registered before each
    receive is destroyed, ownership rechecked before EVERY receive (unsafe ->
    lock kept, no recipe), PARTIAL copies (VM749: one stream, EFI/TPM
    untouched and fingerprinted), the config phase journaled, PVE's strict
    parser in the dry run."""

    def _vm749(self):
        s = Sandbox(self)
        s.vm(749, VM749_CONF, {"vm-749-disk-0": "WIN-after-failed-reinstall",
                               "vm-749-disk-1": "EFI-vars-of-749", "vm-749-disk-2": "TPM-state-of-749"})
        s.backup(VM749_FOLDER, VM749_CONF + "digest: 5555\n", ["WIN-of-749-before-reinstall"])
        s.servers = [[SID749, {"proxmoxId": 749, "nodeId": NODE}]]
        s.reinstall_backups = [["rb749", {"serverId": SID749, "remoteFolder": VM749_FOLDER, "vmid": 749}]]
        return s

    @staticmethod
    def _a749(*extra):
        return [VM749_FOLDER, "--into", "749", "--expect-server", SID749, *extra]

    @staticmethod
    def _sha(r):
        return re.search(r"approval sha256: ([0-9a-f]{64})", r.stdout).group(1)

    def _escalated(self, r, s, vmid=777):
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("do NOT unlock it: ESCALATE", r.stderr)
        self.assertNotIn("ROLL BACK", r.stderr)
        self.assertNotIn("--continue-locked --dry-run", r.stderr)
        self.assertFalse([l for l in r.stderr.splitlines() if l.strip().startswith(("zfs ", "qm unlock"))])
        self.assertIn("lock: create", s.conf(vmid))

    # -- B4: the real VM749 layout ----------------------------------------------
    def test_vm749_partial_copy_writes_only_scsi0(self):
        s = self._vm749()
        efi, tpm = s.ds("rpool/data/vm-749-disk-1"), s.ds("rpool/data/vm-749-disk-2")
        before = {p: (p.read_bytes(), p.stat().st_ino, p.stat().st_mtime_ns) for p in (efi, tpm)}
        # a *_reinstall copy always needs --disks
        r = s.run(*self._a749("--dry-run"))
        self.assertEqual(r.returncode, 1)
        self.assertIn("is a pre-reinstall safety copy", r.stderr)
        self.assertIn("--disks scsi0", r.stderr)
        for bad, msg in ((("--disks", "scsi0", "--config", "backup"), "--config backup is refused"),
                         (("--disks", "scsi0,efidisk0"), "ONE disk key"),
                         (("--disks", "tpmstate0"), "ONE disk key"),
                         (("--disks", "scsi1"), "no such disk key")):
            with self.subTest(bad):
                r = s.run(*self._a749(*bad, "--dry-run"))
                self.assertEqual(r.returncode, 1)
                self.assertIn(msg, r.stderr)
        r = s.run(*self._a749("--disks", "scsi0", "--dry-run"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("scsi0: backup disk0 (vm-749-disk-0) -> local-zfs:vm-749-disk-0", r.stdout)
        self.assertIn("efidisk0: NOT in the copy, left untouched (rpool/data/vm-749-disk-1)", r.stdout)
        self.assertIn("tpmstate0: NOT in the copy, left untouched (rpool/data/vm-749-disk-2)", r.stdout)
        sha = self._sha(r)
        self.assertEqual(s.writes(), [])
        r = s.run(*self._a749("--disks", "scsi0", "--expect-sha256", sha), env={"FAKE_STREAM_SNAP": "prereinstall"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(s.ds("rpool/data/vm-749-disk-0").read_text(), "WIN-of-749-before-reinstall")
        for p, (data, ino, mtime) in before.items():                       # EFI/TPM: byte-identical, same file
            self.assertEqual((p.read_bytes(), p.stat().st_ino, p.stat().st_mtime_ns), (data, ino, mtime), p)
        writes = [l for l in s.writes() if l.startswith("zfs ") and not l.startswith("zfs set")]
        self.assertEqual(writes, ["zfs rename rpool/data/vm-749-disk-0 rpool/data/vm-749-disk-0-pre-restore",
                                  "zfs receive rpool/data/vm-749-disk-0"])   # kept aside, NEW dataset, nothing destroyed
        self.assertEqual(s.ds("rpool/data/vm-749-disk-0-pre-restore").read_text(), "WIN-after-failed-reinstall")
        self.assertFalse([l for l in s.zlog() if ("vm-749-disk-1" in l or "vm-749-disk-2" in l)
                          and not l.startswith("zfs get")])
        self.assertEqual(s.conf(749), VM749_CONF)                           # config untouched, unlocked
        self.assertEqual(s.snaps(), ["rpool/data/vm-749-disk-0@prereinstall"])
        self.assertIn("snapshot rpool/data/vm-749-disk-0@prereinstall  (0 GiB used)", r.stdout)
        self.assertIn("previous disk rpool/data/vm-749-disk-0-pre-restore  (1 GiB volsize", r.stdout)
        self.assertNotIn("zfs destroy", r.stdout)
        self.assertTrue(s.state(749).read_text().startswith("phase\tdone-awaiting-start\n"))

    def test_untouched_disk_changing_is_refused(self):
        # after the dry run: the approval no longer matches, nothing written
        s = self._vm749()
        sha = self._sha(s.run(*self._a749("--disks", "scsi0", "--dry-run")))
        s.ds("rpool/data/vm-749-disk-2").write_text("TPM-rewritten-by-someone")
        r = s.run(*self._a749("--disks", "scsi0", "--expect-sha256", sha), env={"FAKE_STREAM_SNAP": "prereinstall"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("is not the one you checked", r.stderr)
        self.assertEqual(s.writes(), [])
        # during the run (after scsi0 was written): unsafe, lock kept, nothing destroyed
        s = self._vm749()
        sha = self._sha(s.run(*self._a749("--disks", "scsi0", "--dry-run")))
        efi = s.ds("rpool/data/vm-749-disk-1")
        r = s.run(*self._a749("--disks", "scsi0", "--expect-sha256", sha),
                  env={"FAKE_STREAM_SNAP": "prereinstall", "FAKE_AFTER_RECEIVE_1": f"echo changed-EFI > {efi}"})
        self._escalated(r, s, 749)
        self.assertIn("a disk this restore does not write CHANGED", r.stderr)
        self.assertEqual(s.snaps(), ["rpool/data/vm-749-disk-0@prereinstall"])

    # -- B1: one run per VMID ---------------------------------------------------
    def test_a_second_run_while_one_is_alive_touches_nothing(self):
        s = Sandbox(self)
        sha = s.sha()
        args = " ".join(into("--expect-sha256", sha))
        hook = (f"bash {SCRIPT} {args} >{s.t}/second.out 2>&1; echo $? >{s.t}/second.rc; "
                f"bash {SCRIPT} {' '.join(into('--continue-locked', '--dry-run'))} >{s.t}/third.out 2>&1; "
                f"echo $? >{s.t}/third.rc; true")
        r = s.run(*into("--expect-sha256", sha), env={"FAKE_AFTER_RECEIVE_1": hook})
        self.assertEqual(r.returncode, 0, r.stderr)
        for name in ("second", "third"):
            self.assertEqual((s.t / f"{name}.rc").read_text().strip(), "1")
            self.assertIn("another restore of VM 777 is RUNNING", (s.t / f"{name}.out").read_text())
        log = s.zlog()
        self.assertEqual(len([l for l in log if l.startswith("zfs receive")]), 3)
        self.assertEqual([l for l in log if l.startswith("qm unlock")], ["qm unlock 777"])   # only the first's
        self.assertEqual([l for l in log if l.startswith("qm set")], ["qm set 777 --lock create"])
        for i, want in enumerate(STREAMS):
            self.assertEqual(s.ds(f"rpool/data/vm-777-disk-{i}").read_text(), want)
        self.assertNotIn("lock:", s.conf())
        self.assertTrue(s.state().read_text().startswith("phase\tdone-awaiting-start\n"))   # kept until the VM starts

    # -- B2: snapshots ------------------------------------------------------------
    def test_a_foreign_snapshot_mid_run_is_never_destroyed(self):
        for hook_at, where in (("FAKE_AFTER_RECEIVE_2", "[disk2]"), ("FAKE_AFTER_RECEIVE_3", "[verify]")):
            with self.subTest(hook_at):
                s = Sandbox(self)
                nightly = s.snap("rpool/data/vm-777-disk-0@backup-nightly")      # same PREFIX as ours
                r = s.run(*into("--expect-sha256", s.sha()), env={hook_at: f": > {nightly}"})
                self._escalated(r, s)
                self.assertIn(where, r.stderr)
                self.assertIn("rpool/data/vm-777-disk-0@backup-nightly", r.stderr)
                self.assertIn("rpool/data/vm-777-disk-0@backup-nightly", s.snaps())
                self.assertEqual([l for l in s.zlog() if l.startswith("zfs destroy")], [])

    def test_snapshot_list_error_in_the_dry_run_gives_no_sha(self):
        s = Sandbox(self)
        r = s.run(*into("--dry-run"), env={"FAKE_SNAPLIST_FAIL": "1"})
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn("approval sha256", r.stdout)
        self.assertIn("snapshots", r.stderr)
        self.assertEqual(s.writes(), [])

    # -- B3: ownership right before every receive ---------------------------------
    def test_a_reference_added_after_the_rename_stops_before_the_receive(self):
        s = Sandbox(self)
        opts = ("--keep-old-disks", "pre-r10")
        other = s.t / "pve/nodes" / NODE / "qemu-server/900.conf"
        r = s.run(*into("--expect-sha256", s.sha(*opts), *opts),
                  env={"FAKE_AFTER_RENAME_2": f"echo 'scsi1: local-zfs:vm-777-disk-1' > {other}"})
        self._escalated(r, s)
        self.assertIn("[pre-receive disk1]", r.stderr)
        self.assertIn("ALSO referenced by other guest configs", r.stderr)
        self.assertEqual([l for l in s.zlog() if l.startswith("zfs receive")],
                         ["zfs receive rpool/data/vm-777-disk-0"])          # disk1 never received
        self.assertEqual(s.ds("rpool/data/vm-777-disk-1-pre-r10").read_text(), "WIN-new")

    def test_ownership_failing_mid_run_keeps_the_lock_without_a_recipe(self):
        s = Sandbox(self)
        opts = ("--keep-old-disks", "pre-r10")
        other = json.dumps([["srvALTA9999", {"proxmoxId": 777, "nodeId": NODE}]])
        r = s.run(*into("--expect-sha256", s.sha(*opts), *opts),
                  env={"FAKE_AFTER_RECEIVE_1": f"echo '{other}' > {s.t}/servers.json"})
        self._escalated(r, s)
        self.assertIn("[disk1] servers doc", r.stderr)

    # -- B5: the config phase is journaled ----------------------------------------
    def test_cut_after_installing_the_config_finishes_with_continue_locked(self):
        s = Sandbox(self)
        sha = s.sha("--config", "backup")
        r = s.run(*into("--expect-sha256", sha, "--config", "backup"), env={"FAKE_UNLOCK_FAIL": "1"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("finish with --continue-locked", r.stderr)
        self.assertIn("no roll back: the config phase started (installed", r.stderr)
        self.assertNotIn("ROLL BACK", r.stderr)
        conf = dict(l.split(": ", 1) for l in s.conf().splitlines())
        self.assertEqual((conf["cores"], conf["lock"]), ("4", "create"))      # backup config, still locked
        self.assertIn("config\tinstalled", s.state().read_text())
        self.assertTrue((s.t / "state/777.conf.before").exists())
        r = s.run(*into("--continue-locked", "--dry-run", "--config", "backup"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self._sha(r), sha)                                    # the same approval
        n_recv = len([l for l in s.zlog() if l.startswith("zfs receive")])
        r = s.run(*into("--continue-locked", "--expect-sha256", sha, "--config", "backup"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("only the unlock is left", r.stdout)
        self.assertEqual(len([l for l in s.zlog() if l.startswith("zfs receive")]), n_recv)
        conf = dict(l.split(": ", 1) for l in s.conf().splitlines())
        self.assertEqual(conf["cores"], "4")
        self.assertNotIn("lock", conf)
        self.assertTrue(s.state().read_text().startswith("phase\tdone-awaiting-start\n"))   # kept until the VM starts
        self.assertFalse((s.t / "state/777.conf.before").exists())
        kept = list((s.t / "keep").glob("restore-777-*.conf.before"))            # the VM's previous config
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0].read_text(), TARGET_CONF)

    # -- B6: values, through PVE's parser -------------------------------------------
    def test_dry_run_rejects_invalid_values_with_the_pve_parser(self):
        folder = "20261126_060953_0000050-AX102_500_MT-badvalue"
        s = Sandbox(self)
        s.backup(folder, BACKUP_CONF.replace("cores: 4", "cores: invalid"), STREAMS)
        r = s.run(folder, "--into", "777", "--expect-server", SID, "--config", "backup", "--dry-run")
        self.assertEqual(r.returncode, 1)
        self.assertIn("type check ('integer') failed - got 'invalid'", r.stderr)
        self.assertNotIn("approval sha256", r.stdout)
        self.assertEqual(s.writes(), [])


class CodexR11(unittest.TestCase):
    """Codex r11 repros: --disks only for reinstall copies (primary disk,
    one stream); snapshots never destroyed; the WHOLE check before every
    receive (owner, mapping, pool) -> unsafe, never a recipe; fingerprint
    fails closed and follows the current paths; only OUR lock is released."""

    _vm749 = CodexR10._vm749
    _a749 = staticmethod(CodexR10._a749)
    _sha = staticmethod(CodexR10._sha)
    _escalated = CodexR10._escalated

    def test_truncated_full_backup_never_passes_as_a_partial_copy(self):
        # Codex: a full 3-disk backup with only disk0 (= EFI) left
        s = Sandbox(self)
        (s.t / "box" / FOLDER / "disk1.stream.zst").unlink()
        (s.t / "box" / FOLDER / "disk2.stream.zst").unlink()
        r = s.run(*into("--disks", "scsi0", "--dry-run"))
        self.assertEqual(r.returncode, 1)
        self.assertIn("--disks is only for a pre-reinstall safety copy", r.stderr)
        self.assertNotIn("approval sha256", r.stdout)
        r = s.run(*into("--dry-run"))
        self.assertEqual(r.returncode, 1)
        self.assertIn("Backup incomplete or mismatched", r.stderr)
        self.assertNotIn("--disks", r.stderr)
        self.assertEqual(s.writes(), [])
        self.assertEqual(s.ds("rpool/data/vm-777-disk-1").read_text(), "WIN-new")

    def test_disks_must_be_the_copys_primary_disk_and_one_stream(self):
        s = self._vm749()
        conf = VM749_CONF + "scsi1: local-zfs:vm-749-disk-3,size=10G\n"
        s.vm(749, conf, {"vm-749-disk-3": "DATA"})
        s.backup(VM749_FOLDER, conf, ["WIN-of-749-before-reinstall"])
        r = s.run(*self._a749("--disks", "scsi1", "--dry-run"))
        self.assertEqual(r.returncode, 1)
        self.assertIn("holds the PRIMARY disk, which in its config is 'scsi0'", r.stderr)
        # a reinstall copy with a 2nd stream is not what the producer writes
        (s.t / "box" / VM749_FOLDER / "disk1.stream.zst").write_text("x")
        r = s.run(*self._a749("--disks", "scsi0", "--dry-run"))
        self.assertEqual(r.returncode, 1)
        self.assertIn("are not exactly", r.stderr)
        self.assertEqual(s.writes(), [])

    def test_a_snapshot_replaced_under_our_name_is_caught_by_its_guid(self):
        # our disk0@backup replaced by another @backup (another producer) while
        # disk1 is received: the recorded guid differs -> unsafe, nothing destroyed
        s = Sandbox(self)
        sha = s.sha()
        ours = s.snap("rpool/data/vm-777-disk-0@backup")
        r = s.run(*into("--expect-sha256", sha),
                  env={"FAKE_AFTER_RECEIVE_2": f"rm -f {ours}; : > {ours}.new; mv {ours}.new {ours}"})
        self._escalated(r, s)
        self.assertIn("rpool/data/vm-777-disk-0@backup is not the snapshot this run received", r.stderr)
        for args in (into("--dry-run"), into("--continue-locked", "--expect-sha256", sha)):
            r = s.run(*args)
            self.assertEqual(r.returncode, 1)
            self.assertIn("is not the snapshot this run received", r.stderr)
        self.assertTrue(ours.exists())
        self.assertEqual([l for l in s.zlog() if l.startswith("zfs destroy")], [])

    def test_received_is_not_verified(self):
        # Codex r12: the producer retires @backup between the receive and the
        # check: unsafe; --continue-locked re-verifies (never trusts "received")
        s = Sandbox(self)
        sha = s.sha()
        ours = s.snap("rpool/data/vm-777-disk-0@backup")
        r = s.run(*into("--expect-sha256", sha), env={"FAKE_AFTER_RECEIVE_1": f"rm -f {ours}"})
        self._escalated(r, s)
        self.assertIn("not exactly the expected @backup", r.stderr)
        self.assertIn("disk\t0\tefidisk0\trpool/data/vm-777-disk-0\treceived\t", s.state().read_text())
        r = s.run(*into("--continue-locked", "--expect-sha256", sha))
        self.assertEqual(r.returncode, 1)
        self.assertIn("received by the interrupted run but NOT verified", r.stdout)
        self.assertIn("not exactly the expected @backup", r.stderr)
        self.assertIn("lock: create", s.conf())
        self.assertNotIn("guid", r.stdout.split("NOTE")[-1] if "NOTE" in r.stdout else "")
        self.assertEqual([l for l in s.zlog() if l.startswith("qm unlock")], [])

    def test_names_the_old_disk_or_a_roll_back_would_take_are_refused_up_front(self):
        for name in ("rpool/data/vm-777-disk-1-pre-restore", "rpool/data/vm-777-disk-1-restore-aborted-pre-restore"):
            s = Sandbox(self)
            s.ds_full(name).write_text("someone-else")
            r = s.run(*into("--dry-run"))
            self.assertEqual(r.returncode, 1)
            self.assertIn(f"{name} already exists", r.stderr)
            self.assertIn("pass another --keep-old-disks", r.stderr)
            self.assertNotIn("approval sha256", r.stdout)
            self.assertEqual(s.writes(), [])

    def test_not_enough_space_is_refused_with_the_numbers(self):
        s = Sandbox(self)
        r = s.run(*into("--dry-run"), env={"FAKE_AVAIL": str(10 * 2**30)})   # 10 GiB free, 45G disk
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertRegex(r.stderr, r"NOT ENOUGH space on rpool/data: up to 4\d GiB needed .* 10 GiB available")
        self.assertNotIn("approval sha256", r.stdout)
        self.assertEqual(s.writes(), [])
        r = s.run(*into("--dry-run"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("space on rpool/data: up to 47 GiB needed", r.stdout)   # 45G+1M+4M, +3 %, rounded up
        self.assertIn("pool rpool 10% -> up to 11% after", r.stdout)

    def test_a_restore_that_would_leave_the_pool_above_85_percent_is_refused(self):
        s = Sandbox(self)
        tib = 2 ** 40
        r = s.run(*into("--dry-run"), env={"FAKE_POOL_SIZE": str(tib), "FAKE_POOL_ALLOC": str(int(tib * 0.825))})
        self.assertEqual(r.returncode, 1)
        self.assertIn("pool rpool 83% -> up to 88% after", r.stderr)          # rounded UP
        self.assertIn("limit 85%", r.stderr)
        self.assertNotIn("approval sha256", r.stdout)
        self.assertEqual(s.writes(), [])
        r = s.run(*into("--dry-run"), env={"FAKE_POOL_SIZE": str(tib), "FAKE_POOL_ALLOC": str(int(tib * 0.80))})
        self.assertEqual(r.returncode, 0, r.stderr)
        r = s.run(*into("--dry-run"), env={"FAKE_POOL_SIZE": "0"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("cannot read the size of pool rpool", r.stderr)

    def test_owner_or_pool_changing_after_the_rename_stops_before_the_receive(self):
        other = json.dumps([["srvALTA9999", {"proxmoxId": 777, "nodeId": NODE}]])
        for name, hook, msg in (
                ("owner", "echo '{other}' > {t}/servers.json", "servers doc"),
                ("pool", "sed -i 's#pool rpool/data#pool tank/data#' {t}/pve/storage.cfg",
                 "A safety check failed: [pre-receive disk0] disk mapping of VM 777 changed")):
            with self.subTest(name):
                s = Sandbox(self)
                for i in (0, 1, 2):                      # the new pool resolves: a real remap
                    s.ds(f"tank/data/vm-777-disk-{i}").write_text("other")
                opts = ("--keep-old-disks", "pre-r11")
                r = s.run(*into("--expect-sha256", s.sha(*opts), *opts),
                          env={"FAKE_AFTER_RENAME_1": hook.format(other=other, t=s.t)})
                self._escalated(r, s)
                self.assertIn("[pre-receive disk0]", r.stderr)
                self.assertIn(msg, r.stderr)
                self.assertEqual([l for l in s.zlog() if l.startswith("zfs receive")], [])
                self.assertEqual(s.ds("rpool/data/vm-777-disk-0-pre-r11").read_text(), "EFI-new")

    def test_the_fingerprint_fails_closed(self):
        # unreadable in the dry run: no sha
        for env in ({"RESTORE_ZVOL_DEV_ROOT": "/nonexistent"}, {"FAKE_ZFS_GET_FAIL": "1"}):
            with self.subTest(env):
                s = self._vm749()
                r = s.run(*self._a749("--disks", "scsi0", "--dry-run"), env=env)
                self.assertNotEqual(r.returncode, 0)
                self.assertNotIn("approval sha256", r.stdout)
        # unreadable during the run: unsafe, locked
        s = self._vm749()
        sha = self._sha(s.run(*self._a749("--disks", "scsi0", "--dry-run")))
        flag = s.t / "zfs-get-fails"
        r = s.run(*self._a749("--disks", "scsi0", "--expect-sha256", sha),
                  env={"FAKE_STREAM_SNAP": "prereinstall", "FAKE_ZFS_GET_FAIL_FILE": str(flag),
                       "FAKE_AFTER_RECEIVE_1": f": > {flag}"})
        self._escalated(r, s, 749)
        self.assertIn("cannot fingerprint", r.stderr)

    def test_the_fingerprint_follows_the_current_path_of_efi(self):
        # Codex: EFI moved to another pool after scsi0 was written
        s = self._vm749()
        (s.t / "pve/storage.cfg").write_text(STORAGE_CFG + "\nzfspool: efi-zfs\n\tpool tank/efi\n\tcontent images\n")
        s.vm(749, VM749_CONF.replace("local-zfs:vm-749-disk-1", "efi-zfs:vm-749-disk-1"), {})
        s.ds("tank/efi/vm-749-disk-1").write_text("EFI-vars-of-749")
        s.ds("tank/efi2/vm-749-disk-1").write_text("EFI-vars-of-749")
        sha = self._sha(s.run(*self._a749("--disks", "scsi0", "--dry-run")))
        hook = f"sed -i 's#pool tank/efi$#pool tank/efi2#' {s.t}/pve/storage.cfg"
        r = s.run(*self._a749("--disks", "scsi0", "--expect-sha256", sha),
                  env={"FAKE_STREAM_SNAP": "prereinstall", "FAKE_AFTER_RECEIVE_1": hook})
        self._escalated(r, s, 749)
        self.assertIn("a disk this restore does not write CHANGED", r.stderr)
        self.assertIn("tank/efi2/vm-749-disk-1", r.stderr)

    def test_written_alone_changing_is_not_a_change(self):
        # Codex: `written` moves with host snapshots, content intact -> no false UNSAFE
        s = self._vm749()
        sha = self._sha(s.run(*self._a749("--disks", "scsi0", "--dry-run")))
        efi = s.ds("rpool/data/vm-749-disk-1")
        r = s.run(*self._a749("--disks", "scsi0", "--expect-sha256", sha),
                  env={"FAKE_STREAM_SNAP": "prereinstall", "FAKE_AFTER_RECEIVE_1": f"touch -d 2001-01-01 {efi}"})
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_a_lock_that_is_no_longer_ours_is_never_released(self):
        # Codex: lock:create replaced by lock:backup right after our qm set
        s = Sandbox(self)
        conf = s.t / "pve/nodes" / NODE / "qemu-server/777.conf"
        r = s.run(*into("--expect-sha256", s.sha()),
                  env={"FAKE_AFTER_LOCK": f"sed -i 's/^lock: create/lock: backup/' {conf}"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("is not this run's any more (lock: backup): NOT touched", r.stderr)
        self.assertIn("lock: backup", s.conf())
        self.assertEqual([l for l in s.zlog() if l.startswith("qm unlock")], [])
        self.assertEqual([l for l in s.zlog() if l.startswith("zfs receive")], [])
        # our own lock, nothing written, a check failing: released as before
        s = Sandbox(self)
        sha = s.sha()
        r = s.run(*into("--expect-sha256", sha), env={"FAKE_RUNNING_AFTER_LOCK": "1"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("released (nothing was written)", r.stderr)
        self.assertNotIn("lock:", s.conf())


TIB = 2 ** 40


def _need_777():
    """The estimate the script makes for the 777 fixture: size= of each key, +3 % rounded up."""
    total = 0
    for w in (2 ** 20, 45 * 2 ** 30, 4 * 2 ** 20):
        total += w + -(-w * 3 // 100)
    return total


class CodexR13(unittest.TestCase):
    """Codex r13: journal before the lock, space rounded up / from the stream /
    on resume, a guard while receiving, done-awaiting-start, no deletion recipe."""

    def test_a_cut_right_after_qm_set_leaves_lock_and_journal_together(self):
        s = Sandbox(self)
        sha = s.sha()
        r = s.run(*into("--expect-sha256", sha), env={"FAKE_AFTER_LOCK": "kill -9 $SCRIPT_PID"})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("lock: create", s.conf())
        self.assertTrue(s.state().read_text().startswith("phase\tlocking\n"))   # never a lock without journal
        self.assertFalse([w for w in s.writes() if w.startswith("zfs ") and not w.startswith("zfs set")])
        # diagnosis: nothing written -> the way back is unlock, THEN the journal
        r = s.run(*into("--dry-run"))
        self.assertEqual(r.returncode, 1)
        cmds = [l.strip().split("  #")[0].strip() for l in r.stderr.splitlines()
                if l.strip().startswith(("zfs ", "rm ", "qm unlock"))]
        self.assertEqual(cmds, ["qm unlock 777", f"rm {s.state()}"])
        # or finish it, still locked
        r = s.run(*into("--continue-locked", "--dry-run"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"approval sha256: {sha}", r.stdout)
        r = s.run(*into("--continue-locked", "--expect-sha256", sha))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("lock:", s.conf())
        for i, want in enumerate(STREAMS):
            self.assertEqual(s.ds(f"rpool/data/vm-777-disk-{i}").read_text(), want)

    def test_a_journal_of_a_run_that_died_before_locking_is_replaced(self):
        s = Sandbox(self)
        sha = s.sha()
        r = s.run(*into("--expect-sha256", sha), env={"FAKE_AFTER_LOCK": "kill -9 $SCRIPT_PID"})
        self.assertNotEqual(r.returncode, 0, r.stdout)
        self.assertEqual(s.sh("qm unlock 777").returncode, 0)     # as if the lock never landed
        r = s.run(*into("--expect-sha256", sha))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("died BEFORE locking the VM (nothing was written); this run replaces it", r.stdout)

    def test_a_finished_restore_keeps_its_journal_until_the_start(self):
        s = Sandbox(self)
        r = s.run(*into("--expect-sha256", s.sha()))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(s.state().read_text().startswith("phase\tdone-awaiting-start\n"))
        self.assertIn(f"qm start 777 && rm -f {s.state()}", r.stdout)
        self.assertNotIn("lock:", s.conf())
        r = s.run(*into("--continue-locked", "--dry-run"))
        self.assertEqual(r.returncode, 1)
        self.assertIn("no state of an interrupted restore", r.stderr)
        r = s.run(*into("--dry-run"))                             # a new restore, same suffix: refused
        self.assertEqual(r.returncode, 1)
        self.assertIn("vm-777-disk-0-pre-restore already exists", r.stderr)
        for x in (s.t / "zsnap").iterdir():                       # (cleanup by the operator, after escalating)
            x.unlink()
        r = s.run(*into("--keep-old-disks", "second", "--dry-run"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("FINISHED restore awaiting its first start; this run replaces it", r.stdout)

    def test_85_73_percent_is_rounded_up_and_refused(self):
        s = Sandbox(self)
        alloc = int(TIB * 0.8573) - _need_777()
        r = s.run(*into("--dry-run"), env={"FAKE_POOL_SIZE": str(TIB), "FAKE_POOL_ALLOC": str(alloc)})
        self.assertEqual(r.returncode, 1)
        self.assertIn("-> up to 86% after (limit 85%", r.stderr)
        self.assertNotIn("approval sha256", r.stdout)
        alloc = int(TIB * 0.8499) - _need_777()
        r = s.run(*into("--dry-run"), env={"FAKE_POOL_SIZE": str(TIB), "FAKE_POOL_ALLOC": str(alloc)})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("-> up to 85% after", r.stdout)

    def test_a_reinstall_copy_is_sized_by_its_stream_not_the_new_config(self):
        s = CodexR10._vm749(self)
        pool = {"FAKE_POOL_SIZE": str(TIB), "FAKE_POOL_ALLOC": str(int(TIB * 0.70))}
        r = s.run(*CodexR10._a749("--disks", "scsi0", "--dry-run"), env=pool)
        self.assertEqual(r.returncode, 0, r.stderr)                 # size=90G: 70% -> 80%
        stream = s.t / "box" / VM749_FOLDER / "disk0.stream.zst"
        with open(stream, "r+b") as fh:                             # the old disk was bigger: 200 GiB stream
            fh.truncate(200 * 2 ** 30)
        r = s.run(*CodexR10._a749("--disks", "scsi0", "--dry-run"), env=pool)
        self.assertEqual(r.returncode, 1)
        self.assertIn("up to 206 GiB needed", r.stderr)
        self.assertIn("pool rpool 70% -> up to 91% after (limit 85%", r.stderr)
        self.assertNotIn("approval sha256", r.stdout)
        self.assertEqual(s.writes(), [])

    def test_a_resume_rechecks_the_space(self):
        s = Sandbox(self)
        sha = s.sha()
        r = s.run(*into("--expect-sha256", sha), env={"FAKE_AFTER_RENAME_2": "kill -9 $SCRIPT_PID"})
        self.assertNotEqual(r.returncode, 0)                        # disk0 verified, disk1 renamed
        full = {"FAKE_POOL_SIZE": str(TIB), "FAKE_POOL_ALLOC": str(int(TIB * 0.91))}
        for args in (into("--continue-locked", "--dry-run"), into("--continue-locked", "--expect-sha256", sha)):
            r = s.run(*args, env=full)
            self.assertEqual(r.returncode, 1)
            self.assertIn("NOT ENOUGH space on rpool/data", r.stderr)
            self.assertIn("pool rpool 91% ->", r.stderr)
            self.assertNotIn("approval sha256", r.stdout)
        self.assertEqual(len([l for l in s.zlog() if l.startswith("zfs receive")]), 1)
        self.assertIn("lock: create", s.conf())
        r = s.run(*into("--continue-locked", "--expect-sha256", sha))   # space freed: it finishes
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_the_receive_guard_stops_a_receive_that_fills_the_pool(self):
        s = Sandbox(self)
        sha = s.sha()
        f = s.t / "alloc"
        env = {"FAKE_POOL_SIZE": str(TIB), "FAKE_POOL_ALLOC": str(int(TIB * 0.50)), "FAKE_POOL_ALLOC_FILE": str(f),
               "FAKE_BEFORE_RECEIVE_2": f"echo {int(TIB * 0.90)} > {f}; sleep 3"}
        r = s.run(*into("--expect-sha256", sha), env=env)
        self.assertEqual(r.returncode, 1)
        self.assertIn("receive into rpool/data/vm-777-disk-1 STOPPED: pool rpool reached 90% (limit 85%)", r.stderr)
        self.assertIn("LEFT LOCKED", r.stderr)
        self.assertIn("lock: create", s.conf())
        self.assertIn("disk\t1\tscsi0\trpool/data/vm-777-disk-1\treceiving\t", s.state().read_text())
        self.assertFalse(s.ds_full("rpool/data/vm-777-disk-1").exists())     # a stopped receive leaves nothing
        self.assertEqual(s.ds("rpool/data/vm-777-disk-1-pre-restore").read_text(), "WIN-new")
        f.write_text(str(int(TIB * 0.50)))
        r = s.run(*into("--continue-locked", "--expect-sha256", sha), env={"FAKE_POOL_SIZE": str(TIB), "FAKE_POOL_ALLOC_FILE": str(f)})
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_releasing_before_writing_unlocks_first_and_keeps_the_journal_if_that_fails(self):
        s = Sandbox(self)
        r = s.run(*into("--expect-sha256", s.sha()), env={"FAKE_RUNNING_AFTER_LOCK": "1", "FAKE_UNLOCK_FAIL": "1"})
        self.assertEqual(r.returncode, 1)
        self.assertIn(f"run 'qm unlock 777', THEN 'rm {s.state()}'", r.stderr)
        self.assertIn("lock: create", s.conf())
        self.assertTrue(s.state().exists())                         # lock and journal stay together


class CodexR14(unittest.TestCase):
    """Codex r14: a partial copy only into its own VM; the pool read once more
    after each receive (not accepted above 85 %), the guard fails closed, the
    receive dies with the script, and the guard touches the journal."""

    def test_a_partial_copy_of_another_vm_is_refused_before_anything(self):
        s = CodexR10._vm749(self)
        f748 = VM749_FOLDER.replace("_749_", "_748_")
        s.backup(f748, VM749_CONF.replace("vm-749-", "vm-748-") + "digest: 4444\n", ["WIN-of-748"])
        for extra in (("--dry-run",), ("--expect-sha256", "0" * 64)):
            r = s.run(f748, "--into", "749", "--expect-server", SID749, "--disks", "scsi0", *extra)
            self.assertEqual(r.returncode, 1, r.stdout)
            self.assertIn("this pre-reinstall copy is of VM 748", r.stderr)
            self.assertIn("not of VM 749", r.stderr)
            self.assertIn("ESCALATE (runbook E)", r.stderr)
            self.assertNotIn("approval sha256", r.stdout)
        self.assertEqual(s.writes(), [])
        self.assertNotIn("lock:", s.conf(749))
        self.assertFalse(s.state(749).exists())
        self.assertEqual(s.ds("rpool/data/vm-749-disk-0").read_text(), "WIN-after-failed-reinstall")
        r = s.run(*CodexR10._a749("--disks", "scsi0", "--dry-run"))     # its own copy still passes
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_a_receive_that_ends_above_the_line_is_not_accepted(self):
        s = Sandbox(self)
        sha = s.sha()
        f = s.t / "alloc"
        f.write_text(str(int(TIB * 0.50)))
        env = {"FAKE_POOL_SIZE": str(TIB), "FAKE_POOL_ALLOC_FILE": str(f), "RESTORE_POOL_POLL_S": "2",
               "FAKE_AFTER_RECEIVE_3": f"echo {int(TIB * 0.90)} > {f}"}   # the LAST disk; the guard never sees it
        r = s.run(*into("--expect-sha256", sha), env=env)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("received into rpool/data/vm-777-disk-2, but pool rpool is now at 90% (limit 85%): "
                      "the disk is NOT accepted and the VM stays locked", r.stderr)
        st = s.state().read_text()
        self.assertTrue(st.startswith("phase\tpool-full\n"), st)
        self.assertRegex(st, r"disk\t2\t\w+\trpool/data/vm-777-disk-2\treceived\t")   # not verified
        self.assertIn("lock: create", s.conf())
        r = s.run(*into("--continue-locked", "--expect-sha256", sha), env=env)          # still full
        self.assertEqual(r.returncode, 1)
        self.assertIn("pool rpool is at 90% (limit 85%): the interrupted restore of VM 777 is not resumed", r.stderr)
        self.assertIn("\treceived\t", s.state().read_text())
        f.write_text(str(int(TIB * 0.50)))
        r = s.run(*into("--continue-locked", "--expect-sha256", sha), env={**env, "FAKE_AFTER_RECEIVE_3": ""})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("lock:", s.conf())

    def test_an_unreadable_pool_stops_the_receive(self):
        s = Sandbox(self)
        sha = s.sha()
        f = s.t / "alloc"
        env = {"FAKE_POOL_SIZE": str(TIB), "FAKE_POOL_ALLOC": str(int(TIB * 0.50)), "FAKE_POOL_ALLOC_FILE": str(f),
               "FAKE_BEFORE_RECEIVE_2": f"echo unreadable > {f}; sleep 3"}
        r = s.run(*into("--expect-sha256", sha), env=env)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("receive into rpool/data/vm-777-disk-1 STOPPED: the usage of pool rpool could not be read (fail closed)", r.stderr)
        self.assertFalse(s.ds_full("rpool/data/vm-777-disk-1").exists())
        st = s.state().read_text()
        self.assertTrue(st.startswith("phase\tpool-full\n"), st)
        self.assertIn("lock: create", s.conf())

    def test_the_receive_dies_with_the_script(self):
        s = Sandbox(self)
        sha = s.sha()
        s.run(*into("--expect-sha256", sha), env={"FAKE_BEFORE_RECEIVE_1": "kill -9 $SCRIPT_PID; sleep 1"})
        time.sleep(2)                                   # an orphaned receive would have written by now
        self.assertFalse(s.ds_full("rpool/data/vm-777-disk-0").exists())
        self.assertEqual(len([l for l in s.zlog() if l.startswith("zfs receive")]), 1)
        self.assertIn("lock: create", s.conf())

    def test_the_guard_touches_the_journal_while_the_receive_reads(self):
        s = Sandbox(self)
        st, mt = s.state(), s.t / "mtime"
        env = {"FAKE_RECEIVE_DRIP": "1",
               "FAKE_BEFORE_RECEIVE_1": f"touch -d '2 hours ago' {st}",
               "FAKE_AFTER_RECEIVE_1": f"stat -c %Y {st} > {mt}"}
        r = s.run(*into("--expect-sha256", s.sha()), env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertGreater(int(mt.read_text()), time.time() - 600)


class CodexR15(unittest.TestCase):
    """A partial copy only into the SAME server: the VMID can be reused."""

    def test_an_old_copy_of_a_reused_vmid_is_refused(self):
        s = CodexR10._vm749(self)
        s.servers = [["newInstance749", {"proxmoxId": 749, "nodeId": NODE}]]   # 749 now another server
        for extra in (("--dry-run",), ("--expect-sha256", "0" * 64)):
            r = s.run(VM749_FOLDER, "--into", "749", "--expect-server", "newInstance749", "--disks", "scsi0", *extra)
            self.assertEqual(r.returncode, 1, r.stdout)
            self.assertIn(f"serverId ['{SID749}'] (expected only newInstance749)", r.stderr)
            self.assertIn("does not belong to servers/newInstance749", r.stderr)
            self.assertNotIn("approval sha256", r.stdout)
        self.assertEqual(s.writes(), [])
        self.assertNotIn("lock:", s.conf(749))
        self.assertFalse(s.state(749).exists())

    def test_no_record_or_an_unreadable_store_is_refused_unless_checked(self):
        s = CodexR10._vm749(self)
        s.reinstall_backups = []
        r = s.run(*CodexR10._a749("--disks", "scsi0", "--dry-run"))
        self.assertEqual(r.returncode, 1)
        self.assertIn("serverId none", r.stderr)
        s = CodexR10._vm749(self)
        r = s.run(*CodexR10._a749("--disks", "scsi0", "--dry-run"), env={"FAKE_FS_FAIL": "1", "TARGET_CHECKED": f"749:{SID749}"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("cannot read reinstall_backups from this node", r.stderr)
        self.assertNotIn("approval sha256", r.stdout)
        r = s.run(*CodexR10._a749("--disks", "scsi0", "--dry-run"),
                  env={"FAKE_FS_FAIL": "1", "TARGET_CHECKED": f"749:{SID749}", "COPY_CHECKED": f"{VM749_FOLDER}:{SID749}"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("the copy's owner was checked by the operator (COPY_CHECKED)", r.stderr)
        self.assertEqual(s.writes(), [])

    def test_its_own_server_passes(self):
        s = CodexR10._vm749(self)
        r = s.run(*CodexR10._a749("--disks", "scsi0", "--dry-run"))
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_an_absolute_folder_path_is_matched_by_its_name(self):
        # Codex r16: /…/backups/<folder>/ is the same copy as <folder>
        s = CodexR10._vm749(self)
        absolute = f"/home/backups/{VM749_FOLDER}/"
        r = s.run(absolute, "--into", "749", "--expect-server", SID749, "--disks", "scsi0", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("approval sha256", r.stdout)
        fs = [json.loads(l) for l in (s.t / "fs.log").read_text().splitlines()]
        self.assertIn(["remoteFolder", "==", VM749_FOLDER], fs)


class RemovedForms(unittest.TestCase):
    def test_old_forms_abort_with_the_new_procedure(self):
        s = Sandbox(self)
        for args, env, msg in [
            ([FOLDER, "777"], {}, "positional target VMID"),
            ([FOLDER], {}, "--into <vmid> is required"),
            ([FOLDER, "--into", "777"], {}, "--expect-server <serverId> is required"),
            (into("--dry-run"), {"KEEP_UUIDS": "1"}, "KEEP_UUIDS is gone"),
            (into("--dry-run"), {"VM_NAME": "x"}, "VM_NAME is gone"),
        ]:
            with self.subTest(args=args, env=env):
                r = s.run(*args, env=env)
                self.assertEqual(r.returncode, 1)
                self.assertIn(msg, r.stderr)
                self.assertIn("--into <vmid> --expect-server <serverId> --dry-run", r.stderr)
        self.assertEqual(s.zlog(), [])


if __name__ == "__main__":
    unittest.main()
