"""Pure tests of the base side of the dedicated MT IPv4 (no nft, no root).

Real packets: test-egress-dedicated-netns.py.
Run: functions/venv/bin/python -m pytest base/snippets/test_egress_dedicated_plan.py -q
"""
import importlib.util
import json
import logging
import subprocess
from pathlib import Path

import pytest

MAIN = "95.216.102.179"     # b1 (owns HEL)
OTHER = "116.202.118.221"   # b0
DED_HEL, DED_FSN = "198.51.100.0/25", "203.0.113.0/25"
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
        out[vmid] = sbn._server_entry(f"2a01:4f9:c01f:e::{vmid:x}", ipv4=ipv4,
                                      egress_hel="192.0.2.5", egress_fsn="192.0.2.69",
                                      ded_hel=h, ded_fsn=f)
    return out


def test_plan_owner_only_and_blackhole_cidrs(sbn):
    d = desired(sbn, vm1=("10.64.0.1", "198.51.100.1", "203.0.113.1"))
    plan, notes, cidrs = sbn.dedicated_plan(d, ded(), pools(), MAIN)
    assert plan == {"hel": {"10.64.0.1": "198.51.100.1"}, "fsn": {}}
    assert cidrs == [DED_HEL, DED_FSN]
    plan, _, _ = sbn.dedicated_plan(d, ded(), pools(), OTHER)
    assert plan == {"hel": {}, "fsn": {"10.64.0.1": "203.0.113.1"}}
    plan, notes, _ = sbn.dedicated_plan(d, ded(), pools(), "192.0.2.250")
    assert plan == {"hel": {}, "fsn": {}} and "ninguno" in notes[0]


def test_plan_off_states_keep_blackholes_but_empty_maps(sbn):
    d = desired(sbn, vm1=("10.64.0.1", "198.51.100.1", "203.0.113.1"))
    empty = {"hel": {}, "fsn": {}}
    assert sbn.dedicated_plan(d, None, pools(), MAIN) == (empty, ["config/egressDedicated ausente: dedicada apagada"], [])
    plan, notes, cidrs = sbn.dedicated_plan(d, ded(enabled=False), pools(), MAIN)
    assert plan == empty and cidrs == [DED_HEL, DED_FSN]
    sbn.EGRESS_DEDICATED_FORCE_OFF = True
    plan, notes, cidrs = sbn.dedicated_plan(d, ded(), pools(), MAIN)
    assert plan == empty and "FORCE_OFF" in notes[0] and cidrs
    sbn.EGRESS_DEDICATED_FORCE_OFF = False
    plan, _, _ = sbn.dedicated_plan(d, ded(fleetWide=False, canaryVmids=[2]), pools(), MAIN)
    assert plan == empty
    plan, _, _ = sbn.dedicated_plan(d, ded(fleetWide=False, canaryVmids=[1]), pools(), MAIN)
    assert plan["hel"] == {"10.64.0.1": "198.51.100.1"}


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
    plan, notes, cidrs = sbn.dedicated_plan(d, r, pools(), MAIN)
    assert plan == {"hel": {}, "fsn": {}} and cidrs == []


def test_duplicate_ip_is_applied_to_nobody(sbn):
    d = desired(sbn, vm1=("10.64.0.1", "198.51.100.1", ""), vm2=("10.64.0.2", "198.51.100.1", ""),
                vm3=("10.64.0.3", "198.51.100.3", ""))
    plan, notes, _ = sbn.dedicated_plan(d, ded(), pools(), MAIN)
    assert plan["hel"] == {"10.64.0.3": "198.51.100.3"}
    assert any("198.51.100.1 en 2 VMs" in n for n in notes)


def test_outside_block_masked_and_shared_pool_ip_are_ignored(sbn):
    d = desired(sbn, vm1=("10.64.0.1", "198.51.100.0", ""), vm2=("10.64.0.2", "192.0.2.5", ""),
                vm3=("10.64.0.3", "198.51.100.200", ""), vm4=("10.99.0.4", "198.51.100.4", ""))
    r = ded()
    r["pools"]["hel"]["exclude"] = ["198.51.100.9"]
    d[5] = sbn._server_entry("2a01::5", ipv4="10.64.0.5", ded_hel="198.51.100.9")
    plan, notes, _ = sbn.dedicated_plan(d, r, pools(), MAIN)
    assert plan["hel"] == {}
    assert any("4 IP(s) dedicada(s) fuera" in n for n in notes)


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


class _FS:
    """Firestore stand-in for the bulk loaders."""
    def __init__(self, servers, slots):
        self.servers, self.slots = servers, slots

    def client(self):
        return self

    def collection(self, name):
        self.name = name
        return self

    def select(self, _):
        return self

    def stream(self):
        src = self.servers if self.name == "servers" else self.slots

        class S:
            def __init__(self, i, d):
                self.id, self._d = i, d

            def to_dict(self):
                return dict(self._d)
        return [S(i, d) for i, d in src.items()]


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
    assert out[6]["egressDedHel"] == "" and out[7]["egressDedHel"] == "" and out[8]["egressDedHel"] == ""


class _Proc:
    def __init__(self, rc=0, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


def _nft_json(elems):
    return json.dumps({"nftables": [{"metainfo": {}}, {"map": {"name": "m", "elem": [list(e) for e in elems]}}]})


def test_reconcile_flushes_conntrack_of_removed_and_moved_pairs(sbn, monkeypatch):
    live = {"egress_ded_hel4": {"10.64.0.1": "198.51.100.1", "10.64.0.9": "198.51.100.9"},
            "egress_ded_fsn4": {}}
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        if cmd[:2] == ["nft", "list"]:
            return _Proc(0)
        if cmd[:3] == ["nft", "-j", "list"]:
            return _Proc(0, _nft_json(live[cmd[-1]].items()))
        if cmd[:2] == ["nft", "-f"]:
            new = {"egress_ded_hel4": {}, "egress_ded_fsn4": {}}
            for line in kw["input"].splitlines():
                if line.startswith("add element"):
                    parts = line.split()
                    new[parts[4]][parts[6]] = parts[8]
            live.update(new)
            return _Proc(0)
        return _Proc(1)
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(sbn, "_ded_ack_releases", lambda vivos: 0)
    # vm1 moved its IP to vm2 (rebind); vm9 released
    d = desired(sbn, vm2=("10.64.0.2", "198.51.100.1", ""))
    sbn.reconcile_egress_dedicated(d, ded(), pools())
    assert live["egress_ded_hel4"] == {"10.64.0.2": "198.51.100.1"}
    ct = [c for c in calls if c[0] == "conntrack"]
    assert ["conntrack", "-D", "-s", "10.64.0.1", "-q", "198.51.100.1"] in ct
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
    monkeypatch.setattr(sbn, "_nft_map_elements", lambda m: {})
    monkeypatch.setattr(sbn, "_apply_nft_transaction", boom)
    sbn.reconcile_egress_dedicated({}, ded(), pools())  # swallowed


# --- acks ---------------------------------------------------------------------

class FakeFS:
    """Just enough of firebase_admin.firestore for _ded_ack_releases."""
    SERVER_TIMESTAMP = "TS"

    class FieldPath:
        def __init__(self, *parts):
            self.parts = parts

        def to_api_repr(self):
            return ".".join(f"`{p}`" if "-" in p else p for p in self.parts)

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

    def where(self, *a, **k):
        return self

    def stream(self):
        fs = self

        class Ref:
            def __init__(self, i):
                self.id = i

            def get(self, transaction=None):
                return Snap(self.id, fs.slots[self.id])

        class Snap:
            def __init__(self, i, d):
                self.id, self._d, self.exists, self.reference = i, d, True, Ref(i)

            def to_dict(self):
                return dict(self._d)
        return [Snap(i, d) for i, d in self.slots.items() if d.get("state") == "releasing"]


def test_ack_only_when_ip_absent_from_maps_and_conntrack_clean(sbn, monkeypatch):
    key = MAIN.replace(".", "-")
    slots = {
        "1": {"state": "releasing", "releaseId": "r1", "hel": "198.51.100.1", "fsn": "203.0.113.1"},
        "2": {"state": "releasing", "releaseId": "r2", "hel": "198.51.100.2", "fsn": "203.0.113.2"},
        "3": {"state": "releasing", "releaseId": "r3", "hel": "198.51.100.3", "fsn": "203.0.113.3",
              "baseAck": {key: {"releaseId": "r3"}}},
        "4": {"state": "releasing", "releaseId": "r4", "hel": "198.51.100.4", "fsn": "203.0.113.4"},
        "5": {"state": "assigned", "hel": "198.51.100.5", "fsn": "203.0.113.5"},
    }
    fs = FakeFS(slots)
    monkeypatch.setattr(sbn, "firestore", fs, raising=False)
    monkeypatch.setattr(sbn, "ensure_firebase", lambda: True)
    monkeypatch.setattr(sbn, "FIELD_FILTER_AVAILABLE", False)
    ct = []

    def fake_ct(args):
        ct.append(args)
        if args[0] == "-L" and args[-1] == "203.0.113.4":
            return _Proc(0, "tcp 6 300 ESTABLISHED src=10.64.0.4 ...\n")
        return _Proc(1)
    monkeypatch.setattr(sbn, "_conntrack", fake_ct)
    vivos = {"hel": {"10.64.0.2": "198.51.100.2"}, "fsn": {}}
    assert sbn._ded_ack_releases(vivos) == 1
    assert fs.updates == [("1", {f"baseAck.`{key}`": {"releaseId": "r1", "at": "TS",
                                                      "host": __import__("os").uname().nodename}})]
    # slot 2: still mapped -> never touched conntrack nor acked; slot 3 already acked
    assert ["-D", "-q", "198.51.100.2"] not in ct and ["-D", "-q", "198.51.100.3"] not in ct
    # slot 4: conntrack still shows a flow after the delete -> no ack
    assert ["-L", "-q", "203.0.113.4"] in ct


def test_ack_refused_without_conntrack_binary(sbn, monkeypatch):
    fs = FakeFS({"1": {"state": "releasing", "releaseId": "r1", "hel": "198.51.100.1", "fsn": "203.0.113.1"}})
    monkeypatch.setattr(sbn, "firestore", fs, raising=False)
    monkeypatch.setattr(sbn, "ensure_firebase", lambda: True)
    monkeypatch.setattr(sbn, "FIELD_FILTER_AVAILABLE", False)
    monkeypatch.setattr(sbn, "_conntrack", lambda args: None)
    assert sbn._ded_ack_releases({"hel": {}, "fsn": {}}) == 0 and fs.updates == []


def test_ack_transaction_rechecks_release_id(sbn, monkeypatch):
    slots = {"1": {"state": "releasing", "releaseId": "r1", "hel": "198.51.100.1", "fsn": "203.0.113.1"}}
    fs = FakeFS(slots)
    monkeypatch.setattr(sbn, "firestore", fs, raising=False)
    monkeypatch.setattr(sbn, "ensure_firebase", lambda: True)
    monkeypatch.setattr(sbn, "FIELD_FILTER_AVAILABLE", False)

    def ct(args):
        # the slot gets re-assigned while we were cleaning conntrack
        slots["1"] = {"state": "assigned", "hel": "198.51.100.1", "fsn": "203.0.113.1"}
        return _Proc(1)
    monkeypatch.setattr(sbn, "_conntrack", ct)
    assert sbn._ded_ack_releases({"hel": {}, "fsn": {}}) == 0 and fs.updates == []


# --- local cache: written only after a successful apply; never acks ------------

def _structure(sbn, monkeypatch, apply_ok=True):
    monkeypatch.setattr(sbn, "_ded_maps_exist", lambda: True)
    monkeypatch.setattr(sbn, "_nft_map_elements", lambda m: {})
    monkeypatch.setattr(sbn, "_ensure_blackholes", lambda c: None)
    acks = []
    monkeypatch.setattr(sbn, "_ded_ack_releases", lambda vivos: acks.append(1) or 0)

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
    assert not sbn.EGRESS_DED_CONFIG_CACHE.exists() and acks == []     # failed apply: no cache, no ack
    acks = _structure(sbn, monkeypatch, apply_ok=True)
    sbn.reconcile_egress_dedicated({}, raw, pools())
    assert json.loads(sbn.EGRESS_DED_CONFIG_CACHE.read_text())["config"]["enabled"] is True
    assert acks == [1]


def test_config_from_cache_is_applied_but_never_acks_nor_rewrites_cache(sbn, monkeypatch):
    sbn.EGRESS_DED_CONFIG_CACHE.write_text(json.dumps({"config": ded()}))
    before = sbn.EGRESS_DED_CONFIG_CACHE.read_text()
    monkeypatch.setattr(sbn, "ensure_firebase", lambda: False)        # Firestore down
    raw = sbn.load_dedicated_config()
    assert isinstance(raw, sbn._FromCache) and raw["enabled"] is True
    acks = _structure(sbn, monkeypatch)
    applied = []
    monkeypatch.setattr(sbn, "_apply_nft_transaction", lambda lines: applied.append(lines))
    d = desired(sbn, vm1=("10.64.0.1", "198.51.100.1", "203.0.113.1"))
    sbn.reconcile_egress_dedicated(d, raw, pools())
    assert any("10.64.0.1 : 198.51.100.1" in l for l in applied[0])   # still applied from the cache
    assert acks == [] and sbn.EGRESS_DED_CONFIG_CACHE.read_text() == before


def test_no_firestore_no_cache_is_off_and_not_cached(sbn, monkeypatch):
    monkeypatch.setattr(sbn, "ensure_firebase", lambda: False)
    raw = sbn.load_dedicated_config()
    assert raw is sbn.NO_CONFIG and not raw
    acks = _structure(sbn, monkeypatch)
    applied = []
    monkeypatch.setattr(sbn, "_apply_nft_transaction", lambda lines: applied.append(lines))
    sbn.reconcile_egress_dedicated(desired(sbn, vm1=("10.64.0.1", "198.51.100.1", "")), raw, pools())
    assert not any("add element" in l for l in applied[0])
    assert acks == [] and not sbn.EGRESS_DED_CONFIG_CACHE.exists()
