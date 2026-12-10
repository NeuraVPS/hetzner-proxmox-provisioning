#!/usr/bin/env python3
#NEGVER=1
"""neuravps-egresscheck — ¿llegan los invitados a Internet? (lado sonda, corre en cada BASE).

POR QUE EXISTE
Toda la vigilancia de la flota pregunta lo mismo: "¿llego YO a la maquina?"
conncheck sondea el forward RDP/SMB, node_liveness el sshd del nodo, el
failover watchdog las IPs de las bases. Nadie preguntaba lo contrario.

Y esa es justo la averia que tuvimos: al perderse el clamp MSS de los nodos, el
RDP seguia entrando —el cliente accedia a su VPS, y nuestras sondas tambien—
pero desde dentro SQX no podia descargar datos ni validar licencia. Cuatro
semaforos en verde durante dias mientras el cliente veia "cannot connect to
internet", porque no habia ningun sitio donde eso pudiera aparecer.

`node_health` gano despues un contador de reglas maxseg, pero eso comprueba la
CONFIGURACION de esa causa concreta. Esto comprueba el COMPORTAMIENTO, y por
tanto tambien las causas que aun no conocemos.

LAS CUATRO DECISIONES QUE LO HACEN UTIL EN VEZ DE RUIDO

1. Se ejecuta DENTRO del invitado. El camino real es invitado -> nodo -> tunel
   -> base -> Internet. Una sonda que arranque en el nodo o en la base se salta
   hops, y son justo los hops donde se rompio.

2. Se ejecuta por el AGENTE (virtio-serial), no por SSH al invitado. El canal
   de control NO debe compartir el modo de fallo que se esta midiendo: si la
   red del invitado esta rota, un canal que dependa de esa red no da un
   diagnostico, da un silencio. El agente va por puerto serie virtual y llega
   igual con la red muerta. Sin agente = NO MEDIBLE, que no es lo mismo que
   fallo (y se cuenta aparte, ver COBERTURA).

3. Se transfieren BYTES DE VERDAD, no un ping. Esto es lo que no es obvio:
   durante el corte, un ping y un handshake TCP pasaban tan ricamente. Solo
   fallaban los paquetes grandes. Una sonda de "¿abre el puerto?" habria dado
   verde durante toda la averia. Se bajan 32 KB (~23 segmentos a tamaño
   completo), que es lo que obliga al camino a mover MTU llena.

4. La alerta distingue LO NUESTRO de lo del cliente por el TAMAÑO, no por el
   numero de VMs. Se bajan dos cosas: 1 KB (cabe en un segmento) y 32 KB (no).

     1 KB va y 32 KB no  -> el camino esta roto. Un firewall de cliente no
                            puede producir eso: bloquea los dos o ninguno.
                            Es NUESTRO, y basta UNA VM para alertar.
     van los dos pero
     tardando segundos   -> el MISMO camino roto, cuando el destino sabe
                            sortearlo retransmitiendo. Tambien NUESTRO. Sin
                            esta firma la sonda daba VERDE con el clamp
                            quitado: comprobado en produccion el 18-08-2026.
     fallan los dos      -> ambiguo (puede ser el cliente cerrandose el
                            firewall). Se exigen >=2 VMs del mismo nodo.

   Esto importa mas de lo que parece: 115 de los 217 nodos con VMs tienen UNA
   SOLA VM —son los VPS-E, dedicados, el plan mas caro— y con una regla de
   ">=2 VMs fallando" no habrian podido disparar una alerta jamas. El tamaño
   es lo que los devuelve al radar.

   Si falla media flota se presenta UN solo doc global en vez de 227.

EL CONTROL, QUE ES LO QUE EVITA LA FALSA ALARMA
El destino es de un tercero (ajax.googleapis.com, un fichero estatico del que se
pide un `Range` de 32 KB o de 1 KB; existe por v4 y v6). Si el destino se cae,
la flota entera "fallaria" a la vez. Por eso la BASE se descarga lo mismo antes
de empezar, POR CADA PILA:
  - si ninguna pila baja nada, el destino esta caido: se aborta sin escribir;
  - si a la base le CONTESTAN otra cosa por una pila (4xx/5xx, cuerpo corto),
    el destino nos esta rechazando por ahi: esa pila no se juzga en la pasada.
Y lo mismo en cada invitado: una respuesta COMPLETA (curl rc 0) que no es la
pedida es `destino` (bloqueado/no valido), nunca un fallo de salida. El
10-12-2026 speed.cloudflare.com/__down (el destino anterior) devolvio 403 con
~4,7 KB solo para 32 KB y solo por la IPv6 de Helsinki: 1 KB OK + "32 KB no" se
leyo como `mtu` y salieron 36 correos de averias que no existian.

COBERTURA
Si el agente muere en muchas VMs, la sonda mediria cada vez menos y seguiria
diciendo "verde" — el fallo silencioso mas caro de todos. Por eso cada pasada
registra cuantas midio y cuantas no pudo, y el resumen lo dice siempre.

Kill-switch `config/egresscheck` {enabled, dryRun, vmsPorNodo}: doc ausente o
enabled!=true = APAGADO (sistema nuevo, falla cerrado).

IP DE SALIDA (pools de IPv4 por VM, 2026-09)
Con `config/egressPools.enabled`, cada VM tiene un PAR de IPv4 de salida
(`servers.egressIpv4`) y las bases la sacan por la de su region. La misma pasada
pregunta tambien a Cloudflare con que IPv4 LLEGA el invitado
(`/cdn-cgi/trace`, una peticion mas, ~0,1 s) y la compara con su par:
  propia   la de su region                     -> bien
  del_par  la otra de su par                   -> bien (failover o bloque moviendose)
  general  la IP principal de una base         -> alerta si los dos bloques estan
                                                  concedidos (el mapa no la lleva)
  ajena    ninguna de las anteriores           -> alerta siempre
Las VMs canario se sondean SIEMPRE, ademas del muestreo. Se presenta UN doc por
region (`EGRESSIP-<region>`, kind `egress_ip`). `config/egresscheck.verificarIpSalida`
= false lo apaga.

IP DEDICADA MT (config/egressDedicated, 2026-12)
Una VM con `servers.egressDedicatedIpv4` activa (enabled y fleetWide o canario)
sale por SU IP dedicada, por delante del par compartido:
  propia     la dedicada de su region            -> bien
  del_par    la dedicada de la otra region       -> bien (failover)
  compartida una de su par compartido            -> bien mientras el bloque
                                                    dedicado esta revocado; ALERTA
                                                    si los dos bloques dedicados
                                                    estan concedidos (la base no
                                                    aplica la IP que el cliente paga)
  general / ajena                                -> como arriba (general alerta si
                                                    algun juego de bloques esta concedido)
Sus canarios se sondean SIEMPRE, igual que los de los pools.
Desde la revision Codex r2 (02/12):
- Se juzga por ENRUTADO REAL, no por booleanos: con el activeServerIp de cada bloque
  y la MAIN_IPV4 de esta base. Si algun bloque dedicado pasa por esta base (el propio,
  o el de la otra region como reserva cruzada), salir por el par compartido o por la
  general es fallo. Si no pasa ninguno, el par compartido es la salida legitima.
- Solo cuenta como dedicada lo que el ledger respalda: ranura `assigned`, mismo
  servidor, vmid, pedido y par, y doc sin deletionStatus. Una ranura en liberacion
  (tambien la reservada para un cambio de instancia) se juzga como VM SIN dedicada:
  si sale por ella, alerta. Si esta base es duena y aun no acuso `applied` del
  binding vigente, la VM esta «activandose» y no se juzga... durante
  DED_ACTIVANDOSE_MAX_S (15 min por defecto, desde `boundAt`); pasado ese plazo es
  una averia y entra en la incidencia `EGRESSIP` (Codex r2 #10 resto).
- Si la incidencia `EGRESSIP` ya esta abierta, las VMs afectadas NUEVAS se AÑADEN a
  la lista que hay que remedir para cerrarla (antes solo se tocaba lastSeenAt).
- Giro de muestreo sobre horas desde epoch x vmsPorNodo: todo el nodo en
  ceil(N/vmsPorNodo) horas, sin repetirse cada dia.
- Una incidencia `EGRESSIP` solo se cierra cuando esta pasada REMIDE correctas a las
  VMs afectadas que siguen encendidas. Esas VMs se sondean SIEMPRE mientras siga
  abierta.

Reparto: cada base sondea los nodos de SU region (b0=Falkenstein,
b1=Helsinki). Que una base caida deje su region sin sondear no es un hueco:
eso ya lo alerta el failover watchdog, y mucho antes.
"""
import base64
import json
import os
import secrets
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

CREDS = os.environ.get("FIREBASE_CREDENTIALS_FILE", "/etc/firebase-credentials.json")
NODES_FILE = os.environ.get("PVE_NODES_FILE", "/var/lib/base-nat/pve_nodes.json")

# Region que sonda cada base (constantes de topologia; ver memoria dual-region).
REGION_DE_BASE = {
    "0000000-BASE": "falkenstein",
    "0000001-BASE": "helsinki",
}

# Los dos tamaños son el corazon del diagnostico, no una optimizacion:
#   GRANDE 32 KB -> ~23 segmentos a tamaño completo. Obliga al camino a mover
#                   MTU llena, que es donde se rompio.
#   PEQUEÑO 1 KB -> cabe en UN segmento. Pasa por caminos donde el grande se
#                   atraganta, y es lo que separa "camino roto" (nuestro) de
#                   "bloqueado" (del cliente).
BYTES = 32768
BYTES_MIN = 1024
# ⚠️ EL RELOJ ES PARTE DEL VEREDICTO, no un adorno.
# Medido el 18-08-2026 quitando la tabla del clamp en un nodo sin clientes: las
# descargas SEGUIAN entregandose (200 y los bytes enteros) pero tardaban 6,5 s
# en vez de 0,06 s — el backoff de retransmision 1+2+4 que describe nvx-mss.sh.
# Cloudflare sortea muy bien los caminos con la PMTU rota y acaba sirviendo;
# api.strategyquant.com, que es lo que usa el cliente, se quedaba en 000 a los
# 25 s. O sea: mirando solo codigo y bytes, la sonda daba VERDE con la averia
# puesta. Con 1 KB por un camino sano se esta en centesimas desde cualquier
# sitio de Europa, asi que 3 s no es "lento": es un camino retransmitiendo.
UMBRAL_LENTO = 3.0
# Por debajo de esto, los 32 KB demuestran que el camino esta sano y un 1 KB
# lento se descarta como ruido de establecimiento de conexion. 1 s es holgado:
# las medidas buenas de la flota van en centesimas (0,06-0,25 s), asi que aqui
# solo cabe algo que de verdad volo.
GRANDE_SANO_S = 1.0
# Por encima de esta CPU en el invitado, un veredicto `lento` NO se cree: no se
# puede separar una red lenta de un `curl` que no llega a ejecutarse a tiempo.
# 90% y no 100% porque un invitado exprimido oscila. `mtu` SIGUE valiendo por
# encima de este umbral: ninguna carga de CPU puede hacer que 1 KB pase y 32 KB
# no — esa firma sigue siendo infalsificable.
CPU_INVITADO_SATURADO = 90
# Se lee de `config/egresscheck.umbralLentoS` si esta puesto. No es un capricho:
# el backoff de retransmision de TCP va en pasos de ~1 s, 3 s y 7 s, asi que un
# umbral de 3 s puede pillar DOS paquetes perdidos —ruido normal de red— ademas
# del camino roto. Lo sano medido va de 0,02 a 0,28 s y lo roto de 6,45 a 6,55,
# asi que hay sitio de sobra para subirlo; pero subirlo A OJO seria cambiar un
# numero por otro sin evidencia. Por eso primero se GUARDA LA MEDIDA (ver
# `analiza`) y se decide con ella.
# El MISMO fichero para los dos tamaños, pidiendo solo los primeros N bytes
# (`curl -r`): version fijada, inmutable, servido por v4 y v6 y pensado para
# millones de descargas, no un endpoint de test de velocidad con limite.
NOMBRE_DNS = "ajax.googleapis.com"
URL = f"https://{NOMBRE_DNS}/ajax/libs/jquery/3.7.1/jquery.min.js"
RANGO = f"0-{BYTES - 1}"
RANGO_MIN = f"0-{BYTES_MIN - 1}"
PILAS = ("v4", "v6")

VMS_POR_NODO = 2
WORKERS = 24
AGENTE_TIMEOUT = 60
REPROBE_DELAY_S = 45
# Por encima de esto la culpa no es de los nodos: es nuestra o del destino, y
# se presenta UN doc global. 227 correos por una averia unica ya nos paso.
GLOBAL_PCT = 30.0
DEDUPE_OPEN_H = 6
DEDUPE_ALERT_H = 24
# Una dedicada «activandose» (ranura assigned, esta base duena y sin su acuse
# `applied`) mas de este tiempo desde `boundAt` es una averia, no una espera.
DED_ACTIVANDOSE_MAX_S = int(os.environ.get("DED_ACTIVANDOSE_MAX_S", "900"))
# Tope de VMs que guarda una incidencia de IP (todas se remiden hasta cerrarla).
AFECTADAS_TOPE = 100

# --- ANTI-RUIDO de 'lento' (medido el 13-09-2026) -----------------------
# Tres pasadas de b1 seguidas (09:47/10:47/12:47 UTC) marcaron "certeza alta"
# con nodos DISTINTOS cada vez a partir de UNA sola descarga de 32 KB por UNA
# sola pata (v4 o v6): 2-4 s, mientras el 1 KB de la misma pata y la otra pata
# iban finas. Los tres se resolvieron solos en la pasada siguiente y b1 tenia
# el uplink al 0,16% de uso — no era congestion, era ruido de establecimiento
# de conexion (un SYN perdido cuesta 1-2 s de reintento TCP, y eso solo ya
# roza el umbral). El caso REAL del clamp perdido, en cambio, entregaba 6,45-
# 6,55 s de forma REPETIDA: no hace falta perder sensibilidad para dejar de
# fiarse de UNA medida.
#
# Dos filtros, uno detras de otro, y los dos son necesarios por separado:
#
#  1. REINTENTO EN LA MISMA PASADA. Un 'lento' de la ronda 1 no se acepta a la
#     primera: se remide la MISMA VM dos veces mas, unos segundos aparte (no
#     los REPROBE_DELAY_S=45s de la ronda 2 general, que busca otra cosa: un
#     reinicio del invitado o un pico que ya paso). Se necesita MAYORIA
#     (2 de 3) para que siga contando como 'lento'. Un 'mtu' en cualquier
#     reintento manda: es la firma infalsificable y no necesita mayoria.
#
#  2. CONFIRMACION ENTRE PASADAS para una sola VM. Con >=2 VMs del mismo nodo
#     lentas en la MISMA pasada ya se corroboran solas (bastante improbable
#     que dos VMs distintas compartan el mismo SYN perdido) y se alerta ya.
#     Con una sola VM, el 22-08 y el 13-09 demostraron que hasta un `curl`
#     tres veces seguidas puede pillar el mismo hipo de unos segundos si el
#     hipo dura mas que el hueco entre reintentos. Asi que no se alerta a la
#     primera: se anota en `egress_lento_watch` (coleccion aparte, NO dispara
#     el trigger de correo) y solo se convierte en aviso si el MISMO nodo
#     vuelve a salir 'lento' de una sola VM en la pasada siguiente. Una averia
#     de verdad (clamp perdido, tunel caido) sigue lenta hora tras hora; un
#     hipo de red no.
#
# `mtu` y `cortado` (>=2 VMs) NO pasan por ninguno de los dos filtros: son las
# firmas que YA exigian evidencia fuerte (infalsificable, o >=2 VMs) y deben
# seguir alertando a la primera, tal como pide el diseño.
REINTENTOS_LENTO = 2                # medidas extra tras la primera, no la sustituyen
REINTENTOS_LENTO_DELAY_S = 6        # "unos segundos", no los 45s de la ronda 2
LENTO_MAYORIA = 2                   # de 3 medidas (1+REINTENTOS_LENTO), hacen falta 2
LENTO_WATCH_COLL = "egress_lento_watch"
# Cada base pasa una vez por hora; 3h cubre una pasada perdida sin arrastrar
# para siempre un hipo de hace una semana.
LENTO_WATCH_TTL_H = 3.0


def log(msg: str) -> None:
    print(f"egresscheck: {msg}", flush=True)


# --- la sonda que corre DENTRO del invitado -----------------------------------
# Sale por las dos pilas a proposito. Los invitados son IPv6 nativos (modelo
# IDENT) y su IPv4 pasa por el NAT de la base: son dos caminos distintos que se
# rompen por motivos distintos, y saber CUAL fallo es medio diagnostico hecho.
# Se pide tambien el codigo de salida de curl porque distingue lo importante:
# 28 (timeout con la conexion hecha) es la firma del MSS roto, mientras que 7
# (no conecta) apunta a ruta o firewall.
_W = "-w '%{http_code}/%{size_download}/%{time_total}'"
URL_TRACE = "https://speed.cloudflare.com/cdn-cgi/trace"
# Las IPs principales de las bases: si un invitado con pool activo llega con una
# de estas, el mapa de la base no lo lleva. Sobrescribible sin desplegar codigo.
BASES_IPV4 = {x.strip() for x in os.environ.get(
    "EGRESS_BASE_IPV4S", "116.202.118.221,95.216.102.179").split(",") if x.strip()}
REGION_POOL = {"helsinki": "hel", "falkenstein": "fsn"}
_PS = (
    "$ErrorActionPreference='SilentlyContinue';"
    "$ag=curl.exe -4 -s -o NUL --max-time 25 -r " + RANGO + " " + _W + " '" + URL + "';$rag=$LASTEXITCODE;"
    "$ap=curl.exe -4 -s -o NUL --max-time 15 -r " + RANGO_MIN + " " + _W + " '" + URL + "';$rap=$LASTEXITCODE;"
    "$bg=curl.exe -6 -s -o NUL --max-time 25 -r " + RANGO + " " + _W + " '" + URL + "';$rbg=$LASTEXITCODE;"
    "$bp=curl.exe -6 -s -o NUL --max-time 15 -r " + RANGO_MIN + " " + _W + " '" + URL + "';$rbp=$LASTEXITCODE;"
    # Con que IPv4 llega el invitado a Internet (pools de salida por VM).
    "$tr=(curl.exe -4 -s --max-time 10 '" + URL_TRACE + "') -join ' ';"
    "$ip4=([regex]::Match([string]$tr,'(?:^|\\s)ip=([0-9.]+)')).Groups[1].Value;"
    "if(-not $ip4){$ip4='NA'};"
    "$d=try{(Resolve-DnsName " + NOMBRE_DNS + " -Type A -EA Stop|"
    "Select-Object -First 1).IPAddress}catch{'FALLO'};"
    # ⚠️ LA CPU DEL INVITADO ES PARTE DE LA MEDIDA, no un extra.
    # Este curl corre DENTRO del invitado, asi que un invitado con la CPU al
    # tope hace que se planifique tarde y el reloj marque segundos que NO son
    # de red. Paso el 2026-08-21 con la vm587: alerta de 'salida rota' cuando
    # lo que habia era StrategyQuant llevando 2.303 HORAS de CPU al 100% — o
    # sea, el cliente usando el servidor exactamente para lo que lo compro.
    # Sin este dato, la sonda no puede distinguir una red lenta de un invitado
    # ocupado, y confundirlas convierte a cada cliente que exprime su VPS en
    # una falsa alarma.
    "$cpu=try{[int](Get-CimInstance Win32_Processor -EA Stop|"
    "Measure-Object LoadPercentage -Average).Average}catch{-1};"
    "'v4g='+$ag+'/'+$rag+' v4p='+$ap+'/'+$rap+"
    "' v6g='+$bg+'/'+$rbg+' v6p='+$bp+'/'+$rbp+' dns='+$d+' cpu='+$cpu+' ip4='+$ip4"
)


def _enc(ps: str) -> str:
    return base64.b64encode(ps.encode("utf-16-le")).decode()


# --- Solo vale la salida que trae NUESTRO nonce --------------------------------
# qemu-ga guarda el resultado de cada proceso terminado hasta que alguien lo pide
# por PID, y Windows reutiliza PID a menudo: `exec-status <pid>` puede devolver
# primero la entrada vieja de OTRO proceso (medido en la vm749 el 04/10/2026: una
# sonda `Write-Error` recibio el texto del script SMB con exit 0). `qm guest
# exec` sincrono se queda con esa primera respuesta. Por eso se lanza con
# `--synchronous 0`, el nodo sondea ESE PID hasta ver `NV-RUN-<nonce>` (una
# entrada ajena se descarta y se vuelve a preguntar, sin relanzar nada; a la
# tercera se deja) y aqui solo se acepta la salida que lo trae. Mismo patron que
# functions/guest_run_nonce.py (PR #517). Este bloque es identico en
# neuravps-egresscheck.py, mt_portable_optout_sweep.py y vmtool.py.
NV_RUN, NV_END = "NV-RUN-", "NV-END-"
NV_MAX_AJENOS = 3
NV_SEP = "@@NV-AJENO@@"


def nv_marca(ps: str, nonce: str) -> str:
    """El script con el nonce como primera linea de stdout y otra al final.
    La cola repite lo que powershell.exe hace con la ultima sentencia, asi que
    el codigo de salida no cambia; un `exit N` explicito se salta la cola."""
    return (f"'{NV_RUN}{nonce}';{ps}\n"
            f";$nvok=$?;'{NV_END}{nonce}';if(-not $nvok){{exit 1}}")


def nv_lee(salida: str, nonce: str):
    """(propia, salida sin marcas). Propia = la primera linea es nuestro nonce."""
    cuerpo = (salida or "").lstrip("\ufeff \t\r\n")
    primera, _, resto = cuerpo.partition("\n")
    if primera.strip() != NV_RUN + nonce:
        return False, salida or ""
    fin = resto.rfind(NV_END + nonce)
    if fin >= 0 and not resto[fin + len(NV_END + nonce):].strip():
        resto = resto[:fin]
    return True, resto


def nv_orden_nodo(vmid, timeout: int, nonce: str, argv: str) -> str:
    """Lo que se ejecuta EN EL NODO: lanza `argv` en el invitado y sondea su PID
    hasta el resultado con nuestro nonce. Imprime cada resultado terminado,
    separados por NV_SEP; si no hay PID, lo que dijo `qm`; si vence el plazo,
    `{"pid": N}` como el `qm guest exec` sincrono."""
    return (
        f"o=$(qm guest exec {vmid} --synchronous 0 -- {argv} 2>&1); "
        "p=$(printf '%s' \"$o\" | tr -d ' \\r\\n' | sed -n 's/.*\"pid\":\\([0-9][0-9]*\\).*/\\1/p'); "
        "if [ -z \"$p\" ]; then printf '%s\\n' \"$o\"; exit 0; fi; "
        f"f=0; e=$(( $(date +%s) + {int(timeout)} )); "
        "while [ \"$(date +%s)\" -lt \"$e\" ]; do "
        f"s=$(qm guest exec-status {vmid} \"$p\" 2>&1) || {{ printf '%s\\n' \"$s\"; exit 0; }}; "
        "case \"$(printf '%s' \"$s\" | tr -d ' \\r\\n')\" in *'\"exited\":1'*) "
        "printf '%s\\n' \"$s\"; "
        f"case \"$s\" in *'{NV_RUN}{nonce}'*) exit 0;; esac; "
        f"f=$((f+1)); [ \"$f\" -ge {NV_MAX_AJENOS} ] && exit 0; "
        f"printf '%s\\n' '{NV_SEP}'; continue;; esac; "
        "sleep 1; done; "
        "printf '{\"pid\":%s}\\n' \"$p\""
    )


def nv_resultado(stdout: str, nonce: str):
    """('propio', estado) con `out-data` ya sin marcas, ('ajeno', None) si solo
    llegaron resultados de otros procesos, o ('sin_resultado', None)."""
    ajenos = 0
    for trozo in (stdout or "").split(NV_SEP):
        trozo = trozo.strip()
        if '"exited"' not in trozo:
            continue
        try:
            d = json.loads(trozo)
        except ValueError:
            continue
        if not isinstance(d, dict) or not d.get("exited"):
            continue
        propia, texto = nv_lee(d.get("out-data") or "", nonce)
        if propia:
            return "propio", dict(d, **{"out-data": texto})
        ajenos += 1
    return ("ajeno" if ajenos else "sin_resultado"), None


NV_AJENO_MSG = "resultado ajeno: qemu-ga devolvio el de otro proceso con el mismo PID"


def por_agente(node_ip: str, vmid: int):
    """(ok, salida) ejecutando PowerShell por el agente. ok=False = no medible."""
    nonce = secrets.token_hex(16)
    orden = nv_orden_nodo(vmid, AGENTE_TIMEOUT, nonce,
                          f"powershell.exe -NoProfile -EncodedCommand {_enc(nv_marca(_PS, nonce))}")
    try:
        r = subprocess.run(
            ["ssh", "-n", "-o", "ConnectTimeout=10", "-o", "StrictHostKeyChecking=no",
             "-o", "BatchMode=yes", f"root@{node_ip}", orden],
            capture_output=True, text=True, errors="replace", timeout=AGENTE_TIMEOUT + 30)
    except (subprocess.TimeoutExpired, OSError) as e:
        return False, f"ssh/{type(e).__name__}"
    estado, d = nv_resultado(r.stdout, nonce)
    if estado == "propio":
        return True, (d.get("out-data") or d.get("err-data") or "").strip()
    if estado == "ajeno":
        return False, NV_AJENO_MSG
    s = (r.stdout or "").strip()
    return False, " ".join((s + " " + (r.stderr or "")).split())[:100]


def _descarga(campo: str, esperados: int):
    """(ok, motivo, segundos) de UNA descarga."""
    try:
        http, bytes_, t, rc = campo.split("/")
        http, bytes_, rc, t = int(http), int(bytes_), int(rc), float(t)
    except (ValueError, AttributeError):
        return False, "ilegible", 0.0
    if http in (200, 206) and bytes_ >= esperados and rc == 0:
        return True, "", t
    # curl rc 0 = la respuesta llego ENTERA. Si no es la pedida (403, 429, 5xx,
    # redireccion, cuerpo corto), el camino la ha entregado: quien falla es el
    # destino. Un camino roto no acaba nunca en rc 0.
    if rc == 0 and http > 0:
        return False, "destino", t
    if rc == 28:
        return False, ("truncado" if bytes_ > 0 else "timeout"), t
    if rc == 7 or http == 0:
        return False, "sin_conexion", t
    return False, f"curl{rc}", t


def veredicto_pila(grande: str, pequeno: str):
    """'ok' | 'mtu' | 'lento' | 'cortado' | 'raro' | 'destino'  para una pila.

    Aqui vive todo el diagnostico, y son TRES firmas distintas de lo mismo:

      mtu    el pequeño pasa y el grande no. Un cliente no puede fabricar eso:
             un firewall bloquea los dos tamaños o ninguno.
      lento  las dos entregan, pero tardando segundos. Es el mismo camino roto
             cuando el destino sabe sortearlo a base de retransmitir. Sin esta
             firma la sonda daba VERDE con el clamp quitado (medido).
      cortado  no pasa nada de nada. Ambiguo: puede ser el cliente.
      destino  el destino contesto otra cosa (4xx/5xx, cuerpo corto): esta pila
               no se ha podido medir. No es un fallo de salida.

    Las dos primeras señalan a nuestro lado sin ambiguedad y bastan por si
    solas para alertar, incluso en un nodo de una sola VM.
    """
    og, mg, tg = _descarga(grande, BYTES)
    op, mp, tp = _descarga(pequeno, BYTES_MIN)
    if not og and "destino" in (mg, mp):
        return "destino"
    if og and mp == "destino":
        # los 32 KB llegaron: el camino esta probado, solo cuenta su reloj
        return "lento" if tg > UMBRAL_LENTO else "ok"
    if og and op:
        # Un 1 KB no tarda segundos por un camino sano: si ESE va lento suele
        # ser retransmision y no ancho de banda, y por eso cuenta.
        #
        # PERO solo cuenta si el grande no lo desmiente. El 22-08-2026 el
        # 0000045 alerto con v6p=3.026s y v6g=0.123s: 32 KB por el MISMO camino
        # y en la MISMA pasada, 32 veces mas paquetes, 25 veces mas rapido. Si
        # el camino retransmitiera, el grande sufriria mas que el pequeño, no
        # menos. Esos 3,026 s son un SYN perdido (1 s + 2 s de reintento TCP da
        # casi el numero exacto), o sea establecimiento de conexion, no red
        # rota. Re-sondeado seis veces: todas limpias, la peor 0,73 s.
        #
        # Un grande RAPIDO es prueba positiva de que el camino esta sano, y una
        # prueba positiva gana a un unico dato malo. No se toca el caso del
        # grande lento: ese sigue alertando solo, que es la firma del clamp.
        if tg > UMBRAL_LENTO:
            return "lento"
        if tp > UMBRAL_LENTO and tg >= GRANDE_SANO_S:
            return "lento"
        return "ok"
    if op and not og:
        return "mtu"       # NUESTRO: el camino no traga paquete lleno
    if not op and not og:
        return "cortado"   # ambiguo: puede ser el firewall del cliente
    return "raro"          # el grande va y el pequeño no: ruido, no se alerta


def analiza(salida: str, excluidas=()):
    """(ok, detalle). detalle['kind'] decide cuanta evidencia hace falta.

    `excluidas`: pilas ("v4"/"v6") por las que el destino rechaza a la propia
    base en esta pasada; se marcan `destino` sin mirar la medida. kind
    `destino` = nada falla pero alguna pila quedo sin medir: no se alerta y
    tampoco sirve para dar por recuperado el nodo."""
    partes = dict(p.split("=", 1) for p in salida.split() if "=" in p)
    v4, v6 = ("destino" if p in excluidas else
              veredicto_pila(partes.get(p + "g", ""), partes.get(p + "p", ""))
              for p in PILAS)
    dns = "ok" if partes.get("dns", "FALLO") != "FALLO" else "FALLO"
    try:
        cpu = int(partes.get("cpu", "-1"))
    except (TypeError, ValueError):
        cpu = -1
    bien = ("ok", "destino")
    ok = (v4 in bien and v6 in bien and dns == "ok")
    # ⚠️ LA MEDIDA VIAJA CON EL VEREDICTO. Sin esto el aviso dice "lento" y no
    # cuanto, que es justo el dato que lo justifica y el unico con el que se
    # puede calibrar el umbral. Paso el 2026-08-20 con la vm773: salto la
    # alerta, se resolvio sola en una hora, y no habia forma de saber si habian
    # sido 3,1 segundos o 25. Son ~90 caracteres; guardarlos no cuesta nada.
    # `mtu` y `lento` mandan sobre `cortado`: son las firmas que señalan
    # inequivocamente a nuestro lado, y una sola VM con ellas ya alerta.
    if "mtu" in (v4, v6):
        kind = "mtu"
    elif "lento" in (v4, v6):
        # Un invitado saturado explica la lentitud sin que la red tenga nada
        # que ver. No se puede afirmar ni descartar: se marca `no_concluyente`
        # y NO cuenta como fallo. Se guarda la CPU para que el aviso lo diga.
        kind = "no_concluyente" if cpu >= CPU_INVITADO_SATURADO else "lento"
        if kind == "no_concluyente":
            ok = True
    elif not ok:
        kind = "cortado"
    else:
        kind = "destino" if "destino" in (v4, v6) else "ok"
    return ok, {"v4": v4, "v6": v6, "dns": dns, "kind": kind,
                "medida": salida, "cpuInvitado": cpu}


def _confirma_lento(node_ip: str, vmid: int, primer_det: dict, *,
                     probe_fn=por_agente, sleep_fn=time.sleep, excluidas=()):
    """(ok, detalle) tras exigir MAYORIA a un veredicto 'lento' de una sola
    medida (ver ANTI-RUIDO arriba). No sustituye la firma 'mtu': si aparece en
    cualquier reintento, gana al momento porque un cliente no puede fabricarla
    y no necesita mayoria."""
    veredictos = [primer_det]
    for _ in range(REINTENTOS_LENTO):
        sleep_fn(REINTENTOS_LENTO_DELAY_S)
        ok_canal, salida = probe_fn(node_ip, vmid)
        if not ok_canal:
            continue  # esta vuelta no cuenta ni a favor ni en contra
        _ok, det = analiza(salida, excluidas) if excluidas else analiza(salida)
        if det.get("kind") == "mtu":
            return False, det
        veredictos.append(det)
    lentos = sum(1 for d in veredictos if d.get("kind") == "lento")
    if lentos >= LENTO_MAYORIA:
        return False, veredictos[-1]
    return True, primer_det  # no confirmado: un hipo de un momento, se descarta


def clasifica_culpables(fallos_por_nodo: dict, medidas_por_nodo: dict):
    """(culpables, lento_pendiente). Pura: no toca Firestore ni el reloj.

    TRES reglas, y la primera es la que salva a los 115 nodos de una sola VM:
      `mtu`     -> el pequeño pasa y el grande no. Un cliente no puede
                   fabricar eso. Basta UNA VM, a la primera.
      `lento`   -> ya paso por la mayoria de 3 en `_confirma_lento`. Con
                   >=2 VMs del mismo nodo se corroboran solas y alerta ya;
                   con UNA sola VM no basta (ver ANTI-RUIDO): vuelve en
                   `lento_pendiente`, y quien llama decide si ya se vio antes
                   en `egress_lento_watch` (confirmacion entre pasadas).
      `cortado` -> ambiguo. Se exigen >=2 VMs fallando del mismo nodo, con
                   >=2 medidas, para no alertar por el cliente que se ha
                   cerrado el firewall.
    """
    culpables = {}
    lento_pendiente = {}
    for nid, v in fallos_por_nodo.items():
        mtu_vms = [x for x in v if (x.get("detalle") or {}).get("kind") == "mtu"]
        lento_vms = [x for x in v if (x.get("detalle") or {}).get("kind") == "lento"]
        if mtu_vms:
            culpables[nid] = {"vms": v, "regla": "mtu", "certeza": "alta"}
        elif len(lento_vms) >= 2:
            culpables[nid] = {"vms": v, "regla": "lento", "certeza": "alta"}
        elif len(lento_vms) == 1:
            lento_pendiente[nid] = v
        elif len(v) >= 2 and len(medidas_por_nodo.get(nid, [])) >= 2:
            culpables[nid] = {"vms": v, "regla": "varias_vms", "certeza": "media"}
    return culpables, lento_pendiente


def lento_confirmado(watch_doc: dict | None, now, ttl_horas: float = LENTO_WATCH_TTL_H) -> bool:
    """True si un 'lento' de una sola VM ya se habia visto en la pasada
    anterior (documento leido de `egress_lento_watch`) y sigue dentro del
    plazo de confirmacion. Pura: decide solo con lo que ya se leyo."""
    return bool(watch_doc and watch_doc.get("createdAt")
                and now - watch_doc["createdAt"] < timedelta(hours=ttl_horas))


def ip_vista(salida: str) -> str | None:
    """La IPv4 con la que Cloudflare vio llegar al invitado, o None."""
    for p in (salida or "").split():
        if p.startswith("ip4="):
            v = p[4:]
            partes = v.split(".")
            if len(partes) == 4 and all(x.isdigit() and int(x) < 256 for x in partes):
                return v
    return None


def pools_activos(raw) -> dict | None:
    """Lo minimo de `config/egressPools` que necesita la sonda, o None si los
    pools no estan encendidos (entonces no hay nada que verificar)."""
    if not isinstance(raw, dict) or raw.get("enabled") is not True:
        return None
    pools = raw.get("pools") if isinstance(raw.get("pools"), dict) else {}
    try:
        canary = {int(v) for v in (raw.get("canaryVmids") or [])}
    except (TypeError, ValueError):
        return None
    return {
        "fleet": raw.get("fleetWide") is True,
        "canary": canary,
        "concedidos": all((pools.get(r) or {}).get("activeServerIp") for r in ("hel", "fsn")),
    }


def dedicada_activa(raw) -> dict | None:
    """Lo minimo de `config/egressDedicated` para la sonda, o None si apagada."""
    if not isinstance(raw, dict) or raw.get("enabled") is not True:
        return None
    pools = raw.get("pools") if isinstance(raw.get("pools"), dict) else {}
    try:
        canary = {int(v) for v in (raw.get("canaryVmids") or [])}
    except (TypeError, ValueError):
        return None
    activos = {r: (str((pools.get(r) or {}).get("activeServerIp") or "").strip() or None)
               for r in ("hel", "fsn")}
    return {
        "fleet": raw.get("fleetWide") is True,
        "canary": canary,
        # A QUE base esta enrutado cada bloque (no un booleano: la sonda tiene
        # que saber si la reserva cruzada pasa por la base que mide).
        "activos": activos,
        "concedidos": {r: bool(activos[r]) for r in ("hel", "fsn")},
    }


def main_ipv4_local() -> str | None:
    """IPv4 principal de ESTA base (MAIN_IPV4 de /etc/default/base-nat)."""
    v = os.environ.get("MAIN_IPV4")
    if not v:
        try:
            with open(os.environ.get("BASE_NAT_DEFAULTS", "/etc/default/base-nat")) as fh:
                for linea in fh:
                    linea = linea.strip()
                    if linea.startswith("MAIN_IPV4="):
                        v = linea.split("=", 1)[1].strip().strip('"').strip("'")
        except OSError:
            v = None
    import ipaddress
    try:
        return str(ipaddress.IPv4Address(str(v or "").strip()))
    except ValueError:
        return None


def esperado_ded(ded_cfg: dict, region: str, main: str | None) -> str | None:
    """Que debe ver una VM de `region` cuya salida pasa por la base `main`:
    "propia" si el bloque de su region esta enrutado a esta base, "del_par" si
    solo lo esta el de la otra region (reserva cruzada), None si ninguno (sale
    por su par compartido, legitimamente)."""
    r = REGION_POOL.get(region, "")
    otra = "fsn" if r == "hel" else "hel"
    act = ded_cfg.get("activos") or {}
    if main and act.get(r) == main:
        return "propia"
    if main and act.get(otra) == main:
        return "del_par"
    return None


def estado_ded(slot, server_id: str, vmid: int, espejo, main: str | None, esperado: str | None) -> str | None:
    """Si una VM con espejo debe juzgarse como dedicada: "activa", "activandose"
    (ranura assigned pero ESTA base, que es duena, aun no acuso aplicar este
    binding) o None (el ledger no la respalda: liberacion, otro servidor u
    otro vmid -> se juzga como una VM sin dedicada). El `bindingId` del espejo
    (para el panel) no se mira: manda el de la ranura."""
    if not isinstance(slot, dict) or not isinstance(espejo, dict):
        return None
    if (slot.get("state") != "assigned" or slot.get("serverId") != server_id
            or slot.get("orderId") != espejo.get("orderId") or slot.get("hel") != espejo.get("hel")
            or slot.get("fsn") != espejo.get("fsn")):
        return None
    try:
        if int(slot.get("vmid")) != int(vmid):
            return None
    except (TypeError, ValueError):
        return None
    if esperado is not None and main:
        applied = slot.get("applied") if isinstance(slot.get("applied"), dict) else {}
        if not slot.get("bindingId") or applied.get(main.replace(".", "-")) != slot.get("bindingId"):
            return "activandose"
    return "activa"


def activacion_vencida(slot, now, max_s: int = None) -> bool:
    """«Activandose» mas de `max_s` segundos desde `boundAt` (o sin `boundAt`
    legible: una ranura sin fecha no puede esperar para siempre)."""
    max_s = DED_ACTIVANDOSE_MAX_S if max_s is None else max_s
    t = (slot or {}).get("boundAt") or (slot or {}).get("assignedAt")
    if t is None or not hasattr(t, "timestamp"):
        return True
    try:
        return (now.timestamp() - t.timestamp()) > max_s
    except (TypeError, ValueError, OverflowError):
        return True


def junta_afectadas(viejas, nuevas, tope: int = AFECTADAS_TOPE):
    """Como `fusiona_afectadas`, pero devuelve (lista, observadas, truncada):
    `observadas` = VMs distintas vistas ANTES de cortar y `truncada` = hubo mas
    que `tope` (las de mas alla del tope no quedan en la lista y no se remiden
    por su vmid; ver `pendientes_de_cierre`)."""
    out, vistos = [], set()
    for x in list(viejas or []) + list(nuevas or []):
        try:
            v = int((x or {}).get("vmid"))
        except (TypeError, ValueError, AttributeError):
            continue
        if v in vistos:
            continue
        vistos.add(v)
        out.append(x)
    return out[:tope], len(out), len(out) > tope


def fusiona_afectadas(viejas, nuevas, tope: int = AFECTADAS_TOPE) -> list:
    """Lista de VMs de una incidencia de IP abierta + las afectadas NUEVAS de
    esta pasada (por vmid, sin duplicar; las de siempre primero). Todas se
    remiden hasta cerrarla: una B detectada con la incidencia de A abierta ya
    no se pierde (Codex r2 #10 resto)."""
    return junta_afectadas(viejas, nuevas, tope)[0]


def actualiza_existente(d: dict, payload: dict, now, ts, open_h: float, alert_h: float):
    """Dedupe de `presenta` sobre un doc que ya existe. Devuelve None si hay
    que recrearlo (y re-disparar el correo) o el dict de update si basta con
    actualizarlo (sin correo nuevo).
    - Una incidencia RESUELTA que reaparece dentro de la ventana anti-spam se
      REABRE (resolvedAt=None, state=open, reopenedAt, reopenCount+1) y se le
      fusionan las VMs afectadas nuevas; el correo sigue sujeto a alertedAt<24 h.
    - `afectadasTruncadas`/`afectadasObservadas`: se superó AFECTADAS_TOPE; el
      cierre exige entonces PASADAS_LIMPIAS_CIERRE pasadas consecutivas sin
      fallos (`pasadasLimpias`, que este fallo pone a 0; ver cierre_ip)."""
    created, alerted = d.get("createdAt"), d.get("alertedAt")
    resuelto = bool(d.get("resolvedAt"))
    fresco = (not resuelto and created and now - created < timedelta(hours=open_h))
    avisado = alerted and now - alerted < timedelta(hours=alert_h)
    if not (fresco or avisado):
        return None
    upd = {"lastSeenAt": ts}
    if resuelto:
        upd.update(state="open", resolvedAt=None, resolvedBy=None, resolution=None,
                   reopenedAt=ts, reopenCount=int(d.get("reopenCount") or 0) + 1)
    if "vmsFuera" in payload:
        # Reabierta: las nuevas primero, para que el tope no las deje fuera.
        a, b = ((payload["vmsFuera"], d.get("vmsFuera")) if resuelto
                else (d.get("vmsFuera"), payload["vmsFuera"]))
        junta, observadas, trunc = junta_afectadas(a, b)
        observadas = max(observadas, int(d.get("afectadasObservadas") or 0),
                         int(payload.get("afectadasObservadas") or 0))
        trunc = trunc or bool(d.get("afectadasTruncadas")) or bool(payload.get("afectadasTruncadas"))
        if resuelto or junta != (d.get("vmsFuera") or []):
            upd["vmsFuera"] = junta
        if trunc:
            upd["afectadasTruncadas"] = True
            upd["afectadasObservadas"] = observadas
            upd["pasadasLimpias"] = 0          # un fallo en la region reinicia la cuenta
    return upd


def renueva_payload(d: dict, payload: dict) -> dict:
    """Payload con el que se RECREA (para re-disparar el aviso) una incidencia
    que sigue ABIERTA pero cuyo aviso tiene mas de DEDUPE_ALERT_H. Conserva su
    historial (Codex r4 #7a): afectadas registradas + las nuevas, la marca de
    truncamiento y las observadas, y la cuenta de pasadas limpias vuelve a 0
    (esta pasada ha visto un fallo). Antes se recreaba solo con las afectadas
    de la pasada actual: una incidencia truncada que ahora cupiera en el tope
    perdia la marca y podia cerrarse tras una sola pasada. Una incidencia ya
    RESUELTA fuera de la ventana es nueva: payload tal cual."""
    if d.get("resolvedAt") or "vmsFuera" not in payload:
        return payload
    junta, observadas, trunc = junta_afectadas(d.get("vmsFuera"), payload["vmsFuera"])
    out = dict(payload, vmsFuera=junta)
    trunc = trunc or bool(d.get("afectadasTruncadas")) or bool(payload.get("afectadasTruncadas"))
    if trunc:
        out["afectadasTruncadas"] = True
        out["afectadasObservadas"] = max(observadas, int(d.get("afectadasObservadas") or 0),
                                         int(payload.get("afectadasObservadas") or 0))
        out["pasadasLimpias"] = 0
    out["abiertaDesde"] = d.get("abiertaDesde") or d.get("createdAt")
    out["renovaciones"] = int(d.get("renovaciones") or 0) + 1
    if d.get("reopenCount"):
        out["reopenCount"] = d.get("reopenCount")
    return out


# Renovacion del aviso a prueba de cortes (Codex r5 #4b): el doc de una
# incidencia se BORRA y se vuelve a CREAR (el aviso es un trigger de
# creacion). Antes de borrar, el payload renovado (con su historial) se
# guarda aqui; si el `set` falla despues del `delete`, la pasada siguiente lo
# encuentra y recrea la incidencia CON el historial. Se borra tras el `set`.
RENOV_DIR = Path(os.environ.get("EGRESS_RENOV_DIR", "/var/lib/base-nat/egresscheck-renov"))
# No expiry (Codex r7 #6): a copy is only removed once its doc EXISTS (created
# here or by someone else). Discarding it by age before checking would lose
# the history and the VMs pending re-measurement after a long outage.


def _json_default(o):
    return o.isoformat() if hasattr(o, "isoformat") else str(o)


def guarda_renovacion(doc_id: str, payload: dict) -> bool:
    """Escribe (atomico: tmp + rename) el payload renovado ANTES del delete.
    False si no se pudo: entonces NO se renueva en esta pasada."""
    try:
        RENOV_DIR.mkdir(parents=True, exist_ok=True)
        dst = RENOV_DIR / f"{doc_id}.json"
        tmp = dst.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, default=_json_default))
        os.replace(tmp, dst)
        return True
    except OSError as e:
        log(f"{doc_id}: no pude guardar la renovacion ({e}); no renuevo en esta pasada")
        return False


def lee_renovacion(doc_id: str):
    """Payload de una renovacion que no llego a crear el doc, o None. Nunca
    borra nada: la copia solo se quita cuando el doc existe (Codex r7 #6)."""
    p = RENOV_DIR / f"{doc_id}.json"
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return None


def borra_renovacion(doc_id: str) -> None:
    try:
        (RENOV_DIR / f"{doc_id}.json").unlink()
    except OSError:
        pass


def recupera_renovaciones(coll, ts, hostname: str, region: str, dry: bool = False) -> list:
    """Al EMPEZAR cada pasada (Codex r6 #8): toda renovacion guardada que no
    llego a crear su doc (el `set` fallo tras el `delete`) se recrea YA, con su
    historial, aunque la averia no vuelva a presentarse. Si el doc existe, la
    copia sobra y se borra. Sin caducidad: primero se recrea, despues se
    borra la copia (Codex r7 #6). Asi sus VMs vuelven a la lista de re-medida en ESTA
    pasada (se lee la incidencia despues). Devuelve los doc_id recreados.
    Nunca lanza: un fallo deja la copia para la pasada siguiente."""
    hechos = []
    try:
        ficheros = sorted(RENOV_DIR.glob("*.json"))
    except OSError:
        return hechos
    for f in ficheros:
        doc_id = f.stem
        previa = lee_renovacion(doc_id)
        if previa is None:
            continue
        try:
            ref = coll.document(doc_id)
            if ref.get().exists:
                borra_renovacion(doc_id)
                continue
            if dry:
                log(f"{doc_id}: renovacion pendiente sin crear (dryRun: no la recreo)")
                continue
            ref.set(dict(previa, state="open", reportedBy=hostname,
                         region=previa.get("region") or region,
                         createdAt=ts, lastSeenAt=ts, resolvedAt=None))
            borra_renovacion(doc_id)
            hechos.append(doc_id)
            log(f"{doc_id}: renovacion anterior sin crear: RECREADA al empezar la pasada")
        except Exception as e:  # pylint: disable=broad-except
            log(f"{doc_id}: no pude recuperar la renovacion ({e!r}); queda para la siguiente pasada")
    return hechos


def presenta_incidencia(coll, doc_id: str, payload: dict, now, ts, hostname: str, region: str):
    """Presenta (dedupe, reabre, renueva o crea) una incidencia de
    egress_distress. `ts` = firestore.SERVER_TIMESTAMP."""
    ref = coll.document(doc_id)
    snap = ref.get()
    if snap.exists:
        d = snap.to_dict() or {}
        upd = actualiza_existente(d, payload, now, ts,
                                  DEDUPE_OPEN_H, DEDUPE_ALERT_H)
        if upd is not None:
            if d.get("resolvedAt"):
                log(f"{doc_id}: incidencia resuelta que reaparece: REABIERTA")
            elif "vmsFuera" in upd:
                log(f"{doc_id}: afectadas nuevas añadidas a la incidencia abierta")
            ref.update(upd)
            log(f"ya en curso: {doc_id}")
            return
        # recrear para re-disparar el trigger, CON su historial si sigue
        # abierta (Codex r4 #7a). El payload renovado se guarda ANTES de
        # borrar (r5 #4b): si el `set` falla, la pasada siguiente lo recupera.
        payload = renueva_payload(d, payload)
        if not guarda_renovacion(doc_id, payload):
            ref.update({"lastSeenAt": ts})
            return
        ref.delete()
    else:
        previa = lee_renovacion(doc_id)
        if previa is not None:
            log(f"{doc_id}: renovacion anterior sin crear: la recreo con su historial")
            payload = dict(renueva_payload(previa, payload),
                           renovaciones=previa.get("renovaciones") or 1)
    ref.set(dict(payload,
                 state="open", reportedBy=hostname, region=region,
                 createdAt=ts,
                 lastSeenAt=ts, resolvedAt=None))
    borra_renovacion(doc_id)
    log(f"presentado: {doc_id}")


def elige_vms(vms: list, por_nodo: int, hora_epoch: int) -> list:
    """Muestreo rotatorio por nodo: cada hora avanza `por_nodo` posiciones, asi
    que en ceil(len/por_nodo) horas se mide TODO el nodo, y el giro sigue de un
    dia a otro (antes `hora del dia % len`: con 60 VMs y 2/nodo solo se veian
    las posiciones 0-24, siempre las mismas; Codex r2 #10)."""
    vms = sorted(vms)
    if not vms:
        return []
    n = min(max(por_nodo, 1), len(vms))
    off = (hora_epoch * n) % len(vms)
    return [vms[(off + i) % len(vms)] for i in range(n)]


def pendientes_de_cierre(afectadas, candidatas, correctas) -> set:
    """VMs de una incidencia de IP que impiden cerrarla: las afectadas que
    siguen siendo candidatas (encendidas en esta region) y que esta pasada NO
    ha medido correctas. Medir bien a OTRAS VMs no cierra la de A."""
    return (set(afectadas) & set(candidatas)) - set(correctas)


# Incidencia de IP con la lista de afectadas TRUNCADA (mas de AFECTADAS_TOPE):
# las de mas alla del tope no se conocen y NO se sondea la region entera (seria
# un barrido masivo en invitados de clientes, que el operador no quiere). Se
# cierra solo tras K pasadas CONSECUTIVAS sin ningun fallo en la region con la
# cobertura normal: muestreo rotatorio por nodo + re-medida de las afectadas
# registradas (hasta 100). Es evidencia ESTADISTICA, no exhaustiva: con la
# rotacion, K pasadas limpias miran K muestras distintas de cada nodo.
PASADAS_LIMPIAS_CIERRE = int(os.environ.get("EGRESS_PASADAS_LIMPIAS_CIERRE") or 3)


def cierre_ip(afectadas, candidatas, correctas, truncada: bool, limpias_previas: int,
              k: int = PASADAS_LIMPIAS_CIERRE):
    """(cerrar, pendientes, limpias) para una pasada SIN ningun fallo en la
    region. Sin truncar: cierra si las afectadas registradas que siguen
    encendidas se han remedido bien (como siempre). Truncada: ademas cuenta
    esta pasada limpia y cierra al llegar a `k` consecutivas. Un fallo en la
    region (actualiza_existente) o una registrada encendida sin remedir bien
    (aqui: pendientes) ponen el contador a 0."""
    pend = pendientes_de_cierre(afectadas, candidatas, correctas)
    if pend:
        # Una pasada que no ha remedido bien a TODAS las registradas no es
        # limpia con la cobertura exigida: reinicia la secuencia (Codex r4 #7b).
        return False, pend, 0
    if not truncada:
        return True, set(), int(limpias_previas or 0)
    limpias = int(limpias_previas or 0) + 1
    return limpias >= k, set(), limpias


def decide_incidencia_ip(d: dict, hubo_fuera: bool, hubo_medidas: bool,
                         candidatas, correctas):
    """(update del doc o None, nota) para una incidencia `egress_ip` abierta
    tras una pasada. `update` con `resolution` = cerrarla.
    - Un fallo en la region (hubo_fuera): nada aqui (actualiza_existente ya
      puso pasadasLimpias=0).
    - Ninguna medicion: sin cobertura, NO cuenta como limpia y reinicia la
      secuencia (Codex r5 #4a; antes el `continue` iba antes del reinicio).
    - Registradas encendidas sin remedir bien: sigue abierta y reinicia.
    - Truncada: cuenta la pasada limpia y cierra a las 3 consecutivas.
    - Sin truncar y todo remedido: cierra."""
    limpias_previas = int(d.get("pasadasLimpias") or 0)
    if hubo_fuera:
        return None, None
    if not hubo_medidas:
        if limpias_previas:
            return {"pasadasLimpias": 0}, "pasada sin mediciones; secuencia de pasadas limpias reiniciada"
        return None, None
    afect = set()
    for x in d.get("vmsFuera") or []:
        try:
            afect.add(int((x or {}).get("vmid")))
        except (TypeError, ValueError, AttributeError):
            continue
    cerrar, pend, limpias = cierre_ip(afect, candidatas, correctas,
                                      bool(d.get("afectadasTruncadas")), limpias_previas)
    if pend:
        nota = (f"sigue abierta: faltan medidas correctas de {sorted(pend)[:10]}"
                + (" (secuencia de pasadas limpias reiniciada)" if d.get("afectadasTruncadas") else ""))
        return ({"pasadasLimpias": 0} if limpias_previas else None), nota
    if not cerrar:
        return ({"pasadasLimpias": limpias},
                f"(afectadas truncadas) pasada limpia {limpias}/{PASADAS_LIMPIAS_CIERRE}; sigue abierta")
    return {"resolution": "recovered"}, "resuelto"


def bloques_dedicados(raw) -> list:
    """Redes de config/egressDedicated (este o no encendida): ninguna VM sin
    dedicada propia puede salir con una IP de aqui."""
    import ipaddress
    out = []
    pools = (raw or {}).get("pools") if isinstance(raw, dict) else None
    for r in ("hel", "fsn"):
        p = (pools or {}).get(r) if isinstance(pools, dict) else None
        for c in (p.get("cidrs") or []) if isinstance(p, dict) else []:
            try:
                out.append(ipaddress.IPv4Network(str(c).strip(), strict=False))
            except ValueError:
                continue
    return out


def en_bloques(ip, bloques) -> bool:
    import ipaddress
    try:
        a = ipaddress.IPv4Address(str(ip))
    except ValueError:
        return False
    return any(a in n for n in bloques)


def veredicto_ip_ded(vista, ded: dict, par: dict, region: str) -> str:
    """propia | del_par | compartida | general | ajena | sin_dato (VM con dedicada)."""
    if not vista:
        return "sin_dato"
    r = REGION_POOL.get(region, "")
    otra = "fsn" if r == "hel" else "hel"
    if vista == ded.get(r):
        return "propia"
    if vista == ded.get(otra):
        return "del_par"
    if vista and vista in {(par or {}).get("hel"), (par or {}).get("fsn")}:
        return "compartida"
    if vista in BASES_IPV4:
        return "general"
    return "ajena"


def alerta_ded(v: str, ded_cfg: dict, pools: dict | None, region: str = "",
               main: str | None = None) -> bool:
    """Alerta para una VM CON dedicada activa medida desde la base `main` de
    `region`. Con `main`, decide por enrutado real (esperado_ded): si algun
    bloque dedicado pasa por esta base, salir por el par compartido o por la
    general es un fallo (incluida la reserva cruzada); si ninguno pasa, el par
    compartido es la salida legitima. Sin `main` (no se pudo leer), la regla
    antigua por region."""
    if v == "ajena":
        return True
    if main:
        esp = esperado_ded(ded_cfg, region, main)
        if v in ("propia", "del_par"):
            return False
        if esp is not None:
            return v in ("compartida", "general")
        return v == "general" and bool(pools and pools["concedidos"])
    concedida = bool((ded_cfg.get("concedidos") or {}).get(REGION_POOL.get(region, "")))
    if v == "compartida":
        return concedida
    if v == "general":
        return concedida or bool(pools and pools["concedidos"])
    return False


def veredicto_ip(vista, par: dict, region: str, pools: dict) -> str:
    """propia | del_par | general | ajena | sin_dato  (ver cabecera)."""
    if not vista:
        return "sin_dato"
    propia = par.get(REGION_POOL.get(region, ""))
    otra = par.get("fsn" if REGION_POOL.get(region) == "hel" else "hel")
    if vista == propia:
        return "propia"
    if vista == otra:
        return "del_par"
    if vista in BASES_IPV4:
        return "general"
    return "ajena"


def _descarga_base(pila: str, rango: str, esperados: int, run_fn=subprocess.run) -> str:
    """"" (bien) o el motivo de `_descarga` para UNA descarga desde la base."""
    try:
        r = run_fn(
            ["curl", "-" + pila[1], "-s", "-o", "/dev/null", "-r", rango,
             "-w", "%{http_code}/%{size_download}/%{time_total}",
             "--max-time", "20", URL],
            capture_output=True, text=True, timeout=30)
    except (subprocess.TimeoutExpired, OSError):
        return "timeout"
    ok, motivo, _t = _descarga(f"{(r.stdout or '').strip()}/{r.returncode}", esperados)
    return "" if ok else motivo


def control_desde_la_base(run_fn=subprocess.run, sleep_fn=time.sleep):
    """El destino es de un tercero, asi que la base lo prueba antes por cada
    pila. Devuelve las pilas que NO hay que juzgar (el destino contesta otra
    cosa a la base: nos rechaza por ahi), o None = abortar la pasada (ninguna
    pila sirve para medir).

    Una pila que a la base simplemente no le conecta NO se excluye si la otra
    va: puede ser averia nuestra y los invitados deben poder enseñarla."""
    malas = {}
    for intento in range(2):
        malas = {}
        for pila in PILAS:
            motivos = [_descarga_base(pila, RANGO, BYTES, run_fn),
                       _descarga_base(pila, RANGO_MIN, BYTES_MIN, run_fn)]
            if any(motivos):
                malas[pila] = "destino" if "destino" in motivos else next(m for m in motivos if m)
        if not malas:
            return set()
        if intento == 0:
            sleep_fn(10)
    log(f"control desde la base: {malas}")
    if len(malas) == len(PILAS):
        return None
    return {p for p, m in malas.items() if m == "destino"}


def main() -> int:
    hostname = socket.gethostname()
    region = REGION_DE_BASE.get(hostname)
    if not region:
        log(f"host {hostname} no es una BASE conocida — nada que hacer")
        return 0

    import firebase_admin
    from firebase_admin import credentials, firestore
    firebase_admin.initialize_app(credentials.Certificate(CREDS))
    db = firestore.client()

    cfg = (db.collection("config").document("egresscheck").get().to_dict() or {})
    if cfg.get("enabled") is not True:
        log("config/egresscheck.enabled != true — sonda apagada")
        return 0
    dry = bool(cfg.get("dryRun"))
    por_nodo = int(cfg.get("vmsPorNodo") or VMS_POR_NODO)
    global UMBRAL_LENTO
    UMBRAL_LENTO = float(cfg.get("umbralLentoS") or UMBRAL_LENTO)

    excluidas = control_desde_la_base()
    if excluidas is None:
        log(f"ABORT: la propia base no baja {URL} — el destino esta caido, "
            "no la flota. Sin escrituras.")
        return 0
    if excluidas:
        log(f"el destino rechaza a la propia base por {sorted(excluidas)}: "
            "esa pila NO se juzga en esta pasada")

    with open(NODES_FILE) as fh:
        ips_nodo = json.load(fh)

    # --- nodos de MI region -------------------------------------------------
    nodos = {}
    for snap in db.collection("proxmox_nodes").stream():
        d = snap.to_dict() or {}
        if d.get("decommissioned"):
            continue
        if str(d.get("location") or "").strip().lower() != region:
            continue
        ip = ips_nodo.get(snap.id)
        if ip:
            nodos[snap.id] = ip
    if not nodos:
        log(f"no hay nodos de {region} en el mapa NAT — nada que sondear")
        return 0

    # --- candidatas: VMs entregadas y encendidas ----------------------------
    # Mismas exclusiones que conncheck y por los mismos motivos: una VM
    # reinstalandose o a medio aprovisionar esta legitimamente sin red, y
    # medirla solo genera una alarma que se resuelve sola.
    try:
        from google.cloud.firestore_v1 import FieldFilter
        q = db.collection("servers").where(filter=FieldFilter("status", "==", "running"))
    except ImportError:
        q = db.collection("servers").where("status", "==", "running")
    pools = None
    ded_cfg = None
    bloques_ded = []
    main_ip = main_ipv4_local()
    ranuras = {}
    if cfg.get("verificarIpSalida", True) is not False:
        snap_pools = db.collection("config").document("egressPools").get()
        pools = pools_activos(snap_pools.to_dict() if snap_pools.exists else None)
        snap_ded = db.collection("config").document("egressDedicated").get()
        ded_raw = snap_ded.to_dict() if snap_ded.exists else None
        ded_cfg = dedicada_activa(ded_raw)
        bloques_ded = bloques_dedicados(ded_raw)
        if ded_cfg:
            # Ledger (<=126 ranuras por par de /25): solo se juzga como dedicada
            # lo que el ledger respalda, igual que hacen las bases.
            for s_snap in db.collection("egressDedicatedSlots").stream():
                sd = s_snap.to_dict() or {}
                if sd.get("state") == "assigned" and sd.get("serverId"):
                    ranuras[str(sd["serverId"])] = sd
            if not main_ip:
                log("dedicada: MAIN_IPV4 de esta base ilegible; se juzga por region (regla antigua)")
    pares = {}
    dedicadas = {}
    activandose = {}
    vencidas = []
    pares_todos = {}
    por_nodo_cands = {}
    for snap in q.select(["proxmoxId", "nodeId", "maintenance",
                          "provisioningStatus", "reinstalling", "egressIpv4",
                          "egressDedicatedIpv4", "deletionStatus"]).stream():
        d = snap.to_dict() or {}
        nid = d.get("nodeId")
        if nid not in nodos or d.get("maintenance") or d.get("reinstalling") is True:
            continue
        prov = d.get("provisioningStatus")
        if prov is not None and prov != "provisioned":
            continue
        try:
            vmid_c = int(d.get("proxmoxId"))
        except (TypeError, ValueError):
            continue
        por_nodo_cands.setdefault(nid, []).append(vmid_c)
        par = d.get("egressIpv4")
        if pools and isinstance(par, dict) and par.get("hel") and par.get("fsn") \
                and (pools["fleet"] or vmid_c in pools["canary"]):
            pares[vmid_c] = {"hel": par["hel"], "fsn": par["fsn"]}
        if isinstance(par, dict):
            pares_todos[vmid_c] = {"hel": par.get("hel"), "fsn": par.get("fsn")}
        ded = d.get("egressDedicatedIpv4")
        if ded_cfg and isinstance(ded, dict) and ded.get("hel") and ded.get("fsn") \
                and not d.get("deletionStatus") \
                and (ded_cfg["fleet"] or vmid_c in ded_cfg["canary"]):
            est = estado_ded(ranuras.get(snap.id), snap.id, vmid_c, ded, main_ip,
                             esperado_ded(ded_cfg, region, main_ip))
            if est == "activa":
                dedicadas[vmid_c] = {"hel": ded["hel"], "fsn": ded["fsn"]}
            elif est == "activandose":
                activandose[vmid_c] = {ded["hel"], ded["fsn"]}
                if activacion_vencida(ranuras.get(snap.id), datetime.now(timezone.utc)):
                    vencidas.append({"vmid": vmid_c, "nodeId": nid, "vista": None,
                                     "veredicto": f"dedicada:activandose>{DED_ACTIVANDOSE_MAX_S // 60}min",
                                     "dedHel": ded["hel"], "dedFsn": ded["fsn"]})

    # --- muestreo rotatorio -------------------------------------------------
    # Determinista dentro de la pasada (mismo nodo -> mismo orden) pero girando
    # con la hora, para que a lo largo del dia se acabe mirando toda la flota y
    # no siempre las mismas dos VMs — que serian justo las dos que podrian
    # estar sanas mientras el resto del nodo no lo esta.
    # EGRESS_HORA fija el giro para poder reproducir un muestreo concreto
    # (probar que la sonda SALTA exige elegir a dedo que VMs se miran). En
    # produccion no se define y manda el reloj.
    # EGRESS_HORA = horas desde epoch (reproducir un muestreo concreto).
    hora = int(os.environ.get("EGRESS_HORA") or (time.time() // 3600))
    # VMs de una incidencia de IP abierta: se remiden SIEMPRE, porque solo una
    # medida nueva y correcta de ELLAS cierra la incidencia (Codex r2 #10).
    afectadas_ip = set()
    # antes de leer la incidencia: si una renovacion quedo a medias, se recrea
    # ahora, y sus VMs entran en la re-medida de esta misma pasada
    recupera_renovaciones(db.collection("egress_distress"), firestore.SERVER_TIMESTAMP,
                          hostname, region, dry)
    try:
        abierta = db.collection("egress_distress").document(f"EGRESSIP-{region}").get()
        ad = abierta.to_dict() if abierta.exists else None
        if ad and not ad.get("resolvedAt"):
            for x in ad.get("vmsFuera") or []:
                try:
                    afectadas_ip.add(int((x or {}).get("vmid")))
                except (TypeError, ValueError, AttributeError):
                    continue
    except Exception as e:  # pylint: disable=broad-except
        log(f"no pude leer la incidencia de IP abierta: {e!r}")
    trabajos = []
    for nid, vms in por_nodo_cands.items():
        vms.sort()
        if not vms:
            continue
        elegidas = elige_vms(vms, por_nodo, hora)
        elegidas += [v for v in vms if v in afectadas_ip and v not in elegidas]
        # Los canarios de los pools se miran SIEMPRE: son pocos y son justo
        # los que dicen si el cambio de IP de salida funciona.
        if pools and not pools["fleet"]:
            elegidas += [v for v in vms if v in pools["canary"] and v not in elegidas]
        if ded_cfg and not ded_cfg["fleet"]:
            elegidas += [v for v in vms if v in ded_cfg["canary"] and v not in elegidas]
        for v in elegidas:
            trabajos.append((nid, v))

    log(f"{region}: {len(nodos)} nodos, {sum(len(v) for v in por_nodo_cands.values())} "
        f"VMs candidatas, {len(trabajos)} sondas (hasta {por_nodo}/nodo, giro h={hora})")

    ips_vistas = {}
    sin_destino = {}   # vmid -> nodo: alguna pila quedo sin medir por el destino

    def sondear(job):
        nid, vmid = job
        ok_canal, salida = por_agente(nodos[nid], vmid)
        if not ok_canal:
            return (nid, vmid, None, salida)      # no medible
        ips_vistas[vmid] = ip_vista(salida)
        ok, det = analiza(salida, excluidas)
        if "destino" in (det.get("v4"), det.get("v6")):
            sin_destino[vmid] = nid
        if det.get("kind") == "lento":
            # No se acepta un 'lento' a la primera medida (ver ANTI-RUIDO):
            # se remide la MISMA VM un par de veces mas, unos segundos aparte.
            ok, det = _confirma_lento(nodos[nid], vmid, det, excluidas=excluidas)
        return (nid, vmid, ok, det if not ok else salida)

    t0 = time.time()
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        res = list(ex.map(sondear, trabajos))
    medidas = [r for r in res if r[2] is not None]
    sin_agente = [r for r in res if r[2] is None]
    fallos = [r for r in medidas if r[2] is False]
    log(f"ronda 1: {len(medidas)} medidas, {len(sin_agente)} sin agente, "
        f"{len(fallos)} fallos, {time.time()-t0:.0f}s")

    # Re-sonda para filtrar transitorios (un reinicio del invitado, un pico).
    if fallos:
        time.sleep(REPROBE_DELAY_S)
        with ThreadPoolExecutor(max_workers=WORKERS) as ex:
            res2 = list(ex.map(sondear, [(r[0], r[1]) for r in fallos]))
        mudas = [r for r in res2 if r[2] is None]
        fallos = [r for r in res2 if r[2] is False]
        log(f"ronda 2 (tras {REPROBE_DELAY_S}s): {len(fallos)} fallos persistentes")
        if mudas:
            # Una VM que fallaba y ahora no contesta NO se cuenta como
            # recuperada: no lo sabemos. Se deja fuera (conservador) pero se
            # dice, porque si no un agente muriendose parece una mejoria.
            log(f"ronda 2: {len(mudas)} VM(s) dejaron de contestar al agente "
                f"tras fallar — no se alerta por ellas, pero NO son recuperadas: "
                f"{[m[1] for m in mudas][:10]}")

    # --- COBERTURA: decirlo siempre, aunque todo este verde -----------------
    cobertura = 100.0 * len(medidas) / max(len(trabajos), 1)
    log(f"cobertura: {cobertura:.0f}% ({len(medidas)}/{len(trabajos)} sondas "
        f"contestaron por el agente)")

    if sin_destino:
        log(f"destino bloqueado/no valido en {len(sin_destino)} VM(s) (no cuenta como "
            f"fallo ni como recuperacion): {sorted(sin_destino)[:10]}")

    # --- agregacion POR NODO ------------------------------------------------
    medidas_por_nodo = {}
    for nid, _v, ok, _d in medidas:
        medidas_por_nodo.setdefault(nid, []).append(ok)
    fallos_por_nodo = {}
    for nid, vmid, _ok, det in fallos:
        fallos_por_nodo.setdefault(nid, []).append({"vmid": vmid, "detalle": det})

    culpables, lento_pendiente = clasifica_culpables(fallos_por_nodo, medidas_por_nodo)

    # --- CONFIRMACION ENTRE PASADAS de un 'lento' de una sola VM ------------
    # Ver ANTI-RUIDO: ni la mayoria de 3 dentro de la pasada basta si el hipo
    # dura mas que el hueco entre reintentos (pasaba el 13-09 y sobrevivia
    # incluso a la ronda 2 de 45s). Se exige que el MISMO nodo reaparezca en
    # la pasada siguiente antes de convertirlo en aviso; mientras tanto se
    # anota en una coleccion aparte que NO dispara el trigger de correo.
    now = datetime.now(timezone.utc)
    watch = db.collection(LENTO_WATCH_COLL)
    for nid, v in lento_pendiente.items():
        if dry:
            log(f"DRY-RUN 'lento' de 1 VM en {nid}: quedaria pendiente de "
                "confirmar en la pasada siguiente")
            continue
        wref = watch.document(nid)
        wsnap = wref.get()
        wd = wsnap.to_dict() if wsnap.exists else None
        if lento_confirmado(wd, now):
            culpables[nid] = {"vms": v, "regla": "lento", "certeza": "alta"}
            wref.delete()
            log(f"'lento' confirmado entre pasadas: {nid}")
        else:
            wref.set({"createdAt": firestore.SERVER_TIMESTAMP, "region": region,
                      "vms": v[:5]})
            log(f"'lento' de 1 VM en {nid}: primera vez, pendiente de "
                "confirmar en la pasada siguiente")
    if not dry:
        # Limpiar candidatos que esta pasada ya salen limpios: si no, un hipo
        # de hace semanas confirmaria uno nuevo sin relacion. Basta con
        # `watch.stream()` sin filtrar por region: el id es el nodeId, y un
        # nodo de la otra region nunca aparece en `medidas_por_nodo` de esta
        # base, asi que nunca se borra por error.
        for snap in watch.stream():
            nid = snap.id
            if nid in lento_pendiente:
                continue  # sigue acumulando evidencia, no tocar
            if nid in medidas_por_nodo:
                # Ya confirmado (y borrado arriba), o culpable por otra via
                # (mtu/varias VMs), o simplemente limpio: en los tres casos un
                # watch de un 'lento' viejo ya no debe sobrevivir, para que no
                # confirme sin querer un hipo nuevo sin relacion con el de antes.
                snap.reference.delete()
                log(f"'lento' watch limpiado: {nid}")

    nodos_medidos = len(medidas_por_nodo)
    # Punto ciego DECLARADO, y ahora mucho mas estrecho: los nodos de una sola
    # VM SI pueden disparar por `mtu`; lo que no pueden es disparar por
    # `cortado`, que es el veredicto ambiguo. Se dice igualmente, porque
    # callarlo haria que "0 nodos con salida rota" se leyera como "toda la
    # flota comprobada", que no es lo mismo.
    ciegos = [n for n, v in medidas_por_nodo.items() if len(v) < 2]
    sin_medir = [n for n in nodos if n not in medidas_por_nodo]
    if ciegos or sin_medir:
        log(f"alcance: {len(ciegos)} nodo(s) con 1 sola VM medible (alertan por "
            f"`mtu`, no por `cortado`) y {len(sin_medir)} sin ninguna VM medida")
    pct = 100.0 * len(culpables) / max(nodos_medidos, 1)
    coll = db.collection("egress_distress")

    def presenta(doc_id: str, payload: dict):
        if dry:
            log(f"DRY-RUN presentaria: {doc_id} {json.dumps(payload, default=str)[:200]}")
            return
        presenta_incidencia(coll, doc_id, payload, now, firestore.SERVER_TIMESTAMP,
                            hostname, region)

    if culpables and pct > GLOBAL_PCT:
        # Averia ancha: un solo doc. Presentar 227 seria enterrar la señal.
        presenta(f"REGION-{region}", {
            "kind": "egress_region",
            "nodosAfectados": sorted(culpables),
            "nodosMedidos": nodos_medidos,
            "pct": round(pct, 1),
            "muestra": culpables[sorted(culpables)[0]]["vms"][:2],
        })
    else:
        for nid, c in sorted(culpables.items()):
            presenta(nid, {
                "kind": "egress_node", "nodeId": nid,
                "vmsFallando": c["vms"],
                "vmsMedidas": len(medidas_por_nodo.get(nid, [])),
                # Para que el correo pueda decir POR QUE se fia: `mtu` señala
                # a nuestro lado sin ambiguedad; `varias_vms` es inferencia.
                "regla": c["regla"], "certeza": c["certeza"],
            })

    # --- IP de salida: pools por VM ----------------------------------------
    ip_fuera = []
    ip_medidas = 0
    cuenta = {"propia": 0, "del_par": 0, "general": 0, "ajena": 0, "sin_dato": 0}
    if pools or ded_cfg or bloques_ded:
        cuenta_ded = {"propia": 0, "del_par": 0, "compartida": 0, "general": 0, "ajena": 0,
                      "sin_dato": 0}
        nodo_de = {v: n for n, v in trabajos}
        # Una VM con IP dedicada activa se juzga SOLO contra su dedicada (con
        # su par compartido como reserva legitima); el resto, como siempre.
        for vmid, dpar in dedicadas.items():
            if vmid not in ips_vistas:
                continue
            par = pares_todos.get(vmid) or {}
            v = veredicto_ip_ded(ips_vistas[vmid], dpar, par, region)
            cuenta_ded[v] += 1
            if alerta_ded(v, ded_cfg, pools, region, main_ip):
                ip_fuera.append({"vmid": vmid, "nodeId": nodo_de.get(vmid), "vista": ips_vistas[vmid],
                                 "veredicto": f"dedicada:{v}", "hel": par.get("hel"),
                                 "fsn": par.get("fsn"), "dedHel": dpar["hel"], "dedFsn": dpar["fsn"]})
        for vmid, par in pares.items():
            if vmid not in ips_vistas or vmid in dedicadas:
                continue
            if ips_vistas[vmid] in activandose.get(vmid, ()):
                continue        # su propia dedicada, aplicada antes del acuse: no es fallo
            v = veredicto_ip(ips_vistas[vmid], par, region, pools)
            cuenta[v] += 1
            if v == "ajena" or (v == "general" and pools["concedidos"]):
                ip_fuera.append({"vmid": vmid, "nodeId": nodo_de.get(vmid), "vista": ips_vistas[vmid],
                                 "veredicto": v, "hel": par["hel"], "fsn": par["fsn"]})
        # Garantia dura: una VM SIN dedicada propia (con o sin pools) jamas
        # debe salir con una IP de los bloques dedicados (seria la de otro).
        for vmid, vista in ips_vistas.items():
            if vmid in dedicadas or vmid in pares or not en_bloques(vista, bloques_ded):
                continue
            if vista in activandose.get(vmid, ()):
                continue
            cuenta_ded["ajena"] += 1
            par = pares_todos.get(vmid) or {}
            ip_fuera.append({"vmid": vmid, "nodeId": nodo_de.get(vmid), "vista": vista,
                             "veredicto": "dedicada_ajena", "hel": par.get("hel"), "fsn": par.get("fsn")})
        ip_medidas = (sum(cuenta[k] for k in ("propia", "del_par", "general", "ajena"))
                      + sum(v for k, v in cuenta_ded.items() if k != "sin_dato"))
        log(f"ip de salida: {cuenta} dedicada: {cuenta_ded} (medidas: {ip_medidas})")
        if activandose:
            log(f"dedicada: {len(activandose)} VM(s) activandose (esta base aun no acuso el "
                f"binding), sin juzgar: {sorted(activandose)[:10]}")
        if vencidas:
            log(f"dedicada: {len(vencidas)} VM(s) activandose desde hace mas de "
                f"{DED_ACTIVANDOSE_MAX_S // 60} min: AVERIA {[x['vmid'] for x in vencidas][:10]}")
            ip_fuera += vencidas
        if ip_fuera:
            presenta(f"EGRESSIP-{region}", {
                "kind": "egress_ip", "vmsFuera": junta_afectadas(ip_fuera, [])[0], "vmsConPool": ip_medidas,
                **({"afectadasTruncadas": True,
                    "afectadasObservadas": junta_afectadas(ip_fuera, [])[1]}
                   if junta_afectadas(ip_fuera, [])[2] else {}),
                "correctas": cuenta["propia"] + cuenta_ded["propia"],
                "delPar": cuenta["del_par"] + cuenta_ded["del_par"],
            })

    # --- cerrar lo que ya se recupero ---------------------------------------
    resueltos = 0
    if not dry:
        try:
            from google.cloud.firestore_v1 import FieldFilter
            abiertos = coll.where(filter=FieldFilter("resolvedAt", "==", None))
        except ImportError:
            abiertos = coll.where("resolvedAt", "==", None)
        for snap in abiertos.stream():
            d = snap.to_dict() or {}
            if str(d.get("region") or "") != region:
                continue  # el doc es de la otra base; no tengo datos frescos
            nid = d.get("nodeId") or snap.id
            if d.get("kind") == "egress_ip":
                # Solo lo cierra una pasada que SI midio VMs con pool, no vio
                # ninguna fuera de su par y REMIDIO bien a cada VM afectada que
                # sigue encendida en esta region.
                candidatas = {v for vs in por_nodo_cands.values() for v in vs}
                malas = {x["vmid"] for x in ip_fuera}
                correctas = {v for v, ip in ips_vistas.items() if ip and v not in malas}
                upd, nota = decide_incidencia_ip(d, bool(ip_fuera), bool(ip_medidas),
                                                 candidatas, correctas)
                if upd:
                    if upd.get("resolution"):
                        upd = dict(upd, resolvedAt=firestore.SERVER_TIMESTAMP,
                                   resolvedBy=hostname)
                        resueltos += 1
                    snap.reference.update(upd)
                if nota:
                    log(f"{snap.id}: {nota}")
                continue
            if nid in culpables or (d.get("kind") == "egress_region" and culpables):
                continue
            # Solo cierro lo que ACABO de medir. Un nodo que no se muestreo
            # esta pasada no es un nodo recuperado, y cerrarlo seria mentir.
            if d.get("kind") != "egress_region" and nid not in medidas_por_nodo:
                continue
            # Una pila sin medir (destino) tampoco demuestra que haya vuelto.
            if sin_destino and (d.get("kind") == "egress_region" or nid in sin_destino.values()):
                continue
            snap.reference.update({
                "resolvedAt": firestore.SERVER_TIMESTAMP,
                "resolvedBy": hostname, "resolution": "recovered",
            })
            resueltos += 1
            log(f"resuelto: {snap.id}")

    log(f"fin: {nodos_medidos}/{len(nodos)} nodos medidos, {len(culpables)} con "
        f"salida rota, {resueltos} resueltos, cobertura {cobertura:.0f}%, "
        f"{len(sin_medir)} nodo(s) sin medir"
        f"{' [DRY-RUN]' if dry else ''}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
