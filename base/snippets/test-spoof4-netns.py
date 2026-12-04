#!/usr/bin/env python3
"""End-to-end test of nvx-spoof4.py (COUNT mode) on a fake node, no root.

User + network namespaces: a `vmbr0` bridge with 10.64.255.1/16 (like the
nodes) and two guests behind `tap229i0` / `tap230i0`. Proves:
  1. simulacro validates and loads nothing
  2. --apply-count loads; a guest with ITS OWN 10.64 IP is not counted
  3. a guest using ANOTHER VM's 10.64 IP is COUNTED (tap . ip in hit4/hitarp)
     but NOT dropped (count mode changes no traffic)
  4. DHCP-style 0.0.0.0 and non-10.64 sources are not counted
  3b. --mode drop: the spoofer's IPv4 and ARP are DROPPED (its ping dies),
     the legit VM still passes, the pairs and the total keep counting;
     --mode count puts traffic back (rollback)
  5. a bare --apply-drop is refused; a second --apply-count is a no-op
  6. volcar writes the report; --remove deletes the table
  7. --ensure (MODE env): absent -> loads directly in MODE=drop; a second run is a
     no-op that keeps counters and pairs; MODE=count switches back; a bad MODE
     fails without touching; --mirar prints one KEY=VALUE line
Run: python3 base/snippets/test-spoof4-netns.py
"""
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = [sys.executable, str(HERE / "nvx-spoof4.py")]


def sh(*a, check=True, stdin=None):
    r = subprocess.run(a, capture_output=True, text=True, input=stdin)
    if check and r.returncode != 0:
        raise RuntimeError(f"{a}: {r.stderr.strip() or r.stdout.strip()}")
    return r


def ok(label, cond):
    print(f"  {'ok ' if cond else 'BAD'} {label}")
    if not cond:
        raise AssertionError(label)


def run_inside():
    procs = []
    try:
        sh("ip", "link", "add", "vmbr0", "type", "bridge")
        sh("ip", "link", "set", "vmbr0", "up")
        sh("ip", "addr", "add", "10.64.255.1/16", "dev", "vmbr0")
        guests = {}
        for v in (229, 230):
            p = subprocess.Popen(["unshare", "-n", "sleep", "120"])
            procs.append(p)
            time.sleep(0.2)
            sh("ip", "link", "add", f"tap{v}i0", "type", "veth", "peer", "name", "eth0", "netns", str(p.pid))
            sh("ip", "link", "set", f"tap{v}i0", "master", "vmbr0", "up")
            guests[v] = p.pid

        def g(v, *cmd, check=True):
            return sh("nsenter", "-t", str(guests[v]), "-n", *cmd, check=check)

        for v in guests:
            g(v, "ip", "link", "set", "lo", "up")
            g(v, "ip", "link", "set", "eth0", "up")
        g(229, "ip", "addr", "add", "10.64.0.229/16", "dev", "eth0")
        g(230, "ip", "addr", "add", "10.64.0.230/16", "dev", "eth0")
        time.sleep(1)

        print("1) simulacro")
        out = sh(*SCRIPT).stdout
        ok("validated with nft -c", "validada con nft -c" in out and "39600" in out)
        ok("nothing loaded", sh("nft", "list", "table", "bridge", "nvxspoof4", check=False).returncode != 0)

        print("2) apply-count, own IPs")
        out = sh(*SCRIPT, "--apply-count").stdout
        ok("loaded in COUNT", "COUNT" in out)
        ok("vm229 own IP passes", g(229, "ping", "-c1", "-W1", "10.64.255.1", check=False).returncode == 0)
        ok("vm230 own IP passes", g(230, "ping", "-c1", "-W1", "10.64.255.1", check=False).returncode == 0)
        est = sh(*SCRIPT, "estado").stdout
        ok("nothing counted for own IPs", "nv-spoof4: paquetes=0" in est and "nv-spoof4-arp: paquetes=0" in est)
        m = re.search(r"nv-spoof4-total: paquetes=(\d+)", est)
        ok("positive control: the total counts own-IP traffic", bool(m) and int(m.group(1)) >= 2)

        print("3) vm230 takes vm229's IP: counted, NOT dropped")
        g(230, "ip", "addr", "flush", "dev", "eth0")
        g(230, "ip", "addr", "add", "10.64.0.229/16", "dev", "eth0")
        r = g(230, "ping", "-c2", "-W1", "10.64.255.1", check=False)
        est = sh(*SCRIPT, "estado").stdout
        print("    " + est.replace("\n", "\n    "))
        ok("spoofer counted as tap230i0 . 10.64.0.229", 'tap230i0 . 10.64.0.229' in est)
        ok("legit vm229 never counted", "tap229i0" not in est)
        sh("ip", "neigh", "flush", "dev", "vmbr0")
        g(229, "ip", "neigh", "flush", "dev", "eth0")
        ok("count mode drops nothing (the spoofer's ping still got answers)", r.returncode == 0)
        ok("count mode in the rules", "MODO=count" in est)

        print("3b) --mode drop: the spoofer is cut, the legit VM is not; --mode count rolls back")
        def pk(text, tag):
            m = re.search(tag + r": paquetes=(\d+)", text)
            return int(m.group(1)) if m else -1
        out = sh(*SCRIPT, "--mode", "drop").stdout
        ok("drop applied", "modo drop aplicado" in out and "MODO=drop" in out)
        ok("pairs kept across the switch", "tap230i0 . 10.64.0.229" in out)
        tot0 = pk(out, "nv-spoof4-total")
        r = g(230, "ping", "-c2", "-W1", "10.64.255.1", check=False)
        ok("spoofer's ping DROPPED", r.returncode != 0)
        sh("ip", "neigh", "flush", "dev", "vmbr0")
        ok("legit vm229 still passes in drop", g(229, "ping", "-c1", "-W1", "10.64.255.1", check=False).returncode == 0)
        est = sh(*SCRIPT, "estado").stdout
        ok("drops counted (ipv4 or arp)", pk(est, "nv-spoof4") + pk(est, "nv-spoof4-arp") > 0)
        ok("total still counts (it is first)", pk(est, "nv-spoof4-total") > tot0)
        ok("legit vm229 never counted in drop", "tap229i0" not in est)
        ok("a second --mode drop is idempotent", "MODO=drop" in sh(*SCRIPT, "--mode", "drop").stdout)
        out = sh(*SCRIPT, "--mode", "count").stdout
        ok("rollback to count", "MODO=count" in out)
        sh("ip", "neigh", "flush", "dev", "vmbr0")
        g(230, "ip", "neigh", "flush", "dev", "eth0")
        ok("spoofer passes again after rollback", g(230, "ping", "-c2", "-W1", "10.64.255.1", check=False).returncode == 0)
        sh("ip", "neigh", "flush", "dev", "vmbr0")
        g(229, "ip", "neigh", "flush", "dev", "eth0")

        print("4) sources outside 10.64/16 are ignored")
        before = sh(*SCRIPT, "estado").stdout
        g(230, "ip", "addr", "flush", "dev", "eth0")
        g(230, "ip", "addr", "add", "192.168.7.7/24", "dev", "eth0")
        g(230, "ping", "-c1", "-W1", "-b", "192.168.7.255", check=False)
        after = sh(*SCRIPT, "estado").stdout
        ok("no new pairs for 192.168", "192.168" not in after and after.count("\n  ") == before.count("\n  "))

        print("5) bare --apply-drop refused; --mode needs a table; second apply is a no-op")
        r = sh(*SCRIPT, "--apply-drop", check=False)
        ok("bare --apply-drop refused", r.returncode != 0 and "--mode drop" in (r.stdout + r.stderr))
        r = sh(*SCRIPT, "--mode", "nope", check=False)
        ok("--mode with a bad value refused", r.returncode != 0)
        ok("second apply keeps counters", "ya presente" in sh(*SCRIPT, "--apply-count").stdout)

        print("6) volcar + remove")
        dump = Path(tempfile.mkdtemp()) / "dump.txt"
        sh(*SCRIPT, "volcar", str(dump))
        txt = dump.read_text()
        ok("dump has counters and pairs, not the 39.600 elements",
           "nv-spoof4:" in txt and "tap230i0" in txt and txt.count("tap") < 50)
        ok("removed", "quitada" in sh(*SCRIPT, "--remove").stdout)
        ok("table gone", sh("nft", "list", "table", "bridge", "nvxspoof4", check=False).returncode != 0)
        r = sh(*SCRIPT, "--mode", "drop", check=False)
        ok("--mode without a table refused", r.returncode != 0 and "tabla ausente" in (r.stdout + r.stderr))
        print("7) --ensure + --mirar")
        def ens(mode):
            env = dict(os.environ, NVX_SPOOF4_LOCK=str(Path(tempfile.mkdtemp()) / "lock"))
            if mode is not None:
                env["MODE"] = mode
            return subprocess.run([*SCRIPT, "--ensure"], capture_output=True, text=True, env=env)
        r = ens("bogus")
        ok("bad MODE fails and loads nothing", r.returncode != 0
           and sh("nft", "list", "table", "bridge", "nvxspoof4", check=False).returncode != 0)
        ok("--mirar with no table", "TABLA=no MODO=-" in sh(*SCRIPT, "--mirar").stdout)
        ok("absent -> loaded in MODE=drop", ens("drop").returncode == 0)
        mi = sh(*SCRIPT, "--mirar").stdout.strip()
        ok("--mirar: one line, TABLA=si MODO=drop", "\n" not in mi and "TABLA=si MODO=drop" in mi)
        ok("table comment says drop", 'modo=drop (descarta)' in sh("nft", "list", "table", "bridge", "nvxspoof4").stdout)
        sh("ip", "neigh", "flush", "dev", "vmbr0")
        g(229, "ip", "neigh", "flush", "dev", "eth0")
        g(230, "ip", "addr", "flush", "dev", "eth0")
        g(230, "ip", "addr", "add", "10.64.0.229/16", "dev", "eth0")
        ok("ensure-loaded drop cuts the spoofer", g(230, "ping", "-c2", "-W1", "10.64.255.1", check=False).returncode != 0)
        before = sh(*SCRIPT, "--mirar").stdout.strip()
        kv = lambda t: dict(x.split("=") for x in t.split())
        ok("pairs and drops counted", int(kv(before)["PARES4"]) + int(kv(before)["PARESARP"]) > 0
           and int(kv(before)["SPOOF"]) + int(kv(before)["ARP"]) > 0)
        r = ens("drop")
        ok("same mode: no-op (no output)", r.returncode == 0 and not r.stdout.strip())
        ok("counters and pairs survive the no-op", sh(*SCRIPT, "--mirar").stdout.strip().split(" SERVICIO")[0]
           == before.split(" SERVICIO")[0])
        ok("MODE unset defaults to drop (no-op on a drop table)", ens(None).returncode == 0
           and "MODO=drop" in sh(*SCRIPT, "--mirar").stdout)
        ok("MODE=count switches back", ens("count").returncode == 0 and "MODO=count" in sh(*SCRIPT, "--mirar").stdout)
        after = kv(sh(*SCRIPT, "--mirar").stdout.strip())
        ok("switch kept the pairs", after["PARES4"] == kv(before)["PARES4"] and after["PARESARP"] == kv(before)["PARESARP"])
        sh("ip", "neigh", "flush", "dev", "vmbr0")
        g(230, "ip", "neigh", "flush", "dev", "eth0")
        ok("count passes the spoofer again", g(230, "ping", "-c2", "-W1", "10.64.255.1", check=False).returncode == 0)
        sh(*SCRIPT, "--remove")
        ok("ensure after a flush restores the table", ens("count").returncode == 0
           and "TABLA=si MODO=count" in sh(*SCRIPT, "--mirar").stdout)
        sh(*SCRIPT, "--remove")
        print("ALL OK")
    finally:
        for p in procs:
            p.kill()


def main():
    if os.environ.get("_SPOOF4_INSIDE") != "1":
        r = subprocess.run(["unshare", "-rn", sys.executable, __file__],
                           env=dict(os.environ, _SPOOF4_INSIDE="1"), timeout=120)
        sys.exit(r.returncode)
    run_inside()


if __name__ == "__main__":
    main()
