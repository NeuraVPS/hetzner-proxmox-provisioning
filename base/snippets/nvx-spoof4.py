#!/usr/bin/env python3
"""nvx-spoof4: guarda IPv4 anti-suplantación en un NODO (modo COUNT o DROP).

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

MODO COUNT: NO descarta nada. Cuenta, y
apunta en los sets dinamicos `hit4`/`hitarp` cada par tap . IP que habria
caido, con su propio contador (caducan a las 26 h). `nv-spoof4-total` cuenta
TODO el 10.64 que entra por un tap (control positivo: demuestra que la cadena
evalua el trafico de las VMs; añadida el 03/12 en los 3 pilotos).
MODO DROP (OK de Ivan 03/12, plan acelerado): las mismas dos reglas con
`drop`; el par se sigue apuntando en hit4/hitarp y contando. El total va
PRIMERO, asi que tambien cuenta lo que luego cae. `--mode count|drop` cambia
SOLO las reglas de la cadena en una transaccion (flush chain + reglas),
validada antes con nft -c: own4, hit4 y hitarp (y sus contadores) se quedan.
Marcha atras: `--mode count` o `--remove`.

PERSISTENCIA (03/12): `--ensure` + nvx-spoof4.service/.timer (patron de nvx-node64).
`--ensure` lee MODE del entorno (count|drop; defecto drop; otro valor = error, sin
tocar nada) y reconcilia: tabla ausente -> la carga ya en MODE (una transaccion,
validada con nft -c); presente en el mismo modo -> NO HACE NADA (sets y contadores
sobreviven); presente en el otro modo -> mismo camino que --mode. Idempotente: el
timer lo corre cada 5 min y repone la tabla tras un `flush ruleset`. El script se
instala en /usr/local/sbin/nvx-spoof4.py; MODE lo fija un drop-in del servicio.
Sin --ensure no se persiste nada: --apply-count / --mode siguen siendo manuales.

Uso (en el nodo, como root):
    nvx-spoof4.py                 SIMULACRO: genera la tabla y la valida con nft -c
    nvx-spoof4.py --apply-count   carga la tabla en modo count (una transaccion)
    nvx-spoof4.py --mode drop     tabla presente: pasa sus reglas a drop (una transaccion)
    nvx-spoof4.py --mode count    tabla presente: vuelve a count (marcha atras)
    nvx-spoof4.py --ensure        reconcilia con MODE=count|drop del entorno (defecto drop)
    nvx-spoof4.py --mirar         estado en UNA linea KEY=VALOR (TABLA, MODO, SPOOF, ARP, TOTAL, ...)
    nvx-spoof4.py estado          contadores y pares tap . IP contados
    nvx-spoof4.py volcar FICHERO  como estado, a un fichero (para el temporizador)
    nvx-spoof4.py --remove        nft delete table bridge nvxspoof4
"""
from __future__ import annotations

import fcntl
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


def rules(mode: str) -> list[str]:
    """The chain's rules. Total first: it also counts what a drop rule then
    drops. The per-pair rules end in `drop` only in drop mode."""
    act = " drop" if mode == "drop" else ""
    return [
        'iifname "tap*" ether type ip ip saddr 10.64.0.0/16 counter comment "nv-spoof4-total"',
        'iifname "tap*" ether type ip ip saddr 10.64.0.0/16 iifname . ip saddr != @own4 '
        f'add @hit4 {{ iifname . ip saddr }} counter{act} comment "nv-spoof4"',
        'iifname "tap*" ether type arp arp saddr ip 10.64.0.0/16 iifname . arp saddr ip != @own4 '
        f'add @hitarp {{ iifname . arp saddr ip }} counter{act} comment "nv-spoof4-arp"',
    ]


def render_mode(mode: str) -> str:
    """One transaction that swaps the chain's rules on a loaded table."""
    return f"flush chain bridge {TABLE} pre\n" + "".join(
        f"add rule bridge {TABLE} pre {r}\n" for r in rules(mode))


def current_mode(out: str) -> str:
    body = re.sub(r'comment "[^"]*"', "", out)
    return "drop" if re.search(r"\bdrop\b", body) else "count"


def render(stamp: str, mode: str = "count") -> str:
    """The whole table, loaded directly in `mode` (count|drop)."""
    if mode not in ("count", "drop"):
        raise ValueError(f"modo invalido: {mode}")
    desc = "(descarta)" if mode == "drop" else "(sin drop)"
    els = ",\n        ".join(own_elements())
    chain = "\n        ".join(rules(mode))
    return f"""table bridge {TABLE} {{
    comment "nvx-spoof4 modo={mode} {desc} desde {stamp}"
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
        {chain}
    }}
}}
"""


def sh(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, input=stdin, capture_output=True, text=True)


def table_exists() -> bool:
    return sh("nft", "list", "table", "bridge", TABLE).returncode == 0


def check(text: str) -> None:  # nft -c against the live ruleset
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
    lines.append(f"MODO={current_mode(out)} (reglas)  CARGA={m.group(1) if m else '?'}")
    for tag in ("nv-spoof4", "nv-spoof4-arp", "nv-spoof4-total"):
        c = re.search(r'counter packets (\d+) bytes (\d+) (?:drop )?comment "' + re.escape(tag) + '"', out)
        lines.append(f"{tag}: paquetes={c.group(1) if c else '?'} bytes={c.group(2) if c else '?'}")
    for name in ("hit4", "hitarp"):
        s = sh("nft", "list", "set", "bridge", TABLE, name).stdout
        hits = re.findall(r'"([^"]+)" \. ([0-9.]+) counter packets (\d+) bytes (\d+)', s)
        lines.append(f"{name}: {len(hits)} par(es) tap . IP")
        for tap, ip, pk, by in sorted(hits, key=lambda h: -int(h[2])):
            lines.append(f"  {tap} . {ip}  paquetes={pk} bytes={by}")
    return "\n".join(lines) + "\n"


def switch_mode(mode: str) -> None:
    """Swap the chain's rules on the loaded table (one transaction, nft -c first)."""
    text = render_mode(mode)
    check(text)
    r = sh("nft", "-f", "-", stdin=text)
    if r.returncode != 0:
        sys.exit(f"ABORTO al cambiar de modo (transaccion atomica, sigue como estaba): {r.stderr.strip()}")
    now = current_mode(sh("nft", "list", "table", "bridge", TABLE).stdout)
    if now != mode:
        sys.exit(f"ABORTO: tras el cambio el modo es {now}, no {mode}")


def ensure(mode: str) -> int:
    """Reconcile the live table with `mode`. Idempotent; never touches a table
    that is already right (counters and sets survive)."""
    if mode not in ("count", "drop"):
        print("nvx-spoof4: MODE debe ser count o drop", file=sys.stderr)
        return 2
    with open(os.environ.get("NVX_SPOOF4_LOCK", "/run/nvx-spoof4.lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _ensure_locked(mode)


def _ensure_locked(mode: str) -> int:
    if not table_exists():
        text = render(datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ"), mode)
        check(text)
        r = sh("nft", "-f", "-", stdin=text)
        if r.returncode != 0:
            print(f"nvx-spoof4: ERROR al cargar (transaccion atomica, no quedo nada): {r.stderr.strip()}",
                  file=sys.stderr)
            return 1
        print(f"nvx-spoof4: tabla repuesta en modo {mode}")
        return 0
    out = sh("nft", "list", "table", "bridge", TABLE).stdout
    have = current_mode(out)
    complete = all(f'comment "{t}"' in out for t in ("nv-spoof4-total", "nv-spoof4", "nv-spoof4-arp"))
    if have == mode and complete:
        return 0
    if not complete:
        # A `flush chain` (or a hand edit) left the table without all its rules:
        # put them back in MODE (sets and pair counters stay).
        switch_mode(mode)
        print(f"nvx-spoof4: reglas incompletas repuestas en modo {mode}")
        return 0
    switch_mode(mode)
    print(f"nvx-spoof4: modo {have} -> {mode} (sets y contadores conservados)")
    return 0


def unit(prop: str, name: str) -> str:
    out = sh("systemctl", prop, name).stdout.strip()
    return out.split()[0] if out else "?"


def mirar() -> str:
    tail = (f"SERVICIO={unit('is-enabled', 'nvx-spoof4.service')} "
            f"TIMER={unit('is-enabled', 'nvx-spoof4.timer')}")
    if not table_exists():
        return f"TABLA=no MODO=- SPOOF=0 ARP=0 TOTAL=0 PARES4=0 PARESARP=0 {tail}"
    out = sh("nft", "list", "table", "bridge", TABLE).stdout

    def pk(tag: str) -> str:
        c = re.search(r'counter packets (\d+) bytes \d+ (?:drop )?comment "' + re.escape(tag) + '"', out)
        return c.group(1) if c else "?"

    def pares(name: str) -> int:
        s = sh("nft", "list", "set", "bridge", TABLE, name).stdout
        return len(re.findall(r'"[^"]+" \. [0-9.]+ counter packets', s))

    return (f"TABLA=si MODO={current_mode(out)} SPOOF={pk('nv-spoof4')} ARP={pk('nv-spoof4-arp')} "
            f"TOTAL={pk('nv-spoof4-total')} PARES4={pares('hit4')} PARESARP={pares('hitarp')} {tail}")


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
    if args[:1] == ["--mirar"]:
        print(mirar())
        return
    if args[:1] == ["--ensure"]:
        sys.exit(ensure(os.environ.get("MODE", "drop")))
    if args[:1] == ["--remove"]:
        if not table_exists():
            print("tabla ausente: nada que quitar")
            return
        r = sh("nft", "delete", "table", "bridge", TABLE)
        if r.returncode != 0:
            sys.exit(f"ABORTO: {r.stderr.strip()}")
        print("tabla bridge nvxspoof4 quitada")
        return
    if args[:1] == ["--mode"]:
        if len(args) != 2 or args[1] not in ("count", "drop"):
            sys.exit("uso: --mode count|drop")
        if not table_exists():
            sys.exit("ABORTO: tabla ausente; primero --apply-count")
        switch_mode(args[1])
        print(f"modo {args[1]} aplicado (sets y contadores de pares conservados, sin persistir)")
        print(estado(), end="")
        return
    if any(a in ("--apply-drop", "drop", "--drop") for a in args):
        sys.exit("uso: --apply-count para cargar; --mode drop para pasar a drop")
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
