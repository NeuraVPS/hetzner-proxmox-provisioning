#!/usr/bin/env python3
"""Estructura nft de la IP dedicada MT (salida EXCLUSIVA por cliente), en vivo y persistida.

Requiere la estructura de los pools (persist-egress-pools-nft.py) ya aplicada.
Añade a `table ip nat`, SIN `flush` (hay clientes encima):

    map egress_ded_hel4 { type ipv4_addr : ipv4_addr; }   # privada -> dedicada
    map egress_ded_fsn4 { type ipv4_addr : ipv4_addr; }
    chain egress_dedicated {
        iifname "tun-hp*" ip saddr @egress_ded_hel4 snat to ip saddr map @egress_ded_hel4
        iifname "tun-fp*" ip saddr @egress_ded_fsn4 snat to ip saddr map @egress_ded_fsn4
        iifname "tun-hp*" ip saddr @egress_ded_fsn4 snat to ip saddr map @egress_ded_fsn4
        iifname "tun-fp*" ip saddr @egress_ded_hel4 snat to ip saddr map @egress_ded_hel4
    }
    # en postrouting, JUSTO ANTES del salto a egress_pools:
    ip saddr 10.64.0.0/16 iifname "tun-*" oifname "<UP>" jump egress_dedicated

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
CHAIN_RULES = (
    'iifname "tun-hp*" ip saddr @egress_ded_hel4 snat to ip saddr map @egress_ded_hel4',
    'iifname "tun-fp*" ip saddr @egress_ded_fsn4 snat to ip saddr map @egress_ded_fsn4',
    'iifname "tun-hp*" ip saddr @egress_ded_fsn4 snat to ip saddr map @egress_ded_fsn4',
    'iifname "tun-fp*" ip saddr @egress_ded_hel4 snat to ip saddr map @egress_ded_hel4',
)
POOLS_JUMP_RE = re.compile(
    r'^([ \t]*)ip saddr 10\.64\.0\.0/16 iifname "tun-\*" oifname "([^"]+)" jump egress_pools[ \t]*$', re.M)


def sh(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, input=stdin, capture_output=True, text=True)


def jump_rule(up: str) -> str:
    return f'ip saddr 10.64.0.0/16 iifname "tun-*" oifname "{up}" jump egress_dedicated'


# --- en vivo -----------------------------------------------------------------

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
    if "jump egress_dedicated" in listing.stdout:
        return [], up
    tx = [f"add map ip nat {m} {{ type ipv4_addr : ipv4_addr; }}" for m in MAPS]
    tx.append("add chain ip nat egress_dedicated")
    existing = sh("nft", "list", "chain", "ip", "nat", "egress_dedicated")
    if existing.returncode != 0 or "snat to" not in existing.stdout:
        tx += [f"add rule ip nat egress_dedicated {r}" for r in CHAIN_RULES]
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

def file_edit(src: str, up: str) -> str:
    if MARK in src:
        return src
    if src.count(POOLS_MARK + "\n") < 2:
        sys.exit(f"ABORTO: {CONF} no tiene persistida la estructura de los pools")
    hits = list(POOLS_JUMP_RE.finditer(src))
    if len(hits) != 1:
        sys.exit(f"ABORTO: el salto a egress_pools aparece {len(hits)} veces en {CONF}")
    if hits[0].group(2) != up:
        sys.exit(f"ABORTO: interfaz del salto en fichero ({hits[0].group(2)}) != en vivo ({up})")
    if src.count("    chain egress_pools {\n") != 1:
        sys.exit("ABORTO: no encuentro una vez `chain egress_pools {` en el fichero")
    block = (f"    {MARK}\n"
             "    # IPv4 privada de la VM -> su IP dedicada (exclusiva) de cada region. Los\n"
             "    # puebla sync-base-nat.py SOLO en la base a la que Hetzner enruta el bloque\n"
             "    # y SIN persistir elementos (arrancan vacios). Vacios = como siempre.\n"
             + "".join(f"    map {m} {{\n        type ipv4_addr : ipv4_addr\n    }}\n" for m in MAPS)
             + "    # Mismo patron que egress_pools: region por tunel y reserva cruzada.\n"
               "    chain egress_dedicated {\n"
             + "".join(f"        {r}\n" for r in CHAIN_RULES)
             + "    }\n\n")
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
        n = len(re.findall(r"\d+\.\d+\.\d+\.\d+ : \d+\.\d+\.\d+\.\d+",
                           sh("nft", "list", "map", "ip", "nat", m).stdout))
        print(f"  {m}: {n} elementos (vacio hasta config/egressDedicated.enabled)")


if __name__ == "__main__":
    main()
