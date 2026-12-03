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
import json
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
MIGRATE = ["sync", "277", "2a01:4f9::c9", "node=0000266-KDM-9755"]   # migrate_vm.sh


TOKENS = {277: ["10.65.1.2", "2a01:4f9::c9", "20277"], 278: ["10.65.1.3", "2a01:4f9::ca", "20278"]}
PRISTINE = {}


def policy():
    p = wl.FaultPolicy("synthetic", vm_tokens=TOKENS, pristine=lambda path: PRISTINE.get(path))
    p.exact = wl.Exact()
    return p


def run(old, new, ref=None):
    return gate.compare(old, new, {"base": "b0", "variant": "real", "fault": "synthetic"}, policy(), ref)


class ConfirmsChange(unittest.TestCase):
    def test_paths(self):
        for argv in (FW, SMB, POLICY, FLAGS, MIGRATE, ["sync", "277", "--require-anything"]):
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
        self.assertEqual({d["rule"] for d in ok}, {"fault:conserva_red", "estado_final:explicado_por_sus_diferencias"})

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
        self.assertEqual({d["rule"] for d in ok}, {"fault:conserva_red", "estado_final:explicado_por_sus_diferencias"})

    def test_confirming_rc0_cannot_omit_an_external_effect(self):
        # Codex r7 #5: rc 0 everywhere, identical kernel/files hashes; the old
        # one and the reference reload nginx, the new one omits it
        reload = [{"cmd": "systemctl", "args": ["reload", "nginx"], "rc": 0}]
        old = [rec(0, FW, 0, cmds=reload)]
        new = [rec(0, FW, 0)]
        bad, _ok = run(old, new, [rec(0, FW, 0, cmds=reload)])
        self.assertIn("cmds", {d["what"] for d in bad})
        # equal to the reference (which did not reload either): admitted
        bad, ok = run(old, new, [rec(0, FW, 0)])
        self.assertEqual(bad, [])
        # off a confirming path the sub-multiset rule stays
        bad, _ok = run([rec(0, PLAIN, 0, cmds=reload)], [rec(0, PLAIN, 0)], [rec(0, PLAIN, 0, cmds=reload)])
        self.assertEqual(bad, [])

    def test_external_commands_are_an_ordered_sequence(self):
        # Codex r8: `nginx -t` then the reload; the inverse order (or a
        # reordered subset) is a difference even with the same multiset
        t = {"cmd": "nginx", "args": ["-t"], "rc": 0}
        rl = {"cmd": "systemctl", "args": ["reload", "nginx"], "rc": 0}
        old = [rec(0, PLAIN, 1, cmds=[t, rl])]
        bad, _ok = run(old, [rec(0, PLAIN, 1, cmds=[rl, t])], [rec(0, PLAIN, 1, cmds=[t, rl])])
        self.assertIn("cmds", {d["what"] for d in bad})
        # an ordered subsequence off a confirming path: admitted
        bad, _ok = run(old, [rec(0, PLAIN, 1, cmds=[t])], [rec(0, PLAIN, 1, cmds=[t, rl])])
        self.assertEqual(bad, [])
        # confirming rc 0: the reference's sequence, normalized like old/new
        # (stdin and the read-only commands drop out the same way) -> admitted
        ro = {"cmd": "nft", "args": ["list", "ruleset"], "rc": 0}
        bad, _ok = run([rec(0, FW, 0, cmds=[t, rl])], [rec(0, FW, 0, cmds=[t])],
                       [rec(0, FW, 0, cmds=[ro, t])])
        self.assertEqual(bad, [])
        # ...and the old one's commands reordered are not, even if the
        # reference happened to run them in that order
        bad, _ok = run([rec(0, FW, 0, cmds=[t, rl])], [rec(0, FW, 0, cmds=[rl, t])],
                       [rec(0, FW, 0, cmds=[rl, t])])
        self.assertIn("cmds", {d["what"] for d in bad})

    def test_confirming_pending_keeps_network_without_reference(self):
        old = [rec(0, FW, 0, kernel=TOUCHED, cmds=NFT, khash=K_AFTER)]
        new = [rec(0, FW, 75)]
        bad, ok = run(old, new)
        self.assertEqual(bad, [])
        self.assertEqual({d["rule"] for d in ok}, {"fault:pendiente", "fault:conserva_red", "estado_final:explicado_por_sus_diferencias"})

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


class W2RestrictedToTheStepVm(unittest.TestCase):
    """Codex r6 #4."""

    def test_state_json_change_of_another_vm_breaks(self):
        path = "/var/lib/base-nat/state.json"
        PRISTINE[path] = json.dumps({"277": {"a": 1}, "278": {"pair": "x"}})
        try:
            old = [rec(0, PLAIN, 0, kernel=TOUCHED, cmds=NFT, khash=K_AFTER, fhash="f1",
                       files={path: json.dumps({"277": {"a": 2}, "278": {"pair": "x"}})})]
            # keeps 277 as the old one left it but EMPTIES 278's pair
            new = [rec(0, PLAIN, 0, fhash="f2", files={path: json.dumps({"277": {"a": 2}, "278": {}})})]
            bad, _ok = run(old, new)
            self.assertIn("files", {d["what"] for d in bad})
            # the new one keeping 277 as it was (pristine) and 278 untouched: accepted
            new = [rec(0, PLAIN, 0)]
            bad, ok = run(old, new)
            self.assertEqual(bad, [])
            self.assertIn("estado_final:explicado_por_sus_diferencias", {d["rule"] for d in ok})
        finally:
            PRISTINE.clear()

    def test_one_line_nft_elements_are_attributed_per_element(self):
        # persisted .nft keep `elements = { a, b }` on ONE line: the old one
        # dropping 277's element (the new one keeps it) is 277's change only
        path = "/etc/nftables.d/base-nat-elements.nft"
        PRISTINE[path] = ("table ip nat {\n map egress_hel4 { type ipv4_addr : ipv4_addr; "
                          "elements = { 10.65.1.2 : 203.0.113.9, 10.65.1.3 : 203.0.113.10 } }\n}\n")
        try:
            def old_dropping(elem):
                txt = PRISTINE[path].replace(elem + ", ", "").replace(", " + elem, "")
                return [rec(0, PLAIN, 0, kernel=TOUCHED, cmds=NFT, khash=K_AFTER, fhash="f1",
                            files={path: txt})]
            bad, ok = run(old_dropping("10.65.1.2 : 203.0.113.9"), [rec(0, PLAIN, 0)])
            self.assertEqual(bad, [])
            self.assertIn("fault:conserva_red", {d["rule"] for d in ok if d["what"] == "files"})
            # the old one dropping ANOTHER VM's element (278) on a `sync 277` step
            bad, _ok = run(old_dropping("10.65.1.3 : 203.0.113.10"), [rec(0, PLAIN, 0)])
            self.assertIn("files", {d["what"] for d in bad})
        finally:
            PRISTINE.clear()

    def test_old_only_kernel_lines_of_another_vm_break(self):
        other = {"ip nat egress_hel4": ["-10.65.1.3 : 203.0.113.10"]}       # VM 278
        old = [rec(0, PLAIN, 0, kernel=other, cmds=NFT, khash=K_AFTER)]
        bad, _ok = run(old, [rec(0, PLAIN, 0)])
        self.assertIn("kernel", {d["what"] for d in bad})
        # a full sync over the synthetic VMs may: when 278 is one of them
        o = rec(0, ["sync"], 0, kernel=other, cmds=NFT, khash=K_AFTER)
        o["step"]["vms"] = [278]
        n = rec(0, ["sync"], 0)
        n["step"]["vms"] = [278]
        bad, _ok = run([o], [n])
        self.assertEqual(bad, [])

    def test_extra_external_command_breaks(self):
        old = [rec(0, PLAIN, 0, kernel=TOUCHED, cmds=NFT, khash=K_AFTER)]
        new = [rec(0, PLAIN, 0, cmds=[{"cmd": "systemctl", "args": ["reload", "nginx"], "rc": 0}])]
        bad, _ok = run(old, new)
        self.assertIn("cmds", {d["what"] for d in bad})

    def test_reset_step_never_skips_the_final_hash(self):
        # identical deltas, different end state -> unexplained
        old = [rec(0, PLAIN, 0, khash=K_BEFORE)]
        new = [rec(0, PLAIN, 0, khash=K_AFTER)]
        bad, _ok = run(old, new)
        self.assertEqual([d["what"] for d in bad], ["state_hash"])
        # a different files hash explained only by a kernel delta -> still unexplained
        old = [rec(0, PLAIN, 0, kernel=TOUCHED, cmds=NFT, khash=K_AFTER, fhash="f1")]
        new = [rec(0, PLAIN, 0, fhash="f2")]
        bad, _ok = run(old, new)
        self.assertIn("state_hash", {d["what"] for d in bad})


class TimerElements(unittest.TestCase):
    """Codex r6 #3: a chain comment with «(expires)» after the last set of a
    table was attributed to that set, and the emptying was by NAME across
    tables: the permanent elements of cust_closed / cust_trust_pub6 vanished."""

    RS = "\n".join([
        "table ip6 rdpguard {",
        "\tset bf_auto {",
        "\t\ttype ipv6_addr",
        "\t\tflags dynamic,timeout",
        "\t\ttimeout 1d",
        "\t\telements = { 2001:db8::1 expires 3h,",
        "\t\t\t     2001:db8::2 expires 1h }",
        "\t}",
        "\tset cust_trust_pub6 {",
        "\t\ttype ipv6_addr . ipv6_addr",
        "\t\tflags interval",
        "\t\telements = { 2001:db8:1::/64 . 2001:db8::9 }",
        "\t}",
        "\tchain pre {",
        '\t\tip6 saddr @bf_auto drop comment "auto-blocked (expires)"',
        "\t}",
        "}",
        "table ip rdpguard {",
        "\tset mixed {",
        "\t\ttype ipv4_addr",
        "\t\tflags timeout",
        '\t\telements = { 192.0.2.1 comment "permanent, no timer",',
        "\t\t\t     192.0.2.2 timeout 1h expires 59m }",
        "\t}",
        "\tset cust_closed {",
        "\t\ttype inet_proto . inet_service",
        "\t\telements = { tcp . 10593,",
        "\t\t\t     udp . 20593 }",
        "\t}",
        "\tchain closed {",
        '\t\tmeta l4proto . th dport @cust_closed drop comment "x (expires)"',
        "\t}",
        "}", ""])

    def test_only_elements_with_a_real_timer_are_removed(self):
        rs, removed = gate.strip_dynamic_sets(self.RS, "")
        self.assertEqual(sorted((f, t, n) for f, t, n, _e in removed),
                         [("ip", "rdpguard", "mixed"), ("ip6", "rdpguard", "bf_auto"),
                          ("ip6", "rdpguard", "bf_auto")])
        self.assertIn("2001:db8:1::/64 . 2001:db8::9", rs)
        self.assertIn("tcp . 10593", rs)
        self.assertIn("udp . 20593", rs)
        self.assertIn('192.0.2.1 comment "permanent, no timer"', rs)
        self.assertNotIn("expires", rs.split("chain pre")[0])
        self.assertIn('comment "x (expires)"', rs)       # rules untouched
        # the check: loaded == snapshot minus EXACTLY those elements
        self.assertEqual(gate.check_loaded_ruleset(self.RS, rs, removed), [])
        lost = rs.replace("tcp . 10593,\n\t\t\t     ", "")
        diffs = gate.check_loaded_ruleset(self.RS, lost, removed)
        self.assertTrue(diffs and diffs[0]["missing_elements"] == ["tcp . 10593"])

    def test_a_named_dynamic_set_is_refused(self):
        with self.assertRaises(RuntimeError):
            gate.strip_dynamic_sets(self.RS, "nft add element ip rdpguard mixed { 1.2.3.4 }")
