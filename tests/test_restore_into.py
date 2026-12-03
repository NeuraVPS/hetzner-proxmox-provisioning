"""restore_vm_from_backup.sh: ONE write mode, INTO an existing VM (03/12/2026,
Codex r7 + coordinator).

The script never chooses nor creates a VMID: `--into <vmid> --expect-server
<serverId>` names the instance, `--dry-run` shows the mapping and the config
sha256, and the real run (`--expect-config-sha256`) rechecks the servers doc,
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
    def __init__(self, field, value): self.field, self.value = field, value
    def stream(self):
        if os.environ.get("FAKE_FS_FAIL"): raise RuntimeError("unavailable")
        docs = json.load(open(os.environ["FAKE_SERVERS"]))
        return [_Snap(i, d) for i, d in docs if d.get(self.field) == self.value]
class _Coll:
    def __init__(self, name): assert name == "servers", name
    def where(self, field, op, value):
        assert op == "=="; return _Q(field, value)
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
# datasets = files under $ZROOT (name with / -> %); every call logged
echo "zfs $*" >>"$ZLOG"
f() { echo "$ZROOT/${1//\//%}"; }
case "$1" in
  list)
    if [[ " $* " == *" -t snapshot "* ]]; then exit 0; fi
    for x in "$ZROOT"/*; do [[ -e "$x" ]] && basename "$x" | tr '%' '/'; done ;;
  receive)
    ds="${@: -1}"; cat >"$(f "$ds")"
    n=$(grep -c '^zfs receive' "$ZLOG")
    hook="FAKE_AFTER_RECEIVE_${n}"; [[ -n "${!hook:-}" ]] && bash -c "${!hook}"
    exit 0 ;;
  rename) mv "$(f "$2")" "$(f "$3")" ;;
  set|destroy) exit 0 ;;
esac
'''


class Sandbox:
    def __init__(self, tc):
        self.tc = tc
        self.t = Path(tempfile.mkdtemp(prefix="restore-into."))
        tc.addCleanup(shutil.rmtree, self.t, True)
        for d in ("bin", "box", "zroot", "fakepy/firebase_admin", "pve", "up", "wk"):
            (self.t / d).mkdir(parents=True)
        (self.t / "fakepy/firebase_admin/__init__.py").write_text(FAKE_FIREBASE)
        (self.t / "cred.json").write_text("{}")
        self._bin("ssh", 'cmd="${@: -1}"; cmd="${cmd//\\/home\\/backups/$BOX}"; eval "$cmd"')
        self._bin("zstd", "cat")
        self._bin("hostname", f'echo {NODE}')
        self._bin("qm", 'cat "$QMSTATUS"')
        (self.t / "bin/zfs").write_text(FAKE_ZFS)
        (self.t / "bin/zfs").chmod(0o755)
        (self.t / "qmstatus").write_text("status: stopped\n")
        self.servers = [[SID, {"proxmoxId": 777, "nodeId": NODE}]]
        self.backup(FOLDER, BACKUP_CONF, STREAMS)
        self.vm(777, TARGET_CONF, {"vm-777-disk-0": "EFI-new", "vm-777-disk-1": "WIN-new",
                                   "vm-777-disk-2": "TPM-new"})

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

    def ds(self, name):
        return self.t / "zroot" / name.replace("/", "%")

    def zlog(self):
        p = self.t / "zfs.log"
        return p.read_text().splitlines() if p.exists() else []

    def writes(self):
        return [l for l in self.zlog() if l.split()[1] in ("receive", "rename", "destroy", "set")]

    def run(self, *args, env=None):
        (self.t / "servers.json").write_text(json.dumps(self.servers))
        inner = (
            f"mount -t overlay overlay -o lowerdir=/etc,upperdir={self.t}/up,workdir={self.t}/wk /etc"
            f" && mount --bind {self.t}/pve /etc/pve 2>/dev/null"
            f" || {{ mkdir -p /etc/pve && mount --bind {self.t}/pve /etc/pve; }}; "
            "mount -t tmpfs tmpfs /run && mkdir -p /run/qemu-server"
            + (" && touch /run/qemu-server/777.pid" if (env or {}).get("PIDFILE") else "")
            + f' && exec bash {SCRIPT} "$@"')
        e = dict(os.environ, PATH=f"{self.t}/bin:{os.environ['PATH']}", BOX=str(self.t / "box"),
                 ZROOT=str(self.t / "zroot"), ZLOG=str(self.t / "zfs.log"),
                 QMSTATUS=str(self.t / "qmstatus"), PYTHONPATH=str(self.t / "fakepy"),
                 FAKE_SERVERS=str(self.t / "servers.json"),
                 FIREBASE_CREDENTIALS_FILE=str(self.t / "cred.json"))
        e.pop("KEEP_UUIDS", None)
        e.pop("VM_NAME", None)
        e.update({k: v for k, v in (env or {}).items() if k != "PIDFILE"})
        return subprocess.run(["unshare", "-rm", "bash", "-c", inner, "restore", *args],
                              env=e, capture_output=True, text=True, timeout=120)

    def sha(self, vmid=777):
        r = self.run(FOLDER, "--into", str(vmid), "--expect-server", SID, "--dry-run")
        self.tc.assertEqual(r.returncode, 0, r.stderr)
        return re.search(r"config sha256: ([0-9a-f]{64})", r.stdout).group(1)


def into(*extra):
    return [FOLDER, "--into", "777", "--expect-server", SID, *extra]


class DryRunAndInto(unittest.TestCase):
    def test_dry_run_maps_by_key_and_touches_nothing(self):
        s = Sandbox(self)
        r = s.run(*into("--dry-run"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("efidisk0: backup disk0 (vm-500-disk-1) -> rpool/data/vm-777-disk-0", r.stdout)
        self.assertIn("scsi0: backup disk1 (vm-500-disk-0) -> rpool/data/vm-777-disk-1", r.stdout)
        self.assertEqual(s.writes(), [])

    def test_real_run_needs_the_sha_of_the_checked_config(self):
        s = Sandbox(self)
        r = s.run(*into())
        self.assertEqual(r.returncode, 1)
        self.assertIn("--dry-run first", r.stderr)
        r = s.run(*into("--expect-config-sha256", "0" * 64))
        self.assertEqual(r.returncode, 1)
        self.assertIn("not the one you checked", r.stderr)
        self.assertEqual(s.writes(), [])

    def test_keep_config_writes_each_stream_into_the_same_key(self):
        s = Sandbox(self)
        r = s.run(*into("--expect-config-sha256", s.sha()))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(s.ds("rpool/data/vm-777-disk-0").read_text(), "EFI-of-500")
        self.assertEqual(s.ds("rpool/data/vm-777-disk-1").read_text(), "WINDOWS-of-500")
        self.assertEqual(s.ds("rpool/data/vm-777-disk-2").read_text(), "TPM-of-500")
        self.assertEqual(s.conf(), TARGET_CONF)

    def test_same_vm_original_vmid_failed_reinstall(self):
        # coordinator: restoring INTO the customer's own VM, its own VMID (VM749 18/11)
        s = Sandbox(self)
        own = TARGET_CONF.replace("777", "749").replace("MT-new", "MT-customer")
        s.vm(749, own, {"vm-749-disk-0": "e", "vm-749-disk-1": "w", "vm-749-disk-2": "t"})
        folder = "20261118_120000_0000240-AX102_749_MT-customer"
        s.backup(folder, BACKUP_CONF.replace("500", "749"), ["E749", "W749", "T749"])
        s.servers = [["srv749customer", {"proxmoxId": 749, "nodeId": NODE}]]
        base = [folder, "--into", "749", "--expect-server", "srv749customer"]
        r = s.run(*base, "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        sha = re.search(r"config sha256: ([0-9a-f]{64})", r.stdout).group(1)
        r = s.run(*base, "--expect-config-sha256", sha)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(s.ds("rpool/data/vm-749-disk-1").read_text(), "W749")
        self.assertEqual(s.conf(749), own)

    def test_config_backup_is_the_old_relocate_onto_the_new_instance(self):
        s = Sandbox(self)
        r = s.run(*into("--expect-config-sha256", s.sha(), "--config", "backup",
                        "--keep-old-disks", "pre-restore-20261203"))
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
                self._refused(s, *into("--expect-config-sha256", "a" * 64), msg=msg)

    def test_vm_must_exist_here_and_be_stopped(self):
        s = Sandbox(self)
        self._refused(s, FOLDER, "--into", "778", "--expect-server", SID, "--dry-run", msg="no config")
        s = Sandbox(self)
        sha = s.sha()
        (s.t / "qmstatus").write_text("status: running\n")
        self._refused(s, *into("--expect-config-sha256", sha), msg="not STOPPED")
        (s.t / "qmstatus").write_text("status: stopped\n")
        self._refused(s, *into("--expect-config-sha256", sha), env={"PIDFILE": "1"}, msg="appears to be running")

    def test_servers_doc_changing_mid_run_stops_before_the_next_disk(self):
        s = Sandbox(self)
        sha = s.sha()
        other = json.dumps([["srvALTA9999", {"proxmoxId": 777, "nodeId": NODE}]])
        r = s.run(*into("--expect-config-sha256", sha),
                  env={"FAKE_AFTER_RECEIVE_1": f"echo '{other}' > {s.t}/servers.json"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("[disk1] servers doc", r.stderr)
        self.assertEqual(len([l for l in s.zlog() if l.startswith("zfs receive")]), 1)

    def test_config_appearing_or_changing_mid_run_stops(self):
        s = Sandbox(self)
        sha = s.sha()
        conf = s.t / "pve/nodes" / NODE / "qemu-server/777.conf"
        r = s.run(*into("--expect-config-sha256", sha, "--config", "backup"),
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
        self._refused(s, *into("--dry-run"), msg="not one of its own datasets")

    def test_kademar_without_credentials(self):
        s = Sandbox(self)
        env = {"FIREBASE_CREDENTIALS_FILE": "/nonexistent"}
        self._refused(s, *into("--dry-run"), env=env, msg="TARGET_CHECKED=777:" + SID)
        env["TARGET_CHECKED"] = f"777:{SID}"
        r = s.run(*into("--dry-run"), env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        sha = re.search(r"config sha256: ([0-9a-f]{64})", r.stdout).group(1)
        (s.t / "qmstatus").write_text("status: running\n")          # local checks still run
        self._refused(s, *into("--expect-config-sha256", sha), env=env, msg="not STOPPED")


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
