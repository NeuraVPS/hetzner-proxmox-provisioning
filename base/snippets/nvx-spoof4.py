#!/usr/bin/env python3
"""nvx-spoof4: guarda IPv4 anti-suplantación en un NODO (modo COUNT, sin drop).

POR QUE. Un invitado puede salir con el origen 10.64.x.y de OTRA VM de su
mismo nodo: el cortafuegos de PVE no filtra (NIC firewall=0, sin ipfilter),
rp_filter es laxo con 10.64/16 conectado en vmbr0 y ebtables acepta IPv4. La
base hace SNAT por IPv4 privada (pools, IP dedicada, general), asi que ese
invitado podria salir con la IP de su vecina. Detalle y evidencia:
base/docs/spoof4-guard.md.

QUE. Tabla `bridge nvxspoof4`, hook prerouting priority -300, con un set
ESTATICO `own4` = "tap<vmid>i<n>" . 10.64.<vmid//256>.<vmid%256> para todos los
vmid 100-9999 y NIC i0-i3 (39.600 elementos; la regla de
functions/_compute_vm_ipv4). No depende de que VMs hay en el nodo: migraciones,
restauraciones y altas quedan cubiertas desde el primer paquete.
Solo mira origenes 10.64.0.0/16 que entran por un tap (IPv4 y emisor ARP):
DHCP 0.0.0.0, APIPA, 10.0/16 e IPv6 no se tocan.

MODO COUNT (el unico que este script aplica): NO descarta nada. Cuenta, y
apunta en los sets dinamicos `hit4`/`hitarp` cada par tap . IP que habria
caido, con su propio contador (caducan a las 26 h). `nv-spoof4-total` cuenta
TODO el 10.64 que entra por un tap (control positivo: demuestra que la cadena
evalua el trafico de las VMs; añadida el 03/12 en los 3 pilotos).
El modo DROP NO esta implementado aqui a proposito: requiere el OK de Ivan.

NO persiste: no toca /etc/nftables.conf ni crea unidades. Un reinicio la quita
(y en modo count un reinicio no cambia nada del trafico).

Uso (en el nodo, como root):
    nvx-spoof4.py                 SIMULACRO: genera la tabla y la valida con nft -c
    nvx-spoof4.py --apply-count   carga la tabla en modo count (una transaccion)
    nvx-spoof4.py estado          contadores y pares tap . IP contados
    nvx-spoof4.py volcar FICHERO  como estado, a un fichero (para el temporizador)
    nvx-spoof4.py --remove        nft delete table bridge nvxspoof4
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone

TABLE = "nvxspoof4"
VMID_MIN, VMID_MAX, NICS = 100, 9999, 4


def vm_ipv4(vmid: int) -> str:
    return f"10.64.{vmid // 256}.{vmid % 256}"


def own_elements() -> list[str]:
    return [f'"tap{v}i{n}" . {vm_ipv4(v)}'
            for v in range(VMID_MIN, VMID_MAX + 1) for n in range(NICS)]


def render(stamp: str) -> str:
    els = ",\n        ".join(own_elements())
    return f"""table bridge {TABLE} {{
    comment "nvx-spoof4 modo=count (sin drop) desde {stamp}"
    set own4 {{
        type ifname . ipv4_addr
        size 65536
        elements = {{ {els} }}
    }}
    set hit4 {{
        type ifname . ipv4_addr
        size 65536
        flags dynamic,timeout
        timeout 26h
        counter
    }}
    set hitarp {{
        type ifname . ipv4_addr
        size 65536
        flags dynamic,timeout
        timeout 26h
        counter
    }}
    chain pre {{
        type filter hook prerouting priority -300; policy accept;
        iifname "tap*" ether type ip ip saddr 10.64.0.0/16 iifname . ip saddr != @own4 add @hit4 {{ iifname . ip saddr }} counter comment "nv-spoof4"
        iifname "tap*" ether type arp arp saddr ip 10.64.0.0/16 iifname . arp saddr ip != @own4 add @hitarp {{ iifname . arp saddr ip }} counter comment "nv-spoof4-arp"
        iifname "tap*" ether type ip ip saddr 10.64.0.0/16 counter comment "nv-spoof4-total"
    }}
}}
"""


def sh(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, input=stdin, capture_output=True, text=True)


def table_exists() -> bool:
    return sh("nft", "list", "table", "bridge", TABLE).returncode == 0


def check(text: str) -> None:
    fd, path = tempfile.mkstemp(prefix="nvxspoof4.", suffix=".nft")
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    r = sh("nft", "-c", "-f", path)
    os.unlink(path)
    if r.returncode != 0:
        sys.exit(f"ABORTO: nft -c rechaza la tabla (no se ha tocado nada):\n{r.stderr}")


def estado() -> str:
    if not table_exists():
        return "TABLA=ausente\n"
    out = sh("nft", "list", "table", "bridge", TABLE).stdout
    lines = [f"TABLA=presente {datetime.now(timezone.utc).isoformat()}"]
    m = re.search(r'comment "([^"]+)"', out)
    lines.append(f"MODO={m.group(1) if m else '?'}")
    for tag in ("nv-spoof4", "nv-spoof4-arp", "nv-spoof4-total"):
        c = re.search(r'counter packets (\d+) bytes (\d+) comment "' + re.escape(tag) + '"', out)
        lines.append(f"{tag}: paquetes={c.group(1) if c else '?'} bytes={c.group(2) if c else '?'}")
    if "drop" in re.sub(r'comment "[^"]*"', "", out):
        lines.append("ATENCION: la tabla contiene 'drop'")
    for name in ("hit4", "hitarp"):
        s = sh("nft", "list", "set", "bridge", TABLE, name).stdout
        hits = re.findall(r'"([^"]+)" \. ([0-9.]+) counter packets (\d+) bytes (\d+)', s)
        lines.append(f"{name}: {len(hits)} par(es) tap . IP")
        for tap, ip, pk, by in sorted(hits, key=lambda h: -int(h[2])):
            lines.append(f"  {tap} . {ip}  paquetes={pk} bytes={by}")
    return "\n".join(lines) + "\n"


def main() -> None:
    args = sys.argv[1:]
    if args[:1] == ["estado"]:
        print(estado(), end="")
        return
    if args[:1] == ["volcar"] and len(args) == 2:
        with open(args[1], "w") as fh:
            fh.write(estado())
            fh.write("\n--- tabla completa (sin own4) ---\n")
            full = sh("nft", "list", "table", "bridge", TABLE).stdout
            fh.write(re.sub(r"set own4 \{.*?\n\t\}\n", "set own4 { ... }\n", full, flags=re.S))
        print(f"volcado en {args[1]}")
        return
    if args[:1] == ["--remove"]:
        if not table_exists():
            print("tabla ausente: nada que quitar")
            return
        r = sh("nft", "delete", "table", "bridge", TABLE)
        if r.returncode != 0:
            sys.exit(f"ABORTO: {r.stderr.strip()}")
        print("tabla bridge nvxspoof4 quitada")
        return
    if any(a in ("--apply-drop", "drop", "--drop") for a in args):
        sys.exit("El modo DROP no esta implementado: requiere el OK de Ivan (base/docs/spoof4-guard.md).")
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    text = render(stamp)
    check(text)
    print(f"tabla validada con nft -c ({len(own_elements())} elementos en own4, modo count)")
    if args[:1] != ["--apply-count"]:
        print("SIMULACRO: nada aplicado (--apply-count)")
        return
    if table_exists():
        print("ya presente: no se recarga (los contadores siguen). Para empezar de cero: --remove")
        return
    r = sh("nft", "-f", "-", stdin=text)
    if r.returncode != 0:
        sys.exit(f"ABORTO al cargar (transaccion atomica, no quedo nada): {r.stderr.strip()}")
    print("cargada en modo COUNT (sin drop, sin persistir)")
    print(estado(), end="")


if __name__ == "__main__":
    main()
