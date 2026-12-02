"""Whitelist of the base differential gate (tests/base_diff_gate).

Coordinator, 02/12: W3 (the old one fails half-way, the new one answers 0
without touching anything) is NEVER admitted on a path that confirms a
requested change (`--require-ipv6-policy`, `--require-smb-policy`, `sync
policy`, explicit flags): there the new one must answer 75. And W2 (the new
one did LESS) with rc 0 on those paths only when it ends in the reference
state (deployed version on the clean store) — "already applied", never
"confirmed without applying".
"""
import importlib.util
from pathlib import Path
import sys
import unittest

GATE_DIR = Path(__file__).resolve().parent / "base_diff_gate"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"gate_{name}", GATE_DIR / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


wl = _load("whitelist")
gate = _load("gate")

K_BEFORE = {"egress_hel4": "h0", "dnat": "d0"}
K_AFTER = {"egress_hel4": "h1", "dnat": "d1"}


def rec(n, argv, rc, *, kernel=None, cmds=None, files=None, writes=None, khash=None, fhash="f0",
        reset=True):
    return {"n": n, "step": {"argv": argv, "kind": "vmid", "vmid": 277, "fault": "", "reset": reset},
            "rc": rc, "cmds": cmds or [], "writes": writes or [], "kernel_changed": kernel or {},
            "files_changed": files or {}, "killed": False,
            "kernel_hash": khash or K_BEFORE, "files_hash": fhash, "fs_hash": "s0"}


TOUCHED = {"ip nat egress_hel4": ["-10.65.1.2 : 203.0.113.9"]}
NFT = [{"cmd": "nft", "args": ["-f", "-"], "stdin": "delete element ip nat egress_hel4 { 10.65.1.2 }",
        "rc": 0}]

FW = ["sync", "277", "--require-ipv6-policy"]
SMB = ["sync", "policy", "--require-smb-policy"]
POLICY = ["sync", "policy"]
FLAGS = ["sync", "277", "2a01:4f9::c9", "internet=0"]
PLAIN = ["sync", "277"]


def policy():
    p = wl.FaultPolicy("synthetic")
    p.exact = wl.Exact()
    return p


def run(old, new, ref=None):
    return gate.compare(old, new, {"base": "b0", "variant": "real", "fault": "synthetic"}, policy(), ref)


class ConfirmsChange(unittest.TestCase):
    def test_paths(self):
        for argv in (FW, SMB, POLICY, FLAGS, ["sync", "277", "--require-anything"]):
            self.assertTrue(wl.confirms_change({"argv": argv}), argv)
        for argv in (PLAIN, ["sync"], ["sync", "egress"], ["sync", "277", "del"],
                     ["sync", "277", "2a01:4f9::c9"], ["sync", "nodes", "add", "x", "1.2.3.4"]):
            self.assertFalse(wl.confirms_change({"argv": argv}), argv)


class W3(unittest.TestCase):
    """old: rc 1 after touching the kernel; new: rc 0, nothing touched."""

    def pair(self, argv):
        old = [rec(0, argv, 1, kernel=TOUCHED, cmds=NFT, khash=K_AFTER)]
        new = [rec(0, argv, 0)]
        return old, new

    def test_admitted_on_a_non_confirming_path(self):
        bad, ok = run(*self.pair(PLAIN))
        self.assertEqual(bad, [])
        self.assertIn("fault:vieja_falla_nueva_conserva", {d["rule"] for d in ok})

    def test_never_on_confirming_paths_even_with_a_matching_reference(self):
        for argv in (FW, SMB, POLICY, FLAGS):
            old, new = self.pair(argv)
            ref = [rec(0, argv, 0)]                 # even "already applied" does not save rc 0 here
            for r in (None, ref):
                bad, ok = run(old, new, r)
                self.assertIn("rc", {d["what"] for d in bad}, (argv, r is not None))
                self.assertNotIn("fault:vieja_falla_nueva_conserva", {d.get("rule") for d in ok})

    def test_pending_is_what_confirming_paths_must_answer(self):
        for argv in (FW, SMB):
            old = [rec(0, argv, 1, kernel=TOUCHED, cmds=NFT, khash=K_AFTER)]
            new = [rec(0, argv, 75)]
            bad, ok = run(old, new)
            self.assertEqual(bad, [], argv)
            self.assertIn("fault:pendiente", {d["rule"] for d in ok})


class W2OnConfirmingPaths(unittest.TestCase):
    """old: rc 0 touching the kernel; new: rc 0 touching nothing (did less)."""

    def pair(self, argv):
        return [rec(0, argv, 0, kernel=TOUCHED, cmds=NFT, khash=K_AFTER)], [rec(0, argv, 0)]

    def test_non_confirming_path_keeps_w2(self):
        bad, ok = run(*self.pair(PLAIN))
        self.assertEqual(bad, [])
        self.assertEqual({d["rule"] for d in ok}, {"fault:conserva_red"})

    def test_confirming_without_reference_breaks(self):
        bad, _ok = run(*self.pair(FW))
        self.assertTrue(bad)

    def test_confirming_with_different_reference_breaks(self):
        old, new = self.pair(FW)
        ref = [rec(0, FW, 0, kernel={"ip nat dnat": ["+x"]}, khash={"egress_hel4": "h0", "dnat": "d9"})]
        bad, _ok = run(old, new, ref)
        self.assertTrue(bad)

    def test_confirming_with_failed_reference_breaks(self):
        old, new = self.pair(FW)
        bad, _ok = run(old, new, [rec(0, FW, 1)])
        self.assertTrue(bad)

    def test_confirming_already_applied_is_admitted(self):
        old, new = self.pair(FW)
        bad, ok = run(old, new, [rec(0, FW, 0)])   # clean store: nothing to do, same end state
        self.assertEqual(bad, [])
        self.assertEqual({d["rule"] for d in ok}, {"fault:conserva_red"})

    def test_confirming_pending_keeps_network_without_reference(self):
        old = [rec(0, FW, 0, kernel=TOUCHED, cmds=NFT, khash=K_AFTER)]
        new = [rec(0, FW, 75)]
        bad, ok = run(old, new)
        self.assertEqual(bad, [])
        self.assertEqual({d["rule"] for d in ok}, {"fault:pendiente", "fault:conserva_red"})

    def test_reference_step_mismatch_breaks(self):
        old, new = self.pair(FW)
        bad, _ok = run(old, new, [rec(0, PLAIN, 0)])
        self.assertIn("ref_step_mismatch", {d["what"] for d in bad})


class NormalVariantsExact(unittest.TestCase):
    def test_rules_empty_and_any_difference_breaks(self):
        self.assertEqual(wl.RULES, [])
        old = [rec(0, PLAIN, 1, kernel=TOUCHED, cmds=NFT, khash=K_AFTER, reset=False)]
        new = [rec(0, PLAIN, 0, reset=False)]
        p = wl.Exact()
        p.exact = wl.Exact()
        bad, ok = gate.compare(old, new, {"base": "b0", "variant": "real", "fault": None}, p)
        self.assertEqual(ok, [])
        self.assertTrue(bad)


if __name__ == "__main__":
    unittest.main()
