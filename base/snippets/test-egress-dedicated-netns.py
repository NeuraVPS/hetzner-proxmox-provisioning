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
 11. ANTI-SPOOFING (key = private . node tunnel): a VM with the SAME private
     IPv4 behind ANOTHER node's tunnel never leaves with the dedicated IP;
     the cross-region reserve still works
 12. upgrade from the 02/12 structure (old map type): refused while an old map
     has elements, atomic migration when empty; rollback of sync-base-nat.py
     alone (old version on the new maps) leaves the pools intact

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
        # /sys/class/net shows the HOST in this namespace: ask ip(8) instead.
        mod._iface_exists = lambda i: sh("ip", "link", "show", "dev", i, check=False).returncode == 0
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
        check("map empty", mod._nft_ded_elements("egress_ded_hel4"), {})

        print("6) release flushes conntrack of the old pair; the IP goes to another VM only "
              "as a NEW assignment (after the acks)")
        ded_rec(mod, d, ded_config(fleet=True))
        ctlog.write_text("")
        # both slots released (no direct transfer since 02/12): the old pairs
        # leave the map and their sessions are flushed after a fresh re-read
        rel = {k: dict(v, state="releasing", releaseId="r" + k, bindingId=None) for k, v in L(d).items()}
        cur = {"l": rel}
        mod.ensure_firebase = lambda: True
        mod._ded_slot_fresh = lambda sid: (True, cur["l"].get(str(sid)))
        mod._ded_ack_releases = lambda b, l, dl: 0
        ded_rec(mod, desired(mod, a=("", ""), b=("", "")), ded_config(fleet=True), ledger=rel)
        calls = ctlog.read_text().split("\n")
        check("old pair flushed", f"-D -s {VM_A} -q {A_DED[0]}" in calls, True)
        check("vm1097's old pair flushed", f"-D -s {VM_B} -q {B_DED[0]}" in calls, True)
        # acks in -> functions assign A_DED again, to vm1097 (new binding)
        moved = desired(mod, a=("", ""), b=A_DED)
        cur["l"] = L(moved)
        ctlog.write_text("")
        ded_rec(mod, moved, ded_config(fleet=True))
        check("a new assignment flushes nothing", [c for c in ctlog.read_text().split("\n")
                                                   if c.startswith("-D")], [])
        check("vm1097 now leaves by the moved IP", seen(topo, VM_B), A_DED[0])
        check("vm1096 back to its pool", seen(topo, VM_A), POOL_A[0])
        check("one VM per IP in the map",
              mod._nft_ded_elements("egress_ded_hel4"), {(VM_B, "tun-hp238"): A_DED[0], (VM_B, "tun-fp238"): A_DED[0]})

        print("8) reboot: dedicated maps come back EMPTY, pools keep theirs")
        ded_rec(mod, d, ded_config(fleet=True))
        check("before reboot", seen(topo, VM_A), A_DED[0])
        sh("nft", "-f", str(conf))
        check("dedicated map empty after `nft -f`", mod._nft_ded_elements("egress_ded_hel4"), {})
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
        check("cache config: map empty", mod._nft_ded_elements("egress_ded_hel4"), {})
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
        check("deleted vm1097: map empty", mod._nft_ded_elements("egress_ded_hel4"), {})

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
        print("11) anti-spoofing: same private IPv4 from another node's tunnel")
        sh(*persist, "--apply", env=env)                     # jump back
        mod.write_state(mod._state_payload(d))
        ded_rec(mod, d, ded_config(fleet=True))
        check("legit vm1096 (node 238)", seen(topo, VM_A), A_DED[0])
        spoof = topo._ns()
        topo.ns(spoof, "ip", "link", "set", "lo", "up")
        sh("ip", "link", "add", "tun-hp239", "type", "veth", "peer", "name", "g-hp239", "netns", str(spoof))
        sh("ip", "link", "set", "tun-hp239", "up")
        sh("sysctl", "-qw", "net.ipv4.conf.tun-hp239.rp_filter=0")
        sh("sysctl", "-qw", "net.ipv4.conf.tun-hp239.proxy_arp=1")
        topo.ns(spoof, "ip", "link", "set", "g-hp239", "up")
        topo.ns(spoof, "ip", "addr", "add", f"{VM_A}/32", "dev", "g-hp239")
        topo.ns(spoof, "ip", "route", "add", "default", "dev", "g-hp239")
        udp_log = tmp / "udp.log"
        udp = subprocess.Popen(["nsenter", "-t", str(topo.inet), "-n", "python3", "-c",
                                "import socket,sys\n"
                                "s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);s.bind(('%s',9100))\n"
                                "f=open(sys.argv[1],'a')\n"
                                "while True:\n d,a=s.recvfrom(64);f.write(d.decode()+' '+a[0]+'\\n');f.flush()\n"
                                % ECHO[0], str(udp_log)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(0.4)
        send = ("import socket,sys\ns=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);"
                "s.bind((sys.argv[1],0));s.sendto(sys.argv[2].encode(),('%s',9100))" % ECHO[0])
        def wait_log(tag):
            g = {}
            for _ in range(30):
                g = dict(line.split() for line in udp_log.read_text().splitlines()) if udp_log.exists() else {}
                if tag in g:
                    return g
                time.sleep(0.1)
            return g

        topo.ns(topo.guest, "python3", "-c", send, VM_A, "legit")
        topo.ns(spoof, "python3", "-c", send, VM_A, "spoof")
        wait_log("legit")
        got = wait_log("spoof")
        print("    seen by the broker:", got)
        check("legit datagram leaves by the dedicated IP", got.get("legit"), A_DED[0])
        check("SPOOFER (same 10.64 IP, other node tunnel) does NOT get the dedicated IP",
              got.get("spoof") != A_DED[0] and got.get("spoof") in (POOL_A[0], MAIN), True)
        ded_rec(mod, d, ded_config(fleet=True, hel_owner=OTHER_BASE, fsn_owner=MAIN))
        topo.ns(spoof, "python3", "-c", send, VM_A, "spoof2")
        got = wait_log("spoof2")
        print("    seen by the broker:", got)
        check("cross reserve: legit still gets the FSN dedicated IP", seen(topo, VM_A), A_DED[1])
        check("cross reserve: spoofer still does not", got.get("spoof2") in (POOL_A[0], MAIN), True)
        udp.kill()

        print("12) upgrade from the 02/12 structure and rollback of sync-base-nat.py alone")
        root = HERE.parents[1]
        old_persist = tmp / "persist-old.py"
        old_persist.write_text(sh("git", "-C", str(root), "show",
                                  "a324214:base/snippets/persist-egress-dedicated-nft.py").stdout)
        check("old persist script fetched", len(old_persist.read_text()) > 1000, True)
        sh(*persist, "--rollback", "--apply", env=env)
        sh("nft", "-f", "-", stdin="flush chain ip nat egress_dedicated\n"
                                    "delete map ip nat egress_ded_hel4\ndelete map ip nat egress_ded_fsn4\n"
                                    "delete chain ip nat egress_dedicated\n")
        conf.write_text(conf.read_text())  # unchanged file still has the new block: restore old one
        bak = Path(str(conf) + ".pre-egress-dedicated")
        conf.write_text(bak.read_text())   # the file as it was before the first dedicated --apply
        sh(sys.executable, str(old_persist), "--apply", env=env)
        check("old structure installed",
              "type ipv4_addr : ipv4_addr" in sh("nft", "list", "map", "ip", "nat", "egress_ded_hel4").stdout, True)
        sh("nft", "add", "element", "ip", "nat", "egress_ded_hel4", f"{{ {VM_A} : {A_DED[0]} }}")
        r = sh(*persist, "--apply", env=env, check=False)
        check("migration REFUSED while an old map has elements", r.returncode != 0 and "ABORTO" in r.stdout + r.stderr, True)
        check("refused migration left the old map", "type ipv4_addr : ipv4_addr" in
              sh("nft", "list", "map", "ip", "nat", "egress_ded_hel4").stdout, True)
        sh("nft", "flush", "map", "ip", "nat", "egress_ded_hel4")
        dry = sh(*persist, env=env).stdout
        check("dry run shows the atomic migration", "delete map ip nat egress_ded_hel4" in dry
              and "transaccion validada" in dry, True)
        sh(*persist, "--apply", env=env)
        lst = sh("nft", "list", "map", "ip", "nat", "egress_ded_hel4").stdout
        check("migrated to private . ifname", "type ipv4_addr . ifname : ipv4_addr" in lst, True)
        txt = conf.read_text()
        check("file migrated (new type, old type gone, one block)",
              txt.count("type ipv4_addr . ifname : ipv4_addr") == 2
              and "egress_ded_hel4 {\n        type ipv4_addr : ipv4_addr" not in txt
              and txt.count("chain egress_dedicated {") == 1, True)
        check("nft -c of migrated file", sh("nft", "-c", "-f", str(conf), check=False).returncode, 0)
        check("second --apply is a no-op", "ya aplicado" in sh(*persist, "--apply", env=env).stdout, True)
        ded_rec(mod, d, ded_config(fleet=True))
        check("dedicated works after migration", seen(topo, VM_A), A_DED[0])
        # rollback of the SCRIPT only: the previous sync-base-nat.py on the new maps
        old_sbn = tmp / "sbn_old" / "sync-base-nat.py"
        old_sbn.parent.mkdir()
        old_sbn.write_text(sh("git", "-C", str(root), "show", "82e367a:base/snippets/sync-base-nat.py").stdout)
        check("old sync-base-nat fetched", len(old_sbn.read_text()) > 10000, True)
        spec_old = importlib.util.spec_from_file_location("sbn_old", old_sbn)
        old = importlib.util.module_from_spec(spec_old)
        real_exists = Path.exists
        Path.exists = lambda p_: False if str(p_) == "/var/log/sync-base-nat.log" else real_exists(p_)
        spec_old.loader.exec_module(old)
        Path.exists = real_exists
        old.STATE_DIR, old.MAIN_IPV4 = tmp, MAIN
        old.EGRESS_DED_CONFIG_CACHE = tmp / "old-cache.json"
        old.ensure_firebase = lambda: False
        pools_before = mod._nft_map_elements("egress_hel4")
        old.reconcile_egress_pools(d, P.config())
        old.reconcile_egress_dedicated(d, None, P.config())                # config absent
        old.reconcile_egress_dedicated(d, ded_config(fleet=True), P.config())  # wrong element type
        check("old script on new maps: pools intact", mod._nft_map_elements("egress_hel4"), pools_before)
        check("old script on new maps: vm1096 by its pool (dedicated empty, never wrong)",
              seen(topo, VM_A), POOL_A[0])
        check("old script on new maps: dedicated map empty", mod._nft_ded_elements("egress_ded_hel4"), {})
        print("13) migration as the trigger does it: `sync <vmid> del` then the new node")
        mod.write_state(mod._state_payload(d))
        mod.load_dedicated_config = lambda: ded_config(fleet=True)
        mod._ded_ledger_all = lambda: L(d)
        ded_rec(mod, d, ded_config(fleet=True))
        long_mig = Long(topo, VM_A)
        check("session before the move", long_mig.ask(), A_DED[0])
        ctlog.write_text("")
        mod.sync_single_vmid(1096, None, delete_only=True)
        check("del step: no conntrack delete (same owner per ledger)",
              any(f"-s {VM_A}" in l for l in ctlog.read_text().splitlines()), False)
        check("del step: established session keeps the dedicated IP", long_mig.ask(), A_DED[0])
        # The del step also removes the VM from the POOL map (behaviour of the
        # pools since 09/2026): a new connection leaves by the base main IP for
        # those seconds. Never by anybody's dedicated IP.
        check("del step: a NEW connection leaves by the shared path meanwhile",
              seen(topo, VM_A) in (POOL_A[0], MAIN), True)
        moved_entry = mod._server_entry("2a01:4f9:c01f:e::448", node_id="0000238-AX162-2-LTD", ipv4=VM_A,
                                        egress_hel=POOL_A[0], egress_fsn=POOL_A[1],
                                        ded_hel=A_DED[0], ded_fsn=A_DED[1])
        mod.firestore = NoFS()
        mod.ensure_firebase = lambda: True
        mod.sync_single_vmid(1096, None, delete_only=False, server_loader=lambda: moved_entry)
        mod.ensure_firebase = lambda: False
        check("after the move: dedicated again", seen(topo, VM_A), A_DED[0])
        check("after the move: session still alive on the dedicated IP", long_mig.ask(), A_DED[0])
        long_mig.close()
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
