#!/usr/bin/env python3
"""Lee los .jsonl de las dos bases y lista lo que HABRÍA avisado (modo silencioso).

  evaluar.py <carpeta FSN> <carpeta HEL> [destinos.txt]
Aviso = 3 rondas seguidas (15 min) malas en un destino. Ronda mala: pérdida >= 10 % (2 de 20 pings),
o >= 2 de 4 por TCP, o latencia > base*1,4 y > base+25 ms. Base = mediana de esa salida.
Alcance: solo una región = ruta; las dos a la vez = destino. Un destino malo > 50 % del tiempo no sirve: quitarlo."""
import glob, json, statistics, sys
from datetime import datetime, timezone
NEED = 3


def load(d):
    s = {}
    for f in sorted(glob.glob(d + '/*.jsonl')):
        for l in open(f):
            x = json.loads(l)
            k = int(datetime.fromisoformat(x['t'].replace('Z', '+00:00')).timestamp()) // 300
            for ip, v in x['r'].items():
                s.setdefault(ip, {})[k] = v
    return s


def events(rounds):
    ms = [v[2] for v in rounds.values() if v[2]]
    base = statistics.median(ms) if ms else None
    bad = set()
    for k, (n, lost, m, how) in rounds.items():
        if n and (lost / n >= (0.1 if how == 'p' else 0.5) or (m and m > base * 1.4 and m > base + 25)):
            bad.add(k)
    ev, run = [], []
    for k in sorted(bad) + [None]:
        if run and k != run[-1] + 1:
            if len(run) >= NEED:
                ev.append((run[0], run[-1]))
            run = []
        run.append(k)
    return base, ev, len(bad) / len(rounds)


def main(fsn, hel, conf=None):
    name = {l.split()[0]: l.split()[2] for l in open(conf) if l.strip() and l[0] != '#'} if conf else {}
    a, b = load(fsn), load(hel)
    h = lambda k: datetime.fromtimestamp(k * 300, timezone.utc).strftime('%d/%m %H:%MZ')
    tot = 0
    for ip in sorted(set(a) | set(b)):
        ea, eb = events(a.get(ip, {0: [0, 0, None, 'p']})), events(b.get(ip, {0: [0, 0, None, 'p']}))
        for who, (base, ev, frac), other, src in (('FSN', ea, eb, a), ('HEL', eb, ea, b)):
            if frac > 0.5:
                print(f'NO SIRVE {ip} {name.get(ip, "")} {who}: malo el {frac:.0%} de las rondas'); continue
            for s, e in ev:
                both = any(s <= y and x <= e for x, y in other[1]); tot += 1
                r = [src[ip][k] for k in range(s, e + 1)]
                print(f'{h(s)}–{h(e + 1)} {who} {ip} {name.get(ip, "")}: pérdida {sum(x[1] for x in r) / sum(x[0] for x in r):.0%}, '
                      f'{max(x[2] or 0 for x in r)} ms (base {base}) · {"destino (las dos regiones)" if both else "RUTA de " + who}')
    print(f'{tot} avisos; rondas FSN {max(map(len, a.values()), default=0)}, HEL {max(map(len, b.values()), default=0)}')


if __name__ == '__main__':
    main(*sys.argv[1:])
