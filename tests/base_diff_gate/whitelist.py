"""Whitelist of the base differential gate (gate.py). EVERY accepted
difference between the deployed and the new sync-base-nat.py is listed here
with its reason. The coordinator approves it; anything else breaks the gate.

Normal variants (real config of today, config/egressDedicated ABSENT,
enabled=false), every path, every VM: RULES is EMPTY -> zero differences
allowed (commands, Firestore writes, return codes, kernel, files, store).

Fault variants and the synthetic categories whose behaviour changed BY DESIGN
(owner rule and both proxmoxId types, Codex r3 #3 / r4 #4) — FaultPolicy, and
only these three rules, each judged on the step's own deltas from the SAME
pristine state:

  W1 fault:pendiente — the new one answers 75 (pending; the Cloud Function
     retries and never reports success) where the old one answered 0 or
     failed, AND it changes nothing the old one did not change (W2 applies to
     the rest of the step). Seen: Firestore down (old rc 1 -> new 75), the
     text half of the query failing (old rc 0 with only the numeric half ->
     new 75), two LIVE docs for one vmid (old picks one -> new 75, network
     kept).
  W2 fault:conserva_red — the new one removes no kernel line (nft element,
     route) the old one did not remove and adds none the old one did not add;
     it changes no file the old one did not change in the same way (or leaves
     the VM's state.json entry as the old one left it); its Firestore writes
     and `conntrack -D` are a subset of the old one's. Seen: a doc being
     deleted listed BEFORE the live one (old moved the VM to the ghost's node
     and dropped its egress pair and routes; new keeps it), proxmoxId stored
     as text (old removed the VM's whole network; new keeps it), and the full
     sync / `sync egress` over those same docs.
  W3 fault:vieja_falla_nueva_conserva — the old one failed half-way (rc not 0
     / 75, after touching the kernel) and the new one succeeded without
     touching anything. Seen only with inconsistent docs (identity address
     not matching the vmid); kept because it is strictly safer. NEVER on a
     path that CONFIRMS a requested change (coordinator, 02/12): there the
     new one must answer 75, never 0 without touching anything — that would
     be "confirmed without applying" again.

Paths that confirm a requested change (confirms_change): `sync <vmid>
--require-ipv6-policy` (Cloud Function firewall trigger: RDP / SMB / SSH /
IPv6 / Internet; rc 0 = confirmed to the customer, otherwise rollback),
`sync policy [--require-smb-policy]` (SMB policy), any other `--require-*`,
and the override form with explicit flags (`sync <vmid> <ipv6> rdp=0 ...`).
On those paths:
  - W3 is never applied;
  - W2 (the new one did LESS than the old one) with new rc 0 is accepted
    only when the new one ends in the SAME kernel and file state as the
    REFERENCE: the deployed version run on the clean store (real data,
    without the injected fault / synthetic doc) from the same pristine
    state. That is, rc 0 without touching anything is valid only because
    the right state was already applied; with no reference, never.

Categories with UNCHANGED behaviour (RDP / SMB / SSH closed, Internet off)
are compared EXACTLY even inside the synthetic variant: no rule applies.
"""
from __future__ import annotations

import ipaddress
import json
import re
from collections import Counter

EXIT_PENDING = 75

# (id, justification, predicate). Empty until a difference is understood and
# justified line by line.
RULES: list = []


_FLAG_ARG = re.compile(r"^(rdp|samba|ssh|internet|ipv6|node)=", re.I)


def confirms_change(step: dict) -> bool:
    """True when the step's success CONFIRMS a requested change to the caller
    (firewall / Internet / SMB policy): rc 0 there must mean "applied"."""
    argv = [str(a) for a in (step or {}).get("argv") or []]
    if any(a.startswith("--require-") for a in argv):
        return True
    if len(argv) >= 2 and argv[1] == "policy":
        return True
    return any(_FLAG_ARG.match(a) for a in argv[3:])


def ext_cmds(cmds) -> list:
    """External commands (everything but nft / ip) IN ORDER, already
    normalized by the gate (step_view / norm_cmd) for old, new and reference."""
    out = []
    for c in cmds or ():
        name = c[0] if isinstance(c, (list, tuple)) and c else (c.get("cmd") if isinstance(c, dict) else None)
        if name and name not in ("nft", "ip"):
            out.append(json.dumps(c, sort_keys=True, default=str))
    return out


def is_subsequence(small: list, big: list) -> bool:
    it = iter(big)
    return all(any(x == y for y in it) for x in small)


def _same_as_reference(n, r) -> bool:
    return (r is not None and r.get("rc") == 0
            and n.get("kernel_hash") == r.get("kernel_hash")
            and n.get("files_hash") == r.get("files_hash"))


class Exact:
    """Normal variants: identical effects, except RULES."""

    def match(self, d, o, n, r=None):
        for rid, _why, pred in RULES:
            try:
                if pred(d, o, n):
                    return rid
            except Exception:  # noqa: BLE001 - a rule that cannot judge does not match
                continue
        return None


def _removed_added(kdiff: dict):
    rem, add = set(), set()
    for name, lines in (kdiff or {}).items():
        for l in lines:
            if l.startswith("-") and not l.startswith("---"):
                rem.add((name, l[1:].strip()))
            elif l.startswith("+") and not l.startswith("+++"):
                add.add((name, l[1:].strip()))
    return rem, add


def _load_json(txt):
    if txt is None:
        return None
    try:
        v = json.loads(txt)
    except ValueError:
        return None
    return v if isinstance(v, dict) else None


def _vm_index(doc):
    """(by_vmid, rest) for a JSON file keyed by VMID, or None: state.json
    ({"<vmid>": {...}}) and documents with `entries: [{vmid: ...}]`
    (ipv6-policy.json)."""
    if not isinstance(doc, dict):
        return None
    if doc and all(str(k).isdigit() for k in doc):
        return ({str(k): v for k, v in doc.items()}, {})
    ent = doc.get("entries")
    if isinstance(ent, list) and all(isinstance(e, dict) and "vmid" in e for e in ent):
        by = {}
        for e in ent:
            by.setdefault(str(e["vmid"]), []).append(e)
        return (by, {k: v for k, v in doc.items() if k != "entries"})
    return None


def vm_tokens_from(state: dict, docs=(), ipv6_policy=None) -> dict:
    """vmid -> identity tokens, from the pristine state.json entries and the
    server docs: private IPv4, IPv6 (compressed), RDP/SMB/SSH ports and the
    dedicated pair. Shared egress IPs are NOT tokens (many VMs share them)."""
    out = {}
    for k, e in (state or {}).items():
        if not str(k).isdigit() or not isinstance(e, dict):
            continue
        t = out.setdefault(int(k), set())
        for f in ("ipv4", "egressDedHel", "egressDedFsn"):
            if e.get(f):
                t.add(str(e[f]))
        if e.get("ipv6"):
            try:
                t.add(str(ipaddress.ip_address(str(e["ipv6"]))))
            except ValueError:
                t.add(str(e["ipv6"]))
        for f in ("rdp", "samba", "ssh"):
            if isinstance(e.get(f), int):
                t.add(str(e[f]))
    for e in ((ipv6_policy or {}).get("entries") or []):
        if isinstance(e, dict) and str(e.get("vmid", "")).isdigit():
            t = out.setdefault(int(e["vmid"]), set())
            for f in ("public", "target"):
                if e.get(f):
                    try:
                        t.add(str(ipaddress.ip_address(str(e[f]))))
                    except ValueError:
                        pass
    for d in docs or ():
        try:
            v = int(str(d.get("proxmoxId")))
        except (TypeError, ValueError):
            continue
        t = out.setdefault(v, set())
        if d.get("ipv6"):
            try:
                t.add(str(ipaddress.ip_address(str(d["ipv6"]))))
            except ValueError:
                pass
        ded = d.get("egressDedicatedIpv4") if isinstance(d.get("egressDedicatedIpv4"), dict) else {}
        for x in ded.values():
            if isinstance(x, str) and x.count(".") == 3:
                t.add(x)
    return {v: sorted(t) for v, t in out.items()}


_INNER_LIST = re.compile(r"\{([^{}]*)\}")


def _fragments(text: str):
    """Text split into comparable fragments: a line without `{...}` is one
    fragment; a line with lists gives ONE fragment per list element, carrying
    the text before its list (`add element ip nat egress_fsn4 { a }`, or a
    one-line `map x { ...; elements = { a, b } }`). Attributing the element
    then attributes the change; the list prefix never shows up alone."""
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        groups = list(_INNER_LIST.finditer(line))
        if not groups:
            out.append(line)
            continue
        for m in groups:
            head = line[:m.start()].strip()
            for e in m.group(1).split(","):
                if e.strip():
                    out.append(f"{head} {{ {e.strip()} }}")
    return out


class FaultPolicy(Exact):
    """Injected faults: the new version may differ ONLY by being more
    conservative — it keeps the network (removes / changes nothing the old one
    kept, adds nothing the old one did not add) or answers pending (75)."""

    def __init__(self, fault, vm_tokens=None, pristine=None):
        self.fault = fault
        # vmid -> identity tokens (private IPv4, IPv6, RDP/SMB/SSH ports,
        # dedicated pair): which kernel / file lines belong to a VM
        self.vm_tokens = vm_tokens or {}
        # path -> content of the file in the pristine state (None if absent)
        self.pristine = pristine or (lambda path: None)
        self._rx = {}

    @staticmethod
    def _step_vms(step) -> list:
        """The VMs a step may affect: its vmid, or the explicit list of the
        synthetic VMs (full sync / sync egress over the synthetic docs)."""
        if step.get("vms") is not None:
            return [int(v) for v in step["vms"]]
        return [int(step["vmid"])] if step.get("vmid") is not None else []

    def _regex(self, vmid):
        if vmid not in self._rx:
            toks = sorted(self.vm_tokens.get(vmid) or (), key=len, reverse=True)
            self._rx[vmid] = (re.compile(r"(?<![0-9A-Za-z.:])(" + "|".join(re.escape(t) for t in toks)
                                         + r")(?![0-9A-Za-z.:])") if toks else None)
        return self._rx[vmid]

    def _belongs(self, line, vms) -> bool:
        return any(rx is not None and rx.search(line) for rx in (self._regex(v) for v in vms))

    def _files_ok(self, o, n, vms) -> bool:
        fo, fn = o["files_changed"] or {}, n["files_changed"] or {}
        allowed = {str(v) for v in vms}
        for path in sorted(set(fo) | set(fn)):
            if path in fo and path in fn and fo[path] == fn[path]:
                continue
            pr_raw = self.pristine(path)
            pr = _vm_index(_load_json(pr_raw)) if pr_raw is not None else ({}, {})
            so = _vm_index(_load_json(fo[path])) if path in fo else pr
            sn = _vm_index(_load_json(fn[path])) if path in fn else pr
            if pr is not None and so is not None and sn is not None:
                # JSON indexed by VMID (state.json, ipv6-policy.json entries):
                # every VM entry equal to the old one's except the step's VMs,
                # which may be the old one's or the pristine one (kept); the
                # rest of the document identical (Codex r6 #4)
                if so[1] != sn[1]:
                    return False
                for k in set(so[0]) | set(sn[0]):
                    a, b = so[0].get(k), sn[0].get(k)
                    if a == b:
                        continue
                    if k not in allowed or b not in (a, pr[0].get(k)):
                        return False
                continue
            if path in fn:
                return False             # the new one changed a file differently / the old did not
            # the old one changed it, the new one left it as it was: only
            # fragments of the step's VMs. Fragments, not lines: the persisted
            # .nft files keep a whole `elements = { a, b, ... }` on ONE line,
            # so dropping one VM's element would otherwise show as a line
            # without that VM's token
            before = Counter(_fragments(self.pristine(path) or ""))
            after = Counter(_fragments(fo[path] or ""))
            # fragments the old one removed or added (multiset difference:
            # linear, order-insensitive, enough to attribute them to a VM)
            changed = list((before - after).elements()) + list((after - before).elements())
            if not changed or not all(self._belongs(l, vms) for l in changed):
                return False
        return True

    def match(self, d, o, n, r=None):
        rid = super().match(d, o, n, r)
        if rid:
            return rid
        what = d["what"]
        confirm = confirms_change(d.get("step"))
        no_effect = not n["kernel_changed"] and not n["files_changed"] and not n["writes"]
        if what == "rc":
            if n["rc"] in (o["rc"], EXIT_PENDING):
                return "fault:pendiente"
            # the old one failed half-way (rc != 0 after touching things); the new
            # one succeeded WITHOUT touching anything (kept the network). Never on a
            # confirming path: there it must be 75, not "confirmed without applying".
            if (not confirm and n["rc"] == 0 and o["rc"] not in (0, EXIT_PENDING)
                    and no_effect):
                return "fault:vieja_falla_nueva_conserva"
            return None
        if confirm and n["rc"] == 0 and not _same_as_reference(n, r):
            # rc 0 on a confirming path while doing less than the old one: only
            # valid if the right state was already there (== reference run)
            return None
        vms = self._step_vms(d.get("step") or {})
        if what == "kernel":
            # the new one does nothing the old one did not do, and what it does
            # NOT do (old-only lines) concerns ONLY the step's VMs (Codex r6 #4)
            ro, ao = _removed_added(o["kernel_changed"])
            rn, an = _removed_added(n["kernel_changed"])
            if not (rn <= ro and an <= ao):
                return None
            less = (ro - rn) | (ao - an)
            return "fault:conserva_red" if all(self._belongs(l, vms) for _k, l in less) else None
        if what == "cmds":
            # nft / ip are judged by their effect on the kernel (above); every
            # OTHER command (conntrack -D, systemctl, systemd-run, nginx, ssh,
            # scp...) must be an ordered subsequence of the old one's...
            # (ordered: `nginx -t` then the reload, never the other way round;
            # Codex r8)
            new = ext_cmds(d["new"])
            if not is_subsequence(new, ext_cmds(d["old"])):
                return None
            # ...and on a path that CONFIRMS a change with rc 0, the SAME
            # sequence as the old one's or the reference's: omitting an external
            # effect (an nginx reload) there is "confirmed without applying"
            # (Codex r7 #5). `ref_cmds` = the reference normalized like old/new.
            if confirm and n["rc"] == 0:
                if new != ext_cmds(d["old"]) and new != ext_cmds(d.get("ref_cmds")):
                    return None
            return "fault:conserva_red"
        if what == "files":
            return "fault:conserva_red" if self._files_ok(o, n, vms) else None
        if what == "writes":
            return "fault:conserva_red" if not (
                Counter(json.dumps(w, sort_keys=True, default=str) for w in d["new"])
                - Counter(json.dumps(w, sort_keys=True, default=str) for w in d["old"])) else None
        return None
