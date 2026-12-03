#!/usr/bin/env python3
"""Logging shim (base differential gate). Every invocation is appended to
GATE_CMDLOG with its argv and stdin. nft / ip run for real afterwards (inside
the sandbox's network namespace); everything else is simulated:
conntrack -L -> empty rc 0, conntrack -D -> rc 1 "0 flow entries", systemctl /
systemd-run / nginx -> rc 0, ssh / scp -> rc 255 (no network)."""
import json, os, subprocess, sys
name = os.path.basename(sys.argv[0])
args = sys.argv[1:]
data = b""
if not sys.stdin.isatty():
    try:
        data = sys.stdin.buffer.read()
    except Exception:
        data = b""
REAL = {"nft": "/usr/bin/nft", "ip": "/usr/bin/ip"}
rec = {"cmd": name, "args": args, "stdin": data.decode("utf-8", "replace")}
rc, out, err = 0, b"", b""
if name in REAL:
    r = subprocess.run([REAL[name]] + args, input=data, capture_output=True)
    rc, out, err = r.returncode, r.stdout, r.stderr
elif name == "conntrack":
    if "-D" in args or "--delete" in args:
        rc, err = 1, b"conntrack v1.4.8 (conntrack-tools): 0 flow entries have been deleted.\n"
    else:
        rc = 0
elif name in ("ssh", "scp"):
    rc, err = 255, b"ssh: connect to host: Network is unreachable\n"
rec["rc"] = rc
if name in REAL:
    rec["stdout_len"] = len(out)
with open(os.environ["GATE_CMDLOG"], "a") as fh:
    fh.write(json.dumps(rec) + "\n")
sys.stdout.buffer.write(out)
sys.stderr.buffer.write(err)
sys.exit(rc)
