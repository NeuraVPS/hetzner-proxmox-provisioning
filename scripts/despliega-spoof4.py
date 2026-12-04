#!/usr/bin/env python3
"""Despliega la guarda IPv4 anti-suplantacion 10.64 (`bridge nvxspoof4`) de forma PERSISTENTE.

Corre en el SANDBOX. Hermano de despliega-node64.py. Instala nvx-spoof4.py + su
unidad y su timer, fija el MODE por drop-in, arranca la unidad (serializada con
el timer; el script lleva cerrojo) y COMPRUEBA el resultado leyendo el estado del
nodo (`nvx-spoof4.py --mirar`). Sale con codigo 1 si algun nodo queda MAL.

  despliega-spoof4.py --modo count|drop [--nodos a,b,c] [--hilos N] [--base b1|b0]
                      [--solo-mirar | --quitar]

`--modo` es OBLIGATORIO al instalar y al mirar. `--solo-mirar` verifica que cada
nodo siga con la tabla cargada en ese modo y con timer y servicio habilitados.
Repetir el mismo modo NO reinicia los contadores: `--ensure` no toca una tabla
que ya esta en el modo pedido (los pilotos, que hoy tienen la tabla a mano, la
conservan con sus pares); solo la repone si falta o cambia las reglas si el modo
difiere. Marcha atras de modo: repetir con el otro modo.
`--quitar` = marcha atras total: para y deshabilita timer y servicio y borra la
tabla (deja los ficheros, inertes). En un nodo a mano:
  systemctl disable --now nvx-spoof4.timer nvx-spoof4.service; python3 /usr/local/sbin/nvx-spoof4.py --remove
"""
import argparse
import base64
import json
import subprocess
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

DIR = Path(__file__).resolve().parent.parent / "base" / "snippets"
PY = base64.b64encode((DIR / "nvx-spoof4.py").read_bytes()).decode()
SERVICE = base64.b64encode((DIR / "nvx-spoof4.service").read_bytes()).decode()
TIMER = base64.b64encode((DIR / "nvx-spoof4.timer").read_bytes()).decode()

# Nada de comandos inline con comillas embebidas a traves del doble salto SSH:
# se manda un script en base64 y se ejecuta dentro del nodo. La ultima linea es
# siempre la de --mirar, con un marcador para saber que el script llego al final.
_MIRAR_SH = ("if [ -x /usr/local/sbin/nvx-spoof4.py ]; then "
             "echo NVXFIN=1 $(python3 /usr/local/sbin/nvx-spoof4.py --mirar 2>&1) "
             "TIMERACT=$(systemctl is-active nvx-spoof4.timer 2>/dev/null || echo inactive) "
             "ULTIMA=$(systemctl show -p Result --value nvx-spoof4.service | grep . || echo '?'); "
             "else echo NVXFIN=1 TABLA=no INSTALADO=no "
             "TIMER=$(systemctl is-enabled nvx-spoof4.timer 2>/dev/null || echo not-found) "
             "SERVICIO=$(systemctl is-enabled nvx-spoof4.service 2>/dev/null || echo not-found); fi\n")

_INSTALA_SH = """\
set -o pipefail
D=/etc/systemd/system/nvx-spoof4.service.d
# 1) Primero el drop-in con MODE y daemon-reload: si el timer vence en medio, el
#    ejecutable que corra ya ve el modo pedido.
mkdir -p $D
printf '[Service]\\nEnvironment=MODE={modo}\\n' > $D/mode.conf.new && mv $D/mode.conf.new $D/mode.conf || echo DROPIN=fallo
echo {SERVICE} | base64 -d > /etc/systemd/system/nvx-spoof4.service
echo {TIMER} | base64 -d > /etc/systemd/system/nvx-spoof4.timer
systemctl daemon-reload || echo RELOAD=fallo
# Si el drop-in no esta cargado con el valor exacto, NO se toca el ejecutable ni
# se aplica: el nodo queda como estaba y sale MAL.
if [ ! -s $D/mode.conf ] || ! systemctl show -p Environment --value nvx-spoof4.service | tr ' ' '\\n' | grep -qx "MODE={modo}"; then
  echo ABORTADO=dropin
else
# 2) Despues, el ejecutable (sustitucion atomica).
echo {PY} | base64 -d > /usr/local/sbin/nvx-spoof4.py.new && chmod 755 /usr/local/sbin/nvx-spoof4.py.new \\
  && mv /usr/local/sbin/nvx-spoof4.py.new /usr/local/sbin/nvx-spoof4.py || echo INSTALAR=fallo
systemctl enable nvx-spoof4.service nvx-spoof4.timer >/dev/null 2>&1 || echo ENABLE=fallo
systemctl start nvx-spoof4.timer >/dev/null 2>&1 || echo TIMERSTART=fallo
# A traves de la unidad: serializado con el timer. --ensure no toca una tabla ya
# correcta, asi que repetir no reinicia contadores.
systemctl start nvx-spoof4.service >/dev/null 2>&1 || echo APLICAR=fallo
fi
"""

_QUITAR_SH = """\
systemctl disable --now nvx-spoof4.timer nvx-spoof4.service >/dev/null 2>&1
[ -x /usr/local/sbin/nvx-spoof4.py ] && python3 /usr/local/sbin/nvx-spoof4.py --remove >/dev/null
nft list table bridge nvxspoof4 >/dev/null 2>&1 && nft delete table bridge nvxspoof4
"""

_FALLOS = ("INSTALAR", "ENABLE", "TIMERSTART", "APLICAR", "DROPIN", "RELOAD", "ABORTADO")


def _node_script(accion, modo):
    if accion == "instalar":
        body = _INSTALA_SH.format(PY=PY, SERVICE=SERVICE, TIMER=TIMER, modo=modo)
    elif accion == "quitar":
        body = _QUITAR_SH
    else:
        body = ""
    return base64.b64encode((body + _MIRAR_SH).encode()).decode()


def veredicto(accion, modo, d):
    if "ERROR" in d or d.get("NVXFIN") != "1":
        return False
    if any(k in d for k in _FALLOS):
        return False
    if accion == "quitar":
        return (d.get("TABLA") == "no"
                and d.get("TIMER") in ("disabled", "not-found")
                and d.get("SERVICIO") in ("disabled", "not-found"))
    protegido = d.get("TABLA") == "si" and d.get("MODO") == modo
    if accion == "instalar":
        return (protegido and d.get("TIMER") == "enabled" and d.get("TIMERACT") == "active"
                and d.get("SERVICIO") == "enabled" and d.get("ULTIMA") == "success")
    # mirar: la tabla sigue en el modo pedido y la persistencia esta puesta
    return protegido and d.get("TIMER") == "enabled" and d.get("SERVICIO") == "enabled"


def parse_args(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--nodos")
    # Sin valor por defecto a proposito: cada orden dice el modo, para no armar
    # (ni desarmar) la flota sin querer.
    p.add_argument("--modo", choices=["count", "drop"])
    p.add_argument("--hilos", type=int, default=8)
    p.add_argument("--base", default="b1", choices=["b1", "b0"])
    g = p.add_mutually_exclusive_group()
    g.add_argument("--solo-mirar", action="store_true")
    g.add_argument("--quitar", action="store_true")
    a = p.parse_args(argv)
    if a.hilos < 1:
        p.error("--hilos debe ser >= 1")
    a.accion = "mirar" if a.solo_mirar else "quitar" if a.quitar else "instalar"
    if a.accion != "quitar" and not a.modo:
        p.error("indica --modo (count|drop) explicitamente")
    return a


def main(argv=None):
    a = parse_args(argv)
    accion = a.accion
    orden = f"echo {_node_script(accion, a.modo)} | base64 -d | bash"

    r = subprocess.run(["ssh", "-n", a.base, "cat /var/lib/base-nat/pve_nodes.json"],
                       capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise SystemExit(f"no se pudo leer pve_nodes.json de {a.base}: {r.stderr.strip()}")
    nodos = json.loads(r.stdout)
    if a.nodos:
        quiero = set(x.strip() for x in a.nodos.split(",") if x.strip())
        falta = quiero - set(nodos)
        if falta:
            raise SystemExit(f"nodos desconocidos: {sorted(falta)}")
        nodos = {k: v for k, v in nodos.items() if k in quiero}

    def uno(kv):
        n, ip = kv
        try:
            r = subprocess.run(
                ["ssh", "-n", a.base,
                 f"ssh -n -o ConnectTimeout=10 -o StrictHostKeyChecking=no "
                 f"-o BatchMode=yes root@{ip} '{orden}'"],
                capture_output=True, text=True, timeout=180)
        except subprocess.TimeoutExpired:
            return n, {"ERROR": "timeout"}
        d = {}
        for linea in (r.stdout or "").splitlines():
            for trozo in linea.split():
                if "=" in trozo:
                    k, _, v = trozo.partition("=")
                    d[k] = v
        if r.returncode != 0 and d.get("NVXFIN") != "1":
            d["ERROR"] = f"ssh rc={r.returncode} " + " ".join((r.stderr or "").split())[-80:]
        return n, d

    print(f"  {len(nodos)} nodo(s), {a.hilos} hilos via {a.base}, {accion}"
          f"{' modo ' + a.modo if a.modo else ''}\n")
    c = Counter()
    malos, casados = [], []
    with ThreadPoolExecutor(max_workers=a.hilos) as ex:
        for n, d in ex.map(uno, sorted(nodos.items())):
            bien = veredicto(accion, a.modo, d)
            c["ok" if bien else "MAL"] += 1
            if not bien:
                malos.append((n, d))
            if any(int(d.get(k, 0) or 0) for k in ("SPOOF", "ARP") if d.get(k, "").isdigit()):
                casados.append((n, d))
    print(f"  ok={c['ok']}  MAL={c['MAL']}")
    for n, d in malos:
        print(f"    ⚠ {n:<26} {d}")
    if casados:
        print("\n  Suplantaciones vistas (SPOOF/ARP = paquetes que cuentan o caen segun el modo; "
              "TOTAL = control positivo):")
        for n, d in casados:
            print(f"    {n:<26} SPOOF={d.get('SPOOF')} ARP={d.get('ARP')} TOTAL={d.get('TOTAL')}"
                  f" PARES4={d.get('PARES4')} PARESARP={d.get('PARESARP')}")
    return 1 if malos else 0


if __name__ == "__main__":
    sys.exit(main())
