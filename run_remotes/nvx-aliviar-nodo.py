#!/usr/bin/env python3
"""Saca VMs de un nodo cuyo POOL se esta llenando, hasta bajarlo al objetivo.

SE EJECUTA A MANO. No hay timer y no se programa solo: decision del operador
(21-08-2026). El aviso de /admin/salud salta al 75% y a partir de ahi se decide
caso por caso, que es justo lo que esta herramienta permite hacer sin tener que
escribir un script nuevo para cada nodo — que es como se hizo el del 0000199 y
no se puede repetir cada vez.

POR QUE IMPORTA EL DISCO
El defrag reparte por RAM y cores. El disco solo lo mira para NO llenar un
destino, asi que nada saca VMs de un nodo que se llena: se queda donde esta o
sube. Y llenarse no es cosmetico — medido en el 0000199 el 21-08 a 82%: 71% de
fragmentacion frente al 30% de la flota, presion de E/S 3,11 frente a 0,10-0,25
y latencia de lectura 313 us frente a 104-209.

EL USO VENDIDO NO SIRVE
La flota es thin-provisioned (112% de media). La vm1002 tiene 45 GB vendidos y
usa 28,6 reales. Mover por `diskGb` movería VMs que no liberan casi nada, asi
que aqui se mide SIEMPRE el uso real de los zvols en el propio nodo.

MODO POR DEFECTO: PLAN. Mide, enseña exactamente que movería y sale sin tocar
nada. Hay que pedir `--ejecutar` a proposito.

  nvx-aliviar-nodo.py 0000048-AX102
  nvx-aliviar-nodo.py 0000048-AX102 --objetivo 70 --ejecutar

SALVAGUARDAS
  · No hace NADA si el defrag o un lote de migracion esta corriendo:
    competirian por los mismos destinos.
  · Solo saca del nodo que se le nombra. Nunca de otro.
  · El destino tiene que ser del MISMO tipo (nodeType, no el nombre), admitir
    el plan de la VM (allowedServerTypes), tener una CPU compatible con la de
    la VM (una `cpu: host` solo va a la misma CPU; una generica, al mismo
    silicio o, desde el 26/11, entre Genoa y Turin (AX162 <-> Kademar); sin
    dato no se mueve), pasar el gate de disco del 80% (el mismo que la venta y
    el defrag), no estar ya dañado de CPU (cpu_ok: contención > 50 ms/s
    reciente o, en MT, p95 laborable >= 85 %; el mismo criterio que el defrag)
    y tener holgura de cores (un nodo con tope max_vm/max_vcpu, como Kademar,
    solo con config/defrag.cappedDestEnabled=true y dejando libres 1 VM y 20
    vCPU).
  · Se mueve de UNA EN UNA, remidiendo el pool despues de cada una. Un fallo
    para la tanda en vez de arrastrarla.
"""
import argparse
import re
import json
import subprocess
import sys
import time

DISK_REAL_MAX_PCT = 80.0     # mismo umbral que auto_provision y el defrag
# Guarda de CPU del destino, la MISMA que neuravps-defrag.py (cpu_ok /
# weekday_cpu_ok) y auto_provision._mt5_cpu_ok: hasta el 25/11/2026 esta
# herramienta elegia destino solo por disco y cores, y en una flota MT limitada
# por CPU eso podia mandar una VM al nodo que mas sufre (tiene cores "libres").
CPU_MAX_MS = 50.0            # contención involuntaria por vCPU (ms/s)
CPU_MAX_AGE_H = 6.0          # medida mas vieja no decide (falla abierto)
MT_WEEKDAY_P95_MAX = 85.0    # p95 laborable; perfil de <= 48 h
NODES_FILE = "/var/lib/base-nat/pve_nodes.json"
CRED = "/etc/firebase-credentials.json"
LOG = "/var/log/nvx-aliviar-nodo.log"


def log(msg):
    linea = "%s  %s" % (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), msg)
    print(linea, flush=True)
    try:
        with open(LOG, "a") as f:
            f.write(linea + "\n")
    except OSError:
        pass


def firestore():
    """Cliente propio, SIN depender de ningun ayudante suelto en /root: ese
    directorio se ordena de vez en cuando y lo de produccion no puede caerse
    con ello."""
    from google.cloud import firestore as _fs
    from google.oauth2 import service_account
    c = service_account.Credentials.from_service_account_file(CRED)
    return _fs.Client(credentials=c, project=c.project_id)


def hay_defrag():
    r = subprocess.run(["pgrep", "-f", "neuravps-defrag.py|migrate_vms_batch.sh"],
                       capture_output=True, text=True)
    return r.returncode == 0


def en_nodo(nid, cmd, timeout=90):
    ip = json.load(open(NODES_FILE)).get(nid)
    if not ip:
        return None
    try:
        r = subprocess.run(["ssh", "-n", "-o", "ConnectTimeout=10",
                            "-o", "StrictHostKeyChecking=no", "-o", "BatchMode=yes",
                            "root@" + ip, cmd],
                           capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None
    return r.stdout.strip()


def pool(nid):
    """(pct, bytes_ocupados, bytes_totales). En bytes para no redondear el
    calculo de cuanto hay que sacar."""
    out = en_nodo(nid, "zpool list -Hp -o cap,alloc,size rpool 2>/dev/null")
    try:
        cap, alloc, size = out.split()
        return float(cap), int(alloc), int(size)
    except (ValueError, AttributeError):
        return None, None, None


def uso_real(nid):
    """vmid -> GB realmente ocupados por sus zvols. Lo que se transfiere y lo
    que se libera; el tamano vendido no dice nada con thin provisioning."""
    out = en_nodo(nid, "zfs list -Hp -o name,used -t volume 2>/dev/null")
    uso = {}
    for linea in (out or "").split("\n"):
        partes = linea.split()
        if len(partes) != 2 or "/vm-" not in partes[0]:
            continue
        try:
            vmid = int(partes[0].split("/vm-")[1].split("-disk")[0])
            uso[vmid] = uso.get(vmid, 0.0) + int(partes[1]) / (1024.0 ** 3)
        except (ValueError, IndexError):
            continue
    return uso


_SIG_CMD = ("grep -m5 -E '^(vendor_id|cpu family|model|stepping|flags)[[:space:]]*:' "
            "/proc/cpuinfo")
_AVX512 = ("avx512f", "avx512bw", "avx512cd", "avx512dq", "avx512vl")


def firma_cpu(nid):
    """(vendor, familia, modelo, stepping, avx512, tsc_scale) del nodo, de
    /proc/cpuinfo; None si no se puede leer. Misma regla que el defrag
    (cpu_move_ok): los dos ultimos son '1'/'0'."""
    out = en_nodo(nid, _SIG_CMD, timeout=30) or ""
    campos = {}
    for linea in out.split("\n"):
        k, _, v = linea.partition(":")
        campos.setdefault(k.strip(), v.strip())
    firma = tuple(campos.get(k) or "" for k in ("vendor_id", "cpu family", "model", "stepping"))
    if not all(firma):
        return None
    flags = set((campos.get("flags") or "").split())
    if not flags:
        return None
    return firma + ("1" if all(f in flags for f in _AVX512) else "0",
                    "1" if "tsc_scale" in flags else "0")


def cpu_de_vm(nid, vmid):
    """El `cpu:` REAL de la VM en su nodo ('kvm64' si la config no trae linea,
    que es el defecto de PVE); None si no se puede leer."""
    # Si la VM esta encendida manda lo que ejecuta QEMU: una config reescrita
    # en caliente sigue con `-cpu host` hasta el siguiente arranque.
    out = en_nodo(nid, "if test -f /etc/pve/qemu-server/%d.conf; then "
                       "sed '/^\\[/q' /etc/pve/qemu-server/%d.conf | "
                       "grep -m1 '^cpu:'; "
                       "p=$(cat /var/run/qemu-server/%d.pid 2>/dev/null); "
                       "if [ -n \"$p\" ] && [ -r /proc/$p/cmdline ]; then "
                       "echo RUN:$(tr '\\0' '\\n' < /proc/$p/cmdline | grep -A1 -x -- -cpu | tail -1 | cut -d, -f1); fi; "
                       "echo FIN; fi" % (vmid, vmid, vmid), timeout=30)
    if out is None or not out.endswith("FIN"):
        return None
    lineas = [l for l in out[:-3].strip().split("\n") if l.strip()]
    run = next((l[4:].strip() for l in lineas if l.startswith("RUN:")), None)
    cfg = next((l for l in lineas if l.startswith("cpu:")), None)
    cfg = cfg.split(":", 1)[1].strip() if cfg else "kvm64"   # entero: las opciones cuentan
    if run is not None:
        if not run:
            return None
        if run in ("host", "max"):
            return "host"
    return cfg or "kvm64"


# Grupos de silicio entre los que una CPU generica x86-64-v2/v3/v4 si migra en
# caliente (26/11/2026: Genoa 25/17 <-> Turin 26/2, AX162 <-> Kademar). Igual
# que neuravps-defrag.py y migrate_vm.sh (LIVE_GENERIC_SILICON_GROUPS).
GRUPOS_SILICIO = (frozenset({("AuthenticAMD", "25", "17"), ("AuthenticAMD", "26", "2")}),)


def cpu_permite(cpu_vm, firma_origen, firma_destino):
    """Modo seguro (operador 04/11): sin dato, no se mueve. Misma regla que el
    defrag (cpu_move_ok) y que migrate_vm.sh:
      · CPU generica (x86-64-vN): mismo fabricante, familia y modelo; o, con
        v2/v3/v4, dos silicios del mismo grupo y destino con tsc_scale;
        x86-64-v4 ademas necesita AVX-512 en el destino;
      · cualquier otra (`host`, kvm64, con nombre): el MISMO silicio
        (fabricante, familia, modelo, stepping).
    Hasta el 26/11 una generica pasaba con solo el mismo fabricante, y planeaba
    movimientos que migrate_vm.sh rechaza desde el PR #291."""
    if not cpu_vm or not firma_origen or not firma_destino:
        return False
    if firma_origen[0] != firma_destino[0]:
        return False
    modelo = cpu_vm.split(",")[0].strip().lower()
    if modelo.startswith("x86-64-v"):
        if tuple(firma_origen[:3]) != tuple(firma_destino[:3]):
            if "," in cpu_vm or not re.match(r"^x86-64-v[234](-[a-z0-9]+)?$", modelo):
                return False
            if not any(tuple(firma_origen[:3]) in g and tuple(firma_destino[:3]) in g
                       for g in GRUPOS_SILICIO):
                return False
            if len(firma_destino) < 6 or firma_destino[5] != "1":
                return False
        if modelo.startswith("x86-64-v4"):
            return len(firma_destino) >= 5 and firma_destino[4] == "1"
        return True
    return tuple(firma_origen[:4]) == tuple(firma_destino[:4])


def holgura_tope(n, nid, vms_en_nodo, cores_usados, cores_vm):
    """Topes de nodos SQX (max_vm / max_vcpu, Kademar): None si el nodo no
    tiene; True/False si cabe dejando libre 1 VM y 20 vCPU (el plan mas grande),
    margen para un pedido nuevo que entre mientras dura el traslado (el mismo
    que el defrag con cappedDestEnabled). Los recuentos salen de Firestore en
    cada eleccion: migrate_vm.sh cambia el nodeId al acabar cada traslado."""
    if str(n.get("nodeType") or "").strip() != "SQX":
        return None
    def _cap(k):
        try:
            v = int(n.get(k))
        except (TypeError, ValueError):
            return None
        return v if v > 0 else None
    vm_cap, vcpu_cap = _cap("max_vm"), _cap("max_vcpu")
    if vm_cap is None and vcpu_cap is None:
        return None
    if vm_cap is not None and vms_en_nodo.get(nid, 0) + 1 + 1 > vm_cap:
        return False
    if vcpu_cap is not None and cores_usados.get(nid, 0) + cores_vm + 20 > vcpu_cap:
        return False
    return True


def permitidos(n):
    """proxmox_nodes.allowedServerTypes: None = sin restriccion; lista = solo
    esos planes; cualquier otra cosa = ninguno."""
    raw = n.get("allowedServerTypes")
    if raw is None:
        return None
    if not isinstance(raw, (list, tuple)):
        return frozenset()
    return frozenset(str(x).strip() for x in raw if isinstance(x, str) and str(x).strip())


def cpu_ok(n, now=None):
    """False si el destino ya esta por encima del umbral de daño de CPU.

    Falla ABIERTO como el defrag: sin medida, o con medida rancia, no bloquea.
    Un dato ausente no puede dejar sin destino a un nodo que se esta llenando."""
    now = time.time() if now is None else now
    if str(n.get("nodeType") or "").strip() == "MT5":
        at, p95 = n.get("cpuProfileAt"), n.get("cpuWeekdayP95Pct")
        try:
            if (at is not None and p95 is not None
                    and 0 <= now - float(at) <= 48 * 3600
                    and float(p95) >= MT_WEEKDAY_P95_MAX):
                return False
        except (TypeError, ValueError):
            pass
    ms = n.get("cpuContentionMsS")
    if ms is None:
        return True
    at = n.get("cpuContentionAt")
    try:
        if at is not None and (now - float(at)) / 3600.0 > CPU_MAX_AGE_H:
            return True
        return float(ms) <= CPU_MAX_MS
    except (TypeError, ValueError):
        return True


def elige_destino(nid_origen, vmid, db, reservado):
    """Mismo criterio que el defrag: mismo TIPO de nodo (nodeType, nunca el
    nombre), plan admitido por el destino (allowedServerTypes), CPU compatible
    con la de la VM, gate de disco, sin daño de CPU (cpu_ok) y holgura de cores. Se prefiere el pool MAS
    VACIO — el objetivo es repartir presion, no compactar. `reservado`
    descuenta lo ya prometido a destinos en esta tanda, porque zpoolCapPct solo
    se refresca una vez al dia (06:00 UTC) y sin eso las seis migraciones irian
    todas al mismo sitio creyendolo vacio."""
    from google.cloud.firestore_v1 import FieldFilter
    origen = (db.collection("proxmox_nodes").document(nid_origen).get().to_dict() or {})
    modelo = str(origen.get("nodeType") or "").strip()
    if modelo not in ("SQX", "MT5"):
        log("%s no tiene nodeType SQX/MT5 — no elijo destino" % nid_origen)
        return None
    cores_vm = 2
    plan_vm = ""
    for d in db.collection("servers").where(
            filter=FieldFilter("proxmoxId", "==", vmid)).limit(1).stream():
        cores_vm = int((d.to_dict() or {}).get("cores") or 2)
        plan_vm = str((d.to_dict() or {}).get("serverType") or "")
    cpu_vm = cpu_de_vm(nid_origen, vmid)
    firma_origen = firma_cpu(nid_origen)
    if not cpu_vm or not firma_origen:
        log("vm%d: no puedo leer su cpu (%r) o la del origen (%r) — no se mueve"
            % (vmid, cpu_vm, firma_origen))
        return None
    capped_ok = ((db.collection("config").document("defrag").get().to_dict() or {})
                 .get("cappedDestEnabled") is True)
    usados = {}
    vms_en_nodo = {}
    for d in db.collection("servers").select(["nodeId", "cores"]).stream():
        s = d.to_dict() or {}
        if s.get("nodeId"):
            usados[s["nodeId"]] = usados.get(s["nodeId"], 0) + int(s.get("cores") or 2)
            vms_en_nodo[s["nodeId"]] = vms_en_nodo.get(s["nodeId"], 0) + 1
    mejor = None
    for nd in db.collection("proxmox_nodes").stream():
        n = nd.to_dict() or {}
        if str(n.get("nodeType") or "").strip() != modelo or nd.id == nid_origen:
            continue
        if n.get("frozen") or str(n.get("status") or "").strip():
            continue
        lista = permitidos(n)
        if lista is not None and plan_vm not in lista:
            continue
        # nunca mezclar: MT solo mt/mt-plus, SQX solo vps-*
        if not plan_vm.startswith("mt" if modelo == "MT5" else "vps-"):
            continue
        pct = n.get("zpoolCapPct")
        if pct is None:
            continue
        pct = float(pct) + reservado.get(nd.id, 0.0)
        if pct >= DISK_REAL_MAX_PCT:
            continue
        tope = holgura_tope(n, nd.id, vms_en_nodo, usados, cores_vm)
        # Un nodo con tope (Kademar) solo recibe con el MISMO consentimiento que
        # el defrag: config/defrag.cappedDestEnabled=true (Iván 25/11: no se
        # mueve ningun cliente existente a Kademar sin decidirlo).
        if tope is not None and not capped_ok:
            continue
        if tope is False:
            continue
        # max_cores sigue mandando si el nodo lo tiene; sin el, solo vale un tope.
        mc = int(n.get("max_cores") or 0)
        if (mc > 0 or tope is None) and mc - usados.get(nd.id, 0) - cores_vm < 0:
            continue
        if not cpu_ok(n):
            continue
        if mejor is not None and pct >= mejor[1]:
            continue
        # la CPU se comprueba al final: es la unica condicion que cuesta un SSH
        if not cpu_permite(cpu_vm, firma_origen, firma_cpu(nd.id)):
            continue
        mejor = (nd.id, pct, float(n.get("zpoolMainPoolSizeGb") or 0))
    return mejor


def main():
    p = argparse.ArgumentParser(description="Saca VMs de un nodo lleno hasta el objetivo.")
    p.add_argument("nodo")
    p.add_argument("--objetivo", type=float, default=70.0,
                   help="ocupacion a la que se quiere dejar el pool (por defecto 70)")
    p.add_argument("--max", type=int, default=10, help="tope de VMs a mover")
    p.add_argument("--ejecutar", action="store_true",
                   help="mueve de verdad; sin esto solo enseña el plan")
    a = p.parse_args()

    if a.nodo not in json.load(open(NODES_FILE)):
        log("no conozco el nodo %s" % a.nodo)
        return 2
    if a.ejecutar and hay_defrag():
        log("defrag o lote de migracion en curso — no toco nada")
        return 1

    pct, alloc, size = pool(a.nodo)
    if pct is None:
        log("no puedo leer el pool de %s" % a.nodo)
        return 2
    gb = 1024.0 ** 3
    log("%s al %.0f%% (%.0f/%.0f GB), objetivo %.0f%%" %
        (a.nodo, pct, alloc / gb, size / gb, a.objetivo))
    if pct <= a.objetivo:
        log("ya esta por debajo del objetivo — nada que hacer")
        return 0

    sacar = (alloc - size * a.objetivo / 100.0) / gb
    uso = uso_real(a.nodo)
    if not uso:
        log("no puedo leer el uso real de los zvols — abandono")
        return 2
    # De mayor a menor uso REAL: asi se molesta a los MENOS clientes posibles
    # para liberar los mismos GB.
    cola = sorted(uso.items(), key=lambda x: -x[1])
    plan, acum = [], 0.0
    for vmid, g in cola:
        if acum >= sacar or len(plan) >= a.max:
            break
        plan.append((vmid, g))
        acum += g
    log("hay que sacar %.0f GB; plan de %d VM(s) que liberan %.0f GB:" %
        (sacar, len(plan), acum))
    for vmid, g in plan:
        log("   vm%-6d %6.1f GB" % (vmid, g))
    if acum < sacar:
        log("AVISO: con el tope de %d VMs no se llega al objetivo (faltan %.0f GB)"
            % (a.max, sacar - acum))

    if not a.ejecutar:
        log("modo PLAN — no se ha tocado nada. Repite con --ejecutar para moverlas.")
        return 0

    db = firestore()
    reservado = {}
    for vmid, g in plan:
        dest = elige_destino(a.nodo, vmid, db, reservado)
        if not dest:
            log("vm%d: ningun destino pasa el gate y tiene cores — paro aqui" % vmid)
            return 1
        # migrate_vm.sh quiere el NUMERO del nodo, no su id: pasarle
        # "0000198-AX102-1" entero lo rechaza con "NEW_NODE_ID must be a
        # non-negative integer" (visto el 21-08 con la vm1139).
        num = str(int(dest[0].split("-")[0]))
        log("moviendo vm%d (%.0f GB) -> %s (n.%s, destino al %.0f%%)" %
            (vmid, g, dest[0], num, dest[1]))
        r = subprocess.run(["/root/migrate_vm.sh", str(vmid), num],
                           capture_output=True, text=True, timeout=7200)
        if r.returncode != 0:
            log("vm%d -> %s : FALLO rc=%d" % (vmid, dest[0], r.returncode))
            log("  ultimas lineas: %s" %
                " | ".join((r.stdout + r.stderr).strip().split("\n")[-3:])[:300])
            # 87 = ya está en el destino, con un corte largo o sin medir; 88 = no se
            # sabe dónde corre: no tocar. El código sale tal cual para no perderlo.
            return r.returncode if r.returncode in (87, 88) else 1
        log("vm%d -> %s : OK" % (vmid, dest[0]))
        if dest[2]:
            reservado[dest[0]] = reservado.get(dest[0], 0.0) + 100.0 * g / dest[2]
        pct, alloc, size = pool(a.nodo)
        if pct is None:
            log("no puedo remedir el pool — paro por prudencia")
            return 1
        log("%s ahora al %.0f%%" % (a.nodo, pct))
        if pct <= a.objetivo:
            log("OBJETIVO ALCANZADO")
            return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
