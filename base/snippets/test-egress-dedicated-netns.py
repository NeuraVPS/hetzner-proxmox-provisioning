#!/usr/bin/env python3
"""End-to-end test of the dedicated MT IPv4 («IP dedicada») on a FAKE base.

Same harness as test-egress-pools-netns.py (user + network namespaces, no root,
no production; interfaces named like the real ones) on top of the pools
structure, driving the REAL persist-egress-dedicated-nft.py and
sync-base-nat.py. Each line is an assert:

  1. structure with EMPTY dedicated maps changes nothing (same source IPs as
     before, ruleset only gains the new map/chain/jump)
  2. canary / fleet-wide: the VM leaves by its dedicated IP, ahead of its pool
  3. cross-region reserve: base owns only the FSN dedicated block, HEL tunnel
     -> the FSN dedicated IP of the pair (failover of the other base)
  4. no dedicated block owned -> back to the shared pool (nothing invented)
  5. the same dedicated IP on two VMs -> applied to NEITHER
  6. removing/moving an element flushes its conntrack (`-D -s priv -q pub`)
  7. inbound closed: an unsolicited packet to a dedicated IP arrives and dies
     at the base (blackhole), never forwarded, never DNATed to the VM
  8. reboot (`nft -f nftables.conf`): dedicated maps come back EMPTY, pools
     keep theirs, the jump survives
  9. sync entry points carry the dedicated pair through state.json; a
     Firestore read takes the IP away from the stale owner (rebind)
 10. EGRESS_DEDICATED_FORCE_OFF; --rollback removes only the dedicated jump

Run: python3 base/snippets/test-egress-dedicated-netns.py      (~15 s)
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("pools_netns", HERE / "test-egress-pools-netns.py")
P = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(P)

MAIN, VM_A, VM_B, ECHO = P.MAIN, P.VM_A, P.VM_B, P.ECHO
DED_HEL, DED_FSN = "198.18.0.0/25", "198.18.0.128/25"
A_DED = ("198.18.0.5", "198.18.0.133")
B_DED = ("198.18.0.6", "198.18.0.134")
POOL_A = ("203.0.113.5", "203.0.113.69")
OTHER_BASE = "192.0.2.250"
sh, check, seen, Long = P.sh, P.check, P.seen, P.Long


def ded_config(enabled=True, fleet=False, canary=(1096,), hel_owner=MAIN, fsn_owner=OTHER_BASE):
    return {"enabled": enabled, "fleetWide": fleet, "canaryVmids": list(canary),
            "pools": {"hel": {"cidrs": [DED_HEL], "kind": "failover", "activeServerIp": hel_owner},
                      "fsn": {"cidrs": [DED_FSN], "kind": "failover", "activeServerIp": fsn_owner}}}


def desired(mod, a=A_DED, b=B_DED):
    d = P.desired(mod)
    d[1096]["egressDedHel"], d[1096]["egressDedFsn"] = a
    d[1097]["egressDedHel"], d[1097]["egressDedFsn"] = b
    return d


def L(d):
    """Ledger that backs every dedicated pair of `d` (what Firestore would say)."""
    return {str(i + 1): {"state": "assigned", "hel": e["egressDedHel"], "fsn": e["egressDedFsn"],
                         "vmid": v, "orderId": f"o{v}"}
            for i, (v, e) in enumerate(sorted(d.items())) if e.get("egressDedHel") or e.get("egressDedFsn")}


def ded_rec(mod, d, cfg, ledger=None):
    """reconcile + the out-of-lock part, with the ledger Firestore would return."""
    mod._ded_ledger_all = lambda: (L(d) if ledger is None else ledger)
    mod.reconcile_egress_dedicated(d, cfg, P.config())
    mod.ded_after_lock()


def probe_counts() -> tuple[int, int]:
    out = sh("nft", "list", "table", "ip", "probe").stdout
    pre = re.search(r"chain cnt_pre \{.*?packets (\d+)", out, re.S)
    fwd = re.search(r"chain cnt_fwd \{.*?packets (\d+)", out, re.S)
    return int(pre.group(1)), int(fwd.group(1))


def knock(topo, ip: str, port: int = 9001) -> str:
    code = ("import socket,sys\n"
            "s=socket.socket();s.settimeout(1.5)\n"
            f"try:\n s.connect(('{ip}',{port}));print('OPEN')\n"
            "except Exception as e:\n print('CLOSED')\n")
    return topo.ns(topo.inet, "python3", "-c", code, check=False).stdout.strip()


def run_inside():
    tmp = Path(tempfile.mkdtemp(prefix="ded-netns-"))
    inc = tmp / "nftables.d"
    inc.mkdir()
    (inc / "base-nat-elements.nft").write_text("# empty\n")
    conf = tmp / "nftables.conf"
    conf.write_text(P.base_conf(inc))
    defaults = tmp / "base-nat"
    defaults.write_text(f"MAIN_IPV4={MAIN}\n")
    # conntrack is not available in the namespace: a shim records the calls.
    shim = tmp / "bin"
    shim.mkdir()
    ctlog = tmp / "conntrack.log"
    (shim / "conntrack").write_text(f"#!/bin/sh\necho \"$@\" >> {ctlog}\nexit 1\n")
    (shim / "conntrack").chmod(0o755)
    os.environ["PATH"] = f"{shim}:{os.environ['PATH']}"
    topo = P.Topo(tmp)
    server = guest_srv = None
    try:
        topo.build()
        for block in (DED_HEL, DED_FSN):          # Hetzner routes both /25 here
            topo.ns(topo.inet, "ip", "route", "add", block, "via", MAIN)
        sh("nft", "-f", str(conf))
        server = subprocess.Popen(["nsenter", "-t", str(topo.inet), "-n", "python3", "-c",
                                   P.ECHO_SERVER % ECHO],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        # a service inside the guest that an inbound packet must NEVER reach
        guest_srv = subprocess.Popen(["nsenter", "-t", str(topo.guest), "-n", "python3", "-c",
                                      P.ECHO_SERVER % ("0.0.0.0", 9001)],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(0.5)
        env = dict(os.environ, NFT_CONF=str(conf), BASE_NAT_DEFAULTS=str(defaults), NFT_INCLUDE_DIR=str(inc))
        sh(sys.executable, str(HERE / "persist-egress-pools-nft.py"), "--apply", env=env)
        mod = P.load_sync_module(tmp, inc)
        mod.MAIN_IPV4 = MAIN
        mod.EGRESS_DED_CONFIG_CACHE = tmp / "egress-dedicated.json"
        mod.EGRESS_DED_BLACKHOLES_FILE = tmp / "egress-dedicated-blackholes.json"
        d = desired(mod)
        mod.reconcile_egress_pools(d, P.config())           # pools: canary 1096, HEL owned
        persist = [sys.executable, str(HERE / "persist-egress-dedicated-nft.py")]

        print("0) before: pools canary")
        before_a, before_b = seen(topo, VM_A), seen(topo, VM_B)
        check("vm1096 (pool canary)", before_a, POOL_A[0])
        check("vm1097", before_b, MAIN)

        print("1) structure: dry run changes nothing, --apply is inert with empty maps")
        rs0 = sh("nft", "list", "ruleset").stdout
        conf0 = conf.read_text()
        out = sh(*persist, env=env).stdout
        check("dry run: ruleset untouched", sh("nft", "list", "ruleset").stdout == rs0, True)
        check("dry run: file untouched", conf.read_text() == conf0, True)
        check("dry run says SIMULACRO", "SIMULACRO" in out, True)
        long_pool = Long(topo, VM_A)
        check("long session before", long_pool.ask(), POOL_A[0])
        sh(*persist, "--apply", env=env)
        post = sh("nft", "-a", "list", "chain", "ip", "nat", "postrouting").stdout
        check("ded jump before pools jump",
              post.index("jump egress_dedicated") < post.index("jump egress_pools"), True)
        check("vm1096 unchanged", seen(topo, VM_A), before_a)
        check("vm1097 unchanged", seen(topo, VM_B), before_b)
        check("established session unchanged", long_pool.ask(), POOL_A[0])
        rs1 = sh("nft", "list", "ruleset").stdout
        removed = [l for l in rs0.splitlines() if l not in rs1.splitlines()]
        check("ruleset only gained lines (nothing removed)", removed, [])
        check("second --apply is a no-op", "ya aplicado" in sh(*persist, "--apply", env=env).stdout, True)
        check("persisted file validates", sh("nft", "-c", "-f", str(conf), check=False).returncode, 0)
        check("file has no dedicated elements include", "egress-dedicated" in conf.read_text()
              and "include" not in "".join(l for l in conf.read_text().splitlines() if "dedicated" in l), True)
        ded_rec(mod, d, None)
        check("config absent: vm1096", seen(topo, VM_A), POOL_A[0])
        ded_rec(mod, d, ded_config(enabled=False))
        check("enabled=false: vm1096", seen(topo, VM_A), POOL_A[0])

        print("7a) inbound to a dedicated IP BEFORE the blackhole loops back out (the test discriminates)")
        sh("nft", "-f", "-", stdin=(
            "table ip probe {\n"
            " chain cnt_pre {\n  type filter hook prerouting priority -300;\n  ip daddr 198.18.0.0/24 counter\n }\n"
            " chain cnt_fwd {\n  type filter hook forward priority -300;\n  ip daddr 198.18.0.0/24 counter\n }\n"
            "}\n"))
        sh("ip", "route", "del", DED_HEL, check=False)
        sh("ip", "route", "del", "blackhole", DED_HEL, check=False)
        pre0, fwd0 = probe_counts()
        knock(topo, A_DED[0])
        pre1, fwd1 = probe_counts()
        check("without blackhole the base forwards it", fwd1 > fwd0, True)

        print("2) canary, then fleet-wide; dedicated wins over the pool")
        ded_rec(mod, d, ded_config())
        check("blackhole installed for the HEL /25",
              "blackhole" in sh("ip", "route", "show", "type", "blackhole", DED_HEL).stdout, True)
        check("blackhole installed for the FSN /25 too",
              "blackhole" in sh("ip", "route", "show", "type", "blackhole", DED_FSN).stdout, True)
        check("vm1096 (ded canary)", seen(topo, VM_A), A_DED[0])
        check("vm1097 (not canary)", seen(topo, VM_B), MAIN)
        check("established pool session kept its address", long_pool.ask(), POOL_A[0])
        long_ded = Long(topo, VM_A)
        check("new long session", long_ded.ask(), A_DED[0])
        ded_rec(mod, d, ded_config(fleet=True))
        check("vm1097 fleet-wide", seen(topo, VM_B), B_DED[0])

        print("7b) inbound closed with the blackhole")
        pre2, fwd2 = probe_counts()
        res = knock(topo, A_DED[0])
        pre3, fwd3 = probe_counts()
        check("unsolicited packet to a dedicated IP: no connection", res, "CLOSED")
        check("it reached the base", pre3 > pre2, True)
        check("and died there (not forwarded, not DNATed)", fwd3 == fwd2, True)
        rg = sh("ip", "route", "get", A_DED[0], check=False)
        check("route lookup refuses it (blackhole)", rg.returncode != 0 or rg.stdout.startswith("blackhole"), True)
        check("the outbound session still works (replies de-NAT before routing)",
              long_ded.ask(), A_DED[0])

        print("3) cross-region reserve (this base owns only the FSN dedicated block)")
        ded_rec(mod, d, ded_config(fleet=True, hel_owner=OTHER_BASE, fsn_owner=MAIN))
        check("HEL tunnel -> FSN dedicated IP of the pair", seen(topo, VM_A), A_DED[1])
        topo.region("fsn")
        check("FSN tunnel -> FSN dedicated IP", seen(topo, VM_A), A_DED[1])
        topo.region("hel")

        print("4) no dedicated block owned -> back to the pool")
        ded_rec(mod, d, ded_config(fleet=True, hel_owner=OTHER_BASE, fsn_owner="192.0.2.251"))
        check("vm1096", seen(topo, VM_A), POOL_A[0])

        print("5) same dedicated IP on two VMs -> neither")
        dup = desired(mod, a=A_DED, b=A_DED)
        ded_rec(mod, dup, ded_config(fleet=True))
        check("vm1096", seen(topo, VM_A), POOL_A[0])
        check("vm1097", seen(topo, VM_B), MAIN)
        check("map empty", mod._nft_map_elements("egress_ded_hel4"), {})

        print("6) release and move flush conntrack of the old pair")
        ded_rec(mod, d, ded_config(fleet=True))
        ctlog.write_text("")
        moved = desired(mod, a=("", ""), b=A_DED)   # vm1096's IP now belongs to vm1097
        ded_rec(mod, moved, ded_config(fleet=True))
        calls = ctlog.read_text().split("\n")
        check("old pair flushed", f"-D -s {VM_A} -q {A_DED[0]}" in calls, True)
        check("vm1097's old pair flushed", f"-D -s {VM_B} -q {B_DED[0]}" in calls, True)
        check("vm1097 now leaves by the moved IP", seen(topo, VM_B), A_DED[0])
        check("vm1096 back to its pool", seen(topo, VM_A), POOL_A[0])
        check("one VM per IP in the map",
              mod._nft_map_elements("egress_ded_hel4"), {VM_B: A_DED[0]})

        print("8) reboot: dedicated maps come back EMPTY, pools keep theirs")
        ded_rec(mod, d, ded_config(fleet=True))
        check("before reboot", seen(topo, VM_A), A_DED[0])
        sh("nft", "-f", str(conf))
        check("dedicated map empty after `nft -f`", mod._nft_map_elements("egress_ded_hel4"), {})
        check("jump survived", "jump egress_dedicated" in sh("nft", "list", "chain", "ip", "nat",
                                                              "postrouting").stdout, True)
        check("vm1096 on its pool until the first sync", seen(topo, VM_A), POOL_A[0])

        print("9) real sync entry points")
        mod.NFT_INCLUDE_FILE = inc / "base-nat-elements.nft"
        mod.NFT_SIN_INET_FILE = inc / "base-nat-sin-internet.nft"
        (tmp / "egress-pools.json").write_text(json.dumps({"config": P.config()}))
        (tmp / "egress-dedicated.json").write_text(json.dumps({"config": ded_config(fleet=True)}))
        mod.write_state(mod._state_payload(d))
        mod.load_dedicated_config = lambda: ded_config(fleet=True)     # Firestore answered
        mod._ded_ledger_all = lambda: L(d)
        mod.sync_single_vmid(1096, mod._server_entry("2a01:4f9:c01f:e::448", rdp=True, samba=True),
                             delete_only=False, ipv6_override=True)
        st = json.loads((tmp / "state.json").read_text())
        check("override sync kept the dedicated pair in state", st["1096"]["egressDedHel"], A_DED[0])
        check("override sync: vm1096", seen(topo, VM_A), A_DED[0])
        # Firestore now says vm1097 holds vm1096's IP (rebind): reading it takes
        # the IP away from the stale vm1096 entry at once.
        fresh = mod._server_entry("2a01:4f9:c01f:e::449", node_id="0000238-AX162-2-LTD", ipv4=VM_B,
                                  egress_hel="203.0.113.6", egress_fsn="203.0.113.70",
                                  ded_hel=A_DED[0], ded_fsn=A_DED[1])
        class NoFS:
            def client(self):
                raise RuntimeError("no Firestore in the test")
        mod.firestore = NoFS()
        mod._ded_ledger_all = lambda: L({1097: fresh})                # slot now assigned to vm1097
        mod.ensure_firebase = lambda: True      # the Firestore path (configs come from the cache)
        mod.sync_single_vmid(1097, None, delete_only=False, server_loader=lambda: fresh)
        mod.ensure_firebase = lambda: False
        print("9b) a cached config gives EMPTY dedicated maps")
        mod.load_dedicated_config = lambda: mod._FromCache(ded_config(fleet=True))
        mod.sync_single_vmid(1097, mod._server_entry("2a01:4f9:c01f:e::449", rdp=True, samba=True),
                             delete_only=False, ipv6_override=True)
        check("cache config: map empty", mod._nft_map_elements("egress_ded_hel4"), {})
        mod.load_dedicated_config = lambda: ded_config(fleet=True)
        mod._ded_ledger_all = lambda: L({1097: fresh})
        mod.sync_single_vmid(1097, mod._server_entry("2a01:4f9:c01f:e::449", rdp=True, samba=True),
                             delete_only=False, ipv6_override=True)
        check("fresh config again: vm1097", seen(topo, VM_B), A_DED[0])
        st = json.loads((tmp / "state.json").read_text())
        check("stale owner lost the IP in state", (st["1096"]["egressDedHel"], st["1096"]["egressDedFsn"]), ("", ""))
        check("vm1097 has it", seen(topo, VM_B), A_DED[0])
        check("vm1096 back to its pool", seen(topo, VM_A), POOL_A[0])
        mod.sync_single_vmid(1097, None, delete_only=True)
        check("deleted vm1097: map empty", mod._nft_map_elements("egress_ded_hel4"), {})

        print("10) FORCE_OFF and rollback")
        mod.write_state(mod._state_payload(d))
        ded_rec(mod, d, ded_config(fleet=True))
        check("on", seen(topo, VM_A), A_DED[0])
        mod.EGRESS_DEDICATED_FORCE_OFF = True
        ded_rec(mod, d, ded_config(fleet=True))
        check("FORCE_OFF -> pool", seen(topo, VM_A), POOL_A[0])
        mod.EGRESS_DEDICATED_FORCE_OFF = False
        ded_rec(mod, d, ded_config(fleet=True))
        sh(*persist, "--rollback", "--apply", env=env)
        check("after rollback -> pool", seen(topo, VM_A), POOL_A[0])
        check("pools jump intact", "jump egress_pools" in sh("nft", "list", "chain", "ip", "nat",
                                                              "postrouting").stdout, True)
        check("rolled-back file validates", sh("nft", "-c", "-f", str(conf), check=False).returncode, 0)
        check("ded jump gone from file", "jump egress_dedicated" in conf.read_text(), False)
        check("pools jump still in file", "jump egress_pools" in conf.read_text(), True)
        for s in (long_pool, long_ded):
            s.close()
        print("ALL OK")
    finally:
        for p in (server, guest_srv):
            if p:
                p.kill()
        topo.close()


def main():
    if os.environ.get("_DED_NETNS_INSIDE") != "1":
        env = dict(os.environ, _DED_NETNS_INSIDE="1")
        r = subprocess.run(["unshare", "-rn", sys.executable, __file__], env=env, timeout=180)
        sys.exit(r.returncode)
    run_inside()


if __name__ == "__main__":
    main()
