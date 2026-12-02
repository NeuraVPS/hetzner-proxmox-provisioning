"""restore_vm_from_backup.sh: never create or re-create an instance (new-vm,
relocate, in-place to the original VMID whose VM is gone) with a vmid whose
dedicated-IP retirement is not acked by both bases (Codex r4 #3, r5 #2).

The function `vmid_held_status` is run for real with a fake `firebase_admin`
on PYTHONPATH: 0 = free, 3 = held, anything else = could not check (the
operator then has to check from the workstation and confirm with
ALLOW_UNCHECKED_VMID=<vmid>)."""

import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = (ROOT / "scripts" / "restore_vm_from_backup.sh").read_text()
FUNC = re.search(r"^vmid_held_status\(\) \{\n.*?\nPY\n\}\n", SCRIPT, re.S | re.M).group(0)
# The REAL mode selection + guard, from "Decide target VMID" up to the
# stopped-VM checks (nothing destructive happens before them).
SEGMENT = SCRIPT[SCRIPT.index("# Decide target VMID."):
                 SCRIPT.index("# Modes that overwrite an existing VM's zvols require it to be STOPPED.")]
DIE = 'die() { echo "ERROR: $*" >&2; exit 1; }\n'

FAKE = '''
import json, os
_slots = json.loads(os.environ["FAKE_SLOTS"])
class _Snap:
    def __init__(self, i, d): self.id, self._d = i, d
    def to_dict(self): return dict(self._d)
class _Coll:
    def stream(self):
        with open(os.environ["FAKE_QUERIES"], "a") as f: f.write("q\\n")
        if os.environ.get("FAKE_FAIL"): raise RuntimeError("unavailable")
        return [_Snap(i, d) for i, d in _slots.items()]
class _Client:
    def collection(self, name):
        assert name == "egressDedicatedSlots"
        return _Coll()
class firestore:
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


class VmidHeld(unittest.TestCase):
    def _env(self, d, slots, creds=True, fail=False, **extra):
        pkg = Path(d) / "firebase_admin"
        pkg.mkdir(exist_ok=True)
        (pkg / "__init__.py").write_text(FAKE)
        cred = Path(d) / "cred.json"
        if creds:
            cred.write_text("{}")
        env = dict(os.environ, PYTHONPATH=d, FAKE_SLOTS=json.dumps(slots),
                   FIREBASE_CREDENTIALS_FILE=str(cred), FAKE_QUERIES=str(Path(d) / "q"))
        if fail:
            env["FAKE_FAIL"] = "1"
        env.update(extra)
        return env

    def _run(self, vmid, slots, creds=True, fail=False):
        with tempfile.TemporaryDirectory() as d:
            r = subprocess.run(["bash", "-c", FUNC + f'\nvmid_held_status {vmid}'],
                               env=self._env(d, slots, creds, fail), capture_output=True, text=True)
            return r.returncode

    def _restore(self, orig, target, slots, existing=(), **extra):
        """Run the real mode selection + guard. `existing`: vmids with a config
        under a fake /etc/pve. Returns (rc, mode, queries to the ledger, stderr)."""
        with tempfile.TemporaryDirectory() as d:
            pve = Path(d) / "pve"
            (pve / "nodes" / "n1" / "qemu-server").mkdir(parents=True)
            for v in existing:
                (pve / "nodes" / "n1" / "qemu-server" / f"{v}.conf").write_text("name: x\n")
            seg = SEGMENT.replace("/etc/pve", str(pve))
            script = (DIE + f"ARG_TARGET_VMID='{target}'\nORIG_VMID={orig}\nNODE=n1\n" + seg
                      + '\necho "MODE=$MODE"\n')
            r = subprocess.run(["bash", "-c", "set -euo pipefail\n" + script],
                               env=self._env(d, slots, **extra), capture_output=True, text=True)
            qf = Path(d) / "q"
            n = len(qf.read_text().splitlines()) if qf.exists() else 0
            mode = re.search(r"MODE=(\S+)", r.stdout)
            return r.returncode, mode.group(1) if mode else None, n, r.stderr

    def test_in_place_to_the_original_vmid_with_the_vm_gone_is_checked(self):
        """Codex r5 #2: TARGET=ORIG=500, no config, ledger says held -> it
        used to go on as `in-place` with ZERO ledger queries."""
        rc, mode, n, err = self._restore(500, "", {"1": HALF})
        self.assertEqual((rc, n), (1, 1))
        self.assertIn("HELD by a dedicated-IP retirement", err)
        rc, mode, n, _ = self._restore(500, "", {"1": DONE})
        self.assertEqual((rc, mode, n), (0, "in-place", 1))
        # restoring INTO the existing VM (its config is there): not a new instance
        rc, mode, n, _ = self._restore(500, "", {"1": HALF}, existing=(500,))
        self.assertEqual((rc, mode, n), (0, "in-place", 0))

    def test_every_mode_that_creates_an_instance_is_checked(self):
        for target, existing, mode_ok in (("777", (), "new-vm"), ("777", (777,), "data-restore")):
            rc, mode, n, _ = self._restore(500, target, {"1": dict(HALF, vmid=777)}, existing=existing)
            if mode_ok == "data-restore":
                self.assertEqual((rc, mode, n), (0, "data-restore", 0))
            else:
                self.assertEqual((rc, n), (1, 1))
        rc, _, n, _ = self._restore(500, "777", {"1": dict(HALF, vmid=777)}, KEEP_UUIDS="1")
        self.assertEqual((rc, n), (1, 1))                                # relocate

    def test_bound_slot_needs_same_instance_confirmation(self):
        bound = {"1": {"state": "assigned", "vmid": 500, "serverId": "s0", "orderId": "o1"}}
        rc, _, _, err = self._restore(500, "", bound)
        self.assertEqual(rc, 1)
        self.assertIn("servers/s0", err)
        self.assertIn("ALLOW_SAME_INSTANCE_VMID=500", err)
        rc, mode, _, err = self._restore(500, "", bound, ALLOW_SAME_INSTANCE_VMID="500")
        self.assertEqual((rc, mode), (0, "in-place"))
        # the override never covers a retirement
        rc, _, _, _ = self._restore(500, "", {"1": HALF}, ALLOW_SAME_INSTANCE_VMID="500",
                                    ALLOW_UNCHECKED_VMID="500")
        self.assertEqual(rc, 1)

    def test_cannot_check_needs_the_explicit_override(self):
        rc, _, _, err = self._restore(500, "777", {}, creds=False)
        self.assertEqual(rc, 1)
        self.assertIn("vmid-check 777", err)
        rc, mode, _, _ = self._restore(500, "777", {}, creds=False, ALLOW_UNCHECKED_VMID="777")
        self.assertEqual((rc, mode), (0, "new-vm"))

    def test_held_until_both_bases_ack(self):
        self.assertEqual(self._run(500, {"1": HALF}), 3)
        self.assertEqual(self._run(500, {"1": DONE}), 0)
        self.assertEqual(self._run(645, {"1": {"state": "assigned", "vmid": 645, "serverId": "s"}}), 4)
        self.assertEqual(self._run(501, {"1": HALF}), 0)

    def test_cannot_check_is_never_free(self):
        self.assertEqual(self._run(500, {}, creds=False), 2)
        self.assertEqual(self._run(500, {}, fail=True), 2)
        # the deployed format's detach: assigned without vmid -> cannot resolve
        self.assertEqual(self._run(1000, {"1": {"state": "assigned", "vmid": None}}), 2)
        self.assertEqual(self._run(1000, {"1": {"state": "handover", "vmid": 7}}), 2)

if __name__ == "__main__":
    unittest.main()
