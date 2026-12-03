"""restore_vm_from_backup.sh: a restore that creates or re-creates an instance
(new-vm, relocate, in-place to the original VMID whose VM is gone) RESERVES
its VMID in the same transaction that checks the dedicated-IP ledger, keeps
the reservation while the disks arrive, releases it if the run fails, and
never overwrites a VM config that appeared meanwhile (Codex r4 #3, r5 #2,
r6 #1).

`vmid_reservation` and the real mode selection + guard run for real with a
fake `firebase_admin` on PYTHONPATH (reservations persisted in a JSON file)."""

import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = (ROOT / "scripts" / "restore_vm_from_backup.sh").read_text()
FUNC = re.search(r"^vmid_reservation\(\) \{\n.*?\nPY\n\}\n", SCRIPT, re.S | re.M).group(0)
INSTALL = re.search(r"^install_pve_cfg_file\(\) \{\n.*?\n\}\n", SCRIPT, re.S | re.M).group(0)
# The REAL mode selection + guard, from "Decide target VMID" up to the
# stopped-VM checks (nothing destructive happens before them).
SEGMENT = SCRIPT[SCRIPT.index("# Decide target VMID."):
                 SCRIPT.index("# Modes that overwrite an existing VM's zvols require it to be STOPPED.")]
DIE = 'die() { echo "ERROR: $*" >&2; exit 1; }\n'

FAKE = '''
import json, os
from datetime import datetime
_slots = json.loads(os.environ["FAKE_SLOTS"])
_RES = os.environ["FAKE_RES"]
def _q():
    with open(os.environ["FAKE_QUERIES"], "a") as f: f.write("q\\\\n")
    if os.environ.get("FAKE_FAIL"): raise RuntimeError("unavailable")
def _load():
    if not os.path.exists(_RES): return {}
    d = json.load(open(_RES))
    for v in d.values():
        if isinstance(v.get("expiresAt"), str): v["expiresAt"] = datetime.fromisoformat(v["expiresAt"])
    return d
def _save(d): json.dump(d, open(_RES, "w"), default=lambda o: o.isoformat())
class _Snap:
    def __init__(self, i, d): self.id, self._d, self.exists = i, d, d is not None
    def to_dict(self): return dict(self._d) if self._d is not None else None
class _Ref:
    def __init__(self, i): self.id = i
    def get(self, transaction=None):
        _q(); return _Snap(self.id, _load().get(self.id))
class _Txn:
    def __init__(self): self.ops = []
    def set(self, ref, d): self.ops.append(("set", ref.id, d))
    def delete(self, ref): self.ops.append(("del", ref.id, None))
    def commit(self):
        d = _load()
        for op, i, v in self.ops:
            if op == "set": d[i] = v
            else: d.pop(i, None)
        _save(d)
class _Coll:
    def __init__(self, name): self.name = name
    def stream(self, transaction=None):
        _q()
        assert self.name == "egressDedicatedSlots"
        return [_Snap(i, d) for i, d in _slots.items()]
    def document(self, i):
        assert self.name == "vmidReservations"
        return _Ref(i)
class _Client:
    def collection(self, name): return _Coll(name)
    def transaction(self): return _Txn()
def _transactional(fn):
    def run(txn):
        r = fn(txn); txn.commit(); return r
    return run
class firestore:
    transactional = staticmethod(_transactional)
    @staticmethod
    def client(): return _Client()
class credentials:
    @staticmethod
    def Certificate(p): return p
def get_app(): raise ValueError
def initialize_app(c): return None
'''

ACKS = ["116-202-118-221", "95-216-102-179"]
DONE = {"state": "releasing", "vmid": 500, "releaseId": "r", "ackRequired": ACKS,
        "baseAck": {k: {"releaseId": "r"} for k in ACKS}}
HALF = dict(DONE, baseAck={ACKS[0]: {"releaseId": "r"}})


class VmidReservation(unittest.TestCase):
    def _env(self, d, slots, creds=True, fail=False, **extra):
        pkg = Path(d) / "firebase_admin"
        pkg.mkdir(exist_ok=True)
        (pkg / "__init__.py").write_text(FAKE)
        cred = Path(d) / "cred.json"
        if creds:
            cred.write_text("{}")
        env = dict(os.environ, PYTHONPATH=d, FAKE_SLOTS=json.dumps(slots),
                   FIREBASE_CREDENTIALS_FILE=str(cred), FAKE_QUERIES=str(Path(d) / "q"),
                   FAKE_RES=str(Path(d) / "res.json"))
        if fail:
            env["FAKE_FAIL"] = "1"
        env.update(extra)
        return env

    def _run(self, d, *args, slots=None, **kw):
        r = subprocess.run(["bash", "-c", FUNC + "\nvmid_reservation " + " ".join(args)],
                           env=self._env(d, slots or {}, **kw), capture_output=True, text=True)
        return r.returncode, r.stdout.strip()

    def _res(self, d):
        p = Path(d) / "res.json"
        return json.loads(p.read_text()) if p.exists() else {}

    def _restore(self, d, orig, target, slots, existing=(), tail="", **extra):
        """Run the real mode selection + guard (+ `tail`). Returns (rc, mode, stdout, stderr)."""
        pve = Path(d) / "pve"
        (pve / "nodes" / "n1" / "qemu-server").mkdir(parents=True, exist_ok=True)
        for v in existing:
            (pve / "nodes" / "n1" / "qemu-server" / f"{v}.conf").write_text("name: x\n")
        seg = SEGMENT.replace("/etc/pve", str(pve))
        script = (DIE + f"ARG_TARGET_VMID='{target}'\nORIG_VMID={orig}\nNODE=n1\n"
                  "ARG_FOLDER=20261202_x_n1_500_name\nRESERVATION_TOKEN=''\n"
                  "trap '_rc=$?; if [[ \"$_rc\" -ne 0 && -n \"${RESERVATION_TOKEN:-}\" ]]; then "
                  "release_own_reservation; fi; exit \"$_rc\"' EXIT\n"
                  + seg + '\necho "MODE=$MODE"\necho "TOKEN=$RESERVATION_TOKEN"\n' + tail)
        r = subprocess.run(["bash", "-c", "set -euo pipefail\n" + script],
                           env=self._env(d, slots, **extra), capture_output=True, text=True)
        mode = re.search(r"MODE=(\S+)", r.stdout)
        return r.returncode, mode.group(1) if mode else None, r.stdout, r.stderr

    # --- the function ---------------------------------------------------------

    def test_reserve_rules(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(self._run(d, "500", "x", slots={"1": HALF})[0], 2)      # bad action
            self.assertEqual(self._run(d, "reserve", "500", "restore:a", slots={"1": HALF})[0], 3)
            self.assertEqual(self._res(d), {})
            bound = {"1": {"state": "assigned", "vmid": 645, "serverId": "s", "orderId": "o"}}
            self.assertEqual(self._run(d, "reserve", "645", "restore:a", slots=bound)[0], 4)
            rc, tok = self._run(d, "reserve", "645", "restore:a", "1", slots=bound)
            self.assertEqual(rc, 0)
            self.assertRegex(tok, r"^[0-9a-f]{32}$")
            self.assertEqual(self._res(d)["645"]["holder"], "restore:a")
            # another holder: refused; the same one renews with the same token
            self.assertEqual(self._run(d, "reserve", "645", "restore:b", "1", slots=bound)[0], 5)
            self.assertEqual(self._run(d, "reserve", "645", "restore:a", "1", slots=bound), (0, tok))
            # verify / release
            self.assertEqual(self._run(d, "verify", "645", tok)[0], 0)
            self.assertEqual(self._run(d, "verify", "645", "0" * 32)[0], 6)
            self.assertEqual(self._run(d, "release", "645", "0" * 32)[0], 1)
            self.assertEqual(self._run(d, "release", "645", tok)[0], 0)
            self.assertEqual(self._res(d), {})
            self.assertEqual(self._run(d, "verify", "645", tok)[0], 6)

    def test_cannot_check_is_never_a_reservation(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(self._run(d, "reserve", "500", "h", creds=False)[0], 2)
            self.assertEqual(self._run(d, "reserve", "500", "h", fail=True)[0], 2)
            self.assertEqual(self._run(d, "reserve", "1000", "h",
                                       slots={"1": {"state": "assigned", "vmid": None}})[0], 2)
            self.assertEqual(self._run(d, "reserve", "1000", "h",
                                       slots={"1": {"state": "handover", "vmid": 7}})[0], 2)
            self.assertEqual(self._res(d), {})
            self.assertEqual(self._run(d, "reserve", "501", "h", slots={"1": HALF})[0], 0)

    # --- the guard of the real script -----------------------------------------

    def test_creating_modes_reserve_before_receiving(self):
        with tempfile.TemporaryDirectory() as d:
            rc, mode, out, _ = self._restore(d, 500, "", {"1": DONE})
            self.assertEqual((rc, mode), (0, "in-place"))
            tok = re.search(r"TOKEN=(\S+)", out).group(1)
            self.assertEqual(self._res(d)["500"]["token"], tok)
            self.assertEqual(self._res(d)["500"]["holder"], "restore:n1:20261202_x_n1_500_name")
        for target, extra in (("777", {}), ("777", {"KEEP_UUIDS": "1"})):
            with tempfile.TemporaryDirectory() as d:
                rc, mode, _, _ = self._restore(d, 500, target, {}, **extra)
                self.assertEqual(rc, 0)
                self.assertIn(mode, ("new-vm", "relocate"))
                self.assertIn("777", self._res(d))

    def test_restoring_into_an_existing_vm_does_not_reserve(self):
        with tempfile.TemporaryDirectory() as d:
            rc, mode, _, _ = self._restore(d, 500, "", {"1": HALF}, existing=(500,))
            self.assertEqual((rc, mode), (0, "in-place"))
            rc, mode, _, _ = self._restore(d, 500, "777", {}, existing=(777,))
            self.assertEqual((rc, mode), (0, "data-restore"))
            self.assertEqual(self._res(d), {})

    def test_refusals(self):
        with tempfile.TemporaryDirectory() as d:
            rc, _, _, err = self._restore(d, 500, "", {"1": HALF})
            self.assertEqual(rc, 1)
            self.assertIn("HELD by a dedicated-IP retirement", err)
            bound = {"1": {"state": "assigned", "vmid": 500, "serverId": "s0", "orderId": "o1"}}
            rc, _, _, err = self._restore(d, 500, "", bound)
            self.assertEqual(rc, 1)
            self.assertIn("ALLOW_SAME_INSTANCE_VMID=500", err)
            rc, mode, _, _ = self._restore(d, 500, "", bound, ALLOW_SAME_INSTANCE_VMID="500")
            self.assertEqual((rc, mode), (0, "in-place"))
            # the override never covers a retirement
            rc, _, _, _ = self._restore(d, 600, "", {"1": dict(HALF, vmid=600)},
                                        ALLOW_SAME_INSTANCE_VMID="600", ALLOW_UNCHECKED_VMID="600")
            self.assertEqual(rc, 1)
            # reserved by another job
            self._run(d, "reserve", "777", "restore:other")
            rc, _, _, err = self._restore(d, 500, "777", {})
            self.assertEqual(rc, 1)
            self.assertIn("RESERVED by another job", err)

    def test_a_failed_run_releases_its_own_reservation(self):
        with tempfile.TemporaryDirectory() as d:
            rc, _, _, err = self._restore(d, 500, "777", {}, tail="die 'zfs receive failed'\n")
            self.assertEqual(rc, 1)
            self.assertIn("reservation released", err)
            self.assertEqual(self._res(d), {})
            # a successful run keeps it (the sweep drops it once a servers doc registers it)
            rc, _, _, _ = self._restore(d, 500, "777", {})
            self.assertEqual(rc, 0)
            self.assertIn("777", self._res(d))

    def test_node_without_credentials_needs_the_operator_reservation(self):
        """Kademar (B+): no Firestore credentials on the node."""
        with tempfile.TemporaryDirectory() as d:
            rc, _, _, err = self._restore(d, 500, "777", {}, creds=False)
            self.assertEqual(rc, 1)
            self.assertIn("reserve-vmid 777", err)
            self.assertIn("VMID_RESERVATION=777:<token>", err)
            tok = "a" * 32
            rc, mode, _, err = self._restore(d, 500, "777", {}, creds=False,
                                             VMID_RESERVATION=f"777:{tok}")
            self.assertEqual((rc, mode), (0, "new-vm"))
            self.assertIn("cannot read Firestore", err)
            # malformed / another VMID: refused
            for bad in ("777", f"778:{tok}", "777:xyz"):
                rc, _, _, _ = self._restore(d, 500, "777", {}, creds=False, VMID_RESERVATION=bad)
                self.assertEqual(rc, 1, bad)
            # emergency override, documented
            rc, mode, _, err = self._restore(d, 500, "777", {}, creds=False, ALLOW_UNCHECKED_VMID="777")
            self.assertEqual((rc, mode), (0, "new-vm"))
            self.assertIn("WITHOUT a reservation", err)

    def test_with_credentials_the_operator_reservation_is_verified(self):
        with tempfile.TemporaryDirectory() as d:
            rc, tok = self._run(d, "reserve", "777", "restore:op")
            self.assertEqual(rc, 0)
            rc, mode, _, _ = self._restore(d, 500, "777", {}, VMID_RESERVATION=f"777:{tok}")
            self.assertEqual((rc, mode), (0, "new-vm"))
            rc, _, _, err = self._restore(d, 500, "777", {}, VMID_RESERVATION=f"777:{'b' * 32}")
            self.assertEqual(rc, 1)
            self.assertIn("not active", err)


class NoClobber(unittest.TestCase):
    def _install(self, d, existing: bool, noclobber: str):
        dst = Path(d) / "500.conf"
        src = Path(d) / "src"
        src.write_text("new\n")
        if existing:
            dst.write_text("someone else's VM\n")
        r = subprocess.run(["bash", "-c", DIE + INSTALL + f'\ninstall_pve_cfg_file "{src}" "{dst}" {noclobber}'],
                           capture_output=True, text=True)
        return r.returncode, dst.read_text(), sorted(p.name for p in Path(d).iterdir())

    def test_never_overwrites_a_config_that_appeared(self):
        with tempfile.TemporaryDirectory() as d:
            rc, txt, files = self._install(d, True, "1")
            self.assertEqual(rc, 1)
            self.assertEqual(txt, "someone else's VM\n")
            self.assertEqual(files, ["500.conf", "src"])                 # no tmp left behind
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(self._install(d, False, "1")[:2], (0, "new\n"))
        with tempfile.TemporaryDirectory() as d:                         # in-place onto its own VM
            self.assertEqual(self._install(d, True, "0")[:2], (0, "new\n"))

    def test_install_and_receive_use_the_guard(self):
        self.assertIn('install_pve_cfg_file "$CONFIG_TMP" "$CONF_PATH" "$CREATES_INSTANCE"', SCRIPT)
        loop = SCRIPT[SCRIPT.index('remote_file="${REMOTE_BASE}/disk${i}.stream.zst"'):]
        self.assertLess(loop.index("assert_vmid_still_free"), loop.index("zfs receive -F"))


if __name__ == "__main__":
    unittest.main()
