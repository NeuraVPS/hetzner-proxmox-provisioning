#!/usr/bin/env python3
"""Vigilancia de rutas de salida (b0 FSN, b1 HEL). Solo mide y escribe; no avisa ni cambia nada.

Cada 5 min: 20 pings (1/s) a cada destino de /etc/nvx-rutas/destinos.txt, repartidos en ~4 min.
Al que no contesta a ping se le hacen 4 conexiones TCP (un SYN perdido se ve como >0,9 s o fallo).
Sale: /var/log/nvx-rutas/AAAAMMDD.jsonl, una línea por ronda: {"t":..., "r":{ip:[enviados, perdidos, ms, "p"|"t"]}}
"""
import json, os, re, socket, statistics, subprocess, sys, time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
CONF, LOG, KEEP = '/etc/nvx-rutas/destinos.txt', '/var/log/nvx-rutas', 45
SPREAD = float(os.environ.get('SPREAD', '200'))


def ping(ip, n=20):
    out = subprocess.run(['ping', '-4', '-n', '-q', '-c', str(n), '-i', '1', '-W', '2', ip],
                         capture_output=True, text=True, timeout=n + 15).stdout
    m = re.search(r'(\d+) packets transmitted, (\d+) received', out)
    if not m:
        return n, n, None
    r = re.search(r'= [\d.]+/([\d.]+)/', out)
    return int(m[1]), int(m[1]) - int(m[2]), round(float(r[1]), 1) if r else None


def tcp(ip, port, n=4):
    ms, bad = [], 0
    for k in range(n):
        t = time.monotonic()
        try:
            socket.create_connection((ip, port), timeout=3).close()
            d = (time.monotonic() - t) * 1000
            if d > 900:
                bad += 1
            else:
                ms.append(d)
        except OSError:
            bad += 1
        time.sleep(2)
    return n, bad, round(statistics.median(ms), 1) if ms else None


def one(job):
    delay, ip, port = job
    time.sleep(delay)
    try:
        s, l, ms = ping(ip)
        if l < s:
            return ip, [s, l, ms, 'p']
        return ip, [*tcp(ip, port), 't']
    except Exception as e:  # un destino raro no tira la ronda
        return ip, [0, 0, None, type(e).__name__]


def main():
    os.makedirs(LOG, exist_ok=True)
    ds = [l.split()[:2] for l in open(CONF) if l.strip() and not l.startswith('#')]
    t = datetime.now(timezone.utc)
    jobs = [(i * SPREAD / max(1, len(ds)), ip, int(p)) for i, (ip, p) in enumerate(ds)]
    with ThreadPoolExecutor(len(jobs)) as ex:
        res = dict(ex.map(one, jobs))
    with open(f'{LOG}/{t:%Y%m%d}.jsonl', 'a') as f:
        f.write(json.dumps({'t': t.strftime('%Y-%m-%dT%H:%M:%SZ'), 'r': res}, separators=(',', ':')) + '\n')
    for old in sorted(x for x in os.listdir(LOG) if x.endswith('.jsonl'))[:-KEEP]:
        os.remove(f'{LOG}/{old}')


if __name__ == '__main__':
    sys.exit(main())
