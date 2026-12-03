#!/usr/bin/env python3
"""Differential non-regression gate for sync-base-nat.py on the BASES.

Runs the DEPLOYED version and the NEW one over the SAME snapshot (Firestore
read-only dump + each base's nft ruleset, routes, interfaces and
/var/lib/base-nat) in a sandbox, and requires IDENTICAL effects:

- mutating commands (nft transactions normalized, ip route/link changes,
  conntrack -D, systemctl / systemd-run / nginx / ssh / scp),
- Firestore writes,
- return codes,
- resulting state after EVERY step: nft ruleset, routes (v4/v6, all tables),
  /var/lib/base-nat/*, /etc/nftables.d, /etc/nftables.conf, /etc/neuravps,
  /etc/nginx, and the Firestore store.

Any difference breaks the gate unless whitelisted EXPLICITLY (whitelist.py,
one justified entry per rule). Fault variants (Firestore down, text query
failing, a doc being deleted listed before the live one, proxmoxId type flip)
accept only differences where the new version is MORE CONSERVATIVE: it keeps
the network (never removes or changes an element / route / state entry the
old one kept) or answers pending (75 instead of 0).

Sandbox (nothing real is touched): `unshare -rnmpf --mount-proc`, i.e. a user
namespace (root only over our own files), an EMPTY network namespace (only lo
and dummy interfaces named like the base's; real nft/ip act on it), a mount
namespace where /etc, /var, /run and /sys are the sandbox's, and a pid
namespace (stray children are waited for / killed). conntrack, systemctl,
systemd-run, nginx, ssh and scp are logging shims; Firestore is the fake in
fake_firebase/ (projections, where/in, types, preconditions).

Usage:
  gate.py run --snapshot DIR --old OLD.py --new NEW.py --out OUT [--jobs N]
              [--bases b0,b1] [--variants real,absent,disabled] [--vmids all|N]
              [--faults] [--keep]
  exit 0 = green (no difference outside the whitelist), 1 = red, 2 = harness error.

The snapshot is produced by fs_snapshot.py + snapshot_base.sh (see README.md);
it holds customer data and stays OUTSIDE git.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import hashlib
import json
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
FAKE = HERE / "fake_firebase"
SHIMS = HERE / "shims"
PY = os.environ.get("GATE_PYTHON", sys.executable)
EXIT_PENDING = 75

# host /etc files the sandbox needs (python, nft, ip); the base's own files
# (nftables, neuravps, nginx, default/base-nat, hosts) come from the snapshot.
HOST_ETC = ["passwd", "group", "nsswitch.conf", "localtime", "ld.so.cache", "ld.so.conf",
            "protocols", "services", "iproute2", "ethertypes"]


# ---------------------------------------------------------------------------
# Preparation (outside the sandbox)
# ---------------------------------------------------------------------------

def _int_vmid(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, str) and v.strip().isdigit():
        return int(v.strip())
    return None


def load_snapshot(snap: Path):
    fs = json.loads((snap / "firestore" / "firestore.json").read_text())
    return fs


def variant_store(fs: dict, variant: str) -> dict:
    fs = json.loads(json.dumps(fs))
    cfg = fs.setdefault("config", {})
    if variant == "absent":
        cfg.pop("egressDedicated", None)
    elif variant == "disabled":
        if "egressDedicated" in cfg:
            cfg["egressDedicated"]["enabled"] = False
    elif variant != "real":
        raise ValueError(variant)
    return fs


def categories(fs: dict, state: dict) -> dict:
    """VMs by the categories the coordinator asked to cover (real fields:
    servers.deletionStatus / proxmoxId / nodeId / firewall.*Enabled /
    egressDedicatedIpv4, and the state.json flags)."""
    cats = {k: set() for k in ("deleting", "deletion_failed", "odd_proxmoxId", "kademar_266",
                               "no_internet", "rdp_closed", "smb_closed", "ssh_closed",
                               "ipv6_enabled", "dedicated", "several_docs", "state_only", "doc_only")}
    by_vmid = {}
    for sid, d in fs.get("servers", {}).items():
        v = _int_vmid(d.get("proxmoxId"))
        if v is None:
            continue
        by_vmid.setdefault(v, []).append((sid, d))
        if d.get("deletionStatus"):
            cats["deleting"].add(v)
            if "fail" in str(d.get("deletionStatus")).lower():
                cats["deletion_failed"].add(v)
        if not isinstance(d.get("proxmoxId"), int) or isinstance(d.get("proxmoxId"), bool):
            cats["odd_proxmoxId"].add(v)
        if "0000266" in str(d.get("nodeId") or ""):
            cats["kademar_266"].add(v)
        fw = d.get("firewall") if isinstance(d.get("firewall"), dict) else {}
        for key, field in (("no_internet", "internetEnabled"), ("rdp_closed", "rdpEnabled"),
                           ("smb_closed", "sambaEnabled"), ("ssh_closed", "sshEnabled")):
            if fw.get(field) is False:
                cats[key].add(v)
        if fw.get("ipv6Enabled") is True:
            cats["ipv6_enabled"].add(v)
        if d.get("egressDedicatedIpv4"):
            cats["dedicated"].add(v)
    for v, docs in by_vmid.items():
        if len(docs) > 1:
            cats["several_docs"].add(v)
    st = {int(k) for k in state if str(k).isdigit()}
    cats["state_only"] = st - set(by_vmid)
    cats["doc_only"] = set(by_vmid) - st
    for v, e in state.items():
        if str(v).isdigit() and isinstance(e, dict):
            for key, field in (("no_internet", "internetEnabled"), ("rdp_closed", "rdpEnabled"),
                               ("smb_closed", "sambaEnabled"), ("ssh_closed", "sshEnabled")):
                if e.get(field) is False:
                    cats[key].add(int(v))
            if e.get("ipv6Enabled") is True:
                cats["ipv6_enabled"].add(int(v))
    return {k: sorted(x) for k, x in cats.items()}


def migration_targets(fs: dict, state: dict) -> dict:
    """vmid -> (origin node, destination node) for the migration path
    (`migrate_vm.sh`: `sync <vmid> <ipv6> node=<destination>`, a CONFIRMING
    path): Kademar 266 VMs go to the busiest AX162 node and the others to
    Kademar (both directions of the ip6gre tunnel), as in production."""
    nodes = {}
    for v, e in state.items():
        if str(v).isdigit() and isinstance(e, dict) and e.get("nodeId"):
            nodes[int(v)] = e["nodeId"]
    count = {}
    for n in nodes.values():
        count[n] = count.get(n, 0) + 1
    kdm = sorted(n for n in count if "0000266" in n)
    ax = sorted((n for n in count if "AX162" in n), key=lambda n: (-count[n], n))
    if not kdm or not ax:
        return {}
    return {v: (n, ax[0] if n in kdm else kdm[0]) for v, n in nodes.items()}


def plan_steps(fs: dict, state: dict, vmids_mode: str, seed: int = 20261202, fw_sample: int = 300):
    all_v = sorted({_int_vmid(d.get("proxmoxId")) for d in fs.get("servers", {}).values()
                    if _int_vmid(d.get("proxmoxId")) is not None}
                   | {int(k) for k in state if str(k).isdigit()})
    all_v = [v for v in all_v if 0 <= v <= 9999]
    cats = categories(fs, state)
    if vmids_mode == "all":
        vm = all_v
    else:
        n = int(vmids_mode)
        must = sorted({v for k, xs in cats.items() for v in xs[:25]} & set(all_v))
        rest = [v for v in all_v if v not in must]
        random.Random(seed).shuffle(rest)
        vm = sorted(set(must) | set(rest[: max(0, n - len(must))]))
    ipv6 = {}
    for d in fs.get("servers", {}).values():
        v = _int_vmid(d.get("proxmoxId"))
        if v is not None and d.get("ipv6") and not d.get("deletionStatus"):
            ipv6.setdefault(v, d["ipv6"])
    steps = [{"argv": ["sync", "egress"], "kind": "egress"}]
    steps += [{"argv": ["sync", str(v)], "kind": "vmid", "vmid": v} for v in vm]
    # firewall path (Cloud Function `sync <vmid> --require-ipv6-policy`): every
    # VM of every category + a random sample, up to fw_sample
    must = sorted({v for xs in cats.values() for v in xs} & set(vm))
    rest = [v for v in vm if v not in set(must)]
    random.Random(seed + 2).shuffle(rest)
    fw = sorted(set(must[:fw_sample]) | set(rest[: max(0, fw_sample - len(must))]))
    steps += [{"argv": ["sync", str(v), "--require-ipv6-policy"], "kind": "vmid_fw", "vmid": v}
              for v in fw]
    steps += [{"argv": ["sync"], "kind": "full"},
              {"argv": ["sync", "policy", "--require-smb-policy"], "kind": "smb"},
              {"argv": ["sync", "nodes"], "kind": "nodes"},
              {"argv": ["sync", "egress"], "kind": "egress"}]
    rnd = random.Random(seed + 1)
    nat64 = sorted(rnd.sample([v for v in vm if v in ipv6], min(40, len([v for v in vm if v in ipv6]))))
    steps += [{"argv": ["sync", str(v), ipv6[v]], "kind": "nat64", "vmid": v} for v in nat64]
    # migration (confirming path, Codex r6 #5): there and back, Kademar both ways
    mig = migration_targets(fs, state)
    kdm_vms = [v for v in cats["kademar_266"] if v in vm and v in ipv6 and v in mig]
    others = [v for v in vm if v in ipv6 and v in mig and v not in set(cats["kademar_266"])]
    moved = sorted(set(kdm_vms[:10]) | set(rnd.sample(others, min(20, len(others)))))
    for v in moved:
        steps.append({"argv": ["sync", str(v), ipv6[v], f"node={mig[v][1]}"], "kind": "migrate", "vmid": v})
        steps.append({"argv": ["sync", str(v), ipv6[v], f"node={mig[v][0]}"], "kind": "migrate_back",
                      "vmid": v})
    # explicit flags (confirming path): change, then back to the VM's own flags
    flagged = sorted(rnd.sample([v for v in vm if v in ipv6 and isinstance(state.get(str(v)), dict)],
                                min(20, len(vm))))
    for v in flagged:
        e = state[str(v)]
        back = [f"{k}={int(bool(e.get(f, True)))}" for k, f in
                (("rdp", "rdpEnabled"), ("samba", "sambaEnabled"), ("ssh", "sshEnabled"),
                 ("internet", "internetEnabled"))]
        steps.append({"argv": ["sync", str(v), ipv6[v], "rdp=0", "internet=0"], "kind": "flags",
                      "vmid": v})
        steps.append({"argv": ["sync", str(v), ipv6[v]] + back, "kind": "flags_back", "vmid": v})
    dels = sorted(set(cats["deleting"]) & set(vm))[:30]
    dels += sorted(rnd.sample([v for v in vm if v not in dels], min(10, len(vm))))
    steps += [{"argv": ["sync", str(v), "del"], "kind": "del", "vmid": v} for v in sorted(set(dels))]
    steps += [{"argv": ["sync"], "kind": "full"}, {"argv": ["sync", "egress"], "kind": "egress"}]
    return steps, cats, vm


def fault_steps(fs: dict, state: dict, cats: dict, vm: list, seed: int = 7):
    """(fault, steps): per-vmid syncs under each injected fault. The store is
    the real one; `deleting_first` adds a doc being deleted, listed BEFORE
    the live owner, for each sampled vmid (data variant, both versions)."""
    rnd = random.Random(seed)
    live = [v for v in vm if v not in cats["deleting"]]
    sample = sorted(set(rnd.sample(live, min(120, len(live)))) | set(cats["deleting"][:30])
                    | set(cats["odd_proxmoxId"][:10]) | set(cats["kademar_266"][:10]))
    mig = migration_targets(fs, state)
    ipv6 = {}
    for d in fs.get("servers", {}).values():
        v = _int_vmid(d.get("proxmoxId"))
        if v is not None and d.get("ipv6") and not d.get("deletionStatus"):
            ipv6.setdefault(v, d["ipv6"])
    out = []
    for fault in ("text_query", "fs_down", "deleting_first", "type_flip"):
        st = []
        for v in sample:
            f = f"type_flip:{v}" if fault == "type_flip" else ("" if fault == "deleting_first" else fault)
            st.append({"argv": ["sync", str(v)], "kind": "vmid", "vmid": v, "fault": f})
            st.append({"argv": ["sync", str(v), "--require-ipv6-policy"], "kind": "vmid_fw",
                       "vmid": v, "fault": f})
            if v in mig and v in ipv6:
                st.append({"argv": ["sync", str(v), ipv6[v], f"node={mig[v][1]}"], "kind": "migrate",
                           "vmid": v, "fault": f})
        if fault in ("fs_down", "text_query"):
            st.append({"argv": ["sync"], "kind": "full", "fault": fault, "vms": []})
            st.append({"argv": ["sync", "egress"], "kind": "egress", "fault": fault, "vms": []})
        for x in st:
            x["reset"] = True
        out.append((fault, st, sample))
    return out


GHOST_NODE = "0000999-GATE-GHOST"


def _ghost(d: dict, deletion):
    """Another doc of the SAME vmid as it happens in production (VM recreated
    elsewhere): same identity addresses (they derive from the vmid), another
    node and another egress pair, no dedicated mirror."""
    g = dict(d, nodeId=GHOST_NODE)
    eg = dict(g.get("egressIpv4") or {})
    if eg:
        eg = {k: "192.0.2.1" if k == "hel" else "192.0.2.65" for k in eg}
        g["egressIpv4"] = eg
    g.pop("egressDedicatedIpv4", None)
    if deletion:
        g["deletionStatus"] = deletion
    else:
        g.pop("deletionStatus", None)
    return g


def deleting_first_store(fs: dict, sample: list) -> dict:
    fs = json.loads(json.dumps(fs))
    servers = fs["servers"]
    for v in sample:
        live = [d for d in servers.values() if _int_vmid(d.get("proxmoxId")) == v
                and not d.get("deletionStatus")]
        if not live:
            continue
        servers[f"!gate-deleting-{v:05d}"] = _ghost(live[0], "queued")   # '!' sorts first
    return fs


# synthetic categories whose behaviour changed BY DESIGN (owner rule, both
# proxmoxId types): the new version may only be more conservative there.
CONSERVATIVE_CATS = {"only_deleting", "deletion_failed", "deleting_before_live", "two_live",
                     "proxmoxId_text"}


def synthetic_store(fs: dict, state: dict, seed: int = 99):
    """The categories production does not have today, made from REAL VMs of
    the snapshot (state.json and kernel untouched, as if Firestore changed
    just before the sync): only a doc being deleted, deletion failed, a doc
    being deleted listed before the live one, two LIVE docs (ambiguous),
    proxmoxId as text, Internet off, RDP / SMB / SSH closed."""
    fs = json.loads(json.dumps(fs))
    servers = fs["servers"]
    by_vmid = {}
    for sid, d in sorted(servers.items()):
        v = _int_vmid(d.get("proxmoxId"))
        if v is not None and str(v) in state:
            by_vmid.setdefault(v, []).append(sid)
    pool = sorted(v for v, sids in by_vmid.items() if len(sids) == 1)
    random.Random(seed).shuffle(pool)
    take = lambda n: [pool.pop() for _ in range(min(n, len(pool)))]   # noqa: E731
    cats = {}
    for v in (cats.setdefault("only_deleting", take(15))):
        servers[by_vmid[v][0]]["deletionStatus"] = "queued"
    for v in (cats.setdefault("deletion_failed", take(10))):
        servers[by_vmid[v][0]]["deletionStatus"] = "failed"
    for v in (cats.setdefault("deleting_before_live", take(10))):
        servers[f"!gate-del-{v:05d}"] = _ghost(servers[by_vmid[v][0]], "queued")
    for v in (cats.setdefault("two_live", take(5))):
        servers[f"~gate-dup-{v:05d}"] = dict(_ghost(servers[by_vmid[v][0]], None), proxmoxId=str(v))
    for v in (cats.setdefault("proxmoxId_text", take(10))):
        servers[by_vmid[v][0]]["proxmoxId"] = str(v)
    for key, field in (("no_internet", "internetEnabled"), ("rdp_closed", "rdpEnabled"),
                       ("smb_closed", "sambaEnabled"), ("ssh_closed", "sshEnabled")):
        for v in (cats.setdefault(key, take(10))):
            d = servers[by_vmid[v][0]]
            fw = dict(d.get("firewall") or {})
            fw[field] = False
            d["firewall"] = fw
            d[field] = False
    return fs, cats


def prepare_seq(seq: Path, snap: Path, base: str, script: Path, store: dict, steps: list):
    if seq.exists():
        shutil.rmtree(seq)
    root = seq / "root"
    (root / "etc").mkdir(parents=True)
    for name in HOST_ETC:
        src = Path("/etc") / name
        if src.is_dir():
            shutil.copytree(src, root / "etc" / name, symlinks=False, dirs_exist_ok=True)
        elif src.exists():
            shutil.copy2(src, root / "etc" / name, follow_symlinks=True)
    b = snap / base
    shutil.copytree(b / "etc", root / "etc", dirs_exist_ok=True)
    (root / "etc" / "default").mkdir(exist_ok=True)
    shutil.copy2(b / "base-nat.env", root / "etc" / "default" / "base-nat")
    (root / "etc" / "firebase-credentials.json").write_text("{}\n")      # fake: never read
    (root / "var" / "lib").mkdir(parents=True)
    (root / "var" / "log").mkdir(parents=True)
    shutil.copytree(b / "state", root / "var" / "lib" / "base-nat")
    sd = seq / "script"
    sd.mkdir()
    shutil.copy2(script, sd / "sync-base-nat.py")
    for helper in ("base_ipv6_policy.py", "base_smb_policy.py"):
        shutil.copy2(b / helper, sd / helper)
    (seq / "scripts.txt").write_text(script.read_text() + "\n".join(
        (b / h).read_text() for h in ("base_ipv6_policy.py", "base_smb_policy.py")))
    (seq / "fs.json").write_text(json.dumps(store, sort_keys=True))
    (seq / "plan.json").write_text(json.dumps({"base": base, "snap": str(b), "steps": steps}))


def run_seq(seq: Path, timeout: int) -> int:
    cmd = ["unshare", "-rnmpf", "--mount-proc", PY, str(Path(__file__).resolve()), "_inside", str(seq)]
    with open(seq / "inside.log", "w") as log:
        r = subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT, timeout=timeout)
    return r.returncode


# ---------------------------------------------------------------------------
# Inside the sandbox
# ---------------------------------------------------------------------------

def _sh(*args, check=True, **kw):
    r = subprocess.run(list(args), capture_output=True, text=True, **kw)
    if check and r.returncode != 0:
        raise RuntimeError(f"{args}: rc={r.returncode} {r.stderr.strip()[:400]}")
    return r


def _net_setup(b: Path, seq: Path):
    # no random link-local addresses on the dummies (they would differ per run)
    Path("/proc/sys/net/ipv6/conf/default/addr_gen_mode").write_text("1\n")
    links = [l.strip() for l in (b / "links.txt").read_text().splitlines() if l.strip() and l.strip() != "lo"]
    batch = [f"link add {l} type dummy" for l in links] + [f"link set {l} up" for l in links]
    _sh("ip", "-batch", "-", input="\n".join(batch) + "\n", check=False)
    _sh("ip", "link", "set", "lo", "up")
    _routes_and_addrs(b)
    snap_rs = (b / "ruleset.nft").read_text()
    rs, removed = strip_dynamic_sets(snap_rs, _scripts_text())
    (seq / "ruleset-loaded.nft").write_text(rs)
    _sh("nft", "-f", str(seq / "ruleset-loaded.nft"))
    # the initial ruleset of the sandbox = the snapshot except EXACTLY the
    # listed timer elements (Codex r6 #3); otherwise the harness fails
    diffs = check_loaded_ruleset(snap_rs, _sh("/usr/bin/nft", "list", "ruleset").stdout, removed)
    (seq / "timer_elements_removed.json").write_text(json.dumps(
        {"removed": removed, "by_set": _count_by_set(removed), "load_diffs": diffs}, indent=1))
    if diffs:
        raise RuntimeError(f"sandbox ruleset != snapshot minus timer elements: {diffs[:3]}")
    return _count_by_set(removed)


def _count_by_set(removed) -> dict:
    out = {}
    for f, t, n, _e in removed:
        k = f"{f} {t} {n}"
        out[k] = out.get(k, 0) + 1
    return out


def _routes_and_addrs(b: Path):
    addrs = []
    for f, fam in (("addr4.txt", "inet"), ("addr6.txt", "inet6")):
        for line in (b / f).read_text().splitlines():
            m = re.match(r"\d+: (\S+)\s+(inet6?) (\S+)", line)
            if m and m.group(1) != "lo":
                addrs.append(f"addr add {m.group(3)} dev {m.group(1).split('@')[0]}"
                             + (" nodad" if fam == "inet6" else ""))
    _sh("/usr/bin/ip", "-force", "-batch", "-", input="\n".join(addrs) + "\n", check=False)
    for f, fam in (("routes4.txt", "-4"), ("routes6.txt", "-6")):
        lines = [l for l in (b / f).read_text().splitlines()
                 if l.strip() and "table local" not in l and "proto kernel" not in l
                 and not l.startswith(("fe80", "multicast", "anycast", "local ", "broadcast "))]
        _sh("/usr/bin/ip", fam, "-force", "-batch", "-",
            input="\n".join(f"route add {l}" for l in lines) + "\n", check=False)


def _scripts_text() -> str:
    """Text of the scripts under test (both versions are in plan.json's dir)."""
    return os.environ.get("GATE_SCRIPTS_TEXT_FILE") and Path(os.environ["GATE_SCRIPTS_TEXT_FILE"]).read_text() or ""


_TABLE_HDR = re.compile(r"^table (\S+) (\S+) \{\s*$")
_BLOCK_HDR = re.compile(r"^\t(.+?) (\S+) \{\s*$")
_ELEM_START = re.compile(r"^(\s*)elements = \{(.*)$")
_STATS = re.compile(r"\b(packets|bytes) \d+")


def _split_top(text: str, sep: str = ",") -> list:
    """Split on `sep` outside double quotes."""
    out, cur, q = [], [], False
    for ch in text:
        if ch == '"':
            q = not q
        if ch == sep and not q:
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    out.append("".join(cur))
    return out


def _unquoted(text: str) -> str:
    return re.sub(r'"[^"]*"', '""', text)


def _elem_dynamic(e: str) -> bool:
    """An element with a REAL kernel timer: `timeout` / `expires` outside quotes."""
    return bool(re.search(r"\b(expires|timeout)\b", _unquoted(e)))


def _norm_elem(e: str) -> str:
    return re.sub(r"\s+", " ", _STATS.sub(r"\1 0", e)).strip()


def _norm_fmt(line: str) -> str:
    """Only formatting differences between nft versions (snapshot printed by
    the base's nft, sandbox by the local one): the `# count N` annotation of
    set sizes and quotes around flowtable device names."""
    line = re.sub(r" # count \d+$", "", line)
    if line.startswith("devices = {"):
        line = line.replace('"', "")
    return line


def parse_ruleset(text: str):
    """Structural view of `nft list ruleset`: [(key, kind, payload)] where key =
    (family, table, block header, block name); kind "line" (a normalized line
    of the block) or "elements" (list of the set/map elements). Comments in
    chains can never be attributed to a set: blocks are delimited by their
    own header and closing brace, per family and table (Codex r6 #3)."""
    out = []
    fam = tab = None
    blk = None
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        m = _TABLE_HDR.match(line)
        if m:
            fam, tab, blk = m.group(1), m.group(2), None
            out.append(((fam, tab, "", ""), "line", line))
            i += 1
            continue
        if line == "}" and fam is not None:
            out.append(((fam, tab, "", ""), "line", line))
            fam = tab = blk = None
            i += 1
            continue
        if fam is not None:
            m = _BLOCK_HDR.match(line)
            if m and blk is None:
                blk = (m.group(1), m.group(2))
                out.append(((fam, tab) + blk, "line", line))
                i += 1
                continue
            if line == "\t}" and blk is not None:
                out.append(((fam, tab) + blk, "line", line))
                blk = None
                i += 1
                continue
            m = _ELEM_START.match(line)
            if m and blk is not None:
                body, depth = [m.group(2)], 1
                # collect until the closing brace of `elements = {` (quote-aware)
                txt = m.group(2)
                while True:
                    done = False
                    q = False
                    cnt = 0
                    for ch in txt:
                        if ch == '"':
                            q = not q
                        elif not q and ch == "{":
                            depth += 1
                        elif not q and ch == "}":
                            depth -= 1
                            if depth == 0:
                                done = True
                                break
                        cnt += 1
                    if done:
                        body[-1] = txt[:cnt]
                        break
                    i += 1
                    txt = lines[i]
                    body.append(txt)
                elems = [e.strip() for e in _split_top(" ".join(b.strip() for b in body)) if e.strip()]
                out.append(((fam, tab) + blk, "elements", elems))
                i += 1
                continue
            key = (fam, tab) + (blk or ("", ""))
            out.append((key, "line", line))
        else:
            out.append((("", "", "", ""), "line", line))
        i += 1
    return out


def strip_dynamic_sets(ruleset: str, scripts_text: str):
    """Remove ONLY the set/map elements that carry a real kernel timer
    (`expires` / `timeout`): they run on their own and would make two runs
    differ. Permanent elements of the same sets stay (cust_closed,
    cust_trust_pub6…: drop/return rules use them). Refused if a script under
    test names a set that has such elements. Returns (ruleset, removed) with
    removed = [[family, table, set, element], ...]."""
    parsed = parse_ruleset(ruleset)
    removed, sets_with = [], set()
    for key, kind, payload in parsed:
        if kind == "elements":
            for e in payload:
                if _elem_dynamic(e):
                    removed.append([key[0], key[1], key[3], e])
                    sets_with.add(key[3])
    named = sorted(n for n in sets_with if re.search(rf"\b{re.escape(n)}\b", scripts_text))
    if named:
        raise RuntimeError(f"dynamic sets named by the scripts, cannot empty them: {named}")
    out = []
    for key, kind, payload in parsed:
        if kind == "line":
            out.append(payload)
            continue
        keep = [e for e in payload if not _elem_dynamic(e)]
        if keep:
            out.append("\t\telements = { " + ",\n\t\t\t     ".join(keep) + " }")
    return "\n".join(out) + "\n", removed


def ruleset_view(text: str, removed=None) -> dict:
    """Comparable form: {block key: (lines, frozenset(elements))}, counter
    statistics zeroed; `removed` elements taken out."""
    drop = {(f, t, n, _norm_elem(e)) for f, t, n, e in (removed or [])}
    view = {}
    for key, kind, payload in parse_ruleset(text):
        lines, elems = view.setdefault(key, ([], set()))
        if kind == "line":
            l = _norm_fmt(_norm_elem(payload))
            if l:
                lines.append(l)
        else:
            for e in payload:
                ne = _norm_elem(e)
                if (key[0], key[1], key[3], ne) not in drop:
                    elems.add(ne)
    return {k: (tuple(v[0]), frozenset(v[1])) for k, v in view.items()}


def check_loaded_ruleset(snapshot: str, loaded: str, removed) -> list:
    """The sandbox's initial ruleset must be the snapshot's except EXACTLY the
    listed timer elements. Returns the differences (empty = OK)."""
    want, got = ruleset_view(snapshot, removed), ruleset_view(loaded)
    diffs = []
    for k in sorted(set(want) | set(got), key=str):
        if want.get(k) == got.get(k):
            continue
        w, g = want.get(k, ((), frozenset())), got.get(k, ((), frozenset()))
        diffs.append({"block": list(k),
                      "missing_lines": [l for l in w[0] if l not in g[0]][:5],
                      "extra_lines": [l for l in g[0] if l not in w[0]][:5],
                      "missing_elements": sorted(w[1] - g[1])[:5],
                      "extra_elements": sorted(g[1] - w[1])[:5]})
    return diffs


def _mounts(root: Path):
    _sh("mount", "--bind", str(root / "etc"), "/etc")
    _sh("mount", "--bind", str(root / "var"), "/var")
    _sh("mount", "-t", "tmpfs", "tmpfs", "/run")
    Path("/run/systemd/system").mkdir(parents=True)       # as on the bases (systemd-run path)
    _sh("mount", "-t", "sysfs", "sysfs", "/sys")           # /sys/class/net of THIS netns


STATE_PATHS = ["/var/lib/base-nat", "/etc/nftables.d", "/etc/nftables.conf", "/etc/neuravps",
               "/etc/nginx", "/var/lib/nv-cluster-fw.applied", "/etc/hosts"]


def _files_state():
    out = {}
    for p in STATE_PATHS:
        pp = Path(p)
        if pp.is_file():
            out[p] = pp.read_bytes()
        elif pp.is_dir():
            for f in sorted(pp.rglob("*")):
                if f.is_file() and not f.name.endswith(".lock"):
                    out[str(f)] = f.read_bytes()
    return out


def _save_pristine(pristine: Path, seq: Path):
    pristine.mkdir(exist_ok=True)
    for p in STATE_PATHS:
        src = Path(p)
        dst = pristine / p.lstrip("/")
        if src.is_dir():
            shutil.copytree(src, dst, symlinks=True, dirs_exist_ok=True)
        elif src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
    shutil.copy2(seq / "fs.json", pristine / "fs.json")


def _restore_pristine(pristine: Path, seq: Path, b: Path):
    for p in STATE_PATHS:
        dst = Path(p)
        src = pristine / p.lstrip("/")
        if dst.is_dir():
            shutil.rmtree(dst)
        elif dst.is_file():
            dst.unlink()
        if src.is_dir():
            shutil.copytree(src, dst, symlinks=True)
        elif src.is_file():
            shutil.copy2(src, dst)
    shutil.copy2(pristine / "fs.json", seq / "fs.json")
    # kernel: ruleset and routes back to the snapshot (links never change)
    _sh("/usr/bin/nft", "-f", "-", input="flush ruleset\n" + (seq / "ruleset-loaded.nft").read_text())
    # routes: the step only changes a few routes of table main (VM routes,
    # blackholes); addresses and table local are never touched. Undo exactly
    # the difference with the main table this sandbox had after its setup:
    # delete what is extra, add what is missing (on-link before `via`).
    init = json.loads((seq / "initial_kernel.json").read_text())
    for fam, key in (("-4", "routes4"), ("-6", "routes6")):
        def main_lines(txt):
            return {l.strip() for l in txt.splitlines() if l.strip() and " table " not in f" {l} "}
        want = main_lines(init[key])
        for _ in range(3):
            cur = main_lines(_sh("/usr/bin/ip", fam, "route", "show", "table", "main").stdout)
            extra, missing = sorted(cur - want), sorted(want - cur, key=lambda l: " via " in l)
            if not extra and not missing:
                break
            batch = [f"route del {l}" for l in extra] + [f"route add {l}" for l in missing]
            _sh("/usr/bin/ip", fam, "-force", "-batch", "-", input="\n".join(batch) + "\n", check=False)


def _kernel_state():
    rs = _sh("/usr/bin/nft", "list", "ruleset").stdout
    r4 = _sh("/usr/bin/ip", "-4", "route", "show", "table", "all").stdout
    r6 = _sh("/usr/bin/ip", "-6", "route", "show", "table", "all").stdout
    links = _sh("/usr/bin/ip", "-o", "link", "show").stdout
    links = "\n".join(sorted(re.sub(r"^\d+: ", "", l).split(" ")[0] for l in links.splitlines()))
    return {"ruleset": rs, "routes4": r4, "routes6": r6, "links": links}


def _nft_lines(stdin: str) -> list:
    lines = [re.sub(r"\s+", " ", l).strip() for l in (stdin or "").splitlines()]
    return [l for l in lines if l and not l.startswith("#")]


def _slim(c: dict) -> dict:
    """Big stdins (whole-map nft transactions) are kept as the hash of their
    NORMALIZED lines: exact for the comparison, ~1000x smaller on disk."""
    st = c.get("stdin") or ""
    if len(st) > 20000:
        lines = _nft_lines(st) if c["cmd"] == "nft" else st.splitlines()
        c = dict(c, stdin=None, stdin_norm_sha=hashlib.sha256("\n".join(lines).encode()).hexdigest(),
                 stdin_lines=len(lines))
    return c


def _h(b):
    if isinstance(b, str):
        b = b.encode()
    return hashlib.sha256(b).hexdigest()[:16]


def _wait_children(me: int, budget: float = 20.0) -> list:
    """Pid namespace: wait for (then kill) anything the step left running."""
    t0 = time.time()
    while True:
        others = []
        for d in Path("/proc").iterdir():
            if d.name.isdigit() and int(d.name) not in (1, me):
                try:
                    others.append((int(d.name), (d / "cmdline").read_bytes().replace(b"\0", b" ")
                                   .decode(errors="replace")[:200]))
                except OSError:
                    pass
        if not others or time.time() - t0 > budget:
            break
        time.sleep(0.2)
    killed = []
    for pid, cmd in others:
        try:
            os.kill(pid, signal.SIGKILL)
            killed.append(cmd)
        except OSError:
            pass
    return killed


def inside(seq: Path):
    os.environ["GATE_SCRIPTS_TEXT_FILE"] = str(seq / "scripts.txt")
    plan = json.loads((seq / "plan.json").read_text())
    b = Path(plan["snap"])
    root = seq / "root"
    emptied = _net_setup(b, seq)
    (seq / "emptied_sets.json").write_text(json.dumps(emptied))
    _mounts(root)
    script = seq / "script" / "sync-base-nat.py"
    logs = seq / "logs"
    logs.mkdir(exist_ok=True)
    res_f = open(seq / "results.jsonl", "w")
    env0 = {"PATH": f"{SHIMS}:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
            "PYTHONPATH": str(FAKE), "HOME": str(seq), "LANG": "C.UTF-8", "TZ": "UTC",
            "GATE_FS_STORE": str(seq / "fs.json"), "PYTHONDONTWRITEBYTECODE": "1"}
    me = os.getpid()
    pristine = seq / "pristine"
    _save_pristine(pristine, seq)
    prev_files = _files_state()
    prev_k = _kernel_state()
    initial_k = prev_k
    (seq / "initial_kernel.json").write_text(json.dumps(prev_k))
    for n, step in enumerate(plan["steps"]):
        if step.get("reset") and n > 0:
            _restore_pristine(pristine, seq, b)
            prev_files, prev_k = _files_state(), _kernel_state()
            if prev_k != initial_k:
                bad = {k: _unified(initial_k[k], prev_k[k])[:20] for k in prev_k if prev_k[k] != initial_k[k]}
                raise RuntimeError(f"reset: kernel state differs from the pristine one: {bad}")
        cmdlog, fslog = logs / "cmd.jsonl", logs / "fs.jsonl"
        for f in (cmdlog, fslog):
            f.write_text("")
        env = dict(env0, GATE_CMDLOG=str(cmdlog), GATE_FS_LOG=str(fslog),
                   GATE_FAULT=step.get("fault") or "")
        t0 = time.time()
        try:
            r = subprocess.run([PY, str(script)] + step["argv"], env=env, stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, timeout=600, cwd=str(seq))
            rc, err = r.returncode, (r.stderr or "")[-2000:]
            out = (r.stdout or "")[-4000:]
        except subprocess.TimeoutExpired:
            rc, err, out = "timeout", "", ""
        killed = _wait_children(me)
        cmds = [_slim(json.loads(l)) for l in cmdlog.read_text().splitlines() if l.strip()]
        writes = [json.loads(l) for l in fslog.read_text().splitlines() if l.strip()]
        files = _files_state()
        k = _kernel_state()
        fdiff = {p: (None if p not in files else files[p].decode("utf-8", "replace"))
                 for p in set(files) | set(prev_files) if files.get(p) != prev_files.get(p)}
        kdiff = {name: _unified(prev_k[name], k[name]) for name in k if k[name] != prev_k[name]}
        rec = {"n": n, "step": step, "rc": rc, "secs": round(time.time() - t0, 2),
               "cmds": cmds, "writes": writes, "killed": killed,
               "files_changed": fdiff, "kernel_changed": kdiff,
               "kernel_hash": {name: _h(_KNOISE.sub("", v)) for name, v in k.items()},
               "files_hash": _h(json.dumps({p: _h(v) for p, v in sorted(files.items())})),
               "fs_hash": _h((seq / "fs.json").read_bytes()),
               "tail": (out + "\n" + err)[-1500:] if rc not in (0,) else ""}
        res_f.write(json.dumps(rec, default=str) + "\n")
        res_f.flush()
        prev_files, prev_k = files, k
    (seq / "final_kernel.json").write_text(json.dumps(prev_k))
    res_f.close()


def _unified(a: str, b: str) -> list:
    import difflib
    return list(difflib.unified_diff(a.splitlines(), b.splitlines(), lineterm="", n=0))[2:]


# ---------------------------------------------------------------------------
# Comparison
# ---------------------------------------------------------------------------

READ_ONLY_IP = {"show", "list", "get", "lst", "sh", "ls"}


def norm_cmd(c: dict):
    """None for read-only commands; otherwise a comparable form."""
    name, args = c["cmd"], c["args"]
    if name == "nft":
        if any(a in ("list", "-c", "--check", "monitor") for a in args):
            return None
        if c.get("stdin_norm_sha"):
            return ["nft", args, ["sha256:" + c["stdin_norm_sha"]], c["rc"]]
        return ["nft", args, _nft_lines(c.get("stdin") or ""), c["rc"]]
    if name == "ip":
        if any(a in READ_ONLY_IP for a in args) and not any(a in ("add", "del", "delete", "replace",
                                                                    "change", "flush", "set")
                                                             for a in args):
            return None
        return ["ip", args, c["rc"]]
    if name == "conntrack":
        if "-D" not in args and "--delete" not in args:
            return None
        return ["conntrack", args]
    return [name, args, c.get("stdin_norm_sha") or c.get("stdin") or ""]


_TS = re.compile(r"20\d\d-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(\+00:00|Z)?")


def norm_write(w: dict):
    return json.loads(_TS.sub("<ts>", json.dumps(w, sort_keys=True)))


def norm_file(p: str, txt):
    if txt is None:
        return None
    return _TS.sub("<ts>", txt)


_KNOISE = re.compile(r" expires \S+?(?=[ ,}]|$)|\t# count \d+")


def norm_kernel(kd: dict) -> dict:
    out = {}
    for name, lines in (kd or {}).items():
        ls = [_KNOISE.sub("", l) for l in lines if not l.startswith("@@")]
        # a line that only changed by noise appears as -x / +x: cancel the pairs
        rem = sorted(l[1:] for l in ls if l.startswith("-"))
        add = sorted(l[1:] for l in ls if l.startswith("+"))
        r2, a2 = list(rem), list(add)
        for x in rem:
            if x in a2:
                a2.remove(x)
                r2.remove(x)
        if r2 or a2:
            out[name] = ["-" + x for x in r2] + ["+" + x for x in a2]
    return out


def step_view(rec: dict) -> dict:
    return {"rc": rec["rc"],
            "cmds": [x for x in (norm_cmd(c) for c in rec["cmds"]) if x is not None],
            "writes": [norm_write(w) for w in rec["writes"]],
            "kernel": norm_kernel(rec["kernel_changed"]),
            "files": {p: norm_file(p, t) for p, t in rec["files_changed"].items()},
            "killed": rec["killed"]}


def load_results(seq: Path) -> list:
    return [json.loads(l) for l in (seq / "results.jsonl").read_text().splitlines() if l.strip()]


def compare(old: list, new: list, ctx: dict, wl, ref: list | None = None) -> tuple[list, list]:
    """(unexplained differences, whitelisted differences). `ref`: the deployed
    version on the CLEAN store (no injected fault / synthetic doc), same steps
    from the same pristine state — the whitelist uses it on confirming paths."""
    bad, ok = [], []
    if len(old) != len(new):
        bad.append({"ctx": ctx, "what": "step_count", "old": len(old), "new": len(new)})
    if ref is not None and len(ref) != len(old):
        bad.append({"ctx": ctx, "what": "ref_step_count", "old": len(old), "ref": len(ref)})
        ref = None
    diverged = False
    for i, (o, n) in enumerate(zip(old, new)):
        r = ref[i] if ref is not None else None
        if r is not None and r["step"]["argv"] != o["step"]["argv"]:
            bad.append({"ctx": ctx, "n": o["n"], "what": "ref_step_mismatch", "step": o["step"],
                        "ref": r["step"]})
            r = None
        vo, vn = step_view(o), step_view(n)
        same_state = (o["kernel_hash"] == n["kernel_hash"] and o["files_hash"] == n["files_hash"]
                      and o["fs_hash"] == n["fs_hash"])
        step_bad = 0
        differed = set()
        for field in ("rc", "cmds", "writes", "kernel", "files", "killed"):
            if vo[field] == vn[field]:
                continue
            differed.add(field)
            d = {"ctx": ctx, "n": o["n"], "step": o["step"], "what": field,
                 "old": vo[field], "new": vn[field], "diverged_before": diverged}
            if r is not None:
                d["ref_rc"] = r["rc"]
                if field == "cmds":
                    # the reference's commands with the SAME normalization as
                    # old/new (Codex r8: raw records were compared before)
                    d["ref_cmds"] = step_view(r)["cmds"]
            pol = wl.exact if o["step"].get("policy") == "exact" else wl
            rule = pol.match(d, o, n, r)
            if rule:
                d["rule"] = rule
                ok.append(d)
            else:
                bad.append(d)
                step_bad += 1
        if o["step"].get("reset"):
            # independent steps (same pristine state): the final state is fully
            # determined by the deltas, so a different final hash must come with
            # field differences, ALL of them accepted (Codex r6 #4: never skip it)
            if not same_state and not step_bad:
                d = {"ctx": ctx, "n": o["n"], "step": o["step"], "what": "state_hash",
                     "old": [o["kernel_hash"], o["files_hash"], o["fs_hash"]],
                     "new": [n["kernel_hash"], n["files_hash"], n["fs_hash"]]}
                # each part of the end state that differs needs ITS accepted delta
                need = {f for f, h in (("kernel", "kernel_hash"), ("files", "files_hash"),
                                       ("writes", "fs_hash")) if o[h] != n[h]}
                if need <= differed:
                    d["rule"] = "estado_final:explicado_por_sus_diferencias"
                    ok.append(d)
                else:
                    d["unexplained_parts"] = sorted(need - differed)
                    bad.append(d)
            continue
        if not same_state:
            if not diverged:
                d = {"ctx": ctx, "n": o["n"], "step": o["step"], "what": "state_hash",
                     "old": [o["kernel_hash"], o["files_hash"], o["fs_hash"]],
                     "new": [n["kernel_hash"], n["files_hash"], n["fs_hash"]]}
                rule = wl.match(d, o, n, r)
                if rule:
                    d["rule"] = rule
                    ok.append(d)
                else:
                    bad.append(d)
            diverged = True
    return bad, ok


def main_run(a):
    snap = Path(a.snapshot).resolve()
    out = Path(a.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    fs = load_snapshot(snap)
    sys.path.insert(0, str(HERE))
    import whitelist as wl  # noqa: E402
    jobs = []
    meta = {"old": str(a.old), "new": str(a.new),
            "old_md5": hashlib.md5(Path(a.old).read_bytes()).hexdigest(),
            "new_md5": hashlib.md5(Path(a.new).read_bytes()).hexdigest(),
            "snapshot": str(snap), "sequences": {}}
    tokens = {}
    for base in a.bases.split(","):
        state = json.loads((snap / base / "state" / "state.json").read_text())
        pol6 = snap / base / "state" / "ipv6-policy.json"
        tokens[base] = wl.vm_tokens_from(state, fs.get("servers", {}).values(),
                                         json.loads(pol6.read_text()) if pol6.is_file() else None)
        steps, cats, vm = plan_steps(fs, state, a.vmids)
        meta["sequences"][base] = {"vmids": len(vm), "steps": len(steps),
                                   "categories": {k: len(set(v) & set(vm)) for k, v in cats.items()}}
        for variant in [v for v in a.variants.split(",") if v]:   # --variants "" = only synthetic/faults
            store = variant_store(fs, variant)
            for ver, script in (("old", a.old), ("new", a.new)):
                seq = out / f"{base}-{variant}-{ver}"
                prepare_seq(seq, snap, base, Path(script), store, steps)
                jobs.append((seq, {"base": base, "variant": variant, "fault": None}, ver))
        if a.synthetic:
            sstore, scats = synthetic_store(fs, state)
            pol = {v: ("conservative" if k in CONSERVATIVE_CATS else "exact")
                   for k, xs in scats.items() for v in xs}
            catof = {v: k for k, xs in scats.items() for v in xs}
            sv = sorted(pol)
            # each step from the SAME pristine state (independent steps); the
            # owner / type categories may only be MORE conservative, the
            # firewall ones (code unchanged) must be identical.
            cons = sorted(v for v in sv if pol[v] == "conservative")
            ssteps = [{"argv": ["sync", "egress"], "kind": "egress", "policy": "conservative",
                       "vms": cons}]
            ssteps += [{"argv": ["sync", str(v)], "kind": "vmid", "vmid": v, "policy": pol[v],
                        "cat": catof[v]} for v in sv]
            ssteps += [{"argv": ["sync", str(v), "--require-ipv6-policy"], "kind": "vmid_fw",
                        "vmid": v, "policy": pol[v], "cat": catof[v]} for v in sv]
            ssteps += [{"argv": ["sync"], "kind": "full", "policy": "conservative", "vms": cons},
                       {"argv": ["sync", "policy", "--require-smb-policy"], "kind": "smb",
                        "policy": "conservative", "vms": cons}]
            for st in ssteps:
                st["reset"] = True
            meta["sequences"].setdefault(f"{base}-synthetic", {"categories": scats, "steps": len(ssteps)})
            for ver, script in (("old", a.old), ("new", a.new)):
                seq = out / f"{base}-synthetic-{ver}"
                prepare_seq(seq, snap, base, Path(script), sstore, ssteps)
                jobs.append((seq, {"base": base, "variant": "real", "fault": "synthetic"}, ver))
            # reference: the deployed version on the CLEAN store, same steps
            seq = out / f"{base}-synthetic-ref"
            prepare_seq(seq, snap, base, Path(a.old), variant_store(fs, "real"), ssteps)
            jobs.append((seq, {"base": base, "variant": "real", "fault": "synthetic"}, "ref"))
        if a.faults:
            for fault, fsteps, sample in fault_steps(fs, state, cats, vm):
                store = variant_store(fs, "real")
                if fault == "deleting_first":
                    store = deleting_first_store(store, sample)
                meta["sequences"].setdefault(f"{base}-faults", {})[fault] = len(fsteps)
                for ver, script in (("old", a.old), ("new", a.new)):
                    seq = out / f"{base}-fault_{fault}-{ver}"
                    prepare_seq(seq, snap, base, Path(script), store, fsteps)
                    jobs.append((seq, {"base": base, "variant": "real", "fault": fault}, ver))
                # reference: deployed version, clean store, the same steps without the fault
                rsteps = [dict(x, fault="") for x in fsteps]
                seq = out / f"{base}-fault_{fault}-ref"
                prepare_seq(seq, snap, base, Path(a.old), variant_store(fs, "real"), rsteps)
                jobs.append((seq, {"base": base, "variant": "real", "fault": fault}, "ref"))
    (out / "meta.json").write_text(json.dumps(meta, indent=1))
    t0 = time.time()
    with cf.ThreadPoolExecutor(max_workers=a.jobs) as ex:
        futs = {ex.submit(run_seq, seq, a.timeout): seq for seq, _c, _v in jobs}
        for f in cf.as_completed(futs):
            seq = futs[f]
            rc = f.result()
            print(f"  {seq.name}: inside rc={rc} ({time.time() - t0:.0f}s)", flush=True)
            if rc != 0:
                print((seq / "inside.log").read_text()[-3000:], flush=True)
                for other in futs:
                    other.cancel()
                subprocess.run(["pkill", "-9", "-f", f"_inside {out}/"], check=False)
                return 2
    bad_all, ok_all = [], []
    pairs = {}
    for seq, ctx, ver in jobs:
        pairs.setdefault(json.dumps(ctx, sort_keys=True), {})[ver] = seq
    summary = []
    for key, p in sorted(pairs.items()):
        ctx = json.loads(key)
        old, new = load_results(p["old"]), load_results(p["new"])
        ref = load_results(p["ref"]) if "ref" in p else None
        if ctx["fault"]:
            pdir = p["old"] / "pristine"
            policy = wl.FaultPolicy(
                ctx["fault"], vm_tokens=tokens[ctx["base"]],
                pristine=lambda path, pdir=pdir: ((pdir / path.lstrip("/")).read_text(errors="replace")
                                                  if (pdir / path.lstrip("/")).is_file() else None))
        else:
            policy = wl.Exact()
        policy.exact = wl.Exact()
        bad, ok = compare(old, new, ctx, policy, ref)
        bad_all += bad
        ok_all += ok
        rcs = {}
        for r in new:
            rcs[str(r["rc"])] = rcs.get(str(r["rc"]), 0) + 1
        summary.append({"ctx": ctx, "steps": len(new), "unexplained": len(bad), "whitelisted": len(ok),
                        "new_rc": rcs})
    def _brief(d):
        # whitelisted entries: big old/new payloads as hash + size (the full
        # records stay in results.jsonl); unexplained ones are kept whole
        d = dict(d)
        for k in ("old", "new"):
            j = json.dumps(d.get(k), sort_keys=True, default=str)
            if len(j) > 4000:
                d[k] = {"sha256": _h(j), "json_len": len(j)}
        return d
    (out / "differences.json").write_text(json.dumps({"unexplained": bad_all,
                                                      "whitelisted": [_brief(d) for d in ok_all]},
                                                     indent=1, default=str))
    (out / "summary.json").write_text(json.dumps(summary, indent=1))
    for s in summary:
        print(f"  {s['ctx']}: {s['steps']} pasos, {s['unexplained']} diferencias sin explicar, "
              f"{s['whitelisted']} en lista blanca, rc nueva {s['new_rc']}")
    by_rule = {}
    for d in ok_all:
        by_rule[d["rule"]] = by_rule.get(d["rule"], 0) + 1
    print("  lista blanca usada:", json.dumps(by_rule, ensure_ascii=False))
    print("PUERTA", "VERDE" if not bad_all else f"ROJA ({len(bad_all)} diferencias; {out}/differences.json)")
    if not a.keep:
        for seq, _c, _v in jobs:
            for junk in ("root", "pristine"):
                shutil.rmtree(seq / junk, ignore_errors=True)
            for f in ("fs.json", "fs.json.tmp", "scripts.txt", "ruleset-loaded.nft"):
                (seq / f).unlink(missing_ok=True)
    return 0 if not bad_all else 1


def main():
    if len(sys.argv) >= 3 and sys.argv[1] == "_inside":
        inside(Path(sys.argv[2]))
        return 0
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--snapshot", required=True)
    r.add_argument("--old", required=True)
    r.add_argument("--new", required=True)
    r.add_argument("--out", required=True)
    r.add_argument("--jobs", type=int, default=12)
    r.add_argument("--bases", default="b0,b1")
    r.add_argument("--variants", default="real,absent,disabled")
    r.add_argument("--vmids", default="all")
    r.add_argument("--faults", action="store_true")
    r.add_argument("--synthetic", action="store_true")
    r.add_argument("--keep", action="store_true")
    r.add_argument("--timeout", type=int, default=6 * 3600)
    a = ap.parse_args()
    return main_run(a)


if __name__ == "__main__":
    sys.exit(main())
