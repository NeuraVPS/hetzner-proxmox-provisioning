"""Pure tests of the base side of the dedicated MT IPv4 (no nft, no root).

Real packets: test-egress-dedicated-netns.py.
Run: functions/venv/bin/python -m pytest base/snippets/test_egress_dedicated_plan.py -q
"""
import importlib.util
import json
import logging
import subprocess
from pathlib import Path

import time

import pytest

MAIN = "95.216.102.179"     # b1 (owns HEL)
OTHER = "116.202.118.221"   # b0
DED_HEL, DED_FSN = "198.51.100.0/25", "203.0.113.0/25"
NODE = "0000006-AX162-R"           # tunnels tun-hp6 / tun-fp6 on the base
TUNS = ("tun-hp6", "tun-fp6")


def F(plan):
    """{region: {(priv, tunnel): pub}} -> {region: {priv: pub}}, checking that
    every VM got BOTH tunnels of its node with the same address."""
    out = {}
    for r, m in plan.items():
        flat = {}
        for (priv, tun), pub in m.items():
            flat.setdefault(priv, set()).add((tun, pub))
        out[r] = {}
        for priv, tp in flat.items():
            assert {t for t, _ in tp} == set(TUNS) and len({p for _, p in tp}) == 1, tp
            out[r][priv] = next(iter(tp))[1]
    return out
POOL_HEL, POOL_FSN = "192.0.2.0/26", "192.0.2.64/26"


@pytest.fixture
def sbn(tmp_path, monkeypatch):
    original_exists = Path.exists
    monkeypatch.setattr(Path, "exists", lambda p: False if str(p) == "/var/log/sync-base-nat.log" else original_exists(p))
    monkeypatch.setattr(logging, "FileHandler", lambda *a, **kw: logging.NullHandler())
    spec = importlib.util.spec_from_file_location("sbn_ded_test", Path(__file__).with_name("sync-base-nat.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.STATE_DIR = tmp_path
    mod.STATE_FILE = tmp_path / "state.json"
    mod.LOCK_FILE = tmp_path / ".sync.lock"
    mod.EGRESS_CONFIG_CACHE = tmp_path / "egress-pools.json"
    mod.EGRESS_DED_CONFIG_CACHE = tmp_path / "egress-dedicated.json"
    mod.EGRESS_DED_BLACKHOLES_FILE = tmp_path / "egress-dedicated-blackholes.json"
    mod._DED_PENDING.update(flush=[], acks=None)

    def fake_tunnels(node_id):
        alias = mod.node_short_alias(str(node_id or ""))
        return [f"tun-h{alias}", f"tun-f{alias}"] if alias else []
    mod._ded_tunnels = fake_tunnels
    mod.EGRESS_DEDICATED_FORCE_OFF = False
    mod.MAIN_IPV4 = MAIN
    return mod


def ded(**over):
    raw = {"enabled": True, "fleetWide": True, "canaryVmids": [],
           "pools": {"hel": {"cidrs": [DED_HEL], "kind": "failover", "activeServerIp": MAIN},
                     "fsn": {"cidrs": [DED_FSN], "kind": "failover", "activeServerIp": OTHER}}}
    raw.update(over)
    return raw


def pools():
    return {"enabled": True, "pools": {"hel": {"cidrs": [POOL_HEL], "kind": "failover"},
                                       "fsn": {"cidrs": [POOL_FSN], "kind": "failover"}}}


def desired(sbn, **vms):
    """vms: vmid=(ipv4, ded_hel, ded_fsn)"""
    out = {}
    for name, (ipv4, h, f) in vms.items():
        vmid = int(name[2:])
        out[vmid] = sbn._server_entry(f"2a01:4f9:c01f:e::{vmid:x}", ipv4=ipv4, node_id=NODE,
                                      egress_hel="192.0.2.5", egress_fsn="192.0.2.69",
                                      ded_hel=h, ded_fsn=f)
    return out


def L(d):
    """Ledger that backs every dedicated pair of `d` (slot assigned to that vmid)."""
    out = {}
    for i, (vmid, ent) in enumerate(sorted(d.items())):
        if ent.get("egressDedHel") or ent.get("egressDedFsn"):
            out[str(i + 1)] = {"state": "assigned", "hel": ent["egressDedHel"],
                               "fsn": ent["egressDedFsn"], "vmid": vmid, "orderId": f"o{vmid}"}
    return out


def test_plan_owner_only_and_blackhole_cidrs(sbn):
    d = desired(sbn, vm1=("10.64.0.1", "198.51.100.1", "203.0.113.1"))
    plan, notes, cidrs = sbn.dedicated_plan(d, ded(), pools(), MAIN, L(d))
    assert F(plan) == {"hel": {"10.64.0.1": "198.51.100.1"}, "fsn": {}}
    assert cidrs == [DED_HEL, DED_FSN]
    plan, _, _ = sbn.dedicated_plan(d, ded(), pools(), OTHER, L(d))
    assert F(plan) == {"hel": {}, "fsn": {"10.64.0.1": "203.0.113.1"}}
    plan, notes, _ = sbn.dedicated_plan(d, ded(), pools(), "192.0.2.250", L(d))
    assert plan == {"hel": {}, "fsn": {}} and "ninguno" in notes[0]


def test_plan_off_states_keep_blackholes_but_empty_maps(sbn):
    d = desired(sbn, vm1=("10.64.0.1", "198.51.100.1", "203.0.113.1"))
    empty = {"hel": {}, "fsn": {}}
    assert sbn.dedicated_plan(d, None, pools(), MAIN, L(d)) == (empty, ["config/egressDedicated ausente: dedicada apagada"], [])
    plan, notes, cidrs = sbn.dedicated_plan(d, ded(enabled=False), pools(), MAIN, L(d))
    assert plan == empty and cidrs == [DED_HEL, DED_FSN]
    sbn.EGRESS_DEDICATED_FORCE_OFF = True
    plan, notes, cidrs = sbn.dedicated_plan(d, ded(), pools(), MAIN, L(d))
    assert plan == empty and "FORCE_OFF" in notes[0] and cidrs
    sbn.EGRESS_DEDICATED_FORCE_OFF = False
    plan, _, _ = sbn.dedicated_plan(d, ded(fleetWide=False, canaryVmids=[2]), pools(), MAIN, L(d))
    assert plan == empty
    plan, _, _ = sbn.dedicated_plan(d, ded(fleetWide=False, canaryVmids=[1]), pools(), MAIN, L(d))
    assert F(plan)["hel"] == {"10.64.0.1": "198.51.100.1"}


@pytest.mark.parametrize("mutate", [
    lambda r: r["pools"]["hel"].update(cidrs=[POOL_HEL]),            # overlaps shared pool
    lambda r: r["pools"]["fsn"].update(cidrs=["192.0.2.64/27"]),     # overlaps shared pool
    lambda r: r["pools"]["fsn"].update(cidrs=[DED_HEL]),             # hel/fsn overlap
    lambda r: r["pools"]["hel"].update(cidrs=["10.1.0.0/25"]),       # private
    lambda r: r["pools"]["hel"].update(kind="x"),
    lambda r: r.update(pools=None),
])
def test_invalid_or_overlapping_config_is_off_with_no_blackholes(sbn, mutate):
    r = ded()
    mutate(r)
    d = desired(sbn, vm1=("10.64.0.1", "198.51.100.1", "203.0.113.1"))
    plan, notes, cidrs = sbn.dedicated_plan(d, r, pools(), MAIN, L(d))
    assert plan == {"hel": {}, "fsn": {}} and cidrs == []


def test_duplicate_ip_is_applied_to_nobody(sbn):
    d = desired(sbn, vm1=("10.64.0.1", "198.51.100.1", ""), vm2=("10.64.0.2", "198.51.100.1", ""),
                vm3=("10.64.0.3", "198.51.100.3", ""))
    plan, notes, cidrs = sbn.dedicated_plan(d, ded(), pools(), MAIN, L(d))
    # Codex r2 #9: an incoherence empties BOTH maps (vm3 too), blackholes stay
    assert plan == {"hel": {}, "fsn": {}} and cidrs == [DED_HEL, DED_FSN]
    assert any("INCOHERENCIA" in n and "198.51.100.1 en 2 VMs" in n for n in notes)


def test_outside_block_masked_and_shared_pool_ip_are_ignored(sbn):
    d = desired(sbn, vm1=("10.64.0.1", "198.51.100.0", ""), vm2=("10.64.0.2", "192.0.2.5", ""),
                vm3=("10.64.0.3", "198.51.100.200", ""), vm4=("10.99.0.4", "198.51.100.4", ""))
    r = ded()
    r["pools"]["hel"]["exclude"] = ["198.51.100.9"]
    d[5] = sbn._server_entry("2a01::5", ipv4="10.64.0.5", ded_hel="198.51.100.9", node_id=NODE)
    plan, notes, _ = sbn.dedicated_plan(d, r, pools(), MAIN, L(d))
    assert plan == {"hel": {}, "fsn": {}}
    assert any("INCOHERENCIA" in n and "fuera del bloque" in n for n in notes)
    # one good VM next to one IP outside its block: still both maps empty
    d = desired(sbn, vm1=("10.64.0.1", "198.51.100.1", ""), vm3=("10.64.0.3", "198.51.100.200", ""))
    plan, notes, _ = sbn.dedicated_plan(d, ded(), pools(), MAIN, L(d))
    assert plan == {"hel": {}, "fsn": {}}


def test_state_roundtrip_and_take_over(sbn):
    d = desired(sbn, vm1=("10.64.0.1", "198.51.100.1", "203.0.113.1"))
    sbn.write_state(sbn._state_payload(d))
    back = sbn.desired_from_state()
    assert back[1]["egressDedHel"] == "198.51.100.1" and back[1]["egressDedFsn"] == "203.0.113.1"
    assert back[1]["egressHel"] == "192.0.2.5"
    back[2] = sbn._server_entry("2a01::2", ipv4="10.64.0.2")
    sbn._ded_take_over(back, 2, "198.51.100.1", "203.0.113.1")
    assert back[1]["egressDedHel"] == "" and back[1]["egressDedFsn"] == ""
    assert back[1]["egressHel"] == "192.0.2.5"   # shared pair untouched


def test_firestore_doc_parsing(sbn):
    m = {"hel": " 198.51.100.1", "fsn": "203.0.113.1"}
    assert sbn._ded_pair({"proxmoxId": 5, "egressDedicatedIpv4": m}) == ("198.51.100.1", "203.0.113.1")
    assert sbn._ded_pair({"proxmoxId": 5}) == ("", "")
    assert sbn._ded_pair({"proxmoxId": 5, "egressDedicatedIpv4": "x"}) == ("", "")
    # a doc being deleted or without a vmid never carries a dedicated IP
    assert sbn._ded_pair({"proxmoxId": 5, "deletionStatus": "queued", "egressDedicatedIpv4": m}) == ("", "")
    assert sbn._ded_pair({"egressDedicatedIpv4": m}) == ("", "")


MIRROR = {"hel": "198.51.100.1", "fsn": "203.0.113.1", "index": 1, "orderId": "o1"}
SLOT = {"state": "assigned", "orderId": "o1", "serverId": "s0",
        "hel": "198.51.100.1", "fsn": "203.0.113.1"}


def test_validated_requires_ledger_agreement_and_a_single_live_owner(sbn):
    doc = {"proxmoxId": 5, "egressDedicatedIpv4": MIRROR}
    ok = ("198.51.100.1", "203.0.113.1")
    assert sbn._ded_validated("s0", doc, 1, {"1": SLOT}) == ok
    assert sbn._ded_validated("s0", doc, 1, lambda i: SLOT if i == 1 else None) == ok
    assert sbn._ded_validated("s0", doc, 2, {"1": SLOT}) == ("", "")          # vmid claimed twice
    assert sbn._ded_validated("s9", doc, 1, {"1": SLOT}) == ("", "")          # other server
    assert sbn._ded_validated("s0", doc, 1, {"1": dict(SLOT, state="releasing")}) == ("", "")
    assert sbn._ded_validated("s0", doc, 1, {"1": dict(SLOT, orderId="o2")}) == ("", "")
    assert sbn._ded_validated("s0", doc, 1, {"1": dict(SLOT, hel="198.51.100.2")}) == ("", "")
    assert sbn._ded_validated("s0", doc, 1, {}) == ("", "")                   # slot absent
    assert sbn._ded_validated("s0", doc, 1, None) == ("", "")                 # ledger unreadable
    assert sbn._ded_validated("s0", dict(doc, egressDedicatedIpv4=dict(MIRROR, index="x")), 1,
                              {"1": SLOT}) == ("", "")


def _project(d, fields):
    """What Firestore returns for a `select(fields)`: only those top-level
    fields (all of them without a projection)."""
    return dict(d) if fields is None else {k: v for k, v in d.items() if k in fields}


class _SnapP:
    def __init__(self, i, d):
        self.id, self._d = i, d

    def to_dict(self):
        return dict(self._d)


class _FS:
    """Firestore stand-in for the bulk loaders."""
    def __init__(self, servers, slots):
        self.servers, self.slots = servers, slots

    def client(self):
        return self

    def collection(self, name):
        self.name, self.fields = name, None
        return self

    def select(self, fields):
        self.fields = list(fields)          # Firestore returns ONLY these (Codex r5 #1)
        return self

    def stream(self):
        src = self.servers if self.name == "servers" else self.slots
        return [_SnapP(i, _project(d, self.fields)) for i, d in src.items()]


def test_bulk_loader_applies_only_validated_mirrors(sbn, monkeypatch):
    servers = {
        "s0": {"proxmoxId": 5, "ipv6": "2a01::5", "ipv4": "10.64.0.5", "egressDedicatedIpv4": MIRROR},
        "s1": {"proxmoxId": 6, "ipv6": "2a01::6", "ipv4": "10.64.0.6",
               "egressDedicatedIpv4": dict(MIRROR, index=2, hel="198.51.100.2", fsn="203.0.113.2",
                                           orderId="o2")},                       # no slot 2
        "s2": {"proxmoxId": 7, "ipv6": "2a01::7", "ipv4": "10.64.0.7", "deletionStatus": "queued",
               "egressDedicatedIpv4": dict(MIRROR, index=3, orderId="o3")},
        "s3": {"proxmoxId": 8, "ipv6": "2a01::8", "ipv4": "10.64.0.8",
               "egressDedicatedIpv4": dict(MIRROR, index=4, orderId="o4", hel="198.51.100.4",
                                           fsn="203.0.113.4")},
        "s3b": {"proxmoxId": 8, "ipv6": "2a01::8", "ipv4": "10.64.0.8"},         # vmid 8 claimed twice
    }
    slots = {"1": SLOT, "3": dict(SLOT, orderId="o3", serverId="s2"),
             "4": dict(SLOT, orderId="o4", serverId="s3", hel="198.51.100.4", fsn="203.0.113.4")}
    monkeypatch.setattr(sbn, "firestore", _FS(servers, slots), raising=False)
    monkeypatch.setattr(sbn, "ensure_firebase", lambda: True)
    out = sbn.firestore_list_configured_servers()
    assert (out[5]["egressDedHel"], out[5]["egressDedFsn"]) == ("198.51.100.1", "203.0.113.1")
    assert out[6]["egressDedHel"] == "" and out[7]["egressDedHel"] == ""
    # vmid 8 claimed by two live docs: no owner (Codex r4 #4). Without a previous
    # entry it is not invented; with one, it is kept as it was, without dedicated.
    assert 8 not in out
    prev = sbn._server_entry("2a01::8", ipv4="10.64.0.8", egress_hel="192.0.2.8",
                             ded_hel="198.51.100.4", ded_fsn="203.0.113.4")
    sbn.write_state(sbn._state_payload({8: prev}))
    out = sbn.firestore_list_configured_servers()
    assert out[8] == dict(prev, egressDedHel="", egressDedFsn="")


def test_mirror_bindingid_is_ignored_by_the_bases(sbn, monkeypatch):
    """functions writes `bindingId` in the mirror (for the panel). The bases
    validate the mirror against the ledger by hel/fsn/orderId/serverId/index
    only: the extra field (current, stale or missing) changes nothing."""
    for extra in ({"bindingId": "b1"}, {"bindingId": "stale"}, {"bindingId": None}, {}):
        servers = {"s0": {"proxmoxId": 5, "ipv6": "2a01::5", "ipv4": "10.64.0.5",
                          "egressDedicatedIpv4": dict(MIRROR, **extra)}}
        monkeypatch.setattr(sbn, "firestore", _FS(servers, {"1": dict(SLOT, bindingId="b1")}),
                            raising=False)
        monkeypatch.setattr(sbn, "ensure_firebase", lambda: True)
        out = sbn.firestore_list_configured_servers()
        assert (out[5]["egressDedHel"], out[5]["egressDedFsn"]) == ("198.51.100.1", "203.0.113.1")
        assert sbn._ded_matches_slot("s0", servers["s0"], dict(SLOT, bindingId="b1"))


class _Proc:
    def __init__(self, rc=0, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


def _nft_json(elems):
    return json.dumps({"nftables": [{"metainfo": {}}, {"map": {"name": "m", "elem": [
        [{"concat": list(k)}, v] for k, v in elems]}}]})


def test_reconcile_flushes_conntrack_of_removed_and_moved_pairs(sbn, monkeypatch):
    live = {"egress_ded_hel4": {("10.64.0.1", "tun-hp6"): "198.51.100.1",
                                ("10.64.0.1", "tun-fp6"): "198.51.100.1",
                                ("10.64.0.9", "tun-hp6"): "198.51.100.9"},
            "egress_ded_fsn4": {}}
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        if cmd[:2] == ["nft", "list"]:
            return _Proc(0)
        if cmd[:3] == ["nft", "-j", "list"]:
            return _Proc(0, _nft_json(live[cmd[-1]].items()))
        if cmd[:5] == ["ip", "-4", "route", "show", "type"]:
            return _Proc(0, f"blackhole {DED_HEL} proto static \nblackhole {DED_FSN} proto static \n")
        if cmd[:2] == ["nft", "-f"]:
            new = {"egress_ded_hel4": {}, "egress_ded_fsn4": {}}
            for line in kw["input"].splitlines():
                if line.startswith("add element"):
                    parts = line.split()
                    new[parts[4]][(parts[6], parts[8].strip('"'))] = parts[10]
            live.update(new)
            return _Proc(0)
        return _Proc(1)
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(sbn, "_ded_ack_releases", lambda b, l, dl: 0)
    # vm1's IP is now bound to vm2 (a NEW binding, granted after the acks);
    # vm9 released
    d = desired(sbn, vm2=("10.64.0.2", "198.51.100.1", ""))
    ledger = {k: dict(v, bindingId="b2") for k, v in L(d).items()}
    monkeypatch.setattr(sbn, "_ded_ledger_all", lambda: ledger)
    _ack_world(sbn, monkeypatch, ledger)
    sbn.reconcile_egress_dedicated(d, ded(), pools())
    assert live["egress_ded_hel4"] == {("10.64.0.2", "tun-hp6"): "198.51.100.1",
                                       ("10.64.0.2", "tun-fp6"): "198.51.100.1"}
    assert not [c for c in calls if c[0] == "conntrack"]      # deferred: never under the lock
    sbn.ded_after_lock()
    ct = [c for c in calls if c[0] == "conntrack"]
    # the slot of .1 has a binding now: a late cleanup never touches it
    assert ["conntrack", "-D", "-s", "10.64.0.1", "-q", "198.51.100.1"] not in ct
    assert ["conntrack", "-D", "-s", "10.64.0.9", "-q", "198.51.100.9"] in ct
    assert ["ip", "-4", "route", "replace", "blackhole", DED_HEL, "proto", "static"] in calls
    assert ["ip", "-4", "route", "replace", "blackhole", DED_FSN, "proto", "static"] in calls


def test_reconcile_never_raises_and_skips_without_structure(sbn, monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: _Proc(1))
    loader = []
    sbn.reconcile_egress_dedicated({}, lambda: loader.append(1), None)
    assert loader == []   # no structure: config not even read

    def boom(*a, **k):
        raise SystemExit(1)
    monkeypatch.setattr(sbn, "_ded_maps_exist", lambda: True)
    monkeypatch.setattr(sbn, "_nft_ded_elements", lambda m: {})
    monkeypatch.setattr(sbn, "_apply_nft_transaction", boom)
    sbn.reconcile_egress_dedicated({}, ded(), pools())  # swallowed


# --- acks ---------------------------------------------------------------------

class FakeFS:
    """Just enough of firebase_admin.firestore for _ded_ack_releases."""
    SERVER_TIMESTAMP = "TS"
    # NO FieldPath here on purpose: firebase_admin.firestore does not export it
    # on the bases (firebase_admin 7.5.0); a fake that had it hid the bug.

    def __init__(self, slots):
        self.slots = slots
        self.updates = []

    @staticmethod
    def transactional(fn):
        return lambda txn: fn(txn)

    def client(self):
        return self

    def transaction(self):
        fs = self

        class T:
            def update(self, ref, payload):
                fs.updates.append((ref.id, payload))
        return T()

    def collection(self, name):
        assert name == "egressDedicatedSlots"
        return self

    def document(self, i):
        fs = self

        class Ref:
            id = i

            def get(self, transaction=None):
                fs.rpcs += 1
                data = dict(fs.slots[i])           # a snapshot: frozen at read time

                class Snap:
                    exists = True
                    id = i
                    update_time = repr(fs.slots[i])

                    def to_dict(self):
                        return dict(data)
                return Snap()
        return Ref()

    rpcs = 0

    def get_all(self, refs):
        self.rpcs += 1
        n = self.rpcs
        out = [r.get() for r in refs]
        self.rpcs = n
        return out

    @staticmethod
    def write_option(last_update_time=None):
        return ("last_update_time", last_update_time)

    def batch(self):
        fs = self

        class B:
            ops = []

            def update(self, ref, payload, option=None):
                self.ops = self.ops + [(ref, payload, option)]

            def commit(self):
                fs.rpcs += 1
                for ref, _, opt in self.ops:
                    if opt and opt[1] != repr(fs.slots[ref.id]):
                        raise RuntimeError("FAILED_PRECONDITION")
                t = fs.transaction()
                for ref, payload, _ in self.ops:
                    t.update(ref, payload)
        return B()


def _ack_world(sbn, monkeypatch, slots):
    fs = FakeFS(slots)
    monkeypatch.setattr(sbn, "firestore", fs, raising=False)
    monkeypatch.setattr(sbn, "ensure_firebase", lambda: True)
    monkeypatch.setattr(sbn, "_ded_live_ips", lambda: set())     # live maps re-read: empty
    return fs


FAR = float("inf")


def test_ack_only_when_ip_absent_from_maps_state_and_conntrack(sbn, monkeypatch):
    key = MAIN.replace(".", "-")
    slots = {
        "1": {"state": "releasing", "releaseId": "r1", "hel": "198.51.100.1", "fsn": "203.0.113.1"},
        "2": {"state": "releasing", "releaseId": "r2", "hel": "198.51.100.2", "fsn": "203.0.113.2"},
        "3": {"state": "releasing", "releaseId": "r3", "hel": "198.51.100.3", "fsn": "203.0.113.3",
              "baseAck": {key: {"releaseId": "r3"}}},
        "4": {"state": "releasing", "releaseId": "r4", "hel": "198.51.100.4", "fsn": "203.0.113.4"},
        "5": {"state": "assigned", "hel": "198.51.100.5", "fsn": "203.0.113.5"},
        "6": {"state": "releasing", "releaseId": "r6", "hel": "198.51.100.6", "fsn": "203.0.113.6"},
    }
    fs = _ack_world(sbn, monkeypatch, slots)
    ct = []

    def fake_ct(args):
        ct.append(args)
        if args[0] == "-L" and args[-1] == "203.0.113.4":
            return _Proc(0, "tcp 6 300 ESTABLISHED src=10.64.0.4 ...\n")
        if args[0] == "-L":
            return _Proc(0, "", "conntrack v1.4.8 (conntrack-tools): 0 flow entries have been shown.\n")
        return _Proc(1)                       # -D with nothing to delete
    monkeypatch.setattr(sbn, "_conntrack", fake_ct)
    # 198.51.100.2 still in a live map; 203.0.113.6 still in the (sanitized) local state
    assert sbn._ded_ack_releases({"198.51.100.2", "203.0.113.6"}, slots, FAR) == 1
    assert fs.updates == [("1", {f"baseAck.`{key}`": {"releaseId": "r1", "at": "TS",
                                                      "host": __import__("os").uname().nodename}})]
    assert ["-D", "-q", "198.51.100.2"] not in ct and ["-D", "-q", "198.51.100.3"] not in ct
    assert ["-D", "-q", "198.51.100.6"] not in ct
    assert ["-L", "-q", "203.0.113.4"] in ct


def test_ack_refused_when_the_conntrack_listing_fails(sbn, monkeypatch):
    """Codex r2 #2, the exact real result of `conntrack -L` without
    CAP_NET_ADMIN (1.4.9): rc 1, empty stdout, the error on stderr."""
    slots = {"1": {"state": "releasing", "releaseId": "r1", "hel": "198.51.100.1", "fsn": "203.0.113.1"}}
    fs = _ack_world(sbn, monkeypatch, slots)

    def ct(args):
        if args[0] == "-L":
            return _Proc(1, "", "conntrack v1.4.9 (conntrack-tools): Operation not permitted\n")
        return _Proc(1)
    monkeypatch.setattr(sbn, "_conntrack", ct)
    assert sbn._ded_ip_clean("198.51.100.1") is False
    assert sbn._ded_ack_releases(set(), slots, FAR) == 0 and fs.updates == []
    monkeypatch.setattr(sbn, "_conntrack", lambda a: _Proc(0) if a[0] == "-L" else _Proc(1))
    assert sbn._ded_ip_clean("198.51.100.1") is True
    monkeypatch.setattr(sbn, "_conntrack", lambda a: _Proc(2) if a[0] == "-D" else _Proc(0))
    assert sbn._ded_ip_clean("198.51.100.1") is False        # -D itself failed


def test_unknown_or_handover_state_is_never_acked(sbn, monkeypatch):
    slots = {"1": {"state": "handover", "releaseId": "h1", "hel": "198.51.100.1", "fsn": "203.0.113.1"}}
    fs = _ack_world(sbn, monkeypatch, slots)
    ct = []
    monkeypatch.setattr(sbn, "_conntrack", lambda a: ct.append(a) or (_Proc(0) if a[0] == "-L" else _Proc(1)))
    assert sbn._ded_ack_releases(set(), slots, FAR) == 0 and fs.updates == [] and ct == []


def test_ack_refused_without_conntrack_binary(sbn, monkeypatch):
    slots = {"1": {"state": "releasing", "releaseId": "r1", "hel": "198.51.100.1", "fsn": "203.0.113.1"}}
    fs = _ack_world(sbn, monkeypatch, slots)
    monkeypatch.setattr(sbn, "_conntrack", lambda args: None)
    assert sbn._ded_ack_releases(set(), slots, FAR) == 0 and fs.updates == []


def test_ack_transaction_rechecks_release_id(sbn, monkeypatch):
    slots = {"1": {"state": "releasing", "releaseId": "r1", "hel": "198.51.100.1", "fsn": "203.0.113.1"}}
    fs = _ack_world(sbn, monkeypatch, slots)
    ledger = {"1": dict(slots["1"])}

    def ct(args):
        slots["1"] = {"state": "assigned", "hel": "198.51.100.1", "fsn": "203.0.113.1"}
        return _Proc(1)
    monkeypatch.setattr(sbn, "_conntrack", ct)
    assert sbn._ded_ack_releases(set(), ledger, FAR) == 0 and fs.updates == []


def test_ack_respects_the_time_budget(sbn, monkeypatch):
    slots = {"1": {"state": "releasing", "releaseId": "r1", "hel": "198.51.100.1", "fsn": "203.0.113.1"}}
    fs = _ack_world(sbn, monkeypatch, slots)
    monkeypatch.setattr(sbn, "_conntrack", lambda a: _Proc(1))
    assert sbn._ded_ack_releases(set(), slots, 0.0) == 0 and fs.updates == []


# --- local cache: written only after a successful apply; never acks ------------

def _structure(sbn, monkeypatch, apply_ok=True):
    monkeypatch.setattr(sbn, "_ded_maps_exist", lambda: True)
    monkeypatch.setattr(sbn, "_nft_ded_elements", lambda m: {})
    monkeypatch.setattr(sbn, "_ensure_blackholes", lambda c: None)
    acks = []
    monkeypatch.setattr(sbn, "_ded_ack_releases", lambda b, l, dl: acks.append(1) or 0)
    monkeypatch.setattr(sbn, "_ded_ledger_all", lambda: {})
    monkeypatch.setattr(sbn, "_ded_ledger_releasing", lambda: {})

    def apply(lines):
        if not apply_ok:
            raise SystemExit(1)
    monkeypatch.setattr(sbn, "_apply_nft_transaction", apply)
    return acks


class _CfgFS:
    def __init__(self, raw):
        self.raw = raw

    def client(self):
        return self

    def collection(self, _):
        return self

    def document(self, _):
        return self

    def get(self):
        raw = self.raw

        class S:
            exists = raw is not None

            def to_dict(self):
                return dict(raw)
        return S()


def test_dedicated_cache_written_only_after_successful_apply(sbn, monkeypatch):
    monkeypatch.setattr(sbn, "firestore", _CfgFS(ded()), raising=False)
    monkeypatch.setattr(sbn, "ensure_firebase", lambda: True)
    raw = sbn.load_dedicated_config()
    assert raw == ded() and not sbn.EGRESS_DED_CONFIG_CACHE.exists()   # reading does not cache
    acks = _structure(sbn, monkeypatch, apply_ok=False)
    sbn.reconcile_egress_dedicated({}, raw, pools())
    sbn.ded_after_lock()
    assert not sbn.EGRESS_DED_CONFIG_CACHE.exists() and acks == []     # failed apply: no cache, no ack
    acks = _structure(sbn, monkeypatch, apply_ok=True)
    sbn.reconcile_egress_dedicated({}, raw, pools())
    sbn.ded_after_lock()
    assert json.loads(sbn.EGRESS_DED_CONFIG_CACHE.read_text())["config"]["enabled"] is True
    assert acks == [1]


def test_config_from_cache_gives_empty_maps_no_acks_and_keeps_the_cache(sbn, monkeypatch):
    sbn.EGRESS_DED_CONFIG_CACHE.write_text(json.dumps({"config": ded()}))
    before = sbn.EGRESS_DED_CONFIG_CACHE.read_text()
    monkeypatch.setattr(sbn, "ensure_firebase", lambda: False)        # Firestore down
    raw = sbn.load_dedicated_config()
    assert isinstance(raw, sbn._FromCache) and raw["enabled"] is True
    acks = _structure(sbn, monkeypatch)
    applied = []
    monkeypatch.setattr(sbn, "_apply_nft_transaction", lambda lines: applied.append(lines))
    d = desired(sbn, vm1=("10.64.0.1", "198.51.100.1", "203.0.113.1"))
    ledger_reads = []
    monkeypatch.setattr(sbn, "_ded_ledger_all", lambda: ledger_reads.append(1) or L(d))
    sbn.reconcile_egress_dedicated(d, raw, pools())
    sbn.ded_after_lock()
    assert not any("add element" in l for l in applied[0])           # cache = EMPTY maps
    assert ledger_reads == [] and acks == []
    assert sbn.EGRESS_DED_CONFIG_CACHE.read_text() == before


def test_no_firestore_no_cache_is_off_and_not_cached(sbn, monkeypatch):
    monkeypatch.setattr(sbn, "ensure_firebase", lambda: False)
    raw = sbn.load_dedicated_config()
    assert raw is sbn.NO_CONFIG and not raw
    acks = _structure(sbn, monkeypatch)
    applied = []
    monkeypatch.setattr(sbn, "_apply_nft_transaction", lambda lines: applied.append(lines))
    sbn.reconcile_egress_dedicated(desired(sbn, vm1=("10.64.0.1", "198.51.100.1", "")), raw, pools())
    sbn.ded_after_lock()
    assert not any("add element" in l for l in applied[0])
    assert acks == [] and not sbn.EGRESS_DED_CONFIG_CACHE.exists()


# --- isolation: a dedicated failure never touches the pools -------------------

def test_dedicated_failure_flushes_dedicated_maps_and_never_raises(sbn, monkeypatch):
    calls = []
    monkeypatch.setattr(sbn, "_ded_maps_exist", lambda: True)
    monkeypatch.setattr(sbn, "_nft_ded_elements", lambda m: {})

    def boom(*a, **k):
        raise RuntimeError("bug in the dedicated plan")
    monkeypatch.setattr(sbn, "dedicated_plan", boom)
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: calls.append((cmd, kw.get("input"))) or _Proc(0))
    sbn.reconcile_egress_dedicated({}, ded(), pools())
    flushes = [inp for cmd, inp in calls if cmd[:2] == ["nft", "-f"]]
    assert flushes and "flush map ip nat egress_ded_hel4" in flushes[0] \
        and "flush map ip nat egress_ded_fsn4" in flushes[0]
    assert "egress_hel4\n" not in flushes[0] and "egress_fsn4\n" not in flushes[0]


def test_ack_failure_does_not_flush_a_good_map(sbn, monkeypatch):
    acks = _structure(sbn, monkeypatch)
    monkeypatch.setattr(sbn, "_ded_ack_releases", lambda *a: (_ for _ in ()).throw(RuntimeError("x")))
    flushed = []
    monkeypatch.setattr(sbn, "_ded_flush_maps_best_effort", lambda: flushed.append(1))
    sbn.reconcile_egress_dedicated({}, ded(), pools())
    sbn.ded_after_lock()                                   # swallowed
    assert flushed == []


class _ServersFS:
    """Firestore for sync_egress: config docs + servers + slots."""
    def __init__(self, servers, slots=None, fail_slots=False):
        self.servers, self.slots, self.fail_slots = servers, slots or {}, fail_slots

    def client(self):
        return self

    def collection(self, name):
        self.name, self.fields = name, None
        return self

    def document(self, _):
        return self

    def get(self):
        class S:
            exists = False

            def to_dict(self):
                return None
        return S()

    def select(self, fields):
        self.fields = list(fields)          # Firestore returns ONLY these (Codex r5 #1)
        self.selected = getattr(self, "selected", []) + [list(fields)]
        return self

    def stream(self):
        if self.name == "egressDedicatedSlots" and self.fail_slots:
            raise RuntimeError("ledger down")
        src = self.servers if self.name == "servers" else self.slots
        return [_SnapP(i, _project(d, self.fields)) for i, d in src.items()]


def _sync_egress_world(sbn, monkeypatch, fs, pools_raw, ded_raw):
    monkeypatch.setattr(sbn, "firestore", fs, raising=False)
    monkeypatch.setattr(sbn, "ensure_firebase", lambda: True)
    monkeypatch.setattr(sbn, "load_egress_config", lambda: pools_raw)
    monkeypatch.setattr(sbn, "load_dedicated_config", lambda: ded_raw)
    monkeypatch.setattr(sbn, "_ded_maps_exist", lambda: True)
    seen = {}
    monkeypatch.setattr(sbn, "reconcile_egress_pools",
                        lambda d, raw: seen.update(pools={k: (v["egressHel"], v["egressFsn"]) for k, v in d.items()}))
    monkeypatch.setattr(sbn, "reconcile_egress_dedicated",
                        lambda d, raw, p: seen.update(ded={k: v["egressDedHel"] for k, v in d.items()}))
    sbn.write_state(sbn._state_payload(desired(sbn, vm5=("10.64.0.5", "", ""))))
    return seen


def test_sync_egress_pools_survive_a_broken_dedicated_validation(sbn, monkeypatch):
    servers = {"s0": {"proxmoxId": 5, "ipv4": "10.64.0.5",
                      "egressIpv4": {"hel": "192.0.2.9", "fsn": "192.0.2.73"},
                      "egressDedicatedIpv4": MIRROR}}
    seen = _sync_egress_world(sbn, monkeypatch, _ServersFS(servers, fail_slots=True),
                              dict(pools(), enabled=True), ded())
    monkeypatch.setattr(sbn, "_ded_validated_raw", lambda *a: (_ for _ in ()).throw(RuntimeError("bug")))
    sbn.sync_egress()
    assert seen["pools"][5] == ("192.0.2.9", "192.0.2.73")    # pools got the fresh pair
    assert seen["ded"][5] == ""                               # dedicated: nothing


def test_sync_egress_without_firebase_and_pools_off_does_not_abort(sbn, monkeypatch):
    seen = _sync_egress_world(sbn, monkeypatch, _ServersFS({}), {"enabled": False},
                              sbn._FromCache(ded()))
    monkeypatch.setattr(sbn, "ensure_firebase", lambda: False)
    sbn.sync_egress()                       # used to sys.exit(1) before the pools re-render
    assert "pools" in seen and "ded" in seen


def test_single_vm_loader_survives_a_broken_dedicated_validation(sbn, monkeypatch):
    doc = {"proxmoxId": 5, "ipv6": "2a01::5", "ipv4": "10.64.0.5", "egressDedicatedIpv4": MIRROR,
           "egressIpv4": {"hel": "192.0.2.9", "fsn": "192.0.2.73"}}

    class Q:
        def __init__(self, docs):
            self.docs = docs

        def where(self, *a, **k):
            return self

        def limit(self, _):
            return self

        def stream(self):
            class D:
                id = "s0"

                def to_dict(self):
                    return dict(doc)
            return [D()]

    class FS:
        def client(self):
            return self

        def collection(self, _):
            return Q([doc])
    monkeypatch.setattr(sbn, "firestore", FS(), raising=False)
    monkeypatch.setattr(sbn, "ensure_firebase", lambda: True)
    monkeypatch.setattr(sbn, "FIELD_FILTER_AVAILABLE", False)
    monkeypatch.setattr(sbn, "_ded_maps_exist", lambda: True)
    monkeypatch.setattr(sbn, "_ded_validated_raw", lambda *a: (_ for _ in ()).throw(RuntimeError("bug")))
    ent = sbn.firestore_server_for_vmid(5)
    assert ent["egressHel"] == "192.0.2.9" and ent["egressDedHel"] == ""


# --- independent review 02/12: stale state.json can never reach a map ----------

H5, F5 = "198.51.100.5", "203.0.113.5"


def test_review_scenario_stale_state_with_reassigned_slot_never_maps(sbn, monkeypatch):
    """state: VM1000 -> H5 (stale); slot 5 now assigned to vmid 3000; a sync of
    an unrelated VM 2000 must NOT render 10.64.3.232 -> H5, and the stale pair
    is removed from the local state."""
    state = {
        1000: sbn._server_entry("2a01::3e8", ipv4="10.64.3.232", ded_hel=H5, ded_fsn=F5, node_id=NODE),
        3000: sbn._server_entry("2a01::bb8", ipv4="10.64.11.184", ded_hel=H5, ded_fsn=F5, node_id=NODE),
    }
    sbn.write_state(sbn._state_payload(state))
    ledger = {"5": {"state": "assigned", "hel": H5, "fsn": F5, "vmid": 3000, "orderId": "oY"}}
    applied = []
    monkeypatch.setattr(sbn, "_ded_maps_exist", lambda: True)
    monkeypatch.setattr(sbn, "_nft_ded_elements", lambda m: {})
    monkeypatch.setattr(sbn, "_ensure_blackholes", lambda c: None)
    monkeypatch.setattr(sbn, "_ded_sync_blackholes", lambda c: None)
    monkeypatch.setattr(sbn, "_ded_ledger_all", lambda: ledger)
    monkeypatch.setattr(sbn, "load_dedicated_config", lambda: ded())
    monkeypatch.setattr(sbn, "load_egress_config", lambda: pools())
    monkeypatch.setattr(sbn, "_apply_nft_transaction", lambda lines: applied.append(lines))
    for name in ("reconcile_dynamic_dnat_rules", "reconcile_vm_routes", "reconcile_sin_internet",
                 "reconcile_egress_pools", "reconcile_base_ipv6_policy", "ded_after_lock"):
        monkeypatch.setattr(sbn, name, lambda *a, **k: None)
    monkeypatch.setattr(sbn, "ensure_firebase", lambda: True)
    vm2000 = sbn._server_entry("2a01::7d0", ipv4="10.64.7.208", node_id=NODE)
    sbn.sync_single_vmid(2000, None, delete_only=False, server_loader=lambda: vm2000)
    elems = [l for l in applied[-1] if l.startswith("add element")]
    assert not any("10.64.3.232" in l for l in elems)
    assert any('10.64.11.184 . "tun-hp6" : 198.51.100.5' in l for l in elems)   # the ledger owner keeps it
    st = json.loads(sbn.STATE_FILE.read_text())
    assert (st["1000"]["egressDedHel"], st["1000"]["egressDedFsn"]) == ("", "")
    assert st["3000"]["egressDedHel"] == H5


def test_plan_requires_the_ledger(sbn):
    d = desired(sbn, vm1=("10.64.0.1", "198.51.100.1", "203.0.113.1"))
    plan, notes, cidrs = sbn.dedicated_plan(d, ded(), pools(), MAIN, None)
    assert plan == {"hel": {}, "fsn": {}} and cidrs and "ledger" in notes[0]
    other_vmid = {"1": {"state": "assigned", "hel": "198.51.100.1", "fsn": "203.0.113.1", "vmid": 99}}
    assert sbn.dedicated_plan(d, ded(), pools(), MAIN, other_vmid)[0]["hel"] == {}
    releasing = {"1": dict(L(d)["1"], state="releasing")}
    assert sbn.dedicated_plan(d, ded(), pools(), MAIN, releasing)[0]["hel"] == {}
    plan, _, cidrs = sbn.dedicated_plan(d, sbn._FromCache(ded()), pools(), MAIN, L(d))
    assert plan == {"hel": {}, "fsn": {}} and cidrs == [DED_HEL, DED_FSN]


def test_duplicate_private_ip_is_applied_to_nobody(sbn):
    d = desired(sbn, vm1=("10.64.0.1", "198.51.100.1", ""), vm2=("10.64.0.1", "198.51.100.2", ""),
                vm3=("10.64.0.3", "198.51.100.3", ""))
    plan, notes, _ = sbn.dedicated_plan(d, ded(), pools(), MAIN, L(d))
    assert plan == {"hel": {}, "fsn": {}}
    assert any("INCOHERENCIA" in n and "privada 10.64.0.1" in n for n in notes)


@pytest.mark.parametrize("ip", [MAIN, "198.51.100.77"])
def test_block_containing_a_protected_ip_is_off(sbn, ip):
    r = ded()
    if ip == MAIN:
        r["pools"]["hel"]["cidrs"] = ["95.216.102.128/25"]
    d = desired(sbn, vm1=("10.64.0.1", "198.51.100.1", "203.0.113.1"))
    plan, notes, cidrs = sbn.dedicated_plan(d, r, pools(), MAIN, L(d), protegidas=[MAIN, "198.51.100.77"])
    assert plan == {"hel": {}, "fsn": {}} and cidrs == [] and "contiene" in notes[0]


def test_protected_list_includes_main_vip_and_gateway(sbn, monkeypatch):
    monkeypatch.setenv("FAILOVER_IPV4", "77.42.49.79")
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: _Proc(0, "default via 95.216.102.129 dev enp2s0\n"))
    prot = sbn._ded_protegidas()
    assert {MAIN, "77.42.49.79", "95.216.102.129", "116.202.118.221", "94.130.3.118"} <= set(prot)


def test_no_conntrack_flush_when_the_owner_did_not_change(sbn, monkeypatch):
    """enabled=false / revoke / not canary: element leaves the map but the IP is
    still the same VM's -> no conntrack delete (and nothing under the lock)."""
    d = desired(sbn, vm1=("10.64.0.1", "198.51.100.1", "203.0.113.1"))
    monkeypatch.setattr(sbn, "_ded_maps_exist", lambda: True)
    monkeypatch.setattr(sbn, "_nft_ded_elements",
                        lambda m, strict=False: {("10.64.0.1", "tun-hp6"): "198.51.100.1"}
                        if m == "egress_ded_hel4" else {})
    monkeypatch.setattr(sbn, "_ensure_blackholes", lambda c: None)
    monkeypatch.setattr(sbn, "_ded_sync_blackholes", lambda c: None)
    monkeypatch.setattr(sbn, "_apply_nft_transaction", lambda lines: None)
    monkeypatch.setattr(sbn, "_ded_ledger_all", lambda: L(d))
    for raw in (ded(enabled=False), ded(fleetWide=False, canaryVmids=[]),
                ded(pools={"hel": {"cidrs": [DED_HEL], "kind": "failover", "activeServerIp": None},
                           "fsn": {"cidrs": [DED_FSN], "kind": "failover", "activeServerIp": None}})):
        sbn.reconcile_egress_dedicated(d, raw, pools())
        assert sbn._DED_PENDING["flush"] == []
    # the owner changes (released): now it is flushed, after the lock
    gone = desired(sbn, vm1=("10.64.0.1", "", ""))
    monkeypatch.setattr(sbn, "_ded_ledger_all", lambda: {})
    sbn.reconcile_egress_dedicated(gone, ded(), pools())
    assert sbn._DED_PENDING["flush"] == [("10.64.0.1", "198.51.100.1", None)]
    sbn._DED_PENDING["flush"] = []


def test_conntrack_flush_respects_the_budget(sbn, monkeypatch):
    calls = []
    monkeypatch.setattr(sbn, "_ded_flush_pair", lambda p, q: calls.append(p) or True)
    monkeypatch.setattr(sbn, "DED_CONNTRACK_BUDGET_S", -1.0)
    sbn._DED_PENDING["flush"] = [("10.64.0.1", "198.51.100.1"), ("10.64.0.2", "198.51.100.2")]
    sbn.ded_after_lock()
    assert calls == [] and sbn._DED_PENDING["flush"] == []


def test_blackholes_of_blocks_leaving_the_config_are_removed(sbn, monkeypatch):
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: calls.append(cmd) or _Proc(0))
    monkeypatch.setenv("EGRESS_DEDICATED_CIDRS", "192.0.2.128/25")
    sbn.EGRESS_DED_BLACKHOLES_FILE.write_text(json.dumps([DED_HEL, DED_FSN, "198.18.0.0/25", "192.0.2.128/25"]))
    sbn._ded_sync_blackholes([DED_HEL, DED_FSN])
    dels = [c for c in calls if c[:4] == ["ip", "-4", "route", "del"]]
    assert dels == [["ip", "-4", "route", "del", "blackhole", "198.18.0.0/25"]]   # env one stays
    assert json.loads(sbn.EGRESS_DED_BLACKHOLES_FILE.read_text()) == sorted([DED_HEL, DED_FSN])


# --- (b) key = private . node tunnel (anti-spoofing) ---------------------------

def test_no_known_tunnel_means_no_dedicated(sbn, monkeypatch):
    d = desired(sbn, vm1=("10.64.0.1", "198.51.100.1", "203.0.113.1"),
                vm2=("10.64.0.2", "198.51.100.2", "203.0.113.2"))
    d[2]["nodeId"] = ""                                   # unknown node
    plan, notes, _ = sbn.dedicated_plan(d, ded(), pools(), MAIN, L(d))
    assert F(plan)["hel"] == {"10.64.0.1": "198.51.100.1"}
    assert any("sin tunel" in n for n in notes)
    plan, _, _ = sbn.dedicated_plan(d, ded(), pools(), MAIN, L(d), tunnels=lambda n: [])
    assert plan == {"hel": {}, "fsn": {}}


def test_tunnel_names_are_validated(sbn):
    d = desired(sbn, vm1=("10.64.0.1", "198.51.100.1", ""))
    evil = lambda n: ['tun-hp6" ; flush ruleset ; "', "eth0", "tun-fp6"]  # noqa: E731
    plan, _, _ = sbn.dedicated_plan(d, ded(), pools(), MAIN, L(d), tunnels=evil)
    assert plan["hel"] == {("10.64.0.1", "tun-fp6"): "198.51.100.1"}


def test_ded_tunnels_only_existing_interfaces(sbn, monkeypatch):
    import importlib.util
    spec = importlib.util.spec_from_file_location("sbn_tun", Path(__file__).with_name("sync-base-nat.py"))
    real = importlib.util.module_from_spec(spec)
    monkeypatch.setattr(logging, "FileHandler", lambda *a, **kw: logging.NullHandler())
    spec.loader.exec_module(real)
    monkeypatch.setattr(real, "_iface_exists", lambda i: i in {"tun-hp266", "tun-fp266", "tun-hp7"})
    assert real._ded_tunnels("0000266-KDM-9755") == ["tun-hp266", "tun-fp266"]   # Kademar
    assert real._ded_tunnels("0000007-EX44") == ["tun-hp7"]
    assert real._ded_tunnels("0000008-EX44") == []
    assert real._ded_tunnels("") == [] and real._ded_tunnels("weird") == []


def test_migration_moves_the_elements_without_touching_conntrack(sbn, monkeypatch):
    d = desired(sbn, vm1=("10.64.0.1", "198.51.100.1", "203.0.113.1"))
    applied = []
    monkeypatch.setattr(sbn, "_ded_maps_exist", lambda: True)
    monkeypatch.setattr(sbn, "_nft_ded_elements", lambda m, strict=False: {
        ("10.64.0.1", "tun-hp6"): "198.51.100.1", ("10.64.0.1", "tun-fp6"): "198.51.100.1"}
        if m == "egress_ded_hel4" else {})
    monkeypatch.setattr(sbn, "_ensure_blackholes", lambda c: None)
    monkeypatch.setattr(sbn, "_ded_sync_blackholes", lambda c: None)
    monkeypatch.setattr(sbn, "_apply_nft_transaction", lambda lines: applied.append(lines))
    monkeypatch.setattr(sbn, "_ded_ledger_all", lambda: L(d))
    d[1]["nodeId"] = "0000234-AX162-2-LTD"              # migrated 6 -> 234
    sbn.reconcile_egress_dedicated(d, ded(), pools())
    elems = [l for l in applied[0] if l.startswith("add element")]
    assert 'add element ip nat egress_ded_hel4 { 10.64.0.1 . "tun-hp234" : 198.51.100.1 }' in elems
    assert not any("tun-hp6" in l or "tun-fp6" in l for l in elems)
    assert sbn._DED_PENDING["flush"] == []              # same owner: no conntrack


def test_nft_ded_elements_parses_concat_json(sbn, monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: _Proc(0, _nft_json(
        [(("10.64.0.1", "tun-hp6"), "198.51.100.1")])))
    assert sbn._nft_ded_elements("egress_ded_hel4") == {("10.64.0.1", "tun-hp6"): "198.51.100.1"}
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: _Proc(1))
    assert sbn._nft_ded_elements("egress_ded_hel4") == {}


def test_fast_path_keeps_the_node_of_a_non_ident_vm(sbn, monkeypatch):
    """The override path (sync <vmid> <ipv6>) used to leave nodeId empty for a
    non-IDENT VM; the dedicated key needs it, so it is kept from the state."""
    old = {7: sbn._server_entry("2a01:4f8::7", ipv4="10.64.0.7", node_id=NODE,
                                ded_hel="198.51.100.7", ded_fsn="203.0.113.7")}
    sbn.write_state(sbn._state_payload(old))
    seen = {}
    for name in ("reconcile_dynamic_dnat_rules", "reconcile_vm_routes", "reconcile_sin_internet",
                 "reconcile_egress_pools", "reconcile_base_ipv6_policy", "ded_after_lock"):
        monkeypatch.setattr(sbn, name, lambda *a, **k: None)
    monkeypatch.setattr(sbn, "reconcile_egress_dedicated",
                        lambda desired, raw, p: seen.update(node=desired[7]["nodeId"]))
    sbn.sync_single_vmid(7, sbn._server_entry("2a01:4f8::7"), delete_only=False, ipv6_override=True)
    assert seen["node"] == NODE


def test_migration_del_step_does_not_flush_conntrack(sbn, monkeypatch):
    """nat64_sync_trigger on a nodeId change runs `sync <vmid> del` then
    `sync <vmid> <ipv6>`: the del step removes the VM from the state, but the
    ledger still says the IP is its own -> no conntrack delete."""
    d = desired(sbn, vm1=("10.64.0.1", "198.51.100.1", "203.0.113.1"))
    ledger = L(d)
    monkeypatch.setattr(sbn, "_ded_maps_exist", lambda: True)
    monkeypatch.setattr(sbn, "_nft_ded_elements", lambda m, strict=False: {
        ("10.64.0.1", "tun-hp6"): "198.51.100.1", ("10.64.0.1", "tun-fp6"): "198.51.100.1"}
        if m == "egress_ded_hel4" else {})
    monkeypatch.setattr(sbn, "_ensure_blackholes", lambda c: None)
    monkeypatch.setattr(sbn, "_ded_sync_blackholes", lambda c: None)
    monkeypatch.setattr(sbn, "_apply_nft_transaction", lambda lines: None)
    monkeypatch.setattr(sbn, "_ded_ledger_all", lambda: ledger)
    sbn.reconcile_egress_dedicated({}, ded(), pools())        # VM gone from the state (del)
    assert sbn._DED_PENDING["flush"] == []
    # derived owner IP when the VM is not in the state: 10.64.<vmid//256>.<vmid%256>
    assert sbn._ded_owners({"5": {"state": "assigned", "hel": "h", "fsn": "f", "vmid": 1000}}, {}) == \
        {"h": "10.64.3.232", "f": "10.64.3.232"}
    # released in the ledger -> now it IS flushed
    monkeypatch.setattr(sbn, "_ded_ledger_all", lambda: {"1": dict(ledger["1"], state="releasing")})
    sbn.reconcile_egress_dedicated({}, ded(), pools())
    assert sbn._DED_PENDING["flush"] == [("10.64.0.1", "198.51.100.1", "1")]
    sbn._DED_PENDING["flush"] = []


def test_migration_paths_resync_the_dedicated_element(sbn, monkeypatch):
    """(1) migrate_vm.sh: `sync <vmid> <ipv6> node=<dst>` keeps the pair from
    the state and moves it to the destination node; (2) the trigger's create
    after the del (`sync <vmid> <ipv6>`, fast path) re-reads Firestore for an
    IDENT VM and gets the validated pair and the new node."""
    monkeypatch.setattr(sbn, "IDENT_PREFIX", "2a01:4f9:c01f:e::/64")
    seen = []
    for name in ("reconcile_dynamic_dnat_rules", "reconcile_vm_routes", "reconcile_sin_internet",
                 "reconcile_egress_pools", "reconcile_base_ipv6_policy", "ded_after_lock"):
        monkeypatch.setattr(sbn, name, lambda *a, **k: None)
    monkeypatch.setattr(sbn, "reconcile_egress_dedicated",
                        lambda desired, raw, p: seen.append((desired.get(1096, {}).get("nodeId"),
                                                             desired.get(1096, {}).get("egressDedHel"))))
    ip6 = "2a01:4f9:c01f:e::448"
    sbn.write_state(sbn._state_payload({1096: sbn._server_entry(ip6, ipv4="10.64.4.72", node_id=NODE,
                                                                 ded_hel="198.51.100.5", ded_fsn="203.0.113.5")}))
    sbn.sync_single_vmid(1096, sbn._server_entry(ip6), delete_only=False, ipv6_override=True,
                         flags_override={"node": "0000234-AX162-2-LTD"})
    assert seen[-1] == ("0000234-AX162-2-LTD", "198.51.100.5")
    sbn.sync_single_vmid(1096, None, delete_only=True)                 # trigger: del ...
    fresh = sbn._server_entry(ip6, ipv4="10.64.4.72", node_id="0000234-AX162-2-LTD",
                              ded_hel="198.51.100.5", ded_fsn="203.0.113.5")
    monkeypatch.setattr(sbn, "firestore_server_for_vmid", lambda vmid: fresh)
    sbn.sync_single_vmid(1096, sbn._server_entry(ip6), delete_only=False, ipv6_override=True)  # ... create
    assert seen[-1] == ("0000234-AX162-2-LTD", "198.51.100.5")



def test_ledger_read_is_bounded_when_nobody_uses_the_dedicated_ip(sbn, monkeypatch):
    reads = []
    monkeypatch.setattr(sbn, "_ded_maps_exist", lambda: True)
    monkeypatch.setattr(sbn, "_ensure_blackholes", lambda c: None)
    monkeypatch.setattr(sbn, "_ded_sync_blackholes", lambda c: None)
    monkeypatch.setattr(sbn, "_apply_nft_transaction", lambda lines: None)
    monkeypatch.setattr(sbn, "_ded_ledger_all", lambda: reads.append("all") or {})
    monkeypatch.setattr(sbn, "_ded_ledger_releasing", lambda: reads.append("releasing") or {})
    live = {}
    monkeypatch.setattr(sbn, "_nft_ded_elements", lambda m: live.get(m, {}))
    nobody = {7: sbn._server_entry("2a01::7", ipv4="10.64.0.7", node_id=NODE)}
    sbn.reconcile_egress_dedicated(nobody, ded(), pools())
    assert reads == ["releasing"]                       # small query, still acks
    assert sbn._DED_PENDING["acks"] is not None
    reads.clear()
    sbn.reconcile_egress_dedicated(desired(sbn, vm1=("10.64.0.1", "198.51.100.1", "203.0.113.1")), ded(), pools())
    assert reads == ["all"]                             # someone has a pair
    reads.clear()
    live["egress_ded_hel4"] = {("10.64.0.1", "tun-hp6"): "198.51.100.1"}
    sbn.reconcile_egress_dedicated(nobody, ded(), pools())
    assert reads == ["all"]                             # live elements: owners needed
    reads.clear()
    sbn.reconcile_egress_dedicated(nobody, sbn._FromCache(ded()), pools())
    assert reads == []                                  # cache: no ledger at all



def test_ack_field_path_without_firebase_fieldpath(sbn, monkeypatch):
    """Regression 02/12 (flujo D): the ack used firestore.FieldPath, absent on
    the bases -> every ack failed and the slot stayed releasing."""
    assert not hasattr(FakeFS, "FieldPath")
    assert sbn._ack_field_path("95-216-102-179") == "baseAck.`95-216-102-179`"
    import builtins
    real_import = builtins.__import__

    def no_field_path(name, *a, **k):
        if name == "google.cloud.firestore_v1.field_path":
            raise ImportError("simulated")
        return real_import(name, *a, **k)
    monkeypatch.setattr(builtins, "__import__", no_field_path)
    assert sbn._ack_field_path("116-202-118-221") == "baseAck.`116-202-118-221`"
    with pytest.raises(ValueError):
        sbn._ack_field_path("x`y")


# --- Codex infra review round 2 (02/12) ---------------------------------------

def test_private_ip_that_is_not_the_vmid_one_is_an_incoherence(sbn):
    d = desired(sbn, vm1=("10.64.0.1", "198.51.100.1", ""), vm2=("10.64.0.7", "198.51.100.2", ""))
    plan, notes, _ = sbn.dedicated_plan(d, ded(), pools(), MAIN, L(d))
    assert plan == {"hel": {}, "fsn": {}}
    assert any("INCOHERENCIA" in n and "vm 2" in n and "10.64.0.2" in n for n in notes)


def _vivos(*entries):
    """entries: (region, priv, pub) -> {region: {(priv, tun): pub}} over both tunnels."""
    out = {"hel": {}, "fsn": {}}
    for r, priv, pub in entries:
        for t in TUNS:
            out[r][(priv, t)] = pub
    return out


def test_applied_plan_requires_every_region_this_base_owns(sbn):
    key = MAIN.replace(".", "-")
    ledger = {"1": {"state": "assigned", "bindingId": "b1", "vmid": 1, "hel": "198.51.100.1", "fsn": "203.0.113.1"},
              "2": {"state": "assigned", "bindingId": "b2", "vmid": 2, "hel": "198.51.100.2", "fsn": "203.0.113.2",
                    "applied": {key: "b2"}},
              "3": {"state": "handover", "bindingId": None, "vmid": 3, "hel": "198.51.100.3", "fsn": "203.0.113.3"},
              "4": {"state": "assigned", "vmid": 4, "hel": "198.51.100.4", "fsn": "203.0.113.4"},   # legacy
              "5": {"state": "assigned", "bindingId": "b5", "vmid": 5, "hel": "198.51.100.5", "fsn": "203.0.113.5"}}
    vivos = _vivos(("hel", "10.64.0.1", "198.51.100.1"), ("hel", "10.64.0.5", "198.51.100.99"))
    items = sbn.ded_applied_plan(ledger, vivos, ded(), MAIN)       # b1 owns HEL only
    assert items == [("1", "b1", True, None), ("2", "b2", False, "b2"), ("5", "b5", False, None)]
    # a base owning BOTH blocks needs both maps
    r = ded()
    r["pools"]["fsn"]["activeServerIp"] = MAIN
    assert sbn.ded_applied_plan(ledger, vivos, r, MAIN)[0] == ("1", "b1", False, None)
    both = _vivos(("hel", "10.64.0.1", "198.51.100.1"), ("fsn", "10.64.0.1", "203.0.113.1"))
    assert sbn.ded_applied_plan(ledger, both, r, MAIN)[0] == ("1", "b1", True, None)
    # a base that owns nothing never claims anything
    assert all(not ok for _, _, ok, _ in sbn.ded_applied_plan(ledger, vivos, ded(), "192.0.2.250"))


def test_applied_ack_written_only_on_change_and_rechecks_the_binding(sbn, monkeypatch):
    key = MAIN.replace(".", "-")
    slots = {"1": {"state": "assigned", "bindingId": "b1"},
             "2": {"state": "assigned", "bindingId": "b2", "applied": {key: "b2"}},
             "3": {"state": "assigned", "bindingId": "b3-new"},
             "4": {"state": "assigned", "bindingId": "b4", "applied": {key: "b4"}}}
    fs = _ack_world(sbn, monkeypatch, slots)
    items = [("1", "b1", True, None),        # newly applied -> write
             ("2", "b2", True, "b2"),        # already acked -> nothing
             ("3", "b3-old", True, None),    # binding changed meanwhile -> transaction refuses
             ("4", "b4", False, "b4")]       # no longer applied -> delete
    assert sbn._ded_write_applied(items, FAR) == 2
    path = f"applied.`{key}`"
    # invalidations first (Codex r3 #4), then the affirmative acks
    assert fs.updates[0][0] == "4" and fs.updates[0][1][path] is sbn._delete_field()
    assert fs.updates[1] == ("1", {path: "b1"})
    fs.updates.clear()
    assert sbn._ded_write_applied([("1", "b1", True, "b1")], FAR) == 0 and fs.updates == []
    assert sbn._ded_write_applied([("1", "b1", True, None)], 0.0) == 0 and fs.updates == []   # budget
    # an invalidation is NEVER skipped by the budget
    assert sbn._ded_write_applied([("4", "b4", False, "b4"), ("1", "b1", True, None)], 0.0) == 1
    assert fs.updates[0][0] == "4" and len(fs.updates) == 1


def _applied_world(sbn, monkeypatch, ledger, events):
    """nft maps simulated + Firestore fake that records the ORDER of writes and
    nft transactions in `events`."""
    live = {"egress_ded_hel4": {}, "egress_ded_fsn4": {}}

    def fake_run(cmd, **kw):
        if cmd[:2] == ["nft", "list"]:
            return _Proc(0)
        if cmd[:3] == ["nft", "-j", "list"]:
            return _Proc(0, _nft_json(live[cmd[-1]].items()))
        if cmd[:5] == ["ip", "-4", "route", "show", "type"]:
            return _Proc(0, f"blackhole {DED_HEL} proto static\nblackhole {DED_FSN} proto static\n")
        if cmd[:2] == ["nft", "-f"]:
            new = {"egress_ded_hel4": {}, "egress_ded_fsn4": {}}
            for line in kw["input"].splitlines():
                if line.startswith("add element"):
                    parts = line.split()
                    new[parts[4]][(parts[6], parts[8].strip('"'))] = parts[10]
            live.update(new)
            events.append(("nft", sorted(p for m in live.values() for p in m.values())))
            return _Proc(0)
        return _Proc(0)
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(sbn, "_ded_ledger_all", lambda: {k: dict(v) for k, v in ledger.items()})
    fs = _ack_world(sbn, monkeypatch, ledger)
    key = MAIN.replace(".", "-")

    class T:
        def update(self, ref, payload):
            for path, v in payload.items():
                slot = ledger[ref.id]
                if v is sbn._delete_field():
                    slot.setdefault("applied", {}).pop(key, None)
                    events.append(("applied-del", ref.id))
                else:
                    slot.setdefault("applied", {})[key] = v
                    events.append(("applied-set", ref.id, v))
    fs.transaction = lambda: T()
    return live


def test_applied_written_under_the_lock_and_withdrawn_before_the_element_leaves(sbn, monkeypatch):
    """Codex r2 #3 / I3: applied is written in the SAME lock as the map, right
    after the element is live, and withdrawn BEFORE it leaves. Two passes can
    no longer write in reverse order (both run under state_lock)."""
    key = MAIN.replace(".", "-")
    events = []
    d = desired(sbn, vm1=("10.64.0.1", "198.51.100.1", "203.0.113.1"))
    ledger = {k: dict(v, bindingId="bX") for k, v in L(d).items()}
    live = _applied_world(sbn, monkeypatch, ledger, events)
    sbn.reconcile_egress_dedicated(d, ded(), pools())
    assert events == [("nft", ["198.51.100.1", "198.51.100.1"]), ("applied-set", "1", "bX")]
    assert ledger["1"]["applied"] == {key: "bX"}
    assert "applied" not in sbn._DED_PENDING
    # pass 2: the element leaves (here: canary removed). The withdrawal comes FIRST.
    events.clear()
    sbn.reconcile_egress_dedicated(d, ded(fleetWide=False, canaryVmids=[]), pools())
    assert events[0] == ("applied-del", "1") and events[1][0] == "nft" and events[1][1] == []
    assert ledger["1"]["applied"] == {}
    assert live["egress_ded_hel4"] == {}
    # from the cache: no applied write at all
    events.clear()
    sbn.reconcile_egress_dedicated(d, sbn._FromCache(ded()), pools())
    assert not [e for e in events if e[0].startswith("applied")]


def test_budget_exhausted_still_withdraws_applied_before_emptying(sbn, monkeypatch):
    """Codex r3 #4: applied=bX with the element live; the VM leaves the canary
    while the write budget is exhausted -> the map emptied and applied stayed
    `bX` with Firestore available (I3 broken). Now the withdrawal ignores the
    budget and still comes BEFORE the element leaves."""
    key = MAIN.replace(".", "-")
    events = []
    d = desired(sbn, vm1=("10.64.0.1", "198.51.100.1", "203.0.113.1"))
    ledger = {k: dict(v, bindingId="bX") for k, v in L(d).items()}
    live = _applied_world(sbn, monkeypatch, ledger, events)
    sbn.reconcile_egress_dedicated(d, ded(), pools())
    assert ledger["1"]["applied"] == {key: "bX"}
    events.clear()
    monkeypatch.setattr(sbn, "DED_APPLIED_BUDGET_S", -1.0)          # exhausted from the start
    sbn.reconcile_egress_dedicated(d, ded(fleetWide=False, canaryVmids=[]), pools())
    assert events[0] == ("applied-del", "1") and events[1] == ("nft", [])
    assert ledger["1"]["applied"] == {} and live["egress_ded_hel4"] == {}
    # and back in the canary with the budget exhausted: no affirmative ack yet
    # (late «activa», never a false one); the next pass with budget writes it
    events.clear()
    sbn.reconcile_egress_dedicated(d, ded(), pools())
    assert ledger["1"]["applied"] == {} and not [e for e in events if e[0] == "applied-set"]
    monkeypatch.setattr(sbn, "DED_APPLIED_BUDGET_S", 10.0)
    sbn.reconcile_egress_dedicated(d, ded(), pools())
    assert ledger["1"]["applied"] == {key: "bX"}


def test_reconcile_error_withdraws_applied_before_flushing(sbn, monkeypatch):
    key = MAIN.replace(".", "-")
    events = []
    d = desired(sbn, vm1=("10.64.0.1", "198.51.100.1", "203.0.113.1"))
    ledger = {k: dict(v, bindingId="bX", applied={key: "bX"}) for k, v in L(d).items()}
    _applied_world(sbn, monkeypatch, ledger, events)
    monkeypatch.setattr(sbn, "_ded_flush_maps_best_effort", lambda: events.append(("flush",)))

    def boom(lines):
        raise SystemExit(1)
    monkeypatch.setattr(sbn, "_apply_nft_transaction", boom)
    sbn.reconcile_egress_dedicated(d, ded(), pools())
    assert events == [("applied-del", "1"), ("flush",)]
    assert ledger["1"]["applied"] == {}


def test_missing_blackhole_means_no_dedicated_map(sbn, monkeypatch):
    """Codex r2 #8: `ip route replace blackhole` fails for a block -> maps empty."""
    applied = []

    def fake_run(cmd, **kw):
        if cmd[:2] == ["nft", "list"]:
            return _Proc(0)
        if cmd[:3] == ["nft", "-j", "list"]:
            return _Proc(0, _nft_json([]))
        if cmd[:4] == ["ip", "-4", "route", "replace"]:
            return _Proc(2, "", "RTNETLINK answers: Operation not permitted") if cmd[5] == DED_FSN else _Proc(0)
        if cmd[:5] == ["ip", "-4", "route", "show", "type"]:
            return _Proc(0, f"blackhole {DED_HEL} proto static\n")
        if cmd[:2] == ["nft", "-f"]:
            applied.append(kw["input"])
            return _Proc(0)
        return _Proc(0)
    monkeypatch.setattr(subprocess, "run", fake_run)
    assert sbn._ensure_blackholes([DED_HEL, DED_FSN]) == [DED_FSN]
    d = desired(sbn, vm1=("10.64.0.1", "198.51.100.1", ""))
    monkeypatch.setattr(sbn, "_ded_ledger_all", lambda: L(d))
    sbn.reconcile_egress_dedicated(d, ded(), pools())
    assert applied and "add element" not in applied[-1] and "flush map" in applied[-1]
    # unreadable route table: every block counts as missing
    monkeypatch.setattr(sbn, "_blackholes_present", lambda: None)
    assert sbn._ensure_blackholes([DED_HEL]) == [DED_HEL]
    assert sbn._ensure_blackholes([]) == []


def test_sync_egress_firestore_failure_empties_dedicated_maps_and_keeps_pools(sbn, monkeypatch):
    """Codex r2 #7: the servers stream fails before the lock."""
    class Broken(_ServersFS):
        def stream(self):
            if self.name == "servers":
                raise RuntimeError("unavailable")
            return super().stream()
    seen = _sync_egress_world(sbn, monkeypatch, Broken({}), dict(pools(), enabled=True), ded())
    closed = []
    monkeypatch.setattr(sbn, "ded_fail_closed", lambda motivo: closed.append(motivo))
    before = sbn.STATE_FILE.read_text()
    with pytest.raises(SystemExit):
        sbn.sync_egress()
    assert closed and "servidores" in closed[0]
    assert seen == {} and sbn.STATE_FILE.read_text() == before     # pools: untouched, as always
    closed.clear()
    monkeypatch.setattr(sbn, "ensure_firebase", lambda: False)
    with pytest.raises(SystemExit):
        sbn.sync_egress()
    assert closed and "Firebase" in closed[0]


def test_ded_fail_closed_only_skips_when_both_maps_are_verified_empty(sbn, monkeypatch):
    flushed = []
    monkeypatch.setattr(sbn, "_ded_flush_maps_best_effort", lambda: flushed.append(1))
    monkeypatch.setattr(sbn, "_nft_ded_elements", lambda m, strict=False: {})
    sbn.ded_fail_closed("x")
    assert flushed == []
    monkeypatch.setattr(sbn, "_nft_ded_elements",
                        lambda m, strict=False: {("10.64.0.1", "tun-hp6"): "198.51.100.1"}
                        if m.endswith("hel4") else {})
    sbn.ded_fail_closed("x")
    assert flushed == [1]
    # Codex r2 #7 resto: inspection failed (None) -> try to flush anyway
    monkeypatch.setattr(sbn, "_nft_ded_elements", lambda m, strict=False: None if strict else {})
    sbn.ded_fail_closed("x")
    assert flushed == [1, 1]
    monkeypatch.setattr(sbn, "_nft_ded_elements",
                        lambda m, strict=False: (_ for _ in ()).throw(RuntimeError("nft")))
    sbn.ded_fail_closed("x")                                   # never raises, still flushes
    assert flushed == [1, 1, 1]


def test_full_and_single_sync_fail_closed_on_firestore_errors(sbn, monkeypatch):
    closed = []
    monkeypatch.setattr(sbn, "ded_fail_closed", lambda motivo: closed.append(motivo))
    monkeypatch.setattr(sbn, "firestore_list_configured_servers",
                        lambda: (_ for _ in ()).throw(RuntimeError("down")))
    with pytest.raises(RuntimeError):
        sbn.sync_full()
    assert closed and "completo" in closed[0]
    closed.clear()
    monkeypatch.setattr(sbn, "ensure_firebase", lambda: True)
    with pytest.raises(RuntimeError):
        sbn.sync_single_vmid(5, None, False, server_loader=lambda: (_ for _ in ()).throw(RuntimeError("down")))
    assert closed and "sync 5" in closed[0]


def test_retiring_query_is_releasing_only(sbn, monkeypatch):
    seen = {}

    class Q:
        def where(self, *a, **kw):
            f = kw.get("filter")
            seen.setdefault("all", []).append(
                (f.field_path, f.op_string, f.value) if f is not None else a)
            seen["q"] = seen["all"][0]
            return self

        def stream(self):
            return []

    class FS:
        def client(self):
            return self

        def collection(self, _):
            return Q()
    monkeypatch.setattr(sbn, "firestore", FS(), raising=False)
    assert sbn._ded_ledger_releasing() == {}
    q = seen["q"]
    assert "in" in q and ["releasing"] in [list(x) if isinstance(x, (list, tuple)) else x for x in q]



# ---------------------------------------------------------------------------
# Rediseño 02/12 (revisión Codex r2): limpieza atrasada, incoherencias, vmid viejo
# ---------------------------------------------------------------------------

def test_late_ack_pass_never_cuts_the_next_binding(sbn, monkeypatch):
    """Codex r2 #4: a pass prepared the release of slot 1 (r1); meanwhile the
    other pass of this base acked it, the other base too, and the order got
    it back (new binding). The late pass re-reads the slot BEFORE conntrack."""
    key = MAIN.replace(".", "-")
    ledger_pass = {"1": {"state": "releasing", "releaseId": "r1", "hel": "198.51.100.1",
                         "fsn": "203.0.113.1", "vmid": 1}}
    now = {"1": {"state": "assigned", "bindingId": "b2", "hel": "198.51.100.1",
                 "fsn": "203.0.113.1", "vmid": 9}}
    fs = _ack_world(sbn, monkeypatch, now)
    ct = []
    monkeypatch.setattr(sbn, "_conntrack", lambda a: ct.append(a) or (_Proc(0) if a[0] == "-L" else _Proc(1)))
    assert sbn._ded_ack_releases(set(), ledger_pass, FAR) == 0
    assert ct == [] and fs.updates == []
    # same if this base already acked r1 (the other pass did it)
    now["1"] = dict(ledger_pass["1"], baseAck={key: {"releaseId": "r1"}})
    assert sbn._ded_ack_releases(set(), ledger_pass, FAR) == 0 and ct == []
    # and the flush of a retired pair skips a slot that is assigned again
    now["1"] = {"state": "assigned", "bindingId": "b2", "vmid": 1}
    monkeypatch.setattr(sbn, "_ded_flush_pair", lambda p, q: ct.append(("pair", p, q)) or True)
    assert sbn._ded_flush_retired([("10.64.0.1", "198.51.100.1", "1")], FAR) == 0 and ct == []
    # a Firestore error on the re-read: no conntrack either
    monkeypatch.setattr(sbn, "_ded_slot_fresh", lambda sid: (False, None))
    assert sbn._ded_flush_retired([("10.64.0.1", "198.51.100.1", "1")], FAR) == 0 and ct == []
    assert sbn._ded_ack_releases(set(), ledger_pass, FAR) == 0 and ct == []


def test_late_flush_skips_when_this_base_already_acked_the_release(sbn, monkeypatch):
    """Model counterexample (ipded_model `release_reactivate`, bases 631fb45):
    pass 1 removes the pair and queues its flush; pass 2 of this base acks the
    release; pass 1 re-reads the slot (releasing) and, before its conntrack -D,
    the other base acks, the order reactivates on the SAME vmid and a guest
    opens a session -> the late -D cut the new binding. With this base's ack
    already present the flush is skipped (the ack cleaned the whole IP); with
    it missing, nobody can complete the release while ded_lock is held."""
    key = MAIN.replace(".", "-")
    slot = {"state": "releasing", "releaseId": "r1", "hel": "198.51.100.1",
            "fsn": "203.0.113.1", "vmid": 1, "baseAck": {key: {"releaseId": "r1"}}}
    now = {"1": slot}
    _ack_world(sbn, monkeypatch, now)
    ct = []
    monkeypatch.setattr(sbn, "_ded_flush_pair", lambda p, q: ct.append(("pair", p, q)) or True)
    assert sbn._ded_flush_retired([("10.64.0.1", "198.51.100.1", "1")], FAR) == 0 and ct == []
    # the ack of an OLDER release does not count: flush
    now["1"] = dict(slot, releaseId="r2")
    assert sbn._ded_flush_retired([("10.64.0.1", "198.51.100.1", "1")], FAR) == 1
    assert ct == [("pair", "10.64.0.1", "198.51.100.1")]
    # only the other base acked: flush (this base's ack is still pending)
    ct.clear()
    now["1"] = dict(slot, baseAck={"116-202-118-221": {"releaseId": "r1"}})
    assert sbn._ded_flush_retired([("10.64.0.1", "198.51.100.1", "1")], FAR) == 1 and len(ct) == 1
    # unreadable MAIN_IPV4: cannot tell, leave it to the ack
    ct.clear()
    monkeypatch.setattr(sbn, "MAIN_IPV4", "nope")
    assert sbn._ded_flush_retired([("10.64.0.1", "198.51.100.1", "1")], FAR) == 0 and ct == []


def test_ack_deletes_the_retired_pair_then_the_whole_ip_and_rechecks_the_live_map(sbn, monkeypatch):
    slots = {"1": {"state": "releasing", "releaseId": "r1", "hel": "198.51.100.1",
                   "fsn": "203.0.113.1", "vmid": 5}}
    fs = _ack_world(sbn, monkeypatch, slots)
    ct = []
    monkeypatch.setattr(sbn, "_conntrack", lambda a: ct.append(a) or (_Proc(0) if a[0] == "-L" else _Proc(1)))
    # still in a live map NOW (re-read under ded_lock): no ack, no conntrack
    monkeypatch.setattr(sbn, "_ded_live_ips", lambda: {"203.0.113.1"})
    assert sbn._ded_ack_releases(set(), slots, FAR) == 0 and ct == []
    monkeypatch.setattr(sbn, "_ded_live_ips", lambda: None)          # unreadable: same
    assert sbn._ded_ack_releases(set(), slots, FAR) == 0 and ct == []
    monkeypatch.setattr(sbn, "_ded_live_ips", lambda: set())
    assert sbn._ded_ack_releases(set(), slots, FAR) == 1
    assert ct[0] == ["-D", "-s", "10.64.0.5", "-q", "198.51.100.1"]
    assert ["-D", "-q", "198.51.100.1"] in ct and ["-L", "-q", "203.0.113.1"] in ct


def test_ded_after_lock_runs_under_its_own_lock(sbn, monkeypatch):
    seen = []
    import contextlib as _cl

    @_cl.contextmanager
    def fake_lock():
        seen.append("in")
        yield
        seen.append("out")
    monkeypatch.setattr(sbn, "ded_lock", fake_lock)
    monkeypatch.setattr(sbn, "ensure_firebase", lambda: True)
    monkeypatch.setattr(sbn, "_ded_ack_releases", lambda b, l, dl: seen.append("acks") or 0)
    sbn._DED_PENDING["acks"] = (set(), {})
    sbn.ded_after_lock()
    assert seen == ["in", "acks", "out"]


@pytest.mark.parametrize("ipv4", ["", "basura", "192.168.1.5"])
def test_backed_pair_with_unreadable_or_foreign_private_empties_both_maps(sbn, ipv4):
    """Codex r2 #9 resto."""
    d = desired(sbn, vm1=("10.64.0.1", "198.51.100.1", "203.0.113.1"),
                vm2=(ipv4, "198.51.100.2", "203.0.113.2"))
    plan, notas, _ = sbn.dedicated_plan(d, ded(), pools(), MAIN, L(d), ())
    assert plan == {"hel": {}, "fsn": {}} and any("INCOHERENCIA" in n for n in notas)
    # an UNBACKED pair with a bad private is just ignored (sanitized)
    plan, notas, _ = sbn.dedicated_plan(d, ded(), pools(), MAIN, L({1: d[1]}), ())
    assert F(plan)["hel"] == {"10.64.0.1": "198.51.100.1"}


def test_bloqueante2_late_old_vmid_sync_keeps_the_new_owner(sbn, monkeypatch):
    """Codex r2 bloqueante 2, reproducido por el camino REAL: el disparador
    manda `sync <vmid viejo>` (sin `del`) DESPUES de que otro cliente (sin
    add-on) haya recibido ese vmid y su red este instalada. La base relee el
    dueño ACTUAL bajo su lock y lo conserva; nunca `desired.pop` a ciegas."""
    state = {500: sbn._server_entry("2a01:4f9:c01f:e::c500", ipv4="10.64.1.244", node_id=NODE,
                                    egress_hel="192.0.2.5", egress_fsn="192.0.2.69")}
    sbn.write_state(sbn._state_payload(state))
    docs = {"sC": {"proxmoxId": 500, "ipv6": "2a01:4f9:c01f:e::c500", "nodeId": NODE,
                   "ipv4": "10.64.1.244", "userId": "u3"},
            "sA": {"proxmoxId": 800, "ipv6": "2a01:4f9:c01f:e::800", "nodeId": NODE,
                   "ipv4": "10.64.3.32", "userId": "u"}}

    class Q:
        def __init__(self, v):
            self.v = v

        def where(self, *a, **kw):
            f = kw.get("filter")
            return Q(f.value if f is not None else a[2])

        def limit(self, n):
            return self

        def stream(self):
            class S:
                def __init__(self, i, d):
                    self.id, self._d = i, d

                def to_dict(self):
                    return dict(self._d)
            return [S(i, d) for i, d in docs.items() if _matches(d["proxmoxId"], self.v)]

    class FS:
        def client(self):
            return self

        def collection(self, name):
            assert name == "servers"
            return Q(None)
    monkeypatch.setattr(sbn, "firestore", FS(), raising=False)
    monkeypatch.setattr(sbn, "ensure_firebase", lambda: True)
    monkeypatch.setattr(sbn, "_ded_maps_exist", lambda: False)
    seen = {}
    for name in ("reconcile_dynamic_dnat_rules", "reconcile_vm_routes", "reconcile_sin_internet",
                 "reconcile_base_ipv6_policy"):
        monkeypatch.setattr(sbn, name, lambda desired, _n=name: seen.setdefault(_n, dict(desired)))
    monkeypatch.setattr(sbn, "reconcile_egress_pools", lambda desired, cfg: None)
    monkeypatch.setattr(sbn, "reconcile_egress_dedicated", lambda desired, raw, p: None)
    monkeypatch.setattr(sbn, "validate_config", lambda: None)
    monkeypatch.setattr(sbn.sys, "argv", ["sync-base-nat.py", "sync", "500"])
    sbn.main()          # exactly what _nat64_run_on_all_bases sends for the OLD vmid
    after = sbn.desired_from_state()
    assert 500 in after and after[500]["ipv6"] == sbn.normalize_ipv6("2a01:4f9:c01f:e::c500")
    assert 500 in seen["reconcile_dynamic_dnat_rules"]
    # vmid nobody owns any more -> it leaves (correct), still without `del`
    docs.pop("sC")
    sbn.main()
    assert 500 not in sbn.desired_from_state()
    # an owner stored with the vmid as TEXT is seen too (same view as the full sync)
    docs["sC"] = {"proxmoxId": "500", "ipv6": "2a01:4f9:c01f:e::c500", "nodeId": NODE,
                  "ipv4": "10.64.1.244"}
    sbn.main()
    assert 500 in sbn.desired_from_state()


def _matches(pid, v):
    """Firestore equality / `in` on proxmoxId (types never coerced)."""
    if isinstance(v, list):
        return any(type(pid) is type(x) and pid == x for x in v)
    return type(pid) is type(v) and pid == v


def _vmid_fs(sbn, monkeypatch, docs, fail=(), flip=False):
    """Fake Firestore for `sync <vmid>`: a non-empty `fail` makes the owner
    query raise; `flip` switches every proxmoxId between int and text right
    BEFORE each query runs (a type change landing between two queries)."""
    class S:
        def __init__(self, i, d):
            self.id, self._d = i, d

        def to_dict(self):
            return dict(self._d)

    class Q:
        def __init__(self, v=None):
            self.v = v

        def where(self, *a, **kw):
            f = kw.get("filter")
            return Q(f.value if f is not None else a[2])

        def limit(self, n):
            return self

        def stream(self):
            if fail:
                raise RuntimeError("deadline exceeded")
            if flip:
                for d in docs.values():
                    d["proxmoxId"] = int(d["proxmoxId"]) if isinstance(d["proxmoxId"], str) \
                        else str(d["proxmoxId"])
            return [S(i, d) for i, d in docs.items() if _matches(d["proxmoxId"], self.v)]

    class FS:
        def client(self):
            return self

        def collection(self, name):
            return Q()
    monkeypatch.setattr(sbn, "firestore", FS(), raising=False)
    monkeypatch.setattr(sbn, "ensure_firebase", lambda: True)


def _drive_sync(sbn, monkeypatch, vmid, extra=()):
    seen = {}
    for name in ("reconcile_dynamic_dnat_rules", "reconcile_vm_routes", "reconcile_sin_internet",
                 "reconcile_base_ipv6_policy"):
        monkeypatch.setattr(sbn, name, lambda desired, _n=name: seen.setdefault(_n, dict(desired)))
    monkeypatch.setattr(sbn, "reconcile_egress_pools", lambda desired, cfg: None)
    monkeypatch.setattr(sbn, "reconcile_egress_dedicated",
                        lambda desired, raw, p: seen.setdefault("ded", dict(desired)))
    monkeypatch.setattr(sbn, "validate_config", lambda: None)
    monkeypatch.setattr(sbn, "require_base_ipv6_policy", lambda: None)
    monkeypatch.setattr(sbn.sys, "argv", ["sync-base-nat.py", "sync", str(vmid)] + list(extra))
    try:
        sbn.main()
        seen["exit"] = 0
    except SystemExit as e:
        seen["exit"] = e.code
    return seen


def test_owner_lookup_prefers_the_live_doc_over_one_being_deleted(sbn, monkeypatch):
    """Codex r3 #3a: a doc being deleted listed BEFORE the live owner won."""
    docs = {"sDel": {"proxmoxId": 500, "ipv6": "2a01:4f9:c01f:e::dead", "nodeId": NODE,
                     "deletionStatus": "queued"},
            "sLive": {"proxmoxId": 500, "ipv6": "2a01:4f9:c01f:e::c500", "nodeId": NODE,
                      "ipv4": "10.64.1.244"}}
    _vmid_fs(sbn, monkeypatch, docs)
    monkeypatch.setattr(sbn, "_ded_maps_exist", lambda: False)
    got = sbn.firestore_server_for_vmid(500)
    assert got["ipv6"] == sbn.normalize_ipv6("2a01:4f9:c01f:e::c500")
    # only the doc being deleted left: it keeps its network (as the full sync), no dedicated
    docs.pop("sLive")
    assert sbn.firestore_server_for_vmid(500)["ipv6"] == sbn.normalize_ipv6("2a01:4f9:c01f:e::dead")
    # two LIVE owners: no single owner -> incomplete, never one of them at random
    docs["sLive"] = {"proxmoxId": 500, "ipv6": "2a01:4f9:c01f:e::c500", "nodeId": NODE}
    docs["sOther"] = {"proxmoxId": "500", "ipv6": "2a01:4f9:c01f:e::c501", "nodeId": NODE}
    with pytest.raises(sbn.LecturaIncompleta):
        sbn.firestore_server_for_vmid(500)
    # confirmed absence: both queries OK and empty
    docs.clear()
    assert sbn.firestore_server_for_vmid(500) is None
    monkeypatch.setattr(sbn, "ensure_firebase", lambda: False)
    with pytest.raises(sbn.LecturaIncompleta):
        sbn.firestore_server_for_vmid(500)


def test_partial_read_never_removes_the_network_of_a_vm(sbn, monkeypatch):
    """Codex r3 #3b: numeric query empty + text query failing returned None
    and the caller did desired.pop(vmid): a VM WITHOUT add-on lost its DNAT
    and pool. Now its last valid entry is kept."""
    ent = sbn._server_entry("2a01:4f9:c01f:e::c500", ipv4="10.64.1.244", node_id=NODE,
                            egress_hel="192.0.2.5", egress_fsn="192.0.2.69")
    sbn.write_state(sbn._state_payload({500: ent}))
    _vmid_fs(sbn, monkeypatch, {}, fail=("query",))
    assert _drive_sync(sbn, monkeypatch, 500)["exit"] == 75      # pending, never success
    assert sbn.desired_from_state()[500] == ent
    # query OK and empty: confirmed absence -> it leaves
    _vmid_fs(sbn, monkeypatch, {})
    assert _drive_sync(sbn, monkeypatch, 500)["exit"] == 0
    assert 500 not in sbn.desired_from_state()


def test_partial_read_does_not_publish_a_doubtful_dedicated_ip(sbn, monkeypatch):
    """Codex r3 #3c: a numeric owner with a valid mirror and the text query
    failing published the dedicated IP although a second owner could not be
    ruled out. Now DNAT/pool stay and the dedicated pair is withdrawn."""
    ent = sbn._server_entry("2a01:4f9:c01f:e::c500", ipv4="10.64.1.244", node_id=NODE,
                            egress_hel="192.0.2.5", egress_fsn="192.0.2.69",
                            ded_hel="198.51.100.1", ded_fsn="203.0.113.1")
    sbn.write_state(sbn._state_payload({500: ent}))
    docs = {"s0": {"proxmoxId": 500, "ipv6": "2a01:4f9:c01f:e::c500", "nodeId": NODE,
                   "ipv4": "10.64.1.244", "egressIpv4": {"hel": "192.0.2.5", "fsn": "192.0.2.69"},
                   "egressDedicatedIpv4": MIRROR}}
    _vmid_fs(sbn, monkeypatch, docs, fail=("query",))
    monkeypatch.setattr(sbn, "_ded_maps_exist", lambda: True)
    monkeypatch.setattr(sbn, "_ded_slot", lambda idx: dict(SLOT, serverId="s0", vmid=500))
    seen = _drive_sync(sbn, monkeypatch, 500)
    after = sbn.desired_from_state()[500]
    assert (after["egressDedHel"], after["egressDedFsn"]) == ("", "")
    assert dict(after, egressDedHel="198.51.100.1", egressDedFsn="203.0.113.1") == ent
    assert seen["ded"][500]["egressDedHel"] == ""
    # with both queries OK the validated dedicated pair is published again
    _vmid_fs(sbn, monkeypatch, docs)
    _drive_sync(sbn, monkeypatch, 500)
    assert sbn.desired_from_state()[500]["egressDedHel"] == "198.51.100.1"


def test_firewall_change_with_partial_read_is_pending_never_success(sbn, monkeypatch):
    """Codex r4 #1: VM WITHOUT add-on, state allows RDP, the doc asks to close
    it, the owner query fails. The base keeps the last DNAT (right) but used
    to finish with SUCCESS and the Cloud Function confirmed the change. Now it
    keeps the network AND exits EXIT_PENDIENTE (75) -> retryable failure."""
    ent = sbn._server_entry("2a01:4f9:c01f:e::c500", rdp=True, ipv4="10.64.1.244", node_id=NODE)
    sbn.write_state(sbn._state_payload({500: ent}))
    docs = {"s0": {"proxmoxId": 500, "ipv6": "2a01:4f9:c01f:e::c500", "nodeId": NODE,
                   "ipv4": "10.64.1.244", "firewall": {"rdpEnabled": False}}}
    _vmid_fs(sbn, monkeypatch, docs, fail=("query",))
    seen = _drive_sync(sbn, monkeypatch, 500, extra=("--require-ipv6-policy",))
    assert seen["exit"] == sbn.EXIT_PENDIENTE == 75
    assert sbn.desired_from_state()[500]["rdp"] is True          # network kept, not applied
    assert seen["reconcile_dynamic_dnat_rules"][500]["rdp"] is True
    # a VM the base did not have: nothing invented, still pending (not success)
    sbn.write_state(sbn._state_payload({}))
    seen = _drive_sync(sbn, monkeypatch, 500, extra=("--require-ipv6-policy",))
    assert seen["exit"] == 75 and 500 not in sbn.desired_from_state()
    # read OK -> applied and success
    sbn.write_state(sbn._state_payload({500: ent}))
    _vmid_fs(sbn, monkeypatch, docs)
    seen = _drive_sync(sbn, monkeypatch, 500, extra=("--require-ipv6-policy",))
    assert seen["exit"] == 0 and sbn.desired_from_state()[500]["rdp"] is False


def test_owner_rule_is_the_same_for_single_full_and_egress_sync(sbn, monkeypatch):
    """Codex r4 #4: with a live owner and a doc being deleted for the same
    vmid (listed AFTER it), the single sync took the live one, the full sync
    (boot) the one being deleted and `sync egress` the first pair. One rule."""
    servers = {"a-live": {"proxmoxId": 500, "ipv6": "2a01:4f9:c01f:e::1", "nodeId": NODE,
                          "ipv4": "10.64.1.244",
                          "egressIpv4": {"hel": "192.0.2.5", "fsn": "192.0.2.69"}},
               "z-del": {"proxmoxId": 500, "ipv6": "2a01:4f9:c01f:e::2", "nodeId": NODE,
                         "ipv4": "10.64.1.250", "deletionStatus": "queued",
                         "egressIpv4": {"hel": "192.0.2.6", "fsn": "192.0.2.70"}}}
    for order in (("a-live", "z-del"), ("z-del", "a-live")):
        ordered = {k: servers[k] for k in order}
        _vmid_fs(sbn, monkeypatch, ordered)
        single = sbn.firestore_server_for_vmid(500)
        monkeypatch.setattr(sbn, "firestore", _FS(ordered, {}), raising=False)
        full = sbn.firestore_list_configured_servers()[500]
        assert single["ipv6"] == full["ipv6"] == sbn.normalize_ipv6("2a01:4f9:c01f:e::1")
        assert (full["egressHel"], full["egressFsn"]) == ("192.0.2.5", "192.0.2.69")
        seen = _sync_egress_world(sbn, monkeypatch, _ServersFS(ordered),
                                  dict(pools(), enabled=True), ded())
        sbn.write_state(sbn._state_payload({500: single}))
        sbn.sync_egress()
        assert seen["pools"][500] == ("192.0.2.5", "192.0.2.69")
    # two LIVE owners: the egress sync keeps the pair it had, no dedicated
    both = dict(servers)
    both["z-del"] = {k: v for k, v in servers["z-del"].items() if k != "deletionStatus"}
    seen = _sync_egress_world(sbn, monkeypatch, _ServersFS(both), dict(pools(), enabled=True), ded())
    prev = dict(single, egressHel="192.0.2.7", egressFsn="192.0.2.71", egressDedHel="198.51.100.1")
    sbn.write_state(sbn._state_payload({500: prev}))
    sbn.sync_egress()
    assert seen["pools"][500] == ("192.0.2.7", "192.0.2.71") and seen["ded"][500] == ""


def test_owner_type_change_between_queries_is_never_an_absence(sbn, monkeypatch):
    """Codex r4 #4: proxmoxId switching from text to integer between the two
    queries (int, then text) made both come back empty -> false absence ->
    desired.pop. One `in` query with both types sees it in one snapshot."""
    ent = sbn._server_entry("2a01:4f9:c01f:e::c500", ipv4="10.64.1.244", node_id=NODE,
                            egress_hel="192.0.2.5", egress_fsn="192.0.2.69")
    sbn.write_state(sbn._state_payload({500: ent}))
    docs = {"s0": {"proxmoxId": "500", "ipv6": "2a01:4f9:c01f:e::c500", "nodeId": NODE,
                   "ipv4": "10.64.1.244", "egressIpv4": {"hel": "192.0.2.5", "fsn": "192.0.2.69"}}}
    _vmid_fs(sbn, monkeypatch, docs, flip=True)
    seen = _drive_sync(sbn, monkeypatch, 500)
    assert seen["exit"] == 0 and sbn.desired_from_state()[500]["ipv6"] == ent["ipv6"]
    # 10 docs or more for one vmid: not an exhaustive read -> pending, network kept
    many = {f"s{i}": {"proxmoxId": 500, "ipv6": f"2a01:4f9:c01f:e::{i + 1}", "nodeId": NODE,
                      "deletionStatus": "queued"} for i in range(10)}
    _vmid_fs(sbn, monkeypatch, many)
    seen = _drive_sync(sbn, monkeypatch, 500)
    assert seen["exit"] == 75 and sbn.desired_from_state()[500]["ipv6"] == ent["ipv6"]


def test_many_invalidations_under_the_lock_cost_two_rpcs(sbn, monkeypatch):
    """Codex r4 #5: 126 invalidations (the whole pool leaving at once, e.g.
    `enabled=false`) were 126 transactions under the lock shared with DNAT and
    migrations. Now: one get_all + one commit with update-time preconditions;
    a slot changed in between makes that commit fail and falls back to one
    transaction per slot (same guarantees)."""
    key = MAIN.replace(".", "-")
    slots = {str(i): {"state": "assigned", "bindingId": f"b{i}", "applied": {key: f"b{i}"}}
             for i in range(1, 127)}
    slots["5"]["applied"] = {}                  # already withdrawn: nothing to write
    fs = _ack_world(sbn, monkeypatch, slots)
    items = [(str(i), f"b{i}", False, f"b{i}") for i in range(1, 127)]
    assert sbn._ded_write_applied(items, 0.0) == 125         # budget exhausted: still all
    assert fs.rpcs == 2 and len(fs.updates) == 125
    path = f"applied.`{key}`"
    assert all(u[1] == {path: sbn._delete_field()} for u in fs.updates)
    # a slot rebound between the read and the commit: the commit fails as a
    # whole, the per-slot transaction then refuses the stale binding
    fs.updates.clear()
    real_get_all = fs.get_all

    def racing_get_all(refs):
        out = real_get_all(refs)
        slots["7"] = {"state": "assigned", "bindingId": "b7-new"}
        return out
    monkeypatch.setattr(fs, "get_all", racing_get_all)
    fs.rpcs = 0
    # 1..10 minus slot 7 (rebound) and slot 5 (already withdrawn: the re-read skips it)
    assert sbn._ded_write_applied(items[:10], 0.0) == 8
    assert "7" not in [u[0] for u in fs.updates]
    # Codex r5 #3: the conflict does NOT send the whole batch to per-slot
    # transactions: the batch is re-read and split; the re-read drops slot 7
    assert fs.rpcs <= 6                         # 2 reads + 2 commits, no per-slot transactions


def test_sync_egress_keeps_the_pair_of_a_vm_queued_for_deletion(sbn, monkeypatch):
    """Codex r5 #1 (regression of r4, customers WITHOUT add-on): `sync egress`
    projected no `ipv6`; _owner_pick needs it when only a doc being deleted
    is left -> no owner -> its shared pair emptied while the VM still runs.
    The fake now honours the `select` projection, so this is caught."""
    servers = {"s0": {"proxmoxId": 5, "ipv4": "10.64.0.5", "ipv6": "2a01::5",
                      "deletionStatus": "queued", "nodeId": NODE,
                      "egressIpv4": {"hel": "192.0.2.9", "fsn": "192.0.2.73"}}}
    fs = _ServersFS(servers)
    for ded_raw in (None, ded()):                          # dedicated absent / configured
        seen = _sync_egress_world(sbn, monkeypatch, fs, dict(pools(), enabled=True), ded_raw)
        if ded_raw is None:
            monkeypatch.setattr(sbn, "_ded_maps_exist", lambda: False)
        sbn.sync_egress()
        assert seen["pools"][5] == ("192.0.2.9", "192.0.2.73")
        assert sbn.desired_from_state()[5]["egressHel"] == "192.0.2.9"
    # the projection carries every field the owner rule reads
    assert set(sbn.OWNER_FIELDS) <= set(fs.selected[-1])


def test_every_select_in_the_base_projects_the_owner_fields(sbn):
    """Static guard: each `.select(` of sync-base-nat.py goes through a list
    that contains OWNER_FIELDS (today only sync egress)."""
    import inspect
    src = inspect.getsource(sbn)
    assert src.count(".select(") == 1
    assert "cols = sorted(set(OWNER_FIELDS) |" in src


def test_a_slot_in_persistent_conflict_is_the_only_one_done_alone(sbn, monkeypatch):
    """Codex r5 #3: the other base's ack changing ONE slot between read and
    commit sent the 126 withdrawals to 126 per-slot transactions. Now the
    batch is split and re-read; only the slot that keeps conflicting goes to
    its own transaction (bounded by its own budget)."""
    key = MAIN.replace(".", "-")
    slots = {str(i): {"state": "assigned", "bindingId": f"b{i}", "applied": {key: f"b{i}"}}
             for i in range(1, 127)}
    fs = _ack_world(sbn, monkeypatch, slots)
    singles = []

    def transactional(fn):
        def run(txn):
            singles.append(1)
            return fn(txn)
        return run
    monkeypatch.setattr(fs, "transactional", transactional)
    real_get_all = fs.get_all

    def churning_get_all(refs):
        out = real_get_all(refs)
        slots["42"] = dict(slots["42"], n=slots["42"].get("n", 0) + 1)   # touched on every read
        return out
    monkeypatch.setattr(fs, "get_all", churning_get_all)
    items = [(str(i), f"b{i}", False, f"b{i}") for i in range(1, 127)]
    fs.rpcs = 0
    assert sbn._ded_write_applied(items, 0.0) == 126
    assert len(singles) == 1                                  # only slot 42, alone
    assert sorted(u[0] for u in fs.updates) == sorted(str(i) for i in range(1, 127))
    assert fs.rpcs <= 40                                      # ~2*log2(126) reads + commits
    # a Firestore failure is not a conflict: no splitting; the per-slot path
    # has its OWN budget (here exhausted): nothing more under the lock
    fs.updates.clear()
    singles.clear()
    monkeypatch.setattr(fs, "get_all", lambda refs: (_ for _ in ()).throw(RuntimeError("unavailable")))
    monkeypatch.setattr(sbn, "DED_INVALIDATE_SINGLE_BUDGET_S", -1.0)
    assert sbn._ded_write_applied(items[:5], time.monotonic() + 10.0) == 0
    assert singles == [] and fs.updates == []


def test_small_query_also_returns_slots_this_base_still_acks(sbn, monkeypatch):
    """Codex r6 #6: the last dedicated element left during an incomplete read;
    once Firestore is back the state has no dedicated pair and the maps are
    empty, so the pass uses the small query. It must also bring the `assigned`
    slots that still carry applied.<this base>, so the FIRST good pass
    withdraws the ack (I3) even with the map empty."""
    key = MAIN.replace(".", "-")
    queries = []
    slots = {"1": {"state": "assigned", "bindingId": "bX", "vmid": 1, "applied": {key: "bX"},
                   "hel": "198.51.100.1", "fsn": "203.0.113.1"},
             "2": {"state": "releasing", "releaseId": "r2"},
             "3": {"state": "assigned", "bindingId": "b3", "vmid": 3}}

    class Snap:
        def __init__(self, i):
            self.id = i

        def to_dict(self):
            return dict(slots[self.id])

    class Q:
        def __init__(self, f=None):
            self.f = f

        def where(self, *a, **kw):
            f = kw.get("filter")
            f = (f.field_path, f.op_string, f.value) if f is not None else a
            queries.append(f)
            return Q(f)

        def stream(self):
            field, op, value = self.f
            if op == "in":
                return [Snap(i) for i, d in slots.items() if d.get("state") in value]
            assert (field, op, value) == (f"applied.`{key}`", ">", "")
            return [Snap(i) for i, d in slots.items() if (d.get("applied") or {}).get(key)]

    class FS:
        def client(self):
            return self

        def collection(self, _):
            return Q()
    monkeypatch.setattr(sbn, "firestore", FS(), raising=False)
    got = sbn._ded_ledger_releasing()
    assert sorted(got) == ["1", "2"] and len(queries) == 2
    # unreadable MAIN_IPV4: only the releasing query (cannot name the key)
    queries.clear()
    monkeypatch.setattr(sbn, "MAIN_IPV4", "nope")
    assert sorted(sbn._ded_ledger_releasing()) == ["2"] and len(queries) == 1
    monkeypatch.setattr(sbn, "MAIN_IPV4", MAIN)

    # the first good pass withdraws applied of slot 1 with the map EMPTY
    events = []
    ledger = {"1": dict(slots["1"])}
    _applied_world(sbn, monkeypatch, ledger, events)
    monkeypatch.setattr(sbn, "_ded_ledger_releasing", lambda: {k: dict(v) for k, v in ledger.items()})
    monkeypatch.setattr(sbn, "_ded_ledger_all", lambda: (_ for _ in ()).throw(AssertionError("all")))
    nobody = {7: sbn._server_entry("2a01::7", ipv4="10.64.0.7", node_id=NODE)}
    sbn.reconcile_egress_dedicated(nobody, ded(), pools())
    assert ("applied-del", "1") in events
    assert ledger["1"]["applied"] == {}
