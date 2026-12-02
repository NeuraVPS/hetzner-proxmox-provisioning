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

import json
import re

EXIT_PENDING = 75

# (id, justification, predicate). Empty until a difference is understood and
# justified line by line.
RULES: list = []


_FLAG_ARG = re.compile(r"^(rdp|samba|ssh|internet|ipv6)=", re.I)


def confirms_change(step: dict) -> bool:
    """True when the step's success CONFIRMS a requested change to the caller
    (firewall / Internet / SMB policy): rc 0 there must mean "applied"."""
    argv = [str(a) for a in (step or {}).get("argv") or []]
    if any(a.startswith("--require-") for a in argv):
        return True
    if len(argv) >= 2 and argv[1] == "policy":
        return True
    return any(_FLAG_ARG.match(a) for a in argv[3:])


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


def _state_entries(files: dict):
    for p, txt in (files or {}).items():
        if p.endswith("/state.json") and txt:
            try:
                return json.loads(txt)
            except ValueError:
                return None
    return None


class FaultPolicy(Exact):
    """Injected faults: the new version may differ ONLY by being more
    conservative — it keeps the network (removes / changes nothing the old one
    kept, adds nothing the old one did not add) or answers pending (75)."""

    def __init__(self, fault):
        self.fault = fault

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
        if what == "kernel":
            ro, ao = _removed_added(o["kernel_changed"])
            rn, an = _removed_added(n["kernel_changed"])
            return "fault:conserva_red" if rn <= ro and an <= ao else None
        if what == "cmds":
            # judged by their effect (kernel / files / writes); conntrack -D only if the old did it
            co = [c for c in o["cmds"] if c["cmd"] == "conntrack" and "-D" in c["args"]]
            cn = [c for c in n["cmds"] if c["cmd"] == "conntrack" and "-D" in c["args"]]
            return "fault:conserva_red" if all(c in co for c in cn) else None
        if what == "files":
            fo, fn = o["files_changed"] or {}, n["files_changed"] or {}
            if all(p in fo and fo[p] == t for p, t in fn.items()):
                return "fault:conserva_red"          # new changed nothing the old did not change the same way
            so, sn = _state_entries(fo), _state_entries(fn)
            v = str(d["step"].get("vmid"))
            if so is None and sn is None:
                return None
            # the new one may leave state.json untouched (kept) or write the same entry
            if sn is None:
                return "fault:conserva_red"
            if so is not None and sn.get(v) == so.get(v):
                return "fault:conserva_red"
            return None
        if what == "writes":
            return "fault:conserva_red" if all(w in o["writes"] for w in n["writes"]) else None
        if what == "state_hash":
            return "fault:conserva_red"      # each step is judged by its own deltas above
        return None
