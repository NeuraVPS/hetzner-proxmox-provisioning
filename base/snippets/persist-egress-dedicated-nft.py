#!/usr/bin/env python3
"""Estructura nft de la IP dedicada MT (salida EXCLUSIVA por cliente), en vivo y persistida.

Requiere la estructura de los pools (persist-egress-pools-nft.py) ya aplicada.
Añade a `table ip nat`, SIN `flush` (hay clientes encima):

    # privada . tunel del NODO de la VM -> dedicada (anti-suplantacion: una VM
    # con la misma IPv4 privada en otro nodo entra por otro tunel y no casa)
    map egress_ded_hel4 { type ipv4_addr . ifname : ipv4_addr; }
    map egress_ded_fsn4 { type ipv4_addr . ifname : ipv4_addr; }
    chain egress_dedicated {
        iifname "tun-hp*" ip saddr . iifname @egress_ded_hel4 snat to ip saddr . iifname map @egress_ded_hel4
        iifname "tun-fp*" ip saddr . iifname @egress_ded_fsn4 snat to ip saddr . iifname map @egress_ded_fsn4
        iifname "tun-hp*" ip saddr . iifname @egress_ded_fsn4 snat to ip saddr . iifname map @egress_ded_fsn4
        iifname "tun-fp*" ip saddr . iifname @egress_ded_hel4 snat to ip saddr . iifname map @egress_ded_hel4
    }
    # en postrouting, JUSTO ANTES del salto a egress_pools:
    ip saddr 10.64.0.0/16 iifname "tun-*" oifname "<UP>" jump egress_dedicated

Si encuentra la estructura del 02/12 (mapas `ipv4_addr : ipv4_addr`), la
migra en UNA transaccion (vacia la cadena, borra y recrea los mapas con el
tipo nuevo, repone las reglas; el salto no se toca) y SOLO si esos mapas estan
vacios: con elementos se niega.

Con los mapas VACIOS esto no cambia ni un paquete: el salto no casa nada,
vuelve, y siguen `egress_pools` y la regla general como siempre.

Los ELEMENTOS no se persisten (no hay include): tras un reinicio los mapas
dedicados arrancan vacios y los puebla el primer `sync-base-nat.py sync` con
Firestore. Asi una base que vuelve nunca carga un mapa viejo que pudiera
repetir una IP ya movida a otra VM (garantia dura de la IP dedicada).

Uso (en la base, como root):
    persist-egress-dedicated-nft.py            # SIMULACRO: dice que haria y valida el fichero
    persist-egress-dedicated-nft.py --apply    # en vivo (una transaccion) + fichero
    persist-egress-dedicated-nft.py --rollback [--apply]  # quita SOLO el salto (vivo + fichero)

Reglas de la casa: nunca `flush ruleset` ni recargar /etc/nftables.conf en
caliente; el fichero se valida con `nft -c` y se guarda copia en
/etc/nftables.conf.pre-egress-dedicated antes de sobrescribir.
Ver NeuraVPS docs/EGRESS_IPV4_DEDICADA.md.
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile

CONF = os.environ.get("NFT_CONF", "/etc/nftables.conf")
MARK = "# --- egress-dedicated (IP dedicada MT)"
POOLS_MARK = "# --- egress-pools (IPv4 de salida por VM)"

MAPS = ("egress_ded_hel4", "egress_ded_fsn4")
MAP_TYPE = "ipv4_addr . ifname : ipv4_addr"
CHAIN_RULES = (
    'iifname "tun-hp*" ip saddr . iifname @egress_ded_hel4 snat to ip saddr . iifname map @egress_ded_hel4',
    'iifname "tun-fp*" ip saddr . iifname @egress_ded_fsn4 snat to ip saddr . iifname map @egress_ded_fsn4',
    'iifname "tun-hp*" ip saddr . iifname @egress_ded_fsn4 snat to ip saddr . iifname map @egress_ded_fsn4',
    'iifname "tun-fp*" ip saddr . iifname @egress_ded_hel4 snat to ip saddr . iifname map @egress_ded_hel4',
)
POOLS_JUMP_RE = re.compile(
    r'^([ \t]*)ip saddr 10\.64\.0\.0/16 iifname "tun-\*" oifname "([^"]+)" jump egress_pools[ \t]*$', re.M)


def sh(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, input=stdin, capture_output=True, text=True)


def jump_rule(up: str) -> str:
    return f'ip saddr 10.64.0.0/16 iifname "tun-*" oifname "{up}" jump egress_dedicated'


# --- en vivo -----------------------------------------------------------------

def map_state(m: str) -> tuple[str | None, int]:
    """("new"|"old"|None si no existe, numero de elementos)."""
    r = sh("nft", "-j", "list", "map", "ip", "nat", m)
    if r.returncode != 0:
        return None, 0
    import json
    for obj in json.loads(r.stdout).get("nftables", []):
        mp = obj.get("map")
        if isinstance(mp, dict):
            kind = "new" if mp.get("type") == ["ipv4_addr", "ifname"] else "old"
            return kind, len(mp.get("elem") or [])
    return None, 0


def live_plan() -> tuple[list[str], str]:
    """(transaccion nft, interfaz de subida). Vacia si ya esta aplicado."""
    listing = sh("nft", "-a", "list", "chain", "ip", "nat", "postrouting")
    if listing.returncode != 0:
        sys.exit(f"ABORTO: no puedo leer ip nat postrouting: {listing.stderr.strip()}")
    pools = re.findall(r'^\s*ip saddr 10\.64\.0\.0/16 iifname "tun-\*" oifname "([^"]+)" '
                       r'jump egress_pools # handle (\d+)\s*$', listing.stdout, re.M)
    if len(pools) != 1:
        sys.exit(f"ABORTO: esperaba UN salto a egress_pools en postrouting, hay {len(pools)} "
                 "(aplica antes persist-egress-pools-nft.py)")
    up, handle = pools[0]
    have_jump = "jump egress_dedicated" in listing.stdout
    states = {m: map_state(m) for m in MAPS}
    chain = sh("nft", "list", "chain", "ip", "nat", "egress_dedicated")
    chain_exists = chain.returncode == 0
    rules_ok = chain_exists and all(r in chain.stdout for r in CHAIN_RULES)
    old = [m for m, (kind, _n) in states.items() if kind == "old"]
    for m in old:
        if states[m][1]:
            sys.exit(f"ABORTO: {m} tiene {states[m][1]} elemento(s) con el tipo antiguo; vacialo "
                     "(config/egressDedicated.enabled=false + sync egress) antes de migrar")
    tx: list[str] = []
    if chain_exists and (old or not rules_ok):
        tx.append("flush chain ip nat egress_dedicated")
    tx += [f"delete map ip nat {m}" for m in old]
    tx += [f"add map ip nat {m} {{ type {MAP_TYPE}; }}" for m in MAPS
           if states[m][0] != "new"]
    if not chain_exists:
        tx.append("add chain ip nat egress_dedicated")
    if not rules_ok:
        tx += [f"add rule ip nat egress_dedicated {r}" for r in CHAIN_RULES]
    if not have_jump:
        # `insert ... position H` inserta ANTES de la regla H: justo antes de pools.
        tx.append(f"insert rule ip nat postrouting position {handle} {jump_rule(up)}")
    return tx, up


def apply_live(tx: list[str]) -> None:
    if not tx:
        print("  vivo: ya aplicado")
        return
    r = sh("nft", "-f", "-", stdin="\n".join(tx) + "\n")
    if r.returncode != 0:
        sys.exit(f"ABORTO en vivo (transaccion atomica, no quedo nada a medias): {r.stderr.strip()}")
    print(f"  vivo: {len(tx)} ordenes en una transaccion")


def rollback_live() -> None:
    listing = sh("nft", "-a", "list", "chain", "ip", "nat", "postrouting").stdout
    handles = re.findall(r"jump egress_dedicated # handle (\d+)", listing)
    for h in handles:
        r = sh("nft", "delete", "rule", "ip", "nat", "postrouting", "handle", h)
        if r.returncode != 0:
            sys.exit(f"ABORTO borrando handle {h}: {r.stderr.strip()}")
    print(f"  vivo: {len(handles)} salto(s) retirado(s); mapas y cadena quedan (inertes)")


# --- fichero -----------------------------------------------------------------

_BLOCK_RE = re.compile(r"^    " + re.escape(MARK) + r"\n(?:.*\n)*?    chain egress_dedicated \{\n"
                       r"(?:        .*\n)*    \}\n\n", re.M)


def _block() -> str:
    return (f"    {MARK}\n"
            "    # privada . tunel del NODO de la VM -> su IP dedicada (exclusiva) de cada\n"
            "    # region. Los puebla sync-base-nat.py SOLO en la base a la que Hetzner enruta\n"
            "    # el bloque y SIN persistir elementos (arrancan vacios). Vacios = como siempre.\n"
            + "".join(f"    map {m} {{\n        type {MAP_TYPE}\n    }}\n" for m in MAPS)
            + "    # Mismo patron que egress_pools: region por tunel y reserva cruzada.\n"
              "    chain egress_dedicated {\n"
            + "".join(f"        {r}\n" for r in CHAIN_RULES)
            + "    }\n\n")


def file_edit(src: str, up: str) -> str:
    if MARK in src:
        m = _BLOCK_RE.search(src)
        if m is None:
            sys.exit(f"ABORTO: marca presente en {CONF} pero no reconozco el bloque dedicado")
        if m.group(0) == _block():
            return src
        return src[:m.start()] + _block() + src[m.end():]
    if src.count(POOLS_MARK + "\n") < 2:
        sys.exit(f"ABORTO: {CONF} no tiene persistida la estructura de los pools")
    hits = list(POOLS_JUMP_RE.finditer(src))
    if len(hits) != 1:
        sys.exit(f"ABORTO: el salto a egress_pools aparece {len(hits)} veces en {CONF}")
    if hits[0].group(2) != up:
        sys.exit(f"ABORTO: interfaz del salto en fichero ({hits[0].group(2)}) != en vivo ({up})")
    if src.count("    chain egress_pools {\n") != 1:
        sys.exit("ABORTO: no encuentro una vez `chain egress_pools {` en el fichero")
    block = _block()
    out = src.replace("    chain egress_pools {\n", block + "    chain egress_pools {\n", 1)
    m = POOLS_JUMP_RE.search(out)
    indent = m.group(1)
    out = out[:m.start()] + (f"{indent}{MARK}\n"
                             f"{indent}# IP dedicada MT ANTES de los pools compartidos.\n"
                             f"{indent}{jump_rule(up)}\n") + out[m.start():]
    return out


def file_rollback(src: str) -> str:
    pat = re.compile(r"^[ \t]*" + re.escape(MARK) + r"\n[ \t]*# IP dedicada MT ANTES.*\n"
                     r"[ \t]*ip saddr 10\.64\.0\.0/16 iifname \"tun-\*\" oifname \"[^\"]+\" "
                     r"jump egress_dedicated\n", re.M)
    return pat.sub("", src)


def validate(new: str) -> str:
    fd, path = tempfile.mkstemp(prefix="nftables.", suffix=".conf")
    with os.fdopen(fd, "w") as fh:
        fh.write(new)
    r = sh("nft", "-c", "-f", path)
    if r.returncode != 0:
        os.unlink(path)
        sys.exit(f"ABORTO: nft -c rechaza el fichero nuevo (no se ha tocado nada):\n{r.stderr}")
    return path


def install(path: str, backup_suffix: str) -> None:
    shutil.copy2(CONF, CONF + backup_suffix)
    shutil.copyfile(path, CONF)
    os.unlink(path)
    print(f"  fichero: actualizado y validado (copia en {CONF}{backup_suffix})")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--rollback", action="store_true")
    args = ap.parse_args()
    src = open(CONF).read()

    if args.rollback:
        new = file_rollback(src)
        path = validate(new) if new != src else None
        if args.apply:
            rollback_live()
            if path:
                install(path, ".pre-egress-dedicated-rollback")
        print("  fichero: " + ("sin salto que quitar" if path is None else
                               "salto retirado" if args.apply else f"valida (simulacro, {path})"))
        return

    tx, up = live_plan()
    print(f"subida={up}")
    for line in tx:
        print(f"  nft> {line}")
    new = file_edit(src, up)
    path = validate(new) if new != src else None
    if tx:
        chk = sh("nft", "-c", "-f", "-", stdin="\n".join(tx) + "\n")
        if chk.returncode != 0:
            sys.exit(f"ABORTO: nft -c rechaza la transaccion en vivo (no se ha tocado nada):\n{chk.stderr}")
        print("  vivo: transaccion validada con nft -c")
    if not args.apply:
        print("  fichero: " + ("ya persistido (marca presente)" if path is None
                               else f"valida con nft -c (simulacro, {path} para revisar)"))
        print("SIMULACRO: nada aplicado (--apply)")
        return
    apply_live(tx)
    if path:
        install(path, ".pre-egress-dedicated")
    else:
        print("  fichero: ya persistido (marca presente)")
    for m in MAPS:
        n = map_state(m)[1]
        print(f"  {m}: {n} elementos (vacio hasta config/egressDedicated.enabled)")


if __name__ == "__main__":
    main()
