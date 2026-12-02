#!/usr/bin/env python3
"""Change of instance of a dedicated IP (A -> B of the same order), with REAL conntrack.

Codex infra review round 2 (02/12), the decisive test, on the redesign
WITHOUT direct transfer: VM A (1096) holds the dedicated IP with a long TCP
session open; the order's MT becomes VM B (1097) (rebind / restore with a new
proxmoxId) -> the slot is `releasing`, reserved for the order. B must NOT get
the IP until BOTH bases proved that A no longer uses it; then functions make a
NEW assignment of the same IP to B:

  1. A has the dedicated IP, a long session open through it
  2. release reserved for the order, reconcile done but cleanup not run yet
     (the window between reconcile_egress_dedicated() and ded_after_lock()):
     A's long session still holds the IP in conntrack -> B must NOT leave
     with it (even with a stale state entry that names B)
  3. cleanup FAILS (`conntrack -L` errors like without CAP_NET_ADMIN): no ack,
     A's session untouched, B still without the IP
  4. cleanup DELAYED (time budget exhausted): no ack, the pending pair is lost
     but nothing is promoted; the NEXT pass cleans by address and acks
  5. this base acked, the OTHER base did not: B still without the IP
  6. both acked -> new assignment (functions) -> B leaves by the dedicated IP
     and this base writes `applied.<base> = bindingId` (under state_lock)
  7. A's old flows are really gone from the kernel table
  8. a LATE cleanup pass (prepared while the slot was releasing) runs after
     B got the IP and opened a session: it re-reads the slot and does not
     touch conntrack -> B's session survives (Codex r2 #4)

conntrack: the real `conntrack` binary if present, ALWAYS behind a wrapper in
tmp/bin that logs every call and injects the failure (Codex r2 #7: the native
path used to bypass both); otherwise a shim over pyroute2's ctnetlink (REAL
kernel flows in the user+net namespace, same -L/-D -s/-q semantics and return
codes as conntrack-tools 1.4.8 measured on b0). CT_BACKEND=real|pyroute2
forces one; CT_REAL_BINARY points the wrapper at another binary (to test the
wrapper itself). Without either the test says SKIP and fails (exit 2): it is
not a pass. Set PYROUTE2_PYTHON to an interpreter with pyroute2 if `python3`
lacks it.

Run: python3 base/snippets/test-egress-dedicated-handover-netns.py   (~30 s)
"""
from __future__ import annotations

import copy
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("ded_netns", HERE / "test-egress-dedicated-netns.py")
D = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(D)
P = D.P
MAIN, VM_A, VM_B = P.MAIN, P.VM_A, P.VM_B
A_DED, POOL_A = D.A_DED, D.POOL_A
OTHER_BASE = D.OTHER_BASE
sh, check, seen, Long = P.sh, P.check, P.seen, P.Long
KEY, OTHER_KEY = MAIN.replace(".", "-"), OTHER_BASE.replace(".", "-")

SHIM = r'''#!%(py)s
"""conntrack subset over pyroute2 (ctnetlink): -L/-D with -s and -q."""
import os, sys
log, fail = %(log)r, %(fail)r
args = sys.argv[1:]
with open(log, "a") as fh:
    fh.write(" ".join(args) + "\n")
if os.path.exists(fail):
    sys.stderr.write("conntrack v1.4.9 (conntrack-tools): Operation not permitted\n")
    sys.exit(1)
from pyroute2.conntrack import Conntrack
op, src, rdst = args[0], None, None
i = 1
while i < len(args):
    if args[i] == "-s":
        src = args[i + 1]
    elif args[i] == "-q":
        rdst = args[i + 1]
    i += 2
ct = Conntrack()
hits = [e for e in ct.dump_entries()
        if (src is None or e.tuple_orig.saddr == src) and (rdst is None or e.tuple_reply.daddr == rdst)]
if op == "-L":
    for e in hits:
        print(e)
    sys.stderr.write("conntrack v1.4.8 (conntrack-tools): %%d flow entries have been shown.\n" %% len(hits))
    sys.exit(0)
if op == "-D":
    for e in hits:
        ct.entry("del", tuple_orig=e.tuple_orig)
    sys.stderr.write("conntrack v1.4.8 (conntrack-tools): %%d flow entries have been deleted.\n" %% len(hits))
    sys.exit(0 if hits else 1)
sys.exit(2)
'''


WRAP = r'''#!/bin/sh
# Wrapper over the REAL conntrack: same call log and failure injection as the
# pyroute2 shim (Codex r2 #7).
printf '%%s\n' "$*" >> %(log)s
if [ -e %(fail)s ]; then
  echo "conntrack v1.4.9 (conntrack-tools): Operation not permitted" >&2
  exit 1
fi
exec %(real)s "$@"
'''


class FakeFirestore:
    """Just enough Firestore for the acks: one dict ledger, transactions apply
    `baseAck.<key>` / `applied.<key>` writes to it."""
    SERVER_TIMESTAMP = "TS"
    DELETE_FIELD = object()

    def __init__(self, ledger):
        self.ledger, self.writes = ledger, []

    @staticmethod
    def transactional(fn):
        return lambda txn: fn(txn)

    def client(self):
        return self

    def collection(self, name):
        assert name == "egressDedicatedSlots", name
        return self

    def transaction(self):
        fs = self

        class T:
            def update(self, ref, payload):
                for path, val in payload.items():
                    root, key = path.split(".", 1)
                    key = key.strip("`")
                    slot = fs.ledger[ref.id].setdefault(root, {})
                    if val is fs.DELETE_FIELD or type(val).__name__ == "Sentinel":
                        slot.pop(key, None)
                    else:
                        slot[key] = val
                    fs.writes.append((ref.id, root, key, val))
        return T()

    def document(self, i):
        fs = self

        class Ref:
            id = str(i)

            def get(self, transaction=None):
                d = fs.ledger.get(str(i))

                class Snap:
                    exists = d is not None

                    def to_dict(self):
                        return copy.deepcopy(d)
                return Snap()
        return Ref()


def _pyroute2_python() -> str:
    for py in [os.environ.get("PYROUTE2_PYTHON"), sys.executable, "python3"]:
        if py and subprocess.run([py, "-c", "import pyroute2.conntrack"], capture_output=True).returncode == 0:
            return shutil.which(py) or py
    return ""


def conntrack_tool(tmp: Path, log: Path, fail: Path) -> str:
    """'real' | 'pyroute2' | '' (none). Installs tmp/bin/conntrack first in
    PATH: a wrapper over the real binary, or the pyroute2 shim. Both log every
    call to `log` and fail like `conntrack -L` without CAP_NET_ADMIN while
    `fail` exists."""
    import shlex
    b = tmp / "bin"
    b.mkdir(exist_ok=True)
    want = os.environ.get("CT_BACKEND", "")
    real = os.environ.get("CT_REAL_BINARY") or shutil.which("conntrack")
    if real and want in ("", "real"):
        (b / "conntrack").write_text(WRAP % {"log": shlex.quote(str(log)), "fail": shlex.quote(str(fail)),
                                             "real": shlex.quote(str(real))})
        tool = "real"
    else:
        py = _pyroute2_python() if want in ("", "pyroute2") else ""
        if not py:
            return ""
        (b / "conntrack").write_text(SHIM % {"py": py, "log": str(log), "fail": str(fail)})
        tool = "pyroute2"
    (b / "conntrack").chmod(0o755)
    os.environ["PATH"] = f"{b}:{os.environ['PATH']}"
    return tool


def flows_of(pub: str) -> list[str]:
    r = sh("conntrack", "-L", "-q", pub, check=False)
    return [l for l in r.stdout.splitlines() if l.strip()]


def run_inside():
    tmp = Path(tempfile.mkdtemp(prefix="ded-handover-"))
    ctlog, ctfail = tmp / "conntrack.log", tmp / "conntrack.fail"
    tool = conntrack_tool(tmp, ctlog, ctfail)
    if not tool:
        print("SKIP: neither conntrack nor pyroute2 available -> NOT a pass "
              "(install conntrack-tools or set PYROUTE2_PYTHON)")
        sys.exit(2)
    print(f"conntrack: {tool} (real kernel flows)")
    inc = tmp / "nftables.d"
    inc.mkdir()
    (inc / "base-nat-elements.nft").write_text("# empty\n")
    conf = tmp / "nftables.conf"
    conf.write_text(P.base_conf(inc))
    defaults = tmp / "base-nat"
    defaults.write_text(f"MAIN_IPV4={MAIN}\n")
    topo = P.Topo(tmp)
    server = None
    try:
        topo.build()
        for block in (D.DED_HEL, D.DED_FSN):
            topo.ns(topo.inet, "ip", "route", "add", block, "via", MAIN)
        sh("nft", "-f", str(conf))
        server = subprocess.Popen(["nsenter", "-t", str(topo.inet), "-n", "python3", "-c",
                                   P.ECHO_SERVER % P.ECHO],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(0.5)
        env = dict(os.environ, NFT_CONF=str(conf), BASE_NAT_DEFAULTS=str(defaults), NFT_INCLUDE_DIR=str(inc))
        sh(sys.executable, str(HERE / "persist-egress-pools-nft.py"), "--apply", env=env)
        sh(sys.executable, str(HERE / "persist-egress-dedicated-nft.py"), "--apply", env=env)
        mod = P.load_sync_module(tmp, inc)
        mod.MAIN_IPV4 = MAIN
        mod._iface_exists = lambda i: sh("ip", "link", "show", "dev", i, check=False).returncode == 0
        mod.EGRESS_DED_CONFIG_CACHE = tmp / "egress-dedicated.json"
        mod.EGRESS_DED_BLACKHOLES_FILE = tmp / "egress-dedicated-blackholes.json"
        cfg = D.ded_config(fleet=True)            # HEL block on this base, FSN on the other

        ledger = {"1": {"index": 1, "state": "assigned", "hel": A_DED[0], "fsn": A_DED[1], "orderId": "o1",
                        "serverId": "sA", "vmid": 1096, "bindingId": "bA", "applied": {}}}
        fs = FakeFirestore(ledger)
        mod.firestore = fs
        mod.ensure_firebase = lambda: True
        mod._ded_ledger_all = lambda: copy.deepcopy(ledger)
        mod._ded_ledger_releasing = lambda: {k: copy.deepcopy(v) for k, v in ledger.items()
                                             if v.get("state") == "releasing"}

        def lock_part(d):
            mod.reconcile_egress_dedicated(d, cfg, P.config())

        def full_pass(d):
            lock_part(d)
            mod.ded_after_lock()

        d = D.desired(mod, a=A_DED, b=("", ""))
        mod.reconcile_egress_pools(d, P.config())

        print("1) A holds the dedicated IP; long session open")
        full_pass(d)
        check("A leaves by the dedicated IP", seen(topo, VM_A), A_DED[0])
        check("applied ack written for bA", ledger["1"]["applied"].get(KEY), "bA")
        long_a = Long(topo, VM_A)
        check("A's long session on the dedicated IP", long_a.ask(), A_DED[0])
        check("A's flows in the kernel table", len(flows_of(A_DED[0])) >= 1, True)

        print("2) change of instance A -> B: release reserved for the order; the window "
              "between reconcile and cleanup")
        ledger["1"].update(state="releasing", bindingId=None, applied={}, releaseId="h1",
                           ackRequired=sorted([KEY, OTHER_KEY]), baseAck={},
                           reservedForOrder="o1", reservedServerId="sB")
        # the mirror moved to B: even a stale state entry naming B must not map it
        d = D.desired(mod, a=("", ""), b=A_DED)
        lock_part(d)                              # map re-rendered, cleanup NOT run yet
        check("map has neither A nor B", mod._nft_ded_elements("egress_ded_hel4"), {})
        check("A's established session still holds the IP (conntrack)", long_a.ask(), A_DED[0])
        check("B does NOT leave by the dedicated IP meanwhile", seen(topo, VM_B) != A_DED[0], True)
        check("A's NEW connections no longer get it", seen(topo, VM_A) != A_DED[0], True)
        late = (list(mod._DED_PENDING["flush"]), mod._DED_PENDING["acks"])   # kept for step 8
        mod._DED_PENDING.update(flush=[], acks=None)   # drop this pass's cleanup

        print("3) cleanup FAILS (listing error) -> no ack")
        ctfail.write_text("1")
        full_pass(d)
        ctfail.unlink()
        check("no ack written", ledger["1"]["baseAck"], {})
        check("A's session untouched", long_a.ask(), A_DED[0])
        check("B still without the IP", seen(topo, VM_B) != A_DED[0], True)

        print("4) cleanup DELAYED (budget exhausted) -> no ack; the next pass cleans by address")
        mod.DED_CONNTRACK_BUDGET_S = -1
        full_pass(d)
        check("no ack while the budget is exhausted", ledger["1"]["baseAck"], {})
        check("A's flows still there", len(flows_of(A_DED[0])) >= 1, True)
        mod.DED_CONNTRACK_BUDGET_S = 30
        ctlog.write_text("")
        full_pass(d)                               # nothing pending to flush: the ack path cleans
        calls = ctlog.read_text().splitlines()
        check("ack path deleted every flow of the address", f"-D -q {A_DED[0]}" in calls, True)
        check("and listed it successfully before acking", f"-L -q {A_DED[0]}" in calls, True)
        check("this base acked h1", (ledger["1"]["baseAck"].get(KEY) or {}).get("releaseId"), "h1")
        check("A's flows gone from the kernel", flows_of(A_DED[0]), [])
        # (its client may print a ConnectionResetError: the server never saw
        # the re-NATed packets as its connection)
        check("A's old session cannot keep the dedicated IP", long_a.ask() != A_DED[0], True)

        print("5) the OTHER base has not acked -> still releasing, B still without the IP")
        full_pass(d)
        check("B still without the IP", seen(topo, VM_B) != A_DED[0], True)
        check("map still empty", mod._nft_ded_elements("egress_ded_hel4"), {})

        print("6) other base acks -> functions assign it again (new binding) to B; applied ack")
        ledger["1"]["baseAck"][OTHER_KEY] = {"releaseId": "h1"}
        ledger["1"].update(state="assigned", serverId="sB", vmid=1097, bindingId="bB", applied={},
                           releaseId=None, ackRequired=None, baseAck={}, reservedForOrder=None,
                           reservedServerId=None)
        # the new assignment re-triggers `sync egress`, which re-reads B's mirror
        # (earlier passes had sanitized it out of the local state, as they must)
        d = D.desired(mod, a=("", ""), b=A_DED)
        full_pass(d)
        check("B leaves by the dedicated IP", seen(topo, VM_B), A_DED[0])
        check("A does not", seen(topo, VM_A) != A_DED[0], True)
        check("applied ack for bB", ledger["1"]["applied"].get(KEY), "bB")
        full_pass(d)
        n = len([w for w in fs.writes if w[1] == "applied"])
        full_pass(d)
        check("applied written only on change", len([w for w in fs.writes if w[1] == "applied"]), n)

        print("7) only B's flows remain on the address")
        flows = flows_of(A_DED[0])
        check("no flow of A on the dedicated IP", any(f"saddr={VM_A}" in f for f in flows), False)
        long_a.close()

        print("8) a LATE cleanup (prepared while releasing) runs after B got the IP")
        long_b = Long(topo, VM_B)
        check("B's long session on the dedicated IP", long_b.ask(), A_DED[0])
        ctlog.write_text("")
        mod._DED_PENDING["flush"] = late[0] + [(VM_A, A_DED[0], "1")]
        mod._DED_PENDING["acks"] = late[1] if late[1] is not None else (set(), {
            "1": dict(ledger["1"], state="releasing", releaseId="h1", baseAck={})})
        mod.ded_after_lock()
        calls = ctlog.read_text().splitlines()
        check("the late pass ran NO conntrack -D", [c for c in calls if c.startswith("-D")], [])
        check("B's session survives", long_b.ask(), A_DED[0])
        long_b.close()
        print("ALL OK")
    finally:
        if server:
            server.kill()
        topo.close()


def main():
    if os.environ.get("_DED_HANDOVER_INSIDE") != "1":
        env = dict(os.environ, _DED_HANDOVER_INSIDE="1")
        r = subprocess.run(["unshare", "-rn", sys.executable, __file__], env=env, timeout=240)
        sys.exit(r.returncode)
    run_inside()


if __name__ == "__main__":
    main()
