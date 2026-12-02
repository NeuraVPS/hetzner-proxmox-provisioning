"""restore_vm_from_backup.sh, new-vm/relocate: never hand a new VM a vmid
whose dedicated-IP retirement is not acked by both bases (Codex r4 #3).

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

FAKE = '''
import json, os
_slots = json.loads(os.environ["FAKE_SLOTS"])
class _Snap:
    def __init__(self, i, d): self.id, self._d = i, d
    def to_dict(self): return dict(self._d)
class _Coll:
    def stream(self):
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
    def _run(self, vmid, slots, creds=True, fail=False):
        with tempfile.TemporaryDirectory() as d:
            pkg = Path(d) / "firebase_admin"
            pkg.mkdir()
            (pkg / "__init__.py").write_text(FAKE)
            cred = Path(d) / "cred.json"
            if creds:
                cred.write_text("{}")
            env = dict(os.environ, PYTHONPATH=d, FAKE_SLOTS=json.dumps(slots),
                       FIREBASE_CREDENTIALS_FILE=str(cred))
            if fail:
                env["FAKE_FAIL"] = "1"
            r = subprocess.run(["bash", "-c", FUNC + f'\nvmid_held_status {vmid}'], env=env,
                               capture_output=True, text=True)
            return r.returncode

    def test_held_until_both_bases_ack(self):
        self.assertEqual(self._run(500, {"1": HALF}), 3)
        self.assertEqual(self._run(500, {"1": DONE}), 0)
        self.assertEqual(self._run(645, {"1": {"state": "assigned", "vmid": 645, "serverId": "s"}}), 3)
        self.assertEqual(self._run(501, {"1": HALF}), 0)

    def test_cannot_check_is_never_free(self):
        self.assertEqual(self._run(500, {}, creds=False), 2)
        self.assertEqual(self._run(500, {}, fail=True), 2)
        # the deployed format's detach: assigned without vmid -> cannot resolve
        self.assertEqual(self._run(1000, {"1": {"state": "assigned", "vmid": None}}), 2)
        self.assertEqual(self._run(1000, {"1": {"state": "handover", "vmid": 7}}), 2)

    def test_gate_only_new_vm_and_relocate_and_explicit_override(self):
        gate = SCRIPT[SCRIPT.index('if [[ "$MODE" == "new-vm" || "$MODE" == "relocate" ]]; then\n  HELD_RC'):]
        self.assertIn('die "Refusing ${MODE^^} restore: VMID ${TARGET_VMID} is HELD', gate)
        self.assertIn('"${ALLOW_UNCHECKED_VMID:-}" == "$TARGET_VMID"', gate)
        # held always dies, even with the override (it is only for "could not check")
        held = gate[:gate.index("elif")]
        self.assertNotIn("ALLOW_UNCHECKED_VMID", held)
        # checked BEFORE anything is received or written
        self.assertLess(SCRIPT.index("vmid_held_status \"$TARGET_VMID\""), SCRIPT.index("zfs receive")
                        if "zfs receive" in SCRIPT else len(SCRIPT))


if __name__ == "__main__":
    unittest.main()
