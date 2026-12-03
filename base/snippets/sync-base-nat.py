#!/usr/bin/env python3
"""
sync-base-nat: BASE dynamic forwarding sync for Jool+nftables.

Reads /etc/default/base-nat (shell KEY=value). Env overrides.

Commands:
  sync-base-nat.py sync
      Full sync: read Firestore "servers" (proxmoxId + ipv6), then
      reconcile managed dynamic DNAT rules in nftables ip6 nat prerouting.

  sync-base-nat.py sync <proxmoxId>
      Single VM: read one server from Firestore and merge into local state,
      then reconcile managed dynamic DNAT rules.

  sync-base-nat.py sync <proxmoxId> <publicVMIPv6> [rdp=0|1] [samba=0|1] [ssh=0|1]
                                                  [internet=0|1] [node=<nodeId>]
      Single VM override without Firestore read. Optional rdp/samba/ssh/internet
      flags force the matching service on/off; flags not passed are
      preserved from on-disk state (or default enabled for new VMs).
      `node=<nodeId>` fixes the node the VM's /128 and /32 routes point to,
      instead of re-reading `nodeId` from Firestore (migrate_vm.sh passes the
      destination: during a migration Firestore still names the OLD node).

  sync-base-nat.py sync <proxmoxId> del
      Remove one VM from local desired map, reconcile rules.

  sync-base-nat.py sync egress
      Per-VM outbound IPv4 pools only: re-read config/egressPools and every
      server's `egressIpv4` pair from Firestore and re-render the two pool maps
      (`ip nat egress_hel4` / `egress_fsn4`) in one atomic transaction. Touches
      nothing else. See egress_* below and NeuraVPS docs/EGRESS_IPV4_POOLS_ROLLOUT.md.
      Also re-renders the dedicated maps (`egress_ded_hel4` / `egress_ded_fsn4`,
      config/egressDedicated + `servers.egressDedicatedIpv4`) and acks pending
      releases. See docs/EGRESS_IPV4_DEDICADA.md.

  sync-base-nat.py sync nodes
      PVE proxy: full sync from Firestore "proxmox_nodes" (doc id -> field ip),
      write nginx backend map, reload nginx.

  sync-base-nat.py sync nodes <nodeId>
  sync-base-nat.py sync nodes add <nodeId> <ipv6>
  sync-base-nat.py sync nodes del <nodeId>
  sync-base-nat.py sync nodes sync-firewall [--wait]
      Queue a cluster.fw sync (Storage Box + every node) and return at once;
      a detached worker does the work. --wait runs it in the foreground.
"""
from __future__ import annotations

import contextlib
import fcntl
import ipaddress
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
import functools
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    import firebase_admin
    from firebase_admin import credentials, firestore

    try:
        from google.cloud.firestore_v1 import FieldFilter

        FIELD_FILTER_AVAILABLE = True
    except ImportError:
        FIELD_FILTER_AVAILABLE = False
    FIREBASE_AVAILABLE = True
except ImportError:
    FIREBASE_AVAILABLE = False
    FIELD_FILTER_AVAILABLE = False


LOG_FILE = Path("/var/log/sync-base-nat.log")
MAX_LOG_SIZE = 1024 * 1024
STATE_DIR = Path("/var/lib/base-nat")
DEFAULT_STATE_FILE = STATE_DIR / "state.json"
DEFAULT_ENV_FILE = Path("/etc/default/base-nat")
LOCK_FILE = STATE_DIR / ".sync.lock"


def clean_log_if_needed() -> bool:
    if LOG_FILE.exists() and LOG_FILE.stat().st_size > MAX_LOG_SIZE:
        LOG_FILE.unlink()
        return True
    return False


was_cleaned = clean_log_if_needed()
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE, mode="a"),
        logging.StreamHandler(sys.stdout),
    ],
)
logger = logging.getLogger(__name__)
if was_cleaned:
    logger.info("Log truncated (>1 MB)")


def load_default_env(path: Path = DEFAULT_ENV_FILE):
    """Parse KEY=value from /etc/default/base-nat (no export required)."""
    if not path.is_file():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" in line:
            k, _, v = line.partition("=")
            k, v = k.strip(), v.strip().strip('"').strip("'")
            if k and k not in os.environ:
                os.environ[k] = v


def parse_bool_env(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def normalize_ipv4(addr: str) -> str:
    return str(ipaddress.IPv4Address(addr))


def normalize_ipv6(addr: str) -> str:
    return str(ipaddress.IPv6Address(addr))


def check_vmid(vmid: int) -> int:
    if not (0 <= vmid <= VMID_MAX):
        raise ValueError(f"proxmoxId/VMID {vmid} out of range [0, {VMID_MAX}]")
    return vmid


load_default_env()


FIREBASE_CREDENTIALS = os.environ.get(
    "FIREBASE_CREDENTIALS_FILE", "/etc/firebase-credentials.json"
)

SAMBA_PORT_BASE = int(os.environ.get("SAMBA_PORT_BASE", "10000"))
RDP_PORT_BASE = int(os.environ.get("RDP_PORT_BASE", "20000"))
SSH_PORT_BASE = int(os.environ.get("SSH_PORT_BASE", "30000"))
VMID_MAX = int(os.environ.get("VMID_MAX", os.environ.get("PORT_MAX", "9999")))
SAMBA_PORT_END = SAMBA_PORT_BASE + VMID_MAX
RDP_PORT_END = RDP_PORT_BASE + VMID_MAX
SSH_PORT_END = SSH_PORT_BASE + VMID_MAX
INCLUDE_UDP_RDP = parse_bool_env("INCLUDE_UDP_RDP", True)

STATE_FILE = Path(os.environ.get("STATE_FILE", str(DEFAULT_STATE_FILE)))
PVE_NODES_STATE_FILE = Path(
    os.environ.get("PVE_NODES_STATE_FILE", str(STATE_DIR / "pve_nodes.json"))
)
PVE_NGINX_MAP_FILE = Path(
    os.environ.get(
        "PVE_NGINX_MAP_FILE",
        "/etc/nginx/conf.d/pve-proxy-backends.map.conf",
    )
)
HOSTS_FILE = Path(os.environ.get("HOSTS_FILE", "/etc/hosts"))
HOSTS_BLOCK_BEGIN = "# BEGIN sync-base-nat (managed; do not edit)"
HOSTS_BLOCK_END = "# END sync-base-nat"
NFT_INCLUDE_FILE = Path(
    os.environ.get(
        "NFT_INCLUDE_FILE",
        "/etc/nftables.d/base-nat-elements.nft",
    )
)

NFT_DNAT_FAMILY = os.environ.get("NFT_DNAT_FAMILY", "ip6").strip()
NFT_DNAT_TABLE = os.environ.get("NFT_DNAT_TABLE", "nat").strip()
NFT_DNAT_CHAIN = os.environ.get("NFT_DNAT_CHAIN", "prerouting").strip()
MANAGED_RULE_COMMENT_PREFIX = os.environ.get(
    "NFT_MANAGED_RULE_COMMENT_PREFIX", "sync-base-nat"
).strip()

# Storage Box: cluster.fw template (scp port 23). Override via env on BASE.
FIREWALL_STORAGE_USER = os.environ.get("FIREWALL_STORAGE_USER", "u560363").strip()
FIREWALL_STORAGE_HOST = os.environ.get(
    "FIREWALL_STORAGE_HOST", "u560363.your-storagebox.de"
).strip()
FIREWALL_REMOTE_PATH = os.environ.get(
    "FIREWALL_REMOTE_PATH", "/home/firewall/cluster.fw"
).strip()
FIREWALL_SCP_PORT = os.environ.get("FIREWALL_SCP_PORT", "23").strip()

FIREBASE_INITIALIZED = False


def validate_config():
    if not NFT_DNAT_FAMILY or not NFT_DNAT_TABLE or not NFT_DNAT_CHAIN:
        logger.error("NFT_DNAT_FAMILY, NFT_DNAT_TABLE and NFT_DNAT_CHAIN are required")
        sys.exit(1)
    if not MANAGED_RULE_COMMENT_PREFIX:
        logger.error("NFT_MANAGED_RULE_COMMENT_PREFIX cannot be empty")
        sys.exit(1)
    if SAMBA_PORT_BASE < 1 or RDP_PORT_BASE < 1 or SSH_PORT_BASE < 1:
        logger.error("SAMBA_PORT_BASE, RDP_PORT_BASE and SSH_PORT_BASE must be >= 1")
        sys.exit(1)
    if SAMBA_PORT_END > 65535 or RDP_PORT_END > 65535 or SSH_PORT_END > 65535:
        logger.error(
            "Port range overflow: SMB=%s-%s RDP=%s-%s SSH=%s-%s",
            SAMBA_PORT_BASE,
            SAMBA_PORT_END,
            RDP_PORT_BASE,
            RDP_PORT_END,
            SSH_PORT_BASE,
            SSH_PORT_END,
        )
        sys.exit(1)


def initialize_firebase() -> bool:
    global FIREBASE_INITIALIZED
    if not FIREBASE_AVAILABLE:
        return False
    if firebase_admin._apps:
        FIREBASE_INITIALIZED = True
        return True
    p = Path(FIREBASE_CREDENTIALS)
    if not p.is_file():
        logger.warning("Firebase credentials missing: %s", FIREBASE_CREDENTIALS)
        return False
    try:
        firebase_admin.initialize_app(credentials.Certificate(str(p)))
        logger.info("Firebase initialized from %s", FIREBASE_CREDENTIALS)
        FIREBASE_INITIALIZED = True
        return True
    except Exception as e:
        logger.warning("Firebase init failed: %s", e)
        return False


def ensure_firebase() -> bool:
    if FIREBASE_INITIALIZED:
        return True
    if FIREBASE_AVAILABLE and firebase_admin._apps:
        return True
    return initialize_firebase()


def run(cmd: list[str], check: bool = True) -> str:
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if check and result.returncode != 0:
        raise subprocess.CalledProcessError(
            result.returncode,
            cmd,
            result.stdout,
            result.stderr,
        )
    return (result.stdout or "").strip()


def vm_ports(vmid: int) -> tuple[int, int, int]:
    vmid = check_vmid(vmid)
    return SAMBA_PORT_BASE + vmid, RDP_PORT_BASE + vmid, SSH_PORT_BASE + vmid


@contextlib.contextmanager
def state_lock():
    """Serialize the read-modify-write of STATE_FILE + nft maps across
    concurrent sync-base-nat invocations.

    Without this, two processes (e.g. a Firestore-trigger SSH from the
    Cloud Function plus a migrate_vm.sh sync, or two back-to-back
    nat64_sync_trigger_handler del+create calls) can interleave their
    read of state.json with the other's non-atomic truncate-and-write.
    The reader then parses an empty/partial file, falls back to an empty
    desired map, flushes every nft map, and rewrites state.json with
    *only the VM it was processing* — wiping every unrelated client's
    DNAT until the next full sync. The lock is held for the whole
    reconcile (read + nft transaction + write_state + include file)
    because all four operations share the same desired snapshot.
    """
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(LOCK_FILE), os.O_CREAT | os.O_RDWR, 0o644)
    t0 = time.monotonic()
    t1 = t0
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        t1 = time.monotonic()
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)
        # Medida para la revision Codex r2 #14: cuanto espera y cuanto retiene
        # cada pasada el lock que comparten DNAT, migraciones y salida.
        espera, retenido = t1 - t0, time.monotonic() - t1
        (logger.info if espera > 1 or retenido > 1 else logger.debug)(
            "state_lock: espera %.2fs, retenido %.2fs (%s)", espera, retenido,
            " ".join(sys.argv[1:3]) or "-")


def read_state() -> dict:
    if not STATE_FILE.is_file():
        return {}
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception as e:
        # state.json exists but is unreadable/unparseable. Treating this
        # as "empty" is dangerous: the caller would flush every nft map
        # and write back a single-VM state, breaking every unrelated VM.
        # Bail out so the operator (or systemd Restart=) sees the failure
        # and the include file from §7 / a subsequent full sync recovers.
        logger.error("State read failed (refusing to proceed): %s", e)
        sys.exit(1)


def write_state(state: dict):
    """Atomic state file write.

    Non-atomic write_text leaves a window where a concurrent reader sees
    an empty file (open(..., 'w') truncates before the new contents land),
    which read_state used to silently treat as `{}`. Even with the lock
    above, atomicity protects any out-of-band reader that doesn't take
    the lock (`cat`, monitoring scripts, jq queries during incident
    response) from observing a torn file.
    """
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(state, indent=2, sort_keys=True) + "\n"
    tmp = STATE_FILE.with_suffix(STATE_FILE.suffix + ".tmp")
    tmp.write_text(payload)
    os.replace(tmp, STATE_FILE)


# Per-VM desired entry: ipv6 + which services BASE should redirect.
# Defaults: rdp/samba/ssh enabled when the field is missing (back-compat
# with pre-firewall-flag state files and Firestore docs).
def _server_entry(
    ipv6: str,
    rdp: bool = True,
    samba: bool = True,
    ssh: bool = True,
    node_id: str = "",
    ipv4: str = "",
    internet: bool = True,
    egress_hel: str = "",
    egress_fsn: str = "",
    ipv6_enabled: bool = False,
    ded_hel: str = "",
    ded_fsn: str = "",
) -> dict:
    return {
        "ipv6": ipv6,
        "rdp": bool(rdp),
        "samba": bool(samba),
        "ssh": bool(ssh),
        # `internet` False = la VM no sale a Internet. Antes lo hacía el grupo
        # `vm-no-internet` del firewall POR VM del nodo; ahora lo hace la base,
        # que es la única pieza que sigue en pie con el nodo caído.
        "internet": bool(internet),
        # Explicit opt-in for direct public IPv6 on BASE (UI default: protected).
        "ipv6Enabled": ipv6_enabled is True,
        # Modelo nuevo (IDENT): la dirección del invitado ya no se deriva del
        # nodo, así que hace falta saber DÓNDE está para enrutar el /128 al
        # túnel correcto. En el modelo viejo estos campos se ignoran.
        "nodeId": str(node_id or ""),
        "ipv4": str(ipv4 or ""),
        # Par de IPv4 de salida de la VM (pools por VM, `servers.egressIpv4`).
        # Vacío = sin par: la VM sale por la IP principal de la base, como hoy.
        "egressHel": str(egress_hel or ""),
        "egressFsn": str(egress_fsn or ""),
        # IP dedicada MT (`servers.egressDedicatedIpv4`): manda sobre el par
        # compartido. Vacío = sin dedicada.
        "egressDedHel": str(ded_hel or ""),
        "egressDedFsn": str(ded_fsn or ""),
    }


def _ded_live(doc: dict) -> bool:
    """Doc de servidor vivo: sin borrado en curso y con proxmoxId valido."""
    if not isinstance(doc, dict) or doc.get("deletionStatus"):
        return False
    try:
        int(doc.get("proxmoxId"))
    except (TypeError, ValueError):
        return False
    return True


def _ded_pair(doc: dict) -> tuple[str, str]:
    """(hel, fsn) de `servers.egressDedicatedIpv4` SIN validar contra el
    ledger, o ("", "") si no hay espejo o el doc no esta vivo."""
    a = doc.get("egressDedicatedIpv4") if isinstance(doc, dict) else None
    if not isinstance(a, dict) or not _ded_live(doc):
        return "", ""
    return str(a.get("hel") or "").strip(), str(a.get("fsn") or "").strip()


def _ded_matches_slot(doc_id: str, doc: dict, slot) -> bool:
    """El espejo solo vale si el ledger esta de acuerdo: ranura `assigned`,
    mismo pedido, mismo servidor y mismas direcciones (functions:
    egress_dedicated.mirror_matches_ledger)."""
    m = doc.get("egressDedicatedIpv4") if isinstance(doc, dict) else None
    if not isinstance(m, dict) or not isinstance(slot, dict):
        return False
    return (slot.get("state") == "assigned" and slot.get("orderId") == m.get("orderId")
            and slot.get("serverId") == doc_id and slot.get("hel") == m.get("hel")
            and slot.get("fsn") == m.get("fsn"))


def _ded_slot(index) -> dict | None:
    """Una ranura del ledger, o None (ausente o Firestore caido)."""
    try:
        snap = firestore.client().collection("egressDedicatedSlots").document(str(int(index))).get()
        return (snap.to_dict() or {}) if snap.exists else None
    except Exception as e:  # pylint: disable=broad-except
        logger.warning("dedicada: no pude leer la ranura %s: %s", index, e)
        return None


def _ded_ledger_all() -> dict[str, dict] | None:
    """Todo el ledger {id: ranura}, o None si no se pudo leer."""
    try:
        return {snap.id: (snap.to_dict() or {})
                for snap in firestore.client().collection("egressDedicatedSlots").stream()}
    except Exception as e:  # pylint: disable=broad-except
        logger.warning("dedicada: no pude leer el ledger: %s", e)
        return None


# Desde el rediseño del 02/12 no hay traspaso directo: todo cambio de
# instancia es una liberacion completa (`releasing`) y despues una asignacion
# nueva. Un estado desconocido nunca se confirma.
DED_RETIRING_STATES = ("releasing",)


def _ded_ledger_releasing() -> dict[str, dict] | None:
    """Consulta pequeña: las ranuras que esperan acks de retirada
    (`releasing`) MAS las que todavia llevan `applied.<esta base>` (Codex r6
    #6): si el ultimo elemento dedicado salio en una pasada con lectura
    incompleta, el acuse de esa `assigned` quedo afirmativo con el mapa vacio,
    y las pasadas buenas siguientes (estado sin dedicada, mapas vacios) solo
    miraban `releasing`. Asi la primera pasada buena lo retira. None si
    cualquiera de las dos consultas falla (sin acks ni acuses en esa pasada)."""
    try:
        coll = firestore.client().collection("egressDedicatedSlots")
        estados = list(DED_RETIRING_STATES)
        q = (coll.where(filter=FieldFilter("state", "in", estados)) if FIELD_FILTER_AVAILABLE
             else coll.where("state", "in", estados))
        out = {snap.id: (snap.to_dict() or {}) for snap in q.stream()}
        key = _ded_main_key()
        if key:
            campo = _ack_field_path(key, "applied")
            q2 = (coll.where(filter=FieldFilter(campo, ">", "")) if FIELD_FILTER_AVAILABLE
                  else coll.where(campo, ">", ""))
            for snap in q2.stream():
                out.setdefault(snap.id, snap.to_dict() or {})
        return out
    except Exception as e:  # pylint: disable=broad-except
        logger.warning("dedicada: no pude leer las liberaciones pendientes: %s", e)
        return None


def _ded_main_key() -> str:
    """Clave de esta base en applied/baseAck (`1-2-3-4`), o "" si MAIN_IPV4 no es valida."""
    try:
        return str(ipaddress.IPv4Address(MAIN_IPV4)).replace(".", "-")
    except ValueError:
        return ""


def _ded_validated(doc_id: str, doc: dict, claims: int, ledger) -> tuple[str, str]:
    """Como _ded_validated_raw, pero NUNCA lanza: un fallo de la dedicada no
    puede abortar el reparto de los pools ni el DNAT (sin dedicada, sin mas)."""
    try:
        return _ded_validated_raw(doc_id, doc, claims, ledger)
    except Exception as e:  # pylint: disable=broad-except
        logger.error("dedicada: validacion de servers/%s fallida (sin dedicada): %r", doc_id, e)
        return "", ""


def _ded_claims(docs) -> dict[int, int]:
    """vmid -> numero de docs vivos que lo reclaman. Nunca lanza."""
    claims: dict[int, int] = {}
    for doc in docs:
        try:
            d = doc.to_dict() or {}
            if _ded_live(d):
                v = int(d.get("proxmoxId"))
                claims[v] = claims.get(v, 0) + 1
        except Exception as e:  # pylint: disable=broad-except
            logger.error("dedicada: no pude contar dueños de un doc: %r", e)
    return claims


DUENO_AMBIGUO = object()
# Campos que lee _owner_pick (y _ded_live): toda consulta con `select` que
# elija dueño tiene que proyectarlos (Codex r5 #1).
OWNER_FIELDS = ("proxmoxId", "deletionStatus", "ipv6")


def _vmid_of(doc: dict):
    """proxmoxId como entero en [0, VMID_MAX], o None."""
    try:
        v = int(doc.get("proxmoxId"))
    except (TypeError, ValueError):
        return None
    return v if 0 <= v <= VMID_MAX else None


def _owner_pick(snaps):
    """LA regla de dueño de un vmid, comun al sync individual, al completo
    (arranque) y a `sync egress` (Codex r4 #4). `snaps` son los docs de
    servidor que reclaman ESE vmid.

    - un solo doc VIVO -> ese (aunque aun no tenga IPv6: el vmid es suyo y
      la red de un doc en borrado no se le hereda);
    - dos o mas vivos -> DUENO_AMBIGUO (el que llama conserva lo que habia y
      no publica dedicada);
    - ninguno vivo -> el doc en borrado con IPv6 de menor id (determinista,
      sin dedicada: `_ded_pair` ignora los docs en borrado), o None.
    """
    vivos = [x for x in snaps if _ded_live(x.to_dict() or {})]
    if len(vivos) > 1:
        return DUENO_AMBIGUO
    if vivos:
        return vivos[0]
    for x in sorted(snaps, key=lambda x: x.id):
        if (x.to_dict() or {}).get("ipv6"):
            return x
    return None


def _owners_by_vmid(docs):
    """{vmid: snap | DUENO_AMBIGUO} con _owner_pick sobre TODOS los docs."""
    grupos: dict[int, list] = {}
    for x in docs:
        v = _vmid_of(x.to_dict() or {})
        if v is not None:
            grupos.setdefault(v, []).append(x)
    return {v: _owner_pick(g) for v, g in grupos.items()}


def _ded_validated_raw(doc_id: str, doc: dict, claims: int, ledger) -> tuple[str, str]:
    """Par dedicado aplicable de un doc: vivo, unico dueño de su vmid y
    conforme al ledger. `ledger` es {id: ranura} o un callable(index)."""
    hel, fsn = _ded_pair(doc)
    if not (hel or fsn):
        return "", ""
    if claims != 1:
        logger.warning("dedicada: vmid %s reclamado por %d docs vivos; no se aplica a ninguno",
                       doc.get("proxmoxId"), claims)
        return "", ""
    index = (doc.get("egressDedicatedIpv4") or {}).get("index")
    try:
        slot = ledger(index) if callable(ledger) else (ledger or {}).get(str(int(index)))
    except (TypeError, ValueError):
        slot = None
    if not _ded_matches_slot(doc_id, doc, slot):
        logger.warning("dedicada: espejo de servers/%s no coincide con el ledger; ignorado", doc_id)
        return "", ""
    return hel, fsn


def _egress_pair(doc: dict) -> tuple[str, str]:
    """(hel, fsn) de `servers.egressIpv4`, o ("", "") si no hay par legible."""
    a = doc.get("egressIpv4") if isinstance(doc, dict) else None
    if not isinstance(a, dict):
        return "", ""
    return str(a.get("hel") or "").strip(), str(a.get("fsn") or "").strip()


# ---------------------------------------------------------------------------
# Rutas por VM del modelo nuevo (IDENT)
# ---------------------------------------------------------------------------
# Con el direccionamiento independiente del nodo, la dirección del invitado NO
# dice dónde está; lo dice `nodeId`. Así que además del mapa de puertos, la base
# mantiene una ruta por VM hacia el túnel del nodo que la aloja. Eso es lo único
# que se mueve en una migración, y es lo que sustituye a entrar en Windows.
#
# IDENT_PREFIX vacío = función DESACTIVADA: nada cambia para el modelo viejo.
# Ver base/docs/egress-failover-e-ipv6-estable.md §4.3 / §13.
IDENT_PREFIX = (os.environ.get("IDENT_PREFIX") or "").strip()
TUNNEL_IFACE_PREFIX = os.environ.get("TUNNEL_IFACE_PREFIX", "tun-")
# Trozo del /64 de identidad reservado al tránsito de los túneles. NO son VMs y
# este script NUNCA debe tocar sus rutas (ver _managed_route_dst).
TRANSIT_PREFIX = os.environ.get("TRANSIT_PREFIX", "2a01:4f9:c01f:e:ffff::/112")
# Rango de las IPv4 privadas de las VMs. El de los nodos (10.65/16) es aparte y
# no se gestiona desde aquí.
VM_V4_PREFIX = os.environ.get("VM_V4_PREFIX", "10.64.0.0/16")

# --- tuneles base<->nodo: tabla de nodos generada -----------------------------
# El lado BASE de los tuneles (neuravps-base-tunnels.sh) lee esta tabla. Se
# genera aqui y NO se toca a mano: mantenerla en las dos bases era el ultimo
# paso manual para convertir un nodo, y un fichero copiado a mano en dos sitios
# diverge tarde o temprano.
TUNNEL_NODES_FILE = Path(
    os.environ.get("TUNNEL_NODES_FILE", "/etc/neuravps/tunnel-nodes.conf")
)
TUNNEL_UNIT = os.environ.get("TUNNEL_UNIT", "neuravps-base-tunnels.service")
# El /112 de transito da 4096 huecos de 16 direcciones; el hueco 0 esta
# RESERVADO para las direcciones canonicas de las bases.
TUNNEL_SLOT_MIN, TUNNEL_SLOT_MAX = 1, 4095




def _ident_network():
    """La red IDENT como objeto, o None si la función está desactivada."""
    if not IDENT_PREFIX:
        return None
    try:
        return ipaddress.IPv6Network(IDENT_PREFIX, strict=False)
    except ValueError:
        logger.error("IDENT_PREFIX inválido: %r — rutas por VM DESACTIVADAS", IDENT_PREFIX)
        return None


def _is_ident(ipv6: str) -> bool:
    net = _ident_network()
    if net is None:
        return False
    try:
        return ipaddress.IPv6Address(str(ipv6).strip()) in net
    except ValueError:
        return False


def tunnel_iface_for_node(node_id: str) -> str | None:
    """`0000228-AX162-2-LTD` -> `tun-p228`. None si no se puede derivar."""
    alias = node_short_alias(node_id or "")
    return f"{TUNNEL_IFACE_PREFIX}{alias}" if alias else None


def _iface_exists(iface: str) -> bool:
    return Path(f"/sys/class/net/{iface}").exists()


def reconcile_vm_routes(desired: dict[int, dict]) -> None:
    """Rutas /128 (y /32 de la IPv4 privada) hacia el túnel del nodo de cada VM.

    Sólo actúa sobre VMs cuya IPv6 cae dentro de IDENT_PREFIX, así que durante
    el despliegue las del modelo viejo pasan intactas: su dirección vive en el
    /64 del nodo y se enruta nativamente, sin ruta ni túnel.

    Reconcilia de verdad — instala lo que falta y RETIRA lo que sobra — para que
    una migración deje de apuntar al túnel del nodo anterior.
    """
    if _ident_network() is None:
        return

    quieren: dict[str, str] = {}   # destino -> interfaz
    sin_tunel: list[int] = []
    for vmid, ent in desired.items():
        ipv6 = (ent.get("ipv6") or "").strip()
        if not _is_ident(ipv6):
            continue
        iface = tunnel_iface_for_node(ent.get("nodeId") or "")
        if not iface or not _iface_exists(iface):
            sin_tunel.append(vmid)
            continue
        quieren[f"{ipv6}/128"] = iface
        ipv4 = (ent.get("ipv4") or "").strip()
        if ipv4:
            quieren[f"{ipv4}/32"] = iface

    if sin_tunel:
        # No es fatal: la VM sigue alcanzable por el camino viejo si lo tiene.
        # Pero es exactamente lo que hay que mirar si una VM del modelo nuevo
        # deja de responder tras una migración.
        logger.warning(
            "rutas: %d VM(s) del modelo nuevo sin túnel en esta base (nodo sin "
            "preparar o interfaz ausente): %s",
            len(sin_tunel), sorted(sin_tunel)[:20],
        )

    for familia, flag in (("-6", "inet6"), ("-4", "inet")):
        # Sólo se tocan rutas cuyo destino cae en los prefijos gestionados y
        # cuya salida es un túnel: cualquier otra cosa de la tabla es ajena.
        try:
            actuales_raw = run(["ip", familia, "route", "show"], check=False)
        except Exception:  # pylint: disable=broad-except
            logger.exception("rutas: no se pudo leer la tabla %s", flag)
            continue
        actuales: dict[str, str] = {}
        for line in actuales_raw.splitlines():
            parts = line.split()
            if len(parts) < 3 or "dev" not in parts:
                continue
            dst = parts[0]
            iface = parts[parts.index("dev") + 1]
            if not iface.startswith(TUNNEL_IFACE_PREFIX):
                continue
            if "/" not in dst:
                dst = f"{dst}/128" if familia == "-6" else f"{dst}/32"
            actuales[dst] = iface

        esperadas = {d: i for d, i in quieren.items()
                     if (":" in d) == (familia == "-6")}

        for dst, iface in sorted(esperadas.items()):
            if actuales.get(dst) != iface:
                run(["ip", familia, "route", "replace", dst, "dev", iface], check=False)
                logger.info("ruta %s -> %s", dst, iface)
        for dst, iface in sorted(actuales.items()):
            if dst in esperadas:
                continue
            # Sólo se retira lo que está DENTRO de los prefijos gestionados: el
            # tránsito de los túneles y las rutas del propio nodo no se tocan.
            if not _managed_route_dst(dst):
                continue
            run(["ip", familia, "route", "del", dst, "dev", iface], check=False)
            logger.info("ruta RETIRADA %s (estaba en %s)", dst, iface)


def _transit_network():
    """Rango de tránsito de los túneles. Vive DENTRO del /64 de identidad."""
    try:
        return ipaddress.IPv6Network(TRANSIT_PREFIX, strict=False)
    except ValueError:
        return None


def _managed_route_dst(dst: str) -> bool:
    """True si el destino es una VM del modelo nuevo (y por tanto retirable).

    ⚠️ El tránsito de los túneles vive DENTRO del /64 de identidad, así que sin
    excluirlo explícitamente este reconciliador BORRARÍA las rutas de los
    propios túneles y dejaría la base sin camino a ningún nodo. Misma trampa que
    la regla de política del nodo (§13): el prefijo de identidad no es
    homogéneo, tiene un trozo reservado para infraestructura.
    """
    addr = dst.split("/", 1)[0]
    if ":" in addr:
        if not _is_ident(addr):
            return False
        tnet = _transit_network()
        try:
            if tnet is not None and ipaddress.IPv6Address(addr) in tnet:
                return False        # tránsito: NUNCA se toca
        except ValueError:
            return False
        return True
    try:
        # Sólo el rango de VMs. El de los nodos (10.65/16) no se gestiona aquí.
        return ipaddress.IPv4Address(addr) in ipaddress.IPv4Network(VM_V4_PREFIX)
    except ValueError:
        return False


def _firewall_flag(firewall: object, key: str, default: bool = True) -> bool:
    if not isinstance(firewall, dict):
        return default
    val = firewall.get(key)
    if not isinstance(val, bool):
        return default
    return val


def desired_from_state() -> dict[int, dict]:
    """vmid -> {ipv6, rdp, samba} from STATE_FILE (on-box snapshot).

    Reads `rdpEnabled` / `sambaEnabled` flags. Older state files written
    before per-service flags existed only carry `ipv6` plus the `rdp` /
    `samba` port numbers — for those, we default both flags to True.
    """
    out: dict[int, dict] = {}
    raw = read_state()
    if not isinstance(raw, dict):
        return out
    for k, d in raw.items():
        try:
            vmid = int(k)
        except (TypeError, ValueError):
            continue
        if not isinstance(d, dict):
            continue
        ipv6 = d.get("ipv6")
        if not ipv6:
            continue
        s = str(ipv6).strip()
        try:
            normalize_ipv6(s)
        except ValueError:
            continue
        if not (0 <= vmid <= VMID_MAX):
            continue
        rdp_flag = d.get("rdpEnabled", True)
        samba_flag = d.get("sambaEnabled", True)
        ssh_flag = d.get("sshEnabled", True)
        net_flag = d.get("internetEnabled", True)
        out[vmid] = _server_entry(
            s,
            rdp=bool(rdp_flag) if isinstance(rdp_flag, bool) else True,
            samba=bool(samba_flag) if isinstance(samba_flag, bool) else True,
            ssh=bool(ssh_flag) if isinstance(ssh_flag, bool) else True,
            node_id=d.get("nodeId") or "",
            ipv4=d.get("ipv4") or "",
            # Un fichero de estado viejo no trae el campo. Por defecto CON
            # Internet: equivocarse hacia "abierto" deja a un cliente con red
            # de más; hacia "cerrado" lo deja sin ella y sin saber por qué.
            internet=bool(net_flag) if isinstance(net_flag, bool) else True,
            egress_hel=d.get("egressHel") or "",
            egress_fsn=d.get("egressFsn") or "",
            ipv6_enabled=d.get("ipv6Enabled") is True,
            ded_hel=d.get("egressDedHel") or "",
            ded_fsn=d.get("egressDedFsn") or "",
        )
    return out


def firestore_list_configured_servers() -> dict[int, dict]:
    """proxmoxId -> {ipv6, rdp, samba} from Firestore servers collection.

    `rdp`/`samba` come from the server's `firewall.rdpEnabled` /
    `firewall.sambaEnabled` boolean fields and default to True when
    missing or non-boolean.
    """
    if not ensure_firebase():
        logger.error("Firebase required for full sync")
        sys.exit(1)
    db = firestore.client()
    out: dict[int, dict] = {}
    docs = list(db.collection("servers").stream())
    claims = _ded_claims(docs)
    con_espejo = any(isinstance((x.to_dict() or {}).get("egressDedicatedIpv4"), dict) for x in docs)
    ledger = _ded_ledger_all() if con_espejo else {}
    # Un dueño por vmid con la MISMA regla que `sync <vmid>` y `sync egress`
    # (Codex r4 #4): antes ganaba el ultimo doc enumerado, tambien uno en
    # borrado frente al vivo.
    previo = None
    for vmid, doc in sorted(_owners_by_vmid(docs).items()):
        if doc is DUENO_AMBIGUO:
            if previo is None:
                previo = desired_from_state()
            ent = previo.get(vmid)
            logger.warning("vmid %s reclamado por varios docs vivos: conservo su entrada "
                           "anterior%s, sin dedicada", vmid, "" if ent else " (no habia)")
            if ent:
                out[vmid] = dict(ent, egressDedHel="", egressDedFsn="")
            continue
        if doc is None:
            continue
        d = doc.to_dict() or {}
        ipv6 = d.get("ipv6")
        if not ipv6:
            continue
        s = str(ipv6).strip()
        try:
            normalized = normalize_ipv6(s)
        except ValueError:
            logger.warning("Skip server %s: bad ipv6 %s", doc.id, s)
            continue
        firewall = d.get("firewall")
        egress_hel, egress_fsn = _egress_pair(d)
        ded_hel, ded_fsn = _ded_validated(doc.id, d, claims.get(vmid, 0), ledger)
        out[vmid] = _server_entry(
            normalized,
            rdp=_firewall_flag(firewall, "rdpEnabled", True),
            samba=_firewall_flag(firewall, "sambaEnabled", True),
            ssh=_firewall_flag(firewall, "sshEnabled", True),
            internet=_firewall_flag(firewall, "internetEnabled", True),
            ipv6_enabled=_firewall_flag(firewall, "ipv6Enabled", False),
            node_id=d.get("nodeId") or "",
            ipv4=d.get("ipv4") or "",
            egress_hel=egress_hel,
            egress_fsn=egress_fsn,
            ded_hel=ded_hel,
            ded_fsn=ded_fsn,
        )
    return out


# `sync <vmid>` que conservo la red de la VM pero NO pudo aplicar lo pedido
# porque no supo leer el doc del servidor (LecturaIncompleta): ni exito ni
# error permanente. El que llama (Cloud Function del firewall) lo trata como
# fallo reintentable y nunca confirma el cambio al cliente (Codex r4 #1).
# 75 = EX_TEMPFAIL de sysexits.h.
EXIT_PENDIENTE = 75
SYNC_PENDIENTE = "pendiente"


class LecturaIncompleta(Exception):
    """`sync <vmid>`: no se pudo saber con certeza quien es el dueño del vmid
    (Firebase sin iniciar, una de las dos consultas fallo, o dos docs VIVOS
    lo reclaman). No es una ausencia: el que llama conserva el ultimo DNAT y
    pool validos y no publica la dedicada (Codex r3 #3)."""


def firestore_server_for_vmid(vmid: int) -> dict | None:
    """{ipv6, rdp, samba, ...} del dueño del vmid, None si su AUSENCIA esta
    confirmada (la consulta, entero y texto a la vez, correcta y sin dueño
    con IPv6), o LecturaIncompleta si no se puede saber (Codex r3 #3, r4 #4):

    - el dueño lo elige `_owner_pick`, la misma regla que el sync completo y
      `sync egress`: el doc VIVO; un doc en borrado nunca gana a uno vivo; si
      solo quedan docs en borrado, el de menor id con IPv6, sin dedicada;
    - dos docs vivos con el mismo vmid -> LecturaIncompleta (no hay dueño
      unico: ni se borra su red ni se publica una dedicada);
    - un error en la consulta -> LecturaIncompleta, nunca None (el que llama
      haria `desired.pop(vmid)` y quitaria la red de una VM sin add-on)."""
    if not ensure_firebase():
        raise LecturaIncompleta("Firebase no disponible")
    db = firestore.client()
    # UNA consulta con los dos tipos (`in` [entero, texto]) = una sola
    # instantanea: con dos consultas, un proxmoxId que cambiara de tipo entre
    # una y otra no aparecia en ninguna y la ausencia era falsa (Codex r4 #4).
    # El sync completo acepta los dos tipos (int(pid)); esta via debe ver lo
    # mismo. Hoy (02/12) todos son enteros.
    valores = [vmid, str(vmid)]
    try:
        coll = db.collection("servers")
        query = (coll.where(filter=FieldFilter("proxmoxId", "in", valores))
                 if FIELD_FILTER_AVAILABLE else coll.where("proxmoxId", "in", valores))
        docs = list(query.limit(10).stream())
    except Exception as e:  # pylint: disable=broad-except
        raise LecturaIncompleta(f"consulta del vmid {vmid}: {e}") from e
    if len(docs) >= 10:
        raise LecturaIncompleta(f"vmid {vmid}: 10 docs o mas, lectura no exhaustiva")
    owner = _owner_pick(docs)
    if owner is DUENO_AMBIGUO:
        raise LecturaIncompleta(f"vmid {vmid} reclamado por varios docs vivos "
                                f"{sorted(x.id for x in docs)}")
    claims = 1 if owner is not None and _ded_live(owner.to_dict() or {}) else 0
    for doc in [owner] if owner is not None else []:
        d = doc.to_dict() or {}
        ipv6 = d.get("ipv6")
        if not ipv6:
            continue
        s = str(ipv6).strip()
        try:
            normalized = normalize_ipv6(s)
        except ValueError:
            return None
        firewall = d.get("firewall")
        egress_hel, egress_fsn = _egress_pair(d)
        ded_hel, ded_fsn = "", ""
        if any(_ded_pair(d)):
            # Solo con espejo. Los dueños con el vmid como texto ya estan en
            # `docs` (consulta de arriba).
            try:
                if not _ded_maps_exist():
                    raise RuntimeError("estructura dedicada no instalada")
            except Exception as e:  # pylint: disable=broad-except
                logger.warning("dedicada: no pude comprobar dueños de vm %s: %s", vmid, e)
                claims = 0
            ded_hel, ded_fsn = _ded_validated(doc.id, d, claims, _ded_slot)
        return _server_entry(
            normalized,
            rdp=_firewall_flag(firewall, "rdpEnabled", True),
            samba=_firewall_flag(firewall, "sambaEnabled", True),
            ssh=_firewall_flag(firewall, "sshEnabled", True),
            internet=_firewall_flag(firewall, "internetEnabled", True),
            ipv6_enabled=_firewall_flag(firewall, "ipv6Enabled", False),
            # Sin estos dos, una VM del modelo nuevo sincronizada de una en una
            # se queda sin nodo conocido y su ruta /128 no se puede mover. El
            # cargador masivo si los pasaba; este se habia quedado atras.
            node_id=d.get("nodeId") or "",
            ipv4=d.get("ipv4") or "",
            egress_hel=egress_hel,
            egress_fsn=egress_fsn,
            ded_hel=ded_hel,
            ded_fsn=ded_fsn,
        )
    return None


# --- Dynamic DNAT via nftables maps -------------------------------------------
#
# The NAT chain contains four persistent rules declared in
# /etc/nftables.conf (see base/docs/netns-jool-nat46-nat66-guide.md §7):
#
#   tcp dport @rdp_tcp_map dnat ip6 to tcp dport map @rdp_tcp_map
#   udp dport @rdp_udp_map dnat ip6 to udp dport map @rdp_udp_map
#   tcp dport @smb_tcp_map dnat ip6 to tcp dport map @smb_tcp_map
#   tcp dport @ssh_tcp_map dnat ip6 to tcp dport map @ssh_tcp_map
#
# This script only populates the ELEMENTS of those maps; structure stays
# in nftables.conf so it survives reboots and full rule reloads. Each
# reconcile is applied as a single atomic `nft -f -` transaction.

DNAT_MAP_RDP_TCP = "rdp_tcp_map"
DNAT_MAP_RDP_UDP = "rdp_udp_map"
DNAT_MAP_SMB_TCP = "smb_tcp_map"
DNAT_MAP_SSH_TCP = "ssh_tcp_map"
DNAT_MAPS = (DNAT_MAP_RDP_TCP, DNAT_MAP_RDP_UDP, DNAT_MAP_SMB_TCP, DNAT_MAP_SSH_TCP)

RDP_TARGET_PORT = 3389
SMB_TARGET_PORT = 445
SSH_TARGET_PORT = 22


def _build_desired_map_elements(
    desired: dict[int, dict],
) -> dict[str, dict[int, tuple[str, int]]]:
    """Build {map_name: {external_port: (target_ipv6, target_port)}}.

    A VM only contributes RDP and/or SMB elements when the matching
    firewall flag in `desired[vmid]` is True. Disabled services are
    omitted entirely so BASE drops the connection (no DNAT match in
    prerouting => no entry in the forward chain's `ct status dnat`
    accept rule => packet hits the default drop policy).
    """
    out: dict[str, dict[int, tuple[str, int]]] = {m: {} for m in DNAT_MAPS}
    for vmid in sorted(desired.keys()):
        vmid = check_vmid(vmid)
        entry = desired[vmid]
        target_ipv6 = normalize_ipv6(entry["ipv6"])
        samba_p, rdp_p, ssh_p = vm_ports(vmid)
        if entry.get("rdp", True):
            out[DNAT_MAP_RDP_TCP][rdp_p] = (target_ipv6, RDP_TARGET_PORT)
            if INCLUDE_UDP_RDP:
                out[DNAT_MAP_RDP_UDP][rdp_p] = (target_ipv6, RDP_TARGET_PORT)
        if entry.get("samba", True):
            out[DNAT_MAP_SMB_TCP][samba_p] = (target_ipv6, SMB_TARGET_PORT)
        if entry.get("ssh", True):
            out[DNAT_MAP_SSH_TCP][ssh_p] = (target_ipv6, SSH_TARGET_PORT)
    return out


def _map_exists(map_name: str) -> bool:
    result = subprocess.run(
        ["nft", "list", "map", NFT_DNAT_FAMILY, NFT_DNAT_TABLE, map_name],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0


def _ensure_maps_exist():
    try:
        missing = [m for m in DNAT_MAPS if not _map_exists(m)]
    except FileNotFoundError:
        logger.error("nft binary not found")
        sys.exit(1)
    if not missing:
        return
    logger.error(
        "Missing nftables map(s) in %s/%s: %s. Declare them in "
        "/etc/nftables.conf (see netns-jool-nat46-nat66-guide.md §7) and "
        "reload nftables before running sync.",
        NFT_DNAT_FAMILY,
        NFT_DNAT_TABLE,
        ", ".join(missing),
    )
    sys.exit(1)


def _apply_nft_transaction(lines: list[str]):
    if not lines:
        return
    payload = "\n".join(lines) + "\n"
    result = subprocess.run(
        ["nft", "-f", "-"],
        input=payload,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        logger.error(
            "nft transaction failed: %s",
            (result.stderr or result.stdout or "").strip(),
        )
        logger.error("Transaction was:\n%s", payload)
        sys.exit(1)


def _cleanup_legacy_managed_rules() -> int:
    """Remove per-rule managed DNAT entries from the pre-map version.

    Earlier versions added one nft rule per VM/service/protocol in
    `ip6 nat prerouting` tagged with a comment starting with
    ``MANAGED_RULE_COMMENT_PREFIX``. The map-based design makes those
    obsolete; this function drops them on first run after upgrade.
    """
    result = subprocess.run(
        [
            "nft",
            "-a",
            "list",
            "chain",
            NFT_DNAT_FAMILY,
            NFT_DNAT_TABLE,
            NFT_DNAT_CHAIN,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return 0
    handles: list[int] = []
    for line in (result.stdout or "").splitlines():
        if MANAGED_RULE_COMMENT_PREFIX not in line:
            continue
        m = re.search(r"# handle (\d+)\s*$", line.strip())
        if m:
            handles.append(int(m.group(1)))
    if not handles:
        return 0
    logger.info("Removing %d legacy per-rule managed DNAT entries", len(handles))
    removed = 0
    for handle in sorted(handles, reverse=True):
        delete_result = subprocess.run(
            [
                "nft",
                "delete",
                "rule",
                NFT_DNAT_FAMILY,
                NFT_DNAT_TABLE,
                NFT_DNAT_CHAIN,
                "handle",
                str(handle),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if delete_result.returncode == 0:
            removed += 1
        else:
            logger.warning(
                "Failed deleting legacy handle %s: %s",
                handle,
                (delete_result.stderr or "").strip(),
            )
    return removed


def _write_include_file(lines: list[str]):
    """Persist the same elements to NFT_INCLUDE_FILE so any nftables reload
    (boot, manual, package) restores DNAT state without needing Firestore.
    The companion include directive lives inside `table ip6 nat` in
    /etc/nftables.conf (see netns-jool-nat46-nat66-guide.md §7)."""
    try:
        NFT_INCLUDE_FILE.parent.mkdir(parents=True, exist_ok=True)
        body = "# generated by sync-base-nat.py - do not edit\n"
        body += "\n".join(lines) + ("\n" if lines else "")
        tmp = NFT_INCLUDE_FILE.with_suffix(NFT_INCLUDE_FILE.suffix + ".tmp")
        tmp.write_text(body)
        os.replace(tmp, NFT_INCLUDE_FILE)
    except OSError as e:
        logger.warning("Failed writing nft include file %s: %s", NFT_INCLUDE_FILE, e)


def reconcile_dynamic_dnat_rules(desired: dict[int, str]):
    _ensure_maps_exist()
    _cleanup_legacy_managed_rules()

    desired_by_map = _build_desired_map_elements(desired)

    flush_lines: list[str] = []
    element_lines: list[str] = []
    for map_name in DNAT_MAPS:
        flush_lines.append(f"flush map {NFT_DNAT_FAMILY} {NFT_DNAT_TABLE} {map_name}")
        for ext_port in sorted(desired_by_map[map_name].keys()):
            ipv6, tgt_port = desired_by_map[map_name][ext_port]
            element_lines.append(
                f"add element {NFT_DNAT_FAMILY} {NFT_DNAT_TABLE} {map_name} "
                f"{{ {ext_port} : {ipv6} . {tgt_port} }}"
            )

    _apply_nft_transaction(flush_lines + element_lines)
    _write_include_file(element_lines)

    logger.info(
        "Dynamic DNAT reconcile (maps): rdp_tcp=%d rdp_udp=%d smb_tcp=%d ssh_tcp=%d",
        len(desired_by_map[DNAT_MAP_RDP_TCP]),
        len(desired_by_map[DNAT_MAP_RDP_UDP]),
        len(desired_by_map[DNAT_MAP_SMB_TCP]),
        len(desired_by_map[DNAT_MAP_SSH_TCP]),
    )


# --- vm-no-internet servido desde la BASE -------------------------------------
#
# Antes esto vivía en el firewall POR VM del nodo (grupo `vm-no-internet` de
# cluster.fw). Traerlo aquí no es orden: es que el interruptor sigue
# funcionando CON EL NODO CAÍDO. Antes, con el nodo apagado no había forma de
# cortarle Internet a una VM, y al volver arrancaba con Internet antes de que
# nadie pudiera reaccionar — justo el caso malo si dentro hay un robot.
#
# Las reglas que consumen estos sets están en /etc/nftables.conf, al principio
# de `chain forward`, y distinguen la salida de la VM (ct direction original,
# se corta) de la respuesta a un RDP entrante (reply, se deja pasar).
NFT_FILTER_FAMILY = os.environ.get("NFT_FILTER_FAMILY", "inet")
NFT_FILTER_TABLE = os.environ.get("NFT_FILTER_TABLE", "filter")
SET_SIN_INET6 = "sin_internet6"
SET_SIN_INET4 = "sin_internet4"
# Fichero aparte del de los mapas DNAT a propósito: aquél se incluye ANTES de
# que `table inet filter` esté declarada, y un `add element` sobre una tabla que
# aún no existe rompe la recarga entera.
NFT_SIN_INET_FILE = Path(
    os.environ.get("NFT_SIN_INET_FILE", "/etc/nftables.d/base-nat-sin-internet.nft")
)


def _nft_set_exists(nombre: str) -> bool:
    return subprocess.run(
        ["nft", "list", "set", NFT_FILTER_FAMILY, NFT_FILTER_TABLE, nombre],
        capture_output=True, text=True, check=False,
    ).returncode == 0


def _nft_set_members(nombre: str) -> set[str]:
    r = subprocess.run(
        ["nft", "-j", "list", "set", NFT_FILTER_FAMILY, NFT_FILTER_TABLE, nombre],
        capture_output=True, text=True, check=False,
    )
    if r.returncode != 0:
        return set()
    try:
        datos = json.loads(r.stdout)
    except ValueError:
        return set()
    fuera: set[str] = set()
    for obj in datos.get("nftables", []):
        for elem in (obj.get("set", {}) or {}).get("elem", []) or []:
            if isinstance(elem, str):
                fuera.add(elem)
    return fuera


def _corta_conexiones(direcciones: list[str]) -> int:
    """Mata las conexiones ya abiertas de esas direcciones.

    Sin esto la regla nueva no se nota: un flujo ya establecido está descargado
    en el flowtable y sus paquetes se saltan la cadena entera, así que el robot
    de dentro seguiría hablando con su bróker durante horas. Es el equivalente
    del `reset_conntrack` que hacía el disparador cuando esto vivía en el nodo.
    """
    if not direcciones:
        return 0
    n = 0
    for addr in direcciones:
        for sentido in ("--src", "--dst"):
            r = subprocess.run(
                ["conntrack", "-D", sentido, addr],
                capture_output=True, text=True, check=False,
            )
            # rc=1 = no había ninguna. Solo es un fallo si falta el binario.
            if r.returncode not in (0, 1):
                logger.warning("conntrack -D %s %s: %s", sentido, addr,
                               (r.stderr or "").strip()[:120])
            else:
                n += (r.stderr or "").count("deleted")
    return n


def reconcile_sin_internet(desired: dict[int, dict]) -> None:
    """Repuebla los sets de VMs sin Internet y corta lo que ya estaba abierto."""
    if not _nft_set_exists(SET_SIN_INET6):
        # Base sin la parte de nftables instalada todavía. No es un error: el
        # resto de la sincronización tiene que seguir funcionando igual.
        logger.info("sin_internet: sets no declarados en nftables; omito")
        return

    v6: list[str] = []
    v4: list[str] = []
    for vmid in sorted(desired):
        entrada = desired[vmid]
        if entrada.get("internet", True):
            continue
        try:
            v6.append(normalize_ipv6(entrada["ipv6"]))
        except (KeyError, ValueError):
            logger.warning("sin_internet: vm %s con ipv6 ilegible; omito", vmid)
            continue
        bruta4 = str(entrada.get("ipv4") or "").strip()
        if bruta4:
            try:
                v4.append(normalize_ipv4(bruta4))
            except ValueError:
                logger.warning("sin_internet: vm %s con ipv4 ilegible: %s", vmid, bruta4)

    antes6 = _nft_set_members(SET_SIN_INET6)
    antes4 = _nft_set_members(SET_SIN_INET4)

    lineas = [
        f"flush set {NFT_FILTER_FAMILY} {NFT_FILTER_TABLE} {SET_SIN_INET6}",
        f"flush set {NFT_FILTER_FAMILY} {NFT_FILTER_TABLE} {SET_SIN_INET4}",
    ]
    elementos = [
        f"add element {NFT_FILTER_FAMILY} {NFT_FILTER_TABLE} {SET_SIN_INET6} {{ {a} }}"
        for a in v6
    ] + [
        f"add element {NFT_FILTER_FAMILY} {NFT_FILTER_TABLE} {SET_SIN_INET4} {{ {a} }}"
        for a in v4
    ]
    _apply_nft_transaction(lineas + elementos)

    try:
        NFT_SIN_INET_FILE.parent.mkdir(parents=True, exist_ok=True)
        cuerpo = "# generado por sync-base-nat.py - no editar a mano\n"
        cuerpo += "\n".join(elementos) + ("\n" if elementos else "")
        tmp = NFT_SIN_INET_FILE.with_suffix(NFT_SIN_INET_FILE.suffix + ".tmp")
        tmp.write_text(cuerpo)
        os.replace(tmp, NFT_SIN_INET_FILE)
    except OSError as e:
        logger.warning("sin_internet: no pude escribir %s: %s", NFT_SIN_INET_FILE, e)

    # Solo las que ACABAN de perder Internet: cortar las de las demás sería
    # tirarle la sesión a quien no ha cambiado nada.
    nuevas = [a for a in v6 if a not in antes6] + [a for a in v4 if a not in antes4]
    matadas = _corta_conexiones(nuevas)

    logger.info(
        "sin_internet reconcile: %d VM(s) sin Internet (v6=%d v4=%d), "
        "%d dirección(es) recién cortada(s), %d conexión(es) matada(s)",
        len(v6), len(v6), len(v4), len(nuevas), matadas,
    )


# --- Pools de IPv4 de salida por VM --------------------------------------------
#
# POR QUE. Hoy todos los invitados de una region salen a Internet por UNA IPv4:
# la principal de la base que sostiene la VIP de la region. Tras las
# desconexiones masivas de Darwinex-Demo, los terminales de detras de la IP de
# Helsinki tardan 37-85 min en poder volver a entrar (limitacion por IP en el
# broker). Con un bloque por region, cada VM tiene su PAR fijo —una direccion
# de cada bloque— y la carga se reparte entre ~62 IPs.
#
# COMO. Dos mapas `ip nat egress_hel4` / `egress_fsn4` (IPv4 privada -> publica)
# y una cadena `egress_pools` a la que salta postrouting ANTES de la regla
# general `ip saddr 10.64.0.0/16 ... snat to <IP principal>`, que se queda como
# red de seguridad (ver persist-egress-pools-nft.py):
#
#   iifname "tun-hp*" ip saddr @egress_hel4 snat to ip saddr map @egress_hel4
#   iifname "tun-fp*" ip saddr @egress_fsn4 snat to ip saddr map @egress_fsn4
#   iifname "tun-hp*" ip saddr @egress_fsn4 snat to ip saddr map @egress_fsn4
#   iifname "tun-fp*" ip saddr @egress_hel4 snat to ip saddr map @egress_hel4
#
# La REGION la da el tunel por el que entra el paquete: `tun-hp*` estan anclados
# a la VIP de Helsinki, `tun-fp*` a la de Falkenstein. Asi sigue siendo correcto
# cuando una sola base sostiene las dos VIPs tras un failover.
#
# PROPIEDAD. Un mapa solo se puebla en la base a la que Hetzner enruta ese bloque
# (`pools.<r>.activeServerIp` == MAIN_IPV4 de esta base). Hacer SNAT a una
# direccion cuyo bloque esta enrutado a la OTRA base deja las respuestas en la
# otra base, sin conntrack: la unica forma de romper la salida que tiene esto.
# Las dos ultimas reglas cubren la base que tiene la VIP de una region pero no
# su bloque (bloque adicional en una base caida, o bloque failover aun
# moviendose): la VM sale con la OTRA IP de su par, que el cliente ya conoce.
# Si esta base no tiene ningun bloque, nada casa y manda la regla general: hoy.
#
# Todo fallo degrada a "como hoy": config ausente/invalida, Firestore caido sin
# cache, mapas no declarados, par fuera del bloque. Las conexiones YA abiertas
# conservan su direccion al cambiar los mapas (conntrack): el cambio no corta.
# Freno de emergencia que no depende de Firestore: EGRESS_POOLS_FORCE_OFF=1 en
# /etc/default/base-nat y `sync-base-nat.py sync egress`.
EGRESS_REGIONS = ("hel", "fsn")
EGRESS_MAPS = {"hel": "egress_hel4", "fsn": "egress_fsn4"}
NFT_EGRESS_FAMILY = os.environ.get("NFT_EGRESS_FAMILY", "ip")
NFT_EGRESS_TABLE = os.environ.get("NFT_EGRESS_TABLE", "nat")
NFT_EGRESS_FILE = Path(
    os.environ.get("NFT_EGRESS_FILE", "/etc/nftables.d/base-nat-egress-pools.nft")
)
EGRESS_CONFIG_CACHE = Path(
    os.environ.get("EGRESS_CONFIG_CACHE", str(STATE_DIR / "egress-pools.json"))
)
EGRESS_POOLS_FORCE_OFF = parse_bool_env("EGRESS_POOLS_FORCE_OFF", False)
MAIN_IPV4 = (os.environ.get("MAIN_IPV4") or "").strip()
_EGRESS_FORBIDDEN = tuple(ipaddress.IPv4Network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16",
    "172.16.0.0/12", "192.168.0.0/16", "224.0.0.0/3",
))
_EGRESS_MAX_ADDRESSES = 4096


def _egress_maps_exist() -> bool:
    for nombre in EGRESS_MAPS.values():
        r = subprocess.run(
            ["nft", "list", "map", NFT_EGRESS_FAMILY, NFT_EGRESS_TABLE, nombre],
            capture_output=True, text=True, check=False,
        )
        if r.returncode != 0:
            return False
    return True


class _FromCache(dict):
    """Config leida de la cache local (Firestore no contesto)."""


class _NoConfig:
    """Ni Firestore ni cache: para el plan es «ausente», pero no se cachea."""

    def __bool__(self):
        return False


NO_CONFIG = _NoConfig()


def _write_config_cache(doc_id: str, cache: Path, raw) -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = cache.with_suffix(".tmp")
        tmp.write_text(json.dumps({"config": raw}, default=str, sort_keys=True))
        os.replace(tmp, cache)
    except OSError as e:
        logger.warning("egress: no pude cachear config/%s: %s", doc_id, e)


def _load_config_doc(doc_id: str, cache: Path, write_cache: bool = True):
    """`config/<doc_id>` crudo. Firestore primero (y se cachea en disco salvo
    write_cache=False); si Firestore no contesta, la ultima copia buena
    (_FromCache). None = ausente; NO_CONFIG = ni Firestore ni cache."""
    try:
        if not ensure_firebase():
            raise RuntimeError("firebase no disponible")
        snap = firestore.client().collection("config").document(doc_id).get()
        raw = (snap.to_dict() or {}) if snap.exists else None
        if write_cache:
            _write_config_cache(doc_id, cache, raw)
        return raw
    except Exception as e:  # pylint: disable=broad-except
        try:
            cached = json.loads(cache.read_text()).get("config")
            logger.warning("egress: Firestore no disponible (%s); uso la cache de %s", e, doc_id)
            return _FromCache(cached) if isinstance(cached, dict) else cached
        except (OSError, ValueError):
            logger.warning("egress: sin Firestore ni cache (%s); config/%s APAGADA", e, doc_id)
            return NO_CONFIG if not write_cache else None


def load_egress_config() -> dict | None:
    """`config/egressPools` crudo (ver _load_config_doc)."""
    return _load_config_doc("egressPools", EGRESS_CONFIG_CACHE)


def _egress_usable(raw_pool: dict) -> tuple[list, set] | None:
    """(bloques, direcciones utilizables) de un pool, o None si es invalido.
    Mismas reglas que functions/egress_pools.py: red/broadcast fuera salvo
    `useNetworkAndBroadcast`, `exclude` fuera, nunca espacio privado."""
    if not isinstance(raw_pool, dict) or raw_pool.get("kind") not in ("failover", "additional"):
        return None
    cidrs = raw_pool.get("cidrs")
    if not isinstance(cidrs, list) or not cidrs:
        return None
    nets = []
    try:
        for c in cidrs:
            net = ipaddress.IPv4Network(str(c).strip(), strict=True)
            if any(net.overlaps(f) for f in _EGRESS_FORBIDDEN) or any(net.overlaps(o) for o in nets):
                return None
            nets.append(net)
        exclude = {str(ipaddress.IPv4Address(str(x).strip())) for x in (raw_pool.get("exclude") or [])}
    except ValueError:
        return None
    if sum(n.num_addresses for n in nets) > _EGRESS_MAX_ADDRESSES:
        return None
    todas = raw_pool.get("useNetworkAndBroadcast") is True
    usable: set = set()
    for net in nets:
        for off in range(net.num_addresses):
            if not todas and net.prefixlen < 31 and off in (0, net.num_addresses - 1):
                continue
            addr = str(net.network_address + off)
            if addr not in exclude:
                usable.add(addr)
    return nets, usable


def _egress_fleet_ready(raw: dict, now=None) -> bool:
    """Keep fleet changes behind the notice gate or an explicit approval.

    Same contract as the API's egress_activation.fleet_activation_ready.
    Stored as ISO UTC strings so Firestore and the local cache agree.
    """
    def aware(value):
        if isinstance(value, str):
            try:
                value = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return None
        if not isinstance(value, datetime) or value.tzinfo is None:
            return None
        return value.astimezone(timezone.utc)
    current = aware(now) if now is not None else datetime.now(timezone.utc)
    if current is None:
        return False
    approval = raw.get("fleetActivationApproval")
    if isinstance(approval, dict):
        approved_at = aware(approval.get("approvedAt"))
        reason = approval.get("reason")
        if (approval.get("mode") == "immediate_operator"
                and approved_at is not None and approved_at <= current
                and isinstance(reason, str) and reason.strip()):
            return True
    notice, start = aware(raw.get("noticeCompletedAt")), aware(raw.get("fleetNotBefore"))
    return bool(notice and start and current >= start
                and start - notice >= timedelta(days=7))


def egress_plan(desired: dict[int, dict], raw: dict | None,
                main_ipv4: str) -> tuple[dict[str, dict[str, str]], list[str]]:
    """Puro. {region: {ipv4 privada: ipv4 publica}} para ESTA base + notas."""
    vacio: dict[str, dict[str, str]] = {r: {} for r in EGRESS_REGIONS}
    if EGRESS_POOLS_FORCE_OFF:
        return vacio, ["EGRESS_POOLS_FORCE_OFF=1: pools apagados en esta base"]
    if not isinstance(raw, dict):
        return vacio, ["config/egressPools ausente: pools apagados"]
    if raw.get("enabled") is not True:
        return vacio, ["enabled != true: pools apagados"]
    pools_raw = raw.get("pools") if isinstance(raw.get("pools"), dict) else {}
    pools = {r: _egress_usable(pools_raw.get(r)) for r in EGRESS_REGIONS}
    if any(p is None for p in pools.values()):
        return vacio, ["config/egressPools INVALIDA: pools apagados"]
    for a in pools["hel"][0]:
        for b in pools["fsn"][0]:
            if a.overlaps(b):
                return vacio, ["bloques hel y fsn solapados: pools apagados"]
    try:
        canary = {int(v) for v in (raw.get("canaryVmids") or [])}
    except (TypeError, ValueError):
        return vacio, ["canaryVmids ilegible: pools apagados"]
    fleet = raw.get("fleetWide") is True and _egress_fleet_ready(raw)
    try:
        main = str(ipaddress.IPv4Address(main_ipv4))
    except ValueError:
        return vacio, [f"MAIN_IPV4 {main_ipv4!r} ilegible: esta base no reclama ningun bloque"]
    propios = [r for r in EGRESS_REGIONS if pools_raw[r].get("activeServerIp") == main]
    notas = [f"bloques enrutados a esta base ({main}): {propios or 'ninguno'}"]
    if raw.get("fleetWide") is True and not fleet:
        notas.append("fleetWide pendiente de fecha y aviso completo con 7 dias: solo canarios")
    if not propios:
        return vacio, notas
    try:
        vm_net = ipaddress.IPv4Network(VM_V4_PREFIX)
    except ValueError:
        return vacio, notas + [f"VM_V4_PREFIX {VM_V4_PREFIX!r} ilegible: pools apagados"]
    plan = {r: {} for r in EGRESS_REGIONS}
    fuera = 0
    for vmid in sorted(desired):
        if not fleet and vmid not in canary:
            continue
        ent = desired[vmid]
        try:
            priv = str(ipaddress.IPv4Address(str(ent.get("ipv4") or "").strip()))
        except ValueError:
            continue
        if ipaddress.IPv4Address(priv) not in vm_net:
            continue
        for r in propios:
            pub = str(ent.get("egressHel" if r == "hel" else "egressFsn") or "").strip()
            if not pub:
                continue
            if pub not in pools[r][1]:
                fuera += 1
                continue
            if priv in plan[r]:
                notas.append(f"{priv} repetida (vm {vmid}); me quedo con la primera")
                continue
            plan[r][priv] = pub
    if fuera:
        notas.append(f"{fuera} par(es) fuera de su bloque o en direccion excluida: ignorados")
    return plan, notas


def reconcile_egress_pools(desired: dict[int, dict], raw) -> None:
    """Repuebla los dos mapas en UNA transaccion y persiste los elementos.

    `raw` es la config ya leida o un callable que la lee: asi una base SIN la
    estructura no paga ni la lectura de Firestore en cada sync de VM."""
    if not _egress_maps_exist():
        # Base sin la estructura (persist-egress-pools-nft.py sin aplicar): nada
        # que poblar, y el resto de la sincronizacion sigue igual que siempre.
        logger.debug("egress: mapas no declarados en nftables; omito")
        return
    if callable(raw):
        raw = raw()
    plan, notas = egress_plan(desired, raw, MAIN_IPV4)
    lineas = [f"flush map {NFT_EGRESS_FAMILY} {NFT_EGRESS_TABLE} {m}" for m in EGRESS_MAPS.values()]
    elementos = [
        f"add element {NFT_EGRESS_FAMILY} {NFT_EGRESS_TABLE} {EGRESS_MAPS[r]} {{ {priv} : {pub} }}"
        for r in EGRESS_REGIONS for priv, pub in sorted(plan[r].items())
    ]
    _apply_nft_transaction(lineas + elementos)
    try:
        NFT_EGRESS_FILE.parent.mkdir(parents=True, exist_ok=True)
        cuerpo = "# generado por sync-base-nat.py - no editar a mano\n"
        cuerpo += "\n".join(elementos) + ("\n" if elementos else "")
        tmp = NFT_EGRESS_FILE.with_suffix(NFT_EGRESS_FILE.suffix + ".tmp")
        tmp.write_text(cuerpo)
        os.replace(tmp, NFT_EGRESS_FILE)
    except OSError as e:
        logger.warning("egress: no pude escribir %s: %s", NFT_EGRESS_FILE, e)
    logger.info("egress reconcile: hel=%d fsn=%d | %s",
                len(plan["hel"]), len(plan["fsn"]), "; ".join(notas))


def sync_egress() -> None:
    """Solo la salida IPv4 (pools compartidos + IP dedicada MT): config y pares
    desde Firestore, sin tocar DNAT ni rutas."""
    raw = load_egress_config()
    try:
        ded_raw = load_dedicated_config() if _ded_maps_exist() else None
    except Exception as e:  # pylint: disable=broad-except
        logger.error("dedicada: no pude leer su config (mapas dedicados vacios): %r", e)
        ded_raw = None
    pools_on = isinstance(raw, dict) and raw.get("enabled") is True and not EGRESS_POOLS_FORCE_OFF
    # La dedicada lee los espejos SIEMPRE que su config exista (aunque este
    # apagada): una retirada tiene que verse para poder confirmarla (ack).
    # Pero nunca a costa de los pools: sin Firebase, solo los pools deciden si
    # se aborta (como siempre); la dedicada se queda con el estado local.
    ded_on = isinstance(ded_raw, dict)
    pares: dict[int, tuple[str, str, str, str, str]] | None = None
    ambiguos: set[int] = set()
    if ded_on and not pools_on and not ensure_firebase():
        logger.warning("dedicada: sin Firebase no leo espejos; uso el estado local")
        ded_on = False
    if pools_on or ded_on:
        if not ensure_firebase():
            logger.error("egress: Firebase requerido para leer los pares")
            ded_fail_closed("sync egress sin Firebase")
            sys.exit(1)
        pares = {}
        # Todo campo que lean _owner_pick (dueño) y el reparto: sin `ipv6`, un
        # vmid con solo un doc en borrado se quedaba sin dueño y su par
        # compartido se vaciaba (Codex r5 #1). Ver OWNER_FIELDS.
        cols = sorted(set(OWNER_FIELDS) | {"ipv4", "egressIpv4", "egressDedicatedIpv4"})
        t_leer = time.monotonic()
        try:
            docs = list(firestore.client().collection("servers").select(cols).stream())
        except Exception as e:  # pylint: disable=broad-except
            logger.error("egress: no pude leer los servidores: %r", e)
            ded_fail_closed("sync egress: lectura de servidores fallida")
            sys.exit(1)
        claims = _ded_claims(docs) if ded_on else {}
        ledger = (_ded_ledger_all() if ded_on and any(
            isinstance((x.to_dict() or {}).get("egressDedicatedIpv4"), dict) for x in docs) else {})
        logger.info("egress: lectura previa al lock: %d servidores, %d ranuras, %.2fs",
                    len(docs), len(ledger or {}), time.monotonic() - t_leer)
        # Mismo dueño que el sync completo y `sync <vmid>` (Codex r4 #4): antes
        # se quedaba el par compartido del PRIMER doc enumerado para el vmid.
        for vmid, doc in _owners_by_vmid(docs).items():
            if doc is DUENO_AMBIGUO:
                ambiguos.add(vmid)
                continue
            if doc is None:
                continue
            d = doc.to_dict() or {}
            hel, fsn = _egress_pair(d)
            dhel, dfsn = _ded_validated(doc.id, d, claims.get(vmid, 0), ledger) if ded_on else ("", "")
            pares[vmid] = (str(d.get("ipv4") or ""), hel, fsn, dhel, dfsn)
    with state_lock():
        desired = desired_from_state()
        if pares is not None:
            for vmid, ent in desired.items():
                if vmid in ambiguos:
                    # Varios docs vivos: se conserva su par compartido y no
                    # se publica dedicada (como `sync <vmid>` y el completo).
                    logger.warning("egress: vmid %s reclamado por varios docs vivos: "
                                   "conservo su par, sin dedicada", vmid)
                    ent["egressDedHel"], ent["egressDedFsn"] = "", ""
                    continue
                ipv4, hel, fsn, dhel, dfsn = pares.get(vmid, (ent.get("ipv4", ""), "", "", "", ""))
                if pools_on:
                    ent["egressHel"], ent["egressFsn"] = hel, fsn
                if ded_on:
                    ent["egressDedHel"], ent["egressDedFsn"] = dhel, dfsn
                if ipv4 and not ent.get("ipv4"):
                    ent["ipv4"] = ipv4
        reconcile_egress_pools(desired, raw)
        reconcile_egress_dedicated(desired, ded_raw, raw)
        if pares is not None or ded_on:
            write_state(_state_payload(desired))
    ded_after_lock()
    logger.info("Egress sync done (%d servers in state)", len(desired))


# --- IP dedicada MT (IPv4 de salida EXCLUSIVA por cliente) --------------------
#
# Un /25 failover por base (HEL en b1, FSN en b0) emparejados por indice como
# los pools. Mapas `ip nat egress_ded_hel4` / `egress_ded_fsn4` y cadena
# `egress_dedicated`, saltada en postrouting ANTES de `egress_pools` con el
# mismo patron de 4 reglas (region por tunel de entrada + reserva cruzada; ver
# persist-egress-dedicated-nft.py). Si nada casa, vuelve y siguen los pools y
# la general: la VM sale por su par compartido.
#
# GARANTIA DURA (Ivan 02/12): nunca dos VMs con la misma IP dedicada a la vez.
#  - Una IP que aparece en dos VMs del estado NO se aplica a ninguna (y se
#    anota): las dos caen a su par compartido hasta que se aclare.
#  - Al quitar o mover un elemento (priv -> pub) se borran las entradas de
#    conntrack de ese par (`conntrack -D -s priv -q pub`): las sesiones viejas
#    no siguen saliendo con la IP que ya es de otro.
#  - Liberacion: la ranura `releasing` (egressDedicatedSlots) solo se libera
#    cuando CADA base confirma (baseAck.<MAIN_IPV4 con guiones> = releaseId)
#    que la IP no esta en sus mapas y que no queda conntrack con ella.
#  - Los elementos NO se persisten en nftables.conf: tras un reinicio, los
#    mapas dedicados arrancan vacios hasta el primer sync con Firestore (la VM
#    sale un rato por su par compartido) en vez de cargar un mapa viejo.
#
# Rutas nulas: cada bloque dedicado de una config valida lleva `blackhole` en
# ESTA base (las dos, como los pools: en la duena es lo que impide que un
# paquete no solicitado rebote hacia el gateway; en la otra es inocuo). Nunca
# se quitan solas. El arranque las repone con EGRESS_DEDICATED_CIDRS.
#
# Freno sin Firestore: EGRESS_DEDICATED_FORCE_OFF=1 en /etc/default/base-nat y
# `sync-base-nat.py sync egress` (mapas dedicados vacios; los acks siguen).
EGRESS_DED_MAPS = {"hel": "egress_ded_hel4", "fsn": "egress_ded_fsn4"}
EGRESS_DED_CONFIG_CACHE = Path(
    os.environ.get("EGRESS_DED_CONFIG_CACHE", str(STATE_DIR / "egress-dedicated.json"))
)
EGRESS_DEDICATED_FORCE_OFF = parse_bool_env("EGRESS_DEDICATED_FORCE_OFF", False)
EGRESS_DED_SLOTS = "egressDedicatedSlots"


def _ded_take_over(desired: dict[int, dict], vmid: int, hel: str, fsn: str) -> None:
    """Quita `hel`/`fsn` de cualquier otra VM del estado local (rebind)."""
    for other, ent in desired.items():
        if other == vmid:
            continue
        if hel and ent.get("egressDedHel") == hel:
            ent["egressDedHel"] = ""
            logger.info("dedicada: %s pasa de vm %s a vm %s", hel, other, vmid)
        if fsn and ent.get("egressDedFsn") == fsn:
            ent["egressDedFsn"] = ""
            logger.info("dedicada: %s pasa de vm %s a vm %s", fsn, other, vmid)


def _ded_maps_exist() -> bool:
    for nombre in EGRESS_DED_MAPS.values():
        r = subprocess.run(
            ["nft", "list", "map", NFT_EGRESS_FAMILY, NFT_EGRESS_TABLE, nombre],
            capture_output=True, text=True, check=False,
        )
        if r.returncode != 0:
            return False
    return True


def load_dedicated_config():
    """`config/egressDedicated` crudo (ver _load_config_doc). Su cache NO se
    escribe al leer: solo despues de aplicar con exito el mapa
    (_reconcile_egress_dedicated), para que nunca guarde una config que no
    llego a aplicarse."""
    return _load_config_doc("egressDedicated", EGRESS_DED_CONFIG_CACHE, write_cache=False)


def _pool_cidrs_lenient(raw) -> list:
    out = []
    pools = raw.get("pools") if isinstance(raw, dict) else None
    if not isinstance(pools, dict):
        return out
    for r in EGRESS_REGIONS:
        p = pools.get(r)
        for c in (p.get("cidrs") or []) if isinstance(p, dict) else []:
            try:
                out.append(ipaddress.IPv4Network(str(c).strip(), strict=False))
            except ValueError:
                continue
    return out


def _ded_ledger_index(ledger) -> set:
    """{(hel, fsn, vmid)} de las ranuras `assigned` del ledger."""
    out = set()
    for slot in (ledger or {}).values():
        if not isinstance(slot, dict) or slot.get("state") != "assigned":
            continue
        try:
            out.add((str(slot.get("hel") or ""), str(slot.get("fsn") or ""), int(slot.get("vmid"))))
        except (TypeError, ValueError):
            continue
    return out


def _vm_ipv4_of(vmid: int) -> str:
    """IPv4 privada del modelo nuevo (functions: _compute_vm_ipv4)."""
    return f"10.64.{int(vmid) // 256}.{int(vmid) % 256}"


def _ded_owners(ledger, desired: dict[int, dict]) -> dict[str, str]:
    """IP dedicada -> IPv4 privada de su DUEÑO segun el ledger (ranura
    `assigned` y su vmid). No sale del estado local: un `sync <vmid> del`
    (el primer paso de una migracion, ver nat64_sync_trigger) saca la VM del
    estado sin que la IP cambie de dueño, y no debe cortar sus sesiones."""
    out: dict[str, str] = {}
    for slot in (ledger or {}).values():
        if not isinstance(slot, dict) or slot.get("state") != "assigned":
            continue
        try:
            vmid = int(slot.get("vmid"))
        except (TypeError, ValueError):
            continue
        priv = str((desired.get(vmid) or {}).get("ipv4") or "") or _vm_ipv4_of(vmid)
        for pub in (slot.get("hel"), slot.get("fsn")):
            if pub:
                out[str(pub)] = priv
    return out


def _ded_sanitize(desired: dict[int, dict], ledger) -> int:
    """Quita del estado local todo par dedicado que el ledger no respalde
    (ranura `assigned` con el mismo hel/fsn y el MISMO vmid). Asi una entrada
    vieja de state.json no puede volver a un mapa ni bloquear un ack."""
    validos = _ded_ledger_index(ledger)
    limpiadas = 0
    for vmid, ent in desired.items():
        hel, fsn = str(ent.get("egressDedHel") or ""), str(ent.get("egressDedFsn") or "")
        if not (hel or fsn):
            continue
        if (hel, fsn, vmid) not in validos:
            ent["egressDedHel"], ent["egressDedFsn"] = "", ""
            limpiadas += 1
            logger.warning("dedicada: vm %s: par %s/%s sin ranura assigned en el ledger; retirado "
                           "del estado local", vmid, hel, fsn)
    return limpiadas


_DED_IFNAME_RE = re.compile(r"^tun-[a-z0-9]{1,12}$")


def _ded_tunnels(node_id: str) -> list[str]:
    """Tuneles de ESTA base hacia el nodo de la VM (tun-hp<N> y tun-fp<N>)
    que existen. [] si el nodo es desconocido o no hay interfaz: entonces la
    VM no recibe su dedicada (anti-suplantacion: la clave del mapa es
    privada . tunel, asi que una VM con la misma IPv4 privada en OTRO nodo no
    puede salir con ella)."""
    alias = node_short_alias(str(node_id or ""))
    if not alias:
        return []
    return [t for t in (f"tun-h{alias}", f"tun-f{alias}")
            if _DED_IFNAME_RE.match(t) and _iface_exists(t)]


def dedicated_plan(desired: dict[int, dict], raw, pools_raw, main_ipv4: str,
                   ledger=None, protegidas=(), tunnels=None):
    """Puro. ({region: {(ipv4 privada, tunel): ipv4 dedicada}}, notas, bloques validos).

    La clave incluye el tunel del NODO de la VM (`tunnels(nodeId)`, por
    defecto _ded_tunnels): sin nodo/tunel conocido, no hay dedicada.

    Los bloques se devuelven con la config valida aunque este apagada (rutas
    nulas). Ante cualquier duda: mapas vacios. En concreto, vacios con config
    de la cache local o sin ledger (`ledger=None`); y solo entra un par del
    estado si el ledger tiene su ranura `assigned` con ese hel/fsn y ese vmid.
    `protegidas`: IPs que ningun bloque dedicado puede contener (IP principal,
    VIPs, puerta de enlace)."""
    vacio: dict[str, dict[str, str]] = {r: {} for r in EGRESS_REGIONS}
    if not isinstance(raw, dict):
        return vacio, ["config/egressDedicated ausente: dedicada apagada"], []
    pools_raw_d = raw.get("pools") if isinstance(raw.get("pools"), dict) else {}
    pools = {r: _egress_usable(pools_raw_d.get(r)) for r in EGRESS_REGIONS}
    if any(p is None for p in pools.values()):
        return vacio, ["config/egressDedicated INVALIDA: dedicada apagada"], []
    for a in pools["hel"][0]:
        for b in pools["fsn"][0]:
            if a.overlaps(b):
                return vacio, ["bloques dedicados hel y fsn solapados: dedicada apagada"], []
    compartidos = _pool_cidrs_lenient(pools_raw)
    for r in EGRESS_REGIONS:
        for net in pools[r][0]:
            if any(net.overlaps(c) for c in compartidos):
                return vacio, [f"bloque dedicado {net} solapa con un pool compartido: dedicada apagada"], []
            for ip in protegidas:
                try:
                    if ipaddress.IPv4Address(str(ip).strip()) in net:
                        return vacio, [f"bloque dedicado {net} contiene {ip} (IP de la base/VIP/"
                                       "puerta de enlace): dedicada apagada"], []
                except ValueError:
                    continue
    cidrs = [str(n) for r in EGRESS_REGIONS for n in pools[r][0]]
    if isinstance(raw, _FromCache):
        return vacio, ["config de la cache local (Firestore no contesto): mapas dedicados vacios"], cidrs
    if EGRESS_DEDICATED_FORCE_OFF:
        return vacio, ["EGRESS_DEDICATED_FORCE_OFF=1: dedicada apagada en esta base"], cidrs
    if raw.get("enabled") is not True:
        return vacio, ["enabled != true: dedicada apagada"], cidrs
    if ledger is None:
        return vacio, ["ledger egressDedicatedSlots no disponible: mapas dedicados vacios"], cidrs
    try:
        canary = {int(v) for v in (raw.get("canaryVmids") or [])}
    except (TypeError, ValueError):
        return vacio, ["canaryVmids ilegible: dedicada apagada"], cidrs
    fleet = raw.get("fleetWide") is True
    try:
        main = str(ipaddress.IPv4Address(main_ipv4))
    except ValueError:
        return vacio, [f"MAIN_IPV4 {main_ipv4!r} ilegible: ningun bloque dedicado"], cidrs
    propios = [r for r in EGRESS_REGIONS if pools_raw_d[r].get("activeServerIp") == main]
    notas = [f"bloques dedicados enrutados a esta base ({main}): {propios or 'ninguno'}"]
    if not propios:
        return vacio, notas, cidrs
    try:
        vm_net = ipaddress.IPv4Network(VM_V4_PREFIX)
    except ValueError:
        return vacio, notas + [f"VM_V4_PREFIX {VM_V4_PREFIX!r} ilegible: dedicada apagada"], cidrs
    validos = _ded_ledger_index(ledger)
    tunnels = tunnels or _ded_tunnels
    pares: dict[str, list[tuple[str, str, list]]] = {r: [] for r in EGRESS_REGIONS}
    fuera = sin_ranura = sin_tunel = 0
    incoherencias: list[str] = []
    for vmid in sorted(desired):
        if not fleet and vmid not in canary:
            continue
        ent = desired[vmid]
        hel, fsn = str(ent.get("egressDedHel") or "").strip(), str(ent.get("egressDedFsn") or "").strip()
        if not (hel or fsn):
            continue
        if (hel, fsn, vmid) not in validos:
            sin_ranura += 1
            continue
        # Codex r2 #9: un par RESPALDADO por el ledger con la privada ilegible
        # o fuera del prefijo es una incoherencia (mapas vacios), no un salto.
        try:
            priv = str(ipaddress.IPv4Address(str(ent.get("ipv4") or "").strip()))
        except ValueError:
            incoherencias.append(f"vm {vmid}: IPv4 privada ilegible {ent.get('ipv4')!r}")
            continue
        if ipaddress.IPv4Address(priv) not in vm_net:
            incoherencias.append(f"vm {vmid}: IPv4 privada {priv} fuera de {VM_V4_PREFIX}")
            continue
        if priv != _vm_ipv4_of(vmid):
            incoherencias.append(f"vm {vmid}: IPv4 privada {priv} distinta de la del vmid "
                                 f"({_vm_ipv4_of(vmid)})")
            continue
        tuns = [t for t in (tunnels(ent.get("nodeId") or "") or []) if _DED_IFNAME_RE.match(str(t))]
        if not tuns:
            sin_tunel += 1
            continue
        for r in propios:
            pub = hel if r == "hel" else fsn
            if not pub:
                continue
            if pub not in pools[r][1]:
                fuera += 1
                incoherencias.append(f"vm {vmid}: {pub} fuera del bloque {r} o excluida")
                continue
            pares[r].append((priv, pub, tuns))
    plan = {r: {} for r in EGRESS_REGIONS}
    for r in EGRESS_REGIONS:
        n_priv: dict[str, int] = {}
        n_pub: dict[str, int] = {}
        for priv, pub, _t in pares[r]:
            n_priv[priv] = n_priv.get(priv, 0) + 1
            n_pub[pub] = n_pub.get(pub, 0) + 1
        for pub, n in n_pub.items():
            if n > 1:
                incoherencias.append(f"IP dedicada {pub} en {n} VMs")
        for priv, n in n_priv.items():
            if n > 1:
                incoherencias.append(f"IPv4 privada {priv} en {n} VMs")
        for priv, pub, tuns in pares[r]:
            for t in tuns:
                plan[r][(priv, t)] = pub
    if incoherencias:
        # Contrato (Codex r2 #9): ante CUALQUIER incoherencia (IP dedicada
        # repetida, privada repetida, IP fuera de su bloque, privada que no es
        # la del vmid) los dos mapas quedan VACIOS, no parciales. Si los datos
        # se contradicen no hay forma fiable de saber que elementos son
        # buenos; el coste es que todos los clientes con dedicada salen un
        # rato por su par compartido (con conectividad) hasta que se corrija.
        return vacio, notas + [f"INCOHERENCIA ({'; '.join(incoherencias[:5])}"
                               f"{'…' if len(incoherencias) > 5 else ''}): mapas dedicados vacios"], cidrs
    if sin_ranura:
        notas.append(f"{sin_ranura} par(es) sin ranura assigned en el ledger: ignorados")
    if sin_tunel:
        notas.append(f"{sin_tunel} VM(s) sin tunel conocido hacia su nodo: sin dedicada")
    return plan, sorted(set(notas), key=notas.index), cidrs


def _nft_map_elements(nombre: str) -> dict[str, str]:
    """Elementos vivos de un mapa ipv4 -> ipv4. {} si no se puede leer."""
    r = subprocess.run(
        ["nft", "-j", "list", "map", NFT_EGRESS_FAMILY, NFT_EGRESS_TABLE, nombre],
        capture_output=True, text=True, check=False,
    )
    if r.returncode != 0:
        return {}
    try:
        datos = json.loads(r.stdout)
    except ValueError:
        return {}
    out: dict[str, str] = {}
    for obj in datos.get("nftables", []):
        for elem in (obj.get("map", {}) or {}).get("elem", []) or []:
            if isinstance(elem, list) and len(elem) == 2 and all(isinstance(x, str) for x in elem):
                out[elem[0]] = elem[1]
    return out


def _nft_ded_elements(nombre: str, strict: bool = False):
    """Elementos vivos de un mapa dedicado (privada . tunel -> dedicada).
    Si no se puede leer: {} (o None con `strict`, para quien necesita
    distinguir «vacio» de «no lo se»)."""
    malo = None if strict else {}
    try:
        r = subprocess.run(
            ["nft", "-j", "list", "map", NFT_EGRESS_FAMILY, NFT_EGRESS_TABLE, nombre],
            capture_output=True, text=True, check=False,
        )
    except OSError:
        return malo
    if r.returncode != 0:
        return malo
    try:
        datos = json.loads(r.stdout)
    except ValueError:
        return malo
    out: dict[tuple[str, str], str] = {}
    for obj in datos.get("nftables", []):
        for elem in (obj.get("map", {}) or {}).get("elem", []) or []:
            if not (isinstance(elem, list) and len(elem) == 2 and isinstance(elem[1], str)):
                continue
            k = elem[0]
            if isinstance(k, dict) and isinstance(k.get("concat"), list) and len(k["concat"]) == 2:
                out[(str(k["concat"][0]), str(k["concat"][1]))] = elem[1]
    return out


def _conntrack(args: list[str]) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(["conntrack", *args], capture_output=True, text=True,
                              check=False, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        logger.warning("conntrack %s: %s", " ".join(args), e)
        return None


def _ded_flush_pair(priv: str, pub: str) -> bool:
    """Borra las sesiones de `priv` que salen con `pub`. rc 1 = no habia."""
    r = _conntrack(["-D", "-s", priv, "-q", pub])
    return r is not None and r.returncode in (0, 1)


def _ded_ip_clean(pub: str) -> bool:
    """Borra TODA sesion con `pub` como origen SNAT y comprueba que no queda
    ninguna. Solo un listado CORRECTO (rc 0) y vacio cuenta como limpio: un
    `conntrack -L` fallido (p. ej. sin CAP_NET_ADMIN) sale con rc 1, stdout
    vacio y el error en stderr, y eso NO es «no hay sesiones» (Codex r2 #2).
    Medido en b0 (conntrack 1.4.8): sin sesiones, rc 0, stdout vacio y el
    resumen «0 flow entries have been shown.» en stderr."""
    r = _conntrack(["-D", "-q", pub])
    if r is None or r.returncode not in (0, 1):     # -D sin coincidencias: rc 1
        return False
    r = _conntrack(["-L", "-q", pub])
    if r is None or r.returncode != 0:
        return False
    return not any(line.strip() for line in (r.stdout or "").splitlines())


EGRESS_DED_BLACKHOLES_FILE = Path(
    os.environ.get("EGRESS_DED_BLACKHOLES_FILE", str(STATE_DIR / "egress-dedicated-blackholes.json"))
)
# Tope de tiempo TOTAL para conntrack de la dedicada en una pasada (fuera del
# lock). Medido en b1 con ~100.000 entradas: ~0,2 s por llamada.
DED_CONNTRACK_BUDGET_S = float(os.environ.get("DED_CONNTRACK_BUDGET_S", "30"))
# IPs que ningun bloque dedicado puede contener, ademas de MAIN_IPV4,
# FAILOVER_IPV4 y la puerta de enlace por defecto (las dos bases y sus VIPs).
EGRESS_PROTECTED_IPV4S = [x.strip() for x in os.environ.get(
    "EGRESS_PROTECTED_IPV4S",
    "116.202.118.221,95.216.102.179,94.130.3.118,77.42.49.79").split(",") if x.strip()]
# Trabajo que se hace FUERA de state_lock (ver ded_after_lock): conntrack de
# pares retirados [(priv, pub, ranura)] y acks de liberacion. Los acuses de
# aplicacion (`applied`) ya NO van aqui: se escriben DENTRO de state_lock
# (ver _ded_applied_in_lock).
_DED_PENDING: dict = {"flush": [], "acks": None}
# Tope de tiempo de las escrituras de `applied` dentro del lock (solo hay
# escrituras cuando algo cambia: una vez por binding nuevo o retirado).
DED_APPLIED_BUDGET_S = float(os.environ.get("DED_APPLIED_BUDGET_S", "10"))
# Tope PROPIO de las retiradas que van por transaccion individual (las que
# siguen en conflicto tras partir el bloque, o todas si Firestore falla):
# acota el tiempo bajo state_lock (Codex r5 #3). Una retirada que no cabe se
# queda para la pasada siguiente, que las intenta ANTES de aplicar el mapa
# (`solo_retirar`); es la misma excepcion a I3 que un fallo de Firestore.
DED_INVALIDATE_SINGLE_BUDGET_S = float(os.environ.get("DED_INVALIDATE_SINGLE_BUDGET_S", "10"))
DED_LOCK_FILE_NAME = ".ded.lock"


def _default_gateway4() -> str:
    try:
        r = subprocess.run(["ip", "-4", "route", "show", "default"], capture_output=True,
                           text=True, check=False, timeout=10)
        m = re.search(r"\bvia ([0-9.]+)", r.stdout or "")
        return m.group(1) if m else ""
    except Exception:  # pylint: disable=broad-except
        return ""


def _ded_protegidas() -> list[str]:
    ips = [MAIN_IPV4, os.environ.get("FAILOVER_IPV4", ""), _default_gateway4()]
    return [x for x in ips + EGRESS_PROTECTED_IPV4S if x]


def _ack_field_path(key: str, root: str = "baseAck") -> str:
    """`<root>.<key>` (baseAck o applied) como ruta de campo de Firestore (la
    clave lleva guiones).

    `firebase_admin.firestore` NO exporta FieldPath en las versiones de las
    bases (firebase_admin 7.5.0 / google-cloud-firestore 2.29.0): se toma de
    google.cloud.firestore_v1.field_path y, si faltara, se escribe a mano con
    comillas invertidas (la clave solo lleva cifras y guiones)."""
    try:
        from google.cloud.firestore_v1.field_path import FieldPath
        return FieldPath(root, key).to_api_repr()
    except Exception:  # pylint: disable=broad-except
        if not re.fullmatch(r"[0-9-]+", key or ""):
            raise ValueError(f"clave de base ilegible: {key!r}")
        return f"{root}.`{key}`"


def _delete_field():
    try:
        from google.cloud.firestore_v1 import DELETE_FIELD
        return DELETE_FIELD
    except Exception:  # pylint: disable=broad-except
        return firestore.DELETE_FIELD


def ded_applied_plan(ledger, vivos: dict, raw, main_ipv4: str) -> list[tuple[str, str, bool, object]]:
    """Puro. Acuse de aplicacion: [(ranura, bindingId, aplicado, valor actual)]
    de las ranuras `assigned` con bindingId.

    `aplicado` = esta base es duena de al menos un bloque (activeServerIp) y,
    para CADA region suya, el mapa VIVO (`vivos`, leido tras aplicar) lleva la
    privada del vmid de la ranura (por cualquier tunel) -> la IP de la ranura
    en esa region. La app da la dedicada por activa cuando las dos duenas
    escriben `applied.<base> = bindingId` (functions: binding_active)."""
    pools = raw.get("pools") if isinstance(raw, dict) and isinstance(raw.get("pools"), dict) else {}
    propios = [r for r in EGRESS_REGIONS
               if isinstance(pools.get(r), dict) and pools[r].get("activeServerIp") == main_ipv4]
    key = str(main_ipv4).replace(".", "-")
    out = []
    for slot_id, slot in sorted((ledger or {}).items()):
        if not isinstance(slot, dict) or slot.get("state") != "assigned" or not slot.get("bindingId"):
            continue
        try:
            priv = _vm_ipv4_of(int(slot.get("vmid")))
        except (TypeError, ValueError):
            continue
        ok = bool(propios) and all(
            any(k[0] == priv and v == slot.get(r) for k, v in (vivos.get(r) or {}).items())
            for r in propios)
        applied = slot.get("applied") if isinstance(slot.get("applied"), dict) else {}
        out.append((str(slot_id), str(slot["bindingId"]), ok, applied.get(key)))
    return out


DED_INVALIDATE_CHUNK = 400      # < 500 escrituras por commit de Firestore


def _ded_conflicto(e: Exception) -> bool:
    """Un commit rechazado porque una ranura cambio entre la lectura y el
    commit (precondicion `last_update_time`), no un fallo de Firestore."""
    txt = f"{type(e).__name__} {e}"
    return any(x in txt for x in ("FailedPrecondition", "FAILED_PRECONDITION", "Aborted", "ABORTED"))


def _ded_invalidate_batched(db, path: str, invalidar, main: str):
    """Retira `applied.<esta base>` de muchas ranuras con coste acotado:
    lectura get_all + un commit por bloque de DED_INVALIDATE_CHUNK, cada
    escritura con precondicion `last_update_time` de lo leido (equivale a la
    transaccion por ranura). Devuelve (hechas, pendientes para el camino por
    ranura).

    Conflicto (una ranura cambio entre la lectura y el commit; Codex r5 #3):
    el bloque se RELEE y se reintenta partido en dos mitades. La relectura
    descarta las ranuras que ya no llevan este binding y renueva la
    precondicion de las demas; una ranura que sigue en conflicto acaba sola
    en un bloque de 1 y solo ELLA pasa a la transaccion por ranura. Coste con
    una ranura en conflicto entre 126: ~2*log2(126) lecturas+commits, no 126
    transacciones. Un fallo que NO es un conflicto (Firestore caido) no se
    parte: todo lo que queda pasa al camino por ranura, que tiene su propio
    tope (DED_INVALIDATE_SINGLE_BUDGET_S).

    Medido el 02/12 (Codex r4 #5): 126 invalidaciones = 2 RPC en vez de 126
    transacciones (~3 RPC cada una). Las ranuras que ya no tienen `applied` =
    este binding no se escriben (nada que retirar)."""
    get_all = getattr(db, "get_all", None)
    batch_fn = getattr(db, "batch", None)
    write_option = getattr(db, "write_option", None)
    if not (get_all and batch_fn and write_option):
        return 0, list(invalidar)
    hechas, resto = 0, []
    key = main.replace(".", "-")
    pila = [invalidar[i:i + DED_INVALIDATE_CHUNK]
            for i in range(0, len(invalidar), DED_INVALIDATE_CHUNK)][::-1]
    while pila:
        bloque = pila.pop()
        try:
            refs = {str(sid): db.collection(EGRESS_DED_SLOTS).document(str(sid)) for sid, _ in bloque}
            snaps = {x.id: x for x in get_all(list(refs.values()))}
            batch = batch_fn()
            n = 0
            for sid, bid in bloque:
                snap = snaps.get(str(sid))
                c = (snap.to_dict() or {}) if snap is not None and snap.exists else {}
                if (c.get("state") != "assigned" or c.get("bindingId") != bid
                        or (c.get("applied") or {}).get(key) != bid):
                    continue
                batch.update(refs[str(sid)], {path: _delete_field()},
                             option=write_option(last_update_time=snap.update_time))
                n += 1
            if n:
                batch.commit()
                hechas += n
                logger.info("dedicada: %d ranuras ya no aplicadas por %s (un commit)", n, main)
        except Exception as e:  # pylint: disable=broad-except
            if not _ded_conflicto(e):
                logger.warning("dedicada: invalidacion en bloque fallida (%s); el resto una a una", e)
                resto += bloque + [x for b in pila[::-1] for x in b]
                break
            if len(bloque) == 1:
                logger.info("dedicada: ranura %s en conflicto; transaccion propia", bloque[0][0])
                resto += bloque
                continue
            mitad = len(bloque) // 2
            logger.info("dedicada: conflicto en un bloque de %d; relectura en dos mitades", len(bloque))
            pila += [bloque[mitad:], bloque[:mitad]]
    return hechas, resto


def _ded_write_applied(items, deadline: float) -> int:
    """Escribe `applied.<esta base>` SOLO donde cambia: = bindingId si esta
    aplicado y no lo pone ya; se borra si pone este bindingId y ya no esta
    aplicado (apagado, FORCE_OFF, fuera del canario, revocado). Transaccion
    que comprueba state `assigned` y el MISMO bindingId.

    Las INVALIDACIONES van primero y no dependen del tope de tiempo (Codex r3
    #4): con el tope agotado al sacar una VM del canario, el mapa quedaba
    vacio y `applied` seguia afirmando el binding con Firestore disponible.
    Con mas de una, van en bloque (`_ded_invalidate_batched`, coste acotado
    bajo el lock; un conflicto parte el bloque en mitades releidas); la
    transaccion por ranura queda para una sola, para la ranura que siga en
    conflicto y para todo si Firestore falla, con su PROPIO tope
    (DED_INVALIDATE_SINGLE_BUDGET_S), nunca el de los afirmativos. Solo los acuses AFIRMATIVOS respetan el tope: dejarlos para la siguiente
    pasada retrasa «activa», nunca la falsea. Una invalidacion que falla
    (Firestore) se reintenta antes de aplicar en la siguiente pasada (paso
    `solo_retirar`): es la unica excepcion a I3."""
    cambios = [(sid, bid, ok) for sid, bid, ok, cur in items
               if (ok and cur != bid) or (not ok and cur == bid)]
    cambios.sort(key=lambda c: c[2])          # False (invalidar) antes que True
    if not cambios or not ensure_firebase():
        return 0
    try:
        main = str(ipaddress.IPv4Address(MAIN_IPV4))
    except ValueError:
        return 0
    key = main.replace(".", "-")
    path = _ack_field_path(key, "applied")
    db = firestore.client()
    hechos = 0
    invalidar = [(sid, bid) for sid, bid, ok in cambios if not ok]
    if len(invalidar) > 1:
        # Coste acotado bajo el lock (Codex r4 #5): N invalidaciones en
        # ceil(N/400) lecturas get_all + ceil(N/400) commits, no N transacciones.
        n, resto = _ded_invalidate_batched(db, path, invalidar, main)
        hechos += n
        cambios = [(sid, bid, False) for sid, bid in resto] + [c for c in cambios if c[2]]
    inval_deadline = time.monotonic() + DED_INVALIDATE_SINGLE_BUDGET_S
    for sid, bid, ok in cambios:
        if not ok and time.monotonic() > inval_deadline:
            logger.warning("dedicada: tope de las retiradas individuales agotado; ranura %s "
                           "binding %s queda para la siguiente pasada", sid, bid)
            continue
        if ok and time.monotonic() > deadline:
            logger.warning("dedicada: tope de tiempo agotado; acuses de aplicacion para la siguiente pasada")
            break
        ref = db.collection(EGRESS_DED_SLOTS).document(str(sid))

        @firestore.transactional
        def acusa(txn, ref=ref, bid=bid, ok=ok):
            cur = ref.get(transaction=txn)
            c = (cur.to_dict() or {}) if cur.exists else {}
            if c.get("state") != "assigned" or c.get("bindingId") != bid:
                return False
            txn.update(ref, {path: bid if ok else _delete_field()})
            return True

        try:
            if acusa(db.transaction()):
                hechos += 1
                logger.info("dedicada: ranura %s binding %s %s por %s", sid, bid,
                            "APLICADO" if ok else "ya no aplicado", main)
        except Exception as e:  # pylint: disable=broad-except
            logger.warning("dedicada: no pude escribir el acuse de aplicacion de la ranura %s: %s", sid, e)
    return hechos


def _ded_slot_fresh(slot_id) -> tuple[bool, dict | None]:
    """(leido, ranura) de una ranura leida AHORA. leido=False si Firestore no
    contesto (entonces no se toca conntrack: lo seguro para el binding de otro)."""
    try:
        snap = firestore.client().collection(EGRESS_DED_SLOTS).document(str(slot_id)).get()
        return True, ((snap.to_dict() or {}) if snap.exists else None)
    except Exception as e:  # pylint: disable=broad-except
        logger.warning("dedicada: no pude releer la ranura %s: %s", slot_id, e)
        return False, None


@contextlib.contextmanager
def ded_lock():
    """Serializa el trabajo FUERA de state_lock de la dedicada (conntrack y
    acks) entre pasadas de ESTA base. Con el, una pasada que ve una ranura
    `releasing` sin el ack de esta base sabe que nadie puede completarla (y
    por tanto reasignarla) mientras borra conntrack: el ack que falta es el
    suyo. No bloquea los syncs de VM (es otro fichero que state_lock)."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(STATE_DIR / DED_LOCK_FILE_NAME), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)


def _ded_live_ips() -> set | None:
    """IPs dedicadas en los mapas vivos AHORA, o None si no se pudieron leer."""
    out = set()
    for m in EGRESS_DED_MAPS.values():
        el = _nft_ded_elements(m, strict=True)
        if el is None:
            return None
        out |= set(el.values())
    return out


def _ded_ack_releases(bloqueadas: set, ledger: dict, deadline: float) -> int:
    """Confirma las liberaciones pendientes que ESTA base ya cumple. Se llama
    con ded_lock tomado.

    Para cada ranura `releasing` del ledger de la pasada, ANTES de tocar
    conntrack se relee la ranura: sigue `releasing`, con el MISMO releaseId y
    sin el ack de esta base (si no, otra pasada ya lo hizo o la ranura cambio:
    no se toca nada -- Codex r2 #4). Como el ack que falta es el de esta base y
    ded_lock impide que otra pasada de esta base lo de, nadie puede reasignar
    la IP mientras se borran sus sesiones. Luego: IP ausente de los mapas
    VIVOS (releidos) y del estado local de la pasada (`bloqueadas`), sesiones
    del par retirado y despues TODAS las de la IP borradas y comprobadas
    (conntrack -L correcto y vacio), y el ack en una transaccion que vuelve a
    comprobar state y releaseId."""
    if not ensure_firebase():
        return 0
    try:
        main = str(ipaddress.IPv4Address(MAIN_IPV4))
    except ValueError:
        logger.warning("dedicada: MAIN_IPV4 ilegible, no confirmo liberaciones")
        return 0
    key = main.replace(".", "-")
    db = firestore.client()
    hechos = 0
    for slot_id, d in sorted((ledger or {}).items()):
        if not isinstance(d, dict) or d.get("state") not in DED_RETIRING_STATES:
            continue
        rid = d.get("releaseId")
        if not rid:
            continue
        previo = (d.get("baseAck") or {}).get(key)
        if isinstance(previo, dict) and previo.get("releaseId") == rid:
            continue
        ips = [str(d.get(k) or "") for k in ("hel", "fsn")]
        if not all(ips):
            continue
        if any(ip in bloqueadas for ip in ips):
            logger.error("dedicada: ranura %s en retirada pero %s sigue en el estado de esta base; "
                         "NO confirmo", slot_id, [ip for ip in ips if ip in bloqueadas])
            continue
        if time.monotonic() > deadline:
            logger.warning("dedicada: tope de tiempo de conntrack agotado; quedan acks para la "
                           "siguiente pasada")
            break
        leido, cur = _ded_slot_fresh(slot_id)
        mio = ((cur or {}).get("baseAck") or {}).get(key) if leido else None
        if not leido or not isinstance(cur, dict) or cur.get("state") not in DED_RETIRING_STATES \
                or cur.get("releaseId") != rid or (isinstance(mio, dict) and mio.get("releaseId") == rid):
            logger.info("dedicada: ranura %s ya no espera mi ack de %s; conntrack intacto", slot_id, rid)
            continue
        vivas = _ded_live_ips()
        if vivas is None or any(ip in vivas for ip in ips):
            logger.error("dedicada: ranura %s en retirada pero %s sigue (o no se pudo comprobar) "
                         "en un mapa vivo; NO confirmo", slot_id, ips)
            continue
        try:
            priv_vieja = _vm_ipv4_of(int(cur.get("vmid")))
        except (TypeError, ValueError):
            priv_vieja = ""
        for ip in ips:
            if priv_vieja:
                _ded_flush_pair(priv_vieja, ip)     # primero el par de la instancia retirada
        if not all(_ded_ip_clean(ip) for ip in ips):
            logger.warning("dedicada: ranura %s: conntrack no limpia/comprobable; NO confirmo", slot_id)
            continue
        ref = db.collection(EGRESS_DED_SLOTS).document(str(slot_id))

        @firestore.transactional
        def confirma(txn, ref=ref, rid=rid):
            c_snap = ref.get(transaction=txn)
            c = (c_snap.to_dict() or {}) if c_snap.exists else {}
            if c.get("state") not in DED_RETIRING_STATES or c.get("releaseId") != rid:
                return False
            path = _ack_field_path(key)
            txn.update(ref, {path: {"releaseId": rid, "at": firestore.SERVER_TIMESTAMP,
                                    "host": os.uname().nodename}})
            return True

        try:
            if confirma(db.transaction()):
                hechos += 1
                logger.info("dedicada: liberacion de la ranura %s (%s) confirmada por %s",
                            slot_id, "/".join(ips), main)
        except Exception as e:  # pylint: disable=broad-except
            logger.warning("dedicada: no pude confirmar la ranura %s: %s", slot_id, e)
    return hechos


def _ded_flush_retired(flush, deadline: float) -> int:
    """Sesiones de los pares que salieron del mapa porque cambio el dueño. Se
    llama con ded_lock tomado. Antes de cada borrado se relee la ranura de la
    IP: si ya tiene un binding NUEVO (`assigned`; solo se concede tras los acks
    de las dos bases, que ya exigieron conntrack limpia) no se toca -- una
    limpieza atrasada nunca corta al siguiente (Codex r2 #4). Si Firestore no
    contesta, tampoco: el ack de la liberacion limpiara la IP entera.

    Tampoco se toca si la ranura esta en retirada y ESTA base ya dio su ack de
    ese releaseId (lo dio otra pasada, que comprobo la IP fuera de los mapas
    vivos y borro TODAS sus sesiones): la limpieza ya esta hecha y, entre esta
    lectura y el `conntrack -D`, la otra base podria completar la liberacion
    y la ranura volver a la MISMA instancia (mismo vmid y misma privada, binding
    nuevo). El modelo (functions/tests/ipded_model.py, `release_reactivate`)
    encontro ese corte. Con el ack de esta base pendiente y ded_lock tomado,
    nadie puede completarla mientras se borra."""
    try:
        clave = str(ipaddress.IPv4Address(MAIN_IPV4)).replace(".", "-")
    except ValueError:
        clave = None
    hechos = 0
    for item in flush:
        priv, pub, slot_id = (tuple(item) + (None,))[:3]
        if time.monotonic() > deadline:
            logger.warning("dedicada: tope de tiempo de conntrack agotado; %d par(es) sin borrar",
                           len(flush) - hechos)
            break
        if slot_id is not None:
            leido, cur = _ded_slot_fresh(slot_id)
            if not leido or (isinstance(cur, dict) and cur.get("state") == "assigned"):
                logger.info("dedicada: %s -> %s: la ranura %s tiene binding vigente o no se pudo "
                            "leer; conntrack intacto", priv, pub, slot_id)
                continue
            if isinstance(cur, dict) and cur.get("state") in DED_RETIRING_STATES:
                mio = (cur.get("baseAck") or {}).get(clave) if clave else None
                if clave is None or (isinstance(mio, dict) and cur.get("releaseId")
                                     and mio.get("releaseId") == cur.get("releaseId")):
                    logger.info("dedicada: %s -> %s: la ranura %s ya tiene mi ack (o MAIN_IPV4 "
                                "ilegible); conntrack intacto", priv, pub, slot_id)
                    continue
        if not _ded_flush_pair(priv, pub):
            logger.warning("dedicada: no pude borrar conntrack %s -> %s", priv, pub)
        hechos += 1
    return hechos


def ded_after_lock() -> None:
    """conntrack y acks de la dedicada, FUERA de state_lock (una retirada
    masiva no bloquea los syncs de VM) pero bajo ded_lock (serializados entre
    pasadas de esta base) y con un tope de tiempo total. Nunca lanza."""
    flush, acks = _DED_PENDING["flush"], _DED_PENDING["acks"]
    _DED_PENDING["flush"], _DED_PENDING["acks"] = [], None
    if not flush and acks is None:
        return
    try:
        with ded_lock():
            deadline = time.monotonic() + DED_CONNTRACK_BUDGET_S
            hechos = _ded_flush_retired(flush, deadline) if flush and ensure_firebase() else 0
            n = 0
            if acks is not None:
                bloqueadas, ledger = acks
                n = _ded_ack_releases(bloqueadas, ledger, deadline)
            if hechos or n:
                logger.info("dedicada: conntrack de %d par(es) retirado(s), %d liberacion(es) "
                            "confirmada(s)", hechos, n)
    except Exception as e:  # pylint: disable=broad-except
        logger.error("dedicada: fallo en conntrack/acks (sin acks): %r", e)


def _blackholes_present() -> set | None:
    """CIDRs con ruta nula en la tabla main, o None si no se pudo leer."""
    try:
        r = subprocess.run(["ip", "-4", "route", "show", "type", "blackhole"],
                           capture_output=True, text=True, check=False, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    out = set()
    for line in (r.stdout or "").splitlines():
        partes = line.split()
        if len(partes) >= 2 and partes[0] == "blackhole":
            try:
                out.add(str(ipaddress.IPv4Network(partes[1], strict=False)))
            except ValueError:
                continue
    return out


def _ensure_blackholes(cidrs: list[str]) -> list[str]:
    """Pone y COMPRUEBA la ruta nula de cada bloque. Devuelve los que faltan:
    sin ella, un paquete no solicitado a la IP dedicada se reenviaria por la
    base (entrada no cerrada), asi que ningun mapa dedicado se publica
    mientras falte alguna (Codex r2 #8)."""
    for c in cidrs:
        r = subprocess.run(["ip", "-4", "route", "replace", "blackhole", c, "proto", "static"],
                           capture_output=True, text=True, check=False)
        if r.returncode != 0:
            logger.warning("dedicada: no pude poner la ruta nula de %s: %s", c, r.stderr.strip())
    if not cidrs:
        return []
    hay = _blackholes_present()
    if hay is None:
        return list(cidrs)
    return [c for c in cidrs if str(ipaddress.IPv4Network(c, strict=False)) not in hay]


def _ded_sync_blackholes(cidrs: list[str]) -> None:
    """Con una config FRESCA y valida: quita las rutas nulas que puso esta
    pieza para bloques que ya no estan en la config (salvo las de los pools y
    las de EGRESS_DEDICATED_CIDRS, que repone el arranque)."""
    try:
        previas = set(json.loads(EGRESS_DED_BLACKHOLES_FILE.read_text()))
    except (OSError, ValueError):
        previas = set()
    fijas = set((os.environ.get("EGRESS_POOL_CIDRS", "") + " "
                 + os.environ.get("EGRESS_DEDICATED_CIDRS", "")).split())
    for c in sorted(previas - set(cidrs) - fijas):
        r = subprocess.run(["ip", "-4", "route", "del", "blackhole", c], capture_output=True,
                           text=True, check=False)
        logger.warning("dedicada: bloque %s fuera de la config: ruta nula retirada (rc=%s)", c, r.returncode)
    for c in sorted(previas - set(cidrs) & fijas):
        logger.warning("dedicada: bloque %s fuera de la config pero en EGRESS_*_CIDRS: ruta nula se "
                       "queda (quitarlo tambien de /etc/default/base-nat)", c)
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = EGRESS_DED_BLACKHOLES_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(sorted(cidrs)))
        os.replace(tmp, EGRESS_DED_BLACKHOLES_FILE)
    except OSError as e:
        logger.warning("dedicada: no pude guardar %s: %s", EGRESS_DED_BLACKHOLES_FILE, e)


def _ded_applied_in_lock(ledger, mapa, raw, solo_retirar: bool) -> int:
    """Acuses de aplicacion DENTRO de state_lock (Codex r2 #3, invariante I3:
    `applied.<base> == bindingId` implica el elemento en el mapa vivo).

    - ANTES de aplicar el mapa nuevo (`solo_retirar`): se borra `applied` de
      esta base para todo binding que el mapa nuevo ya no lleva. Asi nunca hay
      un instante con el acuse puesto y el elemento fuera.
    - DESPUES de aplicarlo, con el mapa VIVO releido: se escribe `applied` de
      los bindings que estan (y se borra el de los que no).
    Solo esta base escribe `applied.<esta base>` y todas sus pasadas lo hacen
    bajo state_lock, asi que dos pasadas no pueden escribir en orden inverso.
    Si Firestore falla al invalidar, el mapa se aplica igual (mapas vacios es
    la direccion segura para I1) y el acuse queda viejo hasta la siguiente
    pasada que pueda escribir (unica excepcion a I3, documentada)."""
    try:
        main = str(ipaddress.IPv4Address(MAIN_IPV4))
    except ValueError:
        return 0
    items = ded_applied_plan(ledger, mapa, raw, main)
    if solo_retirar:
        items = [(sid, bid, False, cur) for sid, bid, ok, cur in items if cur == bid and not ok]
    return _ded_write_applied(items, time.monotonic() + DED_APPLIED_BUDGET_S)


def _reconcile_egress_dedicated(desired: dict[int, dict], raw, pools_raw) -> None:
    _DED_LAST["ledger"], _DED_LAST["raw"] = None, None
    if not _ded_maps_exist():
        logger.debug("dedicada: mapas no declarados en nftables; omito")
        return
    if callable(raw):
        raw = raw()
    if callable(pools_raw):
        pools_raw = pools_raw()
    fresca = isinstance(raw, dict) and not isinstance(raw, _FromCache)
    antes = {r: _nft_ded_elements(m) for r, m in EGRESS_DED_MAPS.items()}
    # El ledger se lee UNA vez por pasada. Sin el (o con config de cache) los
    # mapas quedan vacios y no se confirma nada. Coste: con la dedicada en uso,
    # cada sync lee todas las ranuras vivas (<=126 por par de /25; ~100-250
    # lecturas). Si nadie del estado tiene dedicada y los mapas estan vacios,
    # basta con las ranuras `releasing` (para los acks): una consulta pequeña.
    if not fresca:
        ledger = None
    elif any(ent.get("egressDedHel") or ent.get("egressDedFsn") for ent in desired.values()) \
            or any(antes.values()):
        ledger = _ded_ledger_all()
    else:
        ledger = _ded_ledger_releasing()
    if fresca and ledger is not None:
        _DED_LAST["ledger"], _DED_LAST["raw"] = ledger, raw
    limpiadas = _ded_sanitize(desired, ledger) if ledger is not None else 0
    plan, notas, cidrs = dedicated_plan(desired, raw, pools_raw, MAIN_IPV4, ledger,
                                        _ded_protegidas())
    faltan = _ensure_blackholes(cidrs)
    if faltan:
        plan = {r: {} for r in EGRESS_REGIONS}
        notas.append(f"ruta nula NO comprobada para {faltan}: mapas dedicados vacios")
    if fresca and cidrs:
        _ded_sync_blackholes(cidrs)
    if fresca and ledger is not None:
        # I3: el acuse se retira ANTES de sacar el elemento.
        _ded_applied_in_lock(ledger, plan, raw, solo_retirar=True)
    lineas = [f"flush map {NFT_EGRESS_FAMILY} {NFT_EGRESS_TABLE} {m}" for m in EGRESS_DED_MAPS.values()]
    lineas += [
        f'add element {NFT_EGRESS_FAMILY} {NFT_EGRESS_TABLE} {EGRESS_DED_MAPS[r]} '
        f'{{ {priv} . "{tun}" : {pub} }}'
        for r in EGRESS_REGIONS for (priv, tun), pub in sorted(plan[r].items())
    ]
    _apply_nft_transaction(lineas)
    if fresca:
        # Firestore contesto y el mapa se aplico: ahora si, esta es la
        # ultima config buena (la cache solo da rutas nulas, nunca mapas).
        _write_config_cache("egressDedicated", EGRESS_DED_CONFIG_CACHE, raw)
    # conntrack solo si el DUEÑO de la IP cambio (liberada o movida a otra VM)
    # segun el ledger. Si solo dejo de aplicarse (apagado, no canario,
    # revocado, FORCE_OFF) no se toca: es el mismo cliente. Cada par lleva su
    # ranura para releerla antes de borrar (ded_after_lock).
    retirar = []
    if ledger is not None:
        dueno = _ded_owners(ledger, desired)
        ranura_de = {}
        for sid, slot in ledger.items():
            for k in ("hel", "fsn"):
                if isinstance(slot, dict) and slot.get(k):
                    ranura_de[str(slot[k])] = sid
        for r in EGRESS_REGIONS:
            for (priv, tun), pub in antes[r].items():
                # Mismo dueño (otro tunel tras una migracion, o solo dejo de
                # aplicarse): no se toca conntrack.
                if plan[r].get((priv, tun)) == pub or dueno.get(pub) == priv:
                    continue
                item = (priv, pub, ranura_de.get(pub))
                if item not in retirar:
                    retirar.append(item)
    _DED_PENDING["flush"].extend(retirar)
    if fresca and ledger is not None:
        vivos_r = {r: _nft_ded_elements(m) for r, m in EGRESS_DED_MAPS.items()}
        vivos = {pub for r in EGRESS_REGIONS for pub in vivos_r[r].values()}
        n_app = _ded_applied_in_lock(ledger, vivos_r, raw, solo_retirar=False)
        if n_app:
            notas.append(f"{n_app} acuse(s) de aplicacion escrito(s)")
        # Tras _ded_sanitize, el estado solo conserva pares con ranura `assigned`
        # del MISMO vmid en este ledger, asi que una IP de una ranura `releasing`
        # no deberia aparecer aqui. Se comprueba igual como cinturon (y el ack
        # relee los mapas vivos bajo ded_lock).
        en_estado = {str(p) for ent in desired.values()
                     for p in (ent.get("egressDedHel"), ent.get("egressDedFsn")) if p}
        _DED_PENDING["acks"] = (vivos | en_estado, ledger)
    else:
        _DED_PENDING["acks"] = None
        if isinstance(raw, _FromCache):
            notas.append("config de la cache local: sin acks")
    logger.info("dedicada reconcile: hel=%d fsn=%d, %d par(es) a retirar de conntrack, "
                "%d par(es) del estado sin ranura | %s",
                len(plan["hel"]), len(plan["fsn"]), len(retirar), limpiadas, "; ".join(notas))


# Ledger y config de la ultima pasada de esta ejecucion que llego a leerlos:
# el camino de error los usa para retirar los acuses de aplicacion antes de
# vaciar los mapas.
_DED_LAST: dict = {"ledger": None, "raw": None}


def _ded_flush_maps_best_effort() -> None:
    """Vacia los mapas dedicados sin lanzar nunca (las VMs caen a su par
    compartido). Sin sys.exit: no usa _apply_nft_transaction."""
    try:
        tx = "".join(f"flush map {NFT_EGRESS_FAMILY} {NFT_EGRESS_TABLE} {m}\n"
                     for m in EGRESS_DED_MAPS.values())
        r = subprocess.run(["nft", "-f", "-"], input=tx, capture_output=True, text=True,
                           check=False, timeout=30)
        if r.returncode != 0:
            logger.error("dedicada: no pude vaciar los mapas tras el fallo: %s", r.stderr.strip())
        else:
            logger.error("dedicada: mapas dedicados VACIADOS tras el fallo (salida por el par compartido)")
    except Exception as e:  # pylint: disable=broad-except
        logger.error("dedicada: no pude vaciar los mapas tras el fallo: %r", e)


def ded_fail_closed(motivo: str) -> None:
    """Firestore no contesto en un sync que iba a decidir la dedicada: los
    mapas dedicados se VACIAN (las VMs salen por su par compartido) en vez de
    quedarse con un estado viejo — relevante si un vmid se reutiliza o se
    restaura mientras tanto (Codex r2 #7). Los pools no se tocan: siguen con su
    regla de siempre (abortar y conservar el estado). Sin conntrack ni acks:
    no cambia el dueño de ninguna IP. Solo se omite el vaciado si se ha
    COMPROBADO que los dos mapas estan vacios; si no se pudo mirar, se intenta
    igual (Codex r2 #7 resto). Los acuses `applied` de esta base no se pueden
    retirar sin Firestore: quedan viejos hasta la siguiente pasada buena
    (excepcion documentada de I3). Nunca lanza."""
    try:
        vistos = [_nft_ded_elements(m, strict=True) for m in EGRESS_DED_MAPS.values()]
        if all(v == {} for v in vistos):
            return
        logger.error("dedicada: %s -> mapas dedicados vacios", motivo)
    except Exception as e:  # pylint: disable=broad-except
        logger.error("dedicada: %s; no pude mirar los mapas (%r): los vacio igual", motivo, e)
    _ded_flush_maps_best_effort()


def reconcile_egress_dedicated(desired: dict[int, dict], raw, pools_raw) -> None:
    """Repuebla los dos mapas dedicados en UNA transaccion, escribe los acuses
    de aplicacion (bajo el mismo lock) y deja preparados conntrack y acks de
    liberacion para ded_after_lock(). Nunca rompe el sync que la llama y
    siempre corre DESPUES de los pools: un fallo retira los acuses de
    aplicacion que pueda, vacia los mapas dedicados (las VMs salen por su par
    compartido), no confirma nada, y deja los pools intactos."""
    try:
        _reconcile_egress_dedicated(desired, raw, pools_raw)
    except (Exception, SystemExit) as e:  # pylint: disable=broad-except
        logger.error("dedicada: reconcile fallido (sin acks): %r", e)
        _DED_PENDING["acks"] = None
        try:
            existe = _ded_maps_exist()
        except Exception:  # pylint: disable=broad-except
            existe = True       # no lo se: se intenta vaciar igual
        if _DED_LAST["ledger"] is not None:
            try:
                vacio = {r: {} for r in EGRESS_REGIONS}
                _ded_applied_in_lock(_DED_LAST["ledger"], vacio, _DED_LAST["raw"], solo_retirar=True)
            except Exception as e2:  # pylint: disable=broad-except
                logger.error("dedicada: no pude retirar los acuses de aplicacion: %r", e2)
        if existe:
            _ded_flush_maps_best_effort()


def _state_payload(desired: dict[int, dict]) -> dict:
    """Serializable view of the desired map for STATE_FILE."""
    return {
        str(k): {
            "ipv6": desired[k]["ipv6"],
            "samba": SAMBA_PORT_BASE + k,
            "rdp": RDP_PORT_BASE + k,
            "ssh": SSH_PORT_BASE + k,
            "rdpEnabled": bool(desired[k].get("rdp", True)),
            "sambaEnabled": bool(desired[k].get("samba", True)),
            "sshEnabled": bool(desired[k].get("ssh", True)),
            "internetEnabled": bool(desired[k].get("internet", True)),
            "ipv6Enabled": desired[k].get("ipv6Enabled") is True,
            "nodeId": desired[k].get("nodeId", ""),
            "ipv4": desired[k].get("ipv4", ""),
            "egressHel": desired[k].get("egressHel", ""),
            "egressFsn": desired[k].get("egressFsn", ""),
            "egressDedHel": desired[k].get("egressDedHel", ""),
            "egressDedFsn": desired[k].get("egressDedFsn", ""),
        }
        for k in sorted(desired.keys())
    }


def reconcile_base_ipv6_policy(desired):
    if parse_bool_env("BASE_IPV6_POLICY_ENABLED", False):
        from base_ipv6_policy import reconcile
        reconcile(desired)


def require_base_ipv6_policy():
    """Fail before changing maps when the caller relies on BASE enforcement.

    An older/partially deployed BASE must never acknowledge a panel IPv6
    change now that the Cloud Function no longer writes per-VM PVE rules.
    """
    if not parse_bool_env("BASE_IPV6_POLICY_ENABLED", False):
        raise RuntimeError("BASE IPv6 policy is disabled; refusing required-policy sync")
    import base_ipv6_policy  # noqa: F401 — also verifies module is installed
    result = subprocess.run(
        ["nft", "list", "table", "inet", "neura_ipv6"],
        capture_output=True, text=True, timeout=10,
    )
    if result.returncode:
        raise RuntimeError("BASE IPv6 policy is not installed in the running ruleset")


def require_base_smb_policy(*, live: bool = True):
    """Prove the account SMB runtime can enforce before acknowledging a trigger."""
    if not parse_bool_env("BASE_SMB_POLICY_ENABLED", False):
        raise RuntimeError("BASE SMB policy is disabled; refusing required-policy sync")
    try:
        from base_smb_policy import (  # noqa: F401 - verifies installed module
            RUNTIME_SCHEMA_VERSION, _receipt_runtime_schema, installed_mode_from_runtime,
        )
    except ImportError as exc:
        raise RuntimeError("BASE SMB policy module is unavailable") from exc
    if not live:
        return
    receipt = os.environ.get("BASE_SMB_POLICY_STATE", "/var/lib/base-nat/smb-policy-last-good.json")
    mode = installed_mode_from_runtime(receipt)
    if mode is None:
        raise RuntimeError("BASE SMB policy is not installed in the running ruleset")
    if _receipt_runtime_schema(receipt) != RUNTIME_SCHEMA_VERSION:
        raise RuntimeError("BASE SMB policy runtime schema is stale; refusing required-policy sync")


def reconcile_base_smb_policy(required: bool = False):
    """Explicit/full sync only; never enumerate all users for a VM toggle."""
    if not parse_bool_env("BASE_SMB_POLICY_ENABLED", False):
        if required:
            raise RuntimeError("BASE SMB policy is disabled; refusing required-policy sync")
        return
    if not ensure_firebase():
        raise RuntimeError("Firestore unavailable; retaining last-good SMB policy")
    from base_smb_policy import installed_mode_from_runtime, reconcile_from_firestore
    include = os.environ.get("BASE_SMB_POLICY_FILE", "/etc/nftables.d/nvx-smb-policy.nft")
    receipt = os.environ.get("BASE_SMB_POLICY_STATE", "/var/lib/base-nat/smb-policy-last-good.json")
    mode = installed_mode_from_runtime(receipt)

    def apply(transaction):
        result = subprocess.run(["nft", "-f", "-"], input=transaction,
                                capture_output=True, text=True, timeout=30)
        if result.returncode:
            raise RuntimeError("SMB policy transaction rejected: " + result.stderr)

    plan = reconcile_from_firestore(firestore.client(), apply, include, receipt,
                                    installed_mode=mode, logger=logger, required=required)
    if required:
        require_base_smb_policy()
    logger.info("SMB policy: mode=%s guests=%s/%s allowed pairs=%s",
                plan.mode, len(plan.guest_v4), len(plan.guest_v6),
                len(plan.allowed_server_pairs))


def sync_full():
    # Take the lock BEFORE the authoritative read. Otherwise a full sync can
    # queue an old "enabled" snapshot behind a completed customer disable and
    # silently reopen it after the per-VM trigger has already returned success.
    with state_lock():
        try:
            desired = firestore_list_configured_servers()
        except (Exception, SystemExit):
            ded_fail_closed("sync completo: lectura de Firestore fallida")
            raise
        egress_cfg = load_egress_config if not _egress_maps_exist() else load_egress_config()
        reconcile_dynamic_dnat_rules(desired)
        reconcile_vm_routes(desired)
        reconcile_sin_internet(desired)
        reconcile_egress_pools(desired, egress_cfg)
        reconcile_egress_dedicated(desired, load_dedicated_config, egress_cfg)
        reconcile_base_ipv6_policy(desired)
        write_state(_state_payload(desired))
        # Persist the NAT state before optional SMB processing: an SMB read
        # failure must not leave successfully applied NAT maps with stale state.
        reconcile_base_smb_policy()
    ded_after_lock()
    logger.info("Full sync done (%d servers)", len(desired))


def sync_single_vmid(
    vmid: int,
    server: dict | None,
    delete_only: bool,
    ipv6_override: bool = False,
    flags_override: dict | None = None,
    server_loader=None,
):
    """Reconcile a single VM in the desired map.

    `server` is a `_server_entry` dict (ipv6 + flags) or None.
    `ipv6_override=True` skips Firestore (use `server` as-is). Otherwise
    `server` is the Firestore snapshot (already includes firewall flags)
    or None when the VM is not configured anymore.

    `server_loader` (callable returning the Firestore snapshot) defers the
    read until AFTER the state lock is held. Concurrent per-VM syncs for
    the same vmid (e.g. a burst of panel firewall toggles firing several
    cloud triggers) serialize on the lock, and each one then reads the
    CURRENT doc — so the last to run converges to the latest truth even
    when the trigger executions arrive out of order (VM 231's recurring
    lost rdp element, 2026-07-04).

    `flags_override` (only meaningful with `ipv6_override`) lets the
    caller force specific service flags by key (`rdp` and/or `samba`).
    Keys not present fall back to the previous on-disk state, or to
    enabled when the VM is new.
    """
    if not delete_only and not ipv6_override and not ensure_firebase():
        logger.error("Firebase required for sync <proxmoxId> (lookup)")
        ded_fail_closed(f"sync {vmid} sin Firebase")
        sys.exit(1)
    if ipv6_override and (server is None or not server.get("ipv6")):
        logger.error("Explicit IPv6 required for sync <proxmoxId> <ipv6>")
        sys.exit(2)

    # All read-modify-write of state.json + nft maps must run under the
    # lock — see state_lock() docstring for why a torn read here used to
    # nuke unrelated VMs' DNAT.
    pendiente = False
    with state_lock():
        if server_loader is not None:
            try:
                server = server_loader()
            except LecturaIncompleta as e:
                # Ni ausencia ni dueño: se conserva el ultimo DNAT/pool valido
                # del estado y se retira solo la dedicada de este vmid (no se
                # publica una dedicada dudosa; `applied` se invalida antes de
                # quitar el elemento, como en cualquier retirada).
                # El cambio pedido (p. ej. cerrar RDP) queda SIN aplicar: se
                # devuelve "pendiente" para que main salga con EXIT_PENDIENTE y
                # el que llama no lo confirme (Codex r4 #1).
                prev_ent = desired_from_state().get(vmid)
                logger.warning("sync %s: lectura incompleta (%s); conservo su DNAT/pool%s; "
                               "cambio PENDIENTE (no aplicado)",
                               vmid, e, " y retiro su dedicada" if prev_ent else " (no estaba)")
                pendiente = True
                if prev_ent is None:
                    return SYNC_PENDIENTE
                server = dict(prev_ent, egressDedHel="", egressDedFsn="")
            except (Exception, SystemExit):
                ded_fail_closed(f"sync {vmid}: lectura de Firestore fallida")
                raise
        desired = desired_from_state()
        previo = desired.get(vmid)
        if delete_only:
            desired.pop(vmid, None)
            logger.info("proxmoxId=%s removed from desired map", vmid)
        elif server is not None:
            if ipv6_override:
                # Override path: caller is authoritative when it supplied a
                # flag, otherwise preserve the previous state so an IPv6
                # change doesn't accidentally re-enable a service the user
                # previously toggled off.
                existing = desired.get(vmid)
                rdp_default = bool(existing.get("rdp", True)) if existing else True
                samba_default = bool(existing.get("samba", True)) if existing else True
                ssh_default = bool(existing.get("ssh", True)) if existing else True
                net_default = bool(existing.get("internet", True)) if existing else True
                ipv6_flag = (existing or {}).get("ipv6Enabled") is True
                override = flags_override or {}
                rdp_flag = bool(override["rdp"]) if "rdp" in override else rdp_default
                samba_flag = bool(override["samba"]) if "samba" in override else samba_default
                ssh_flag = bool(override["ssh"]) if "ssh" in override else ssh_default
                net_flag = bool(override["internet"]) if "internet" in override else net_default
                # La IPv4 privada NO viene por esta via (el que llama solo pasa
                # la IPv6), y sin ella el corte de Internet quedaria a medias:
                # se cerraria la salida v6 y la v4 seguiria abierta. Se recupera
                # del estado en disco, que lo dejo el ultimo sync completo.
                ipv4_flag = str((existing or {}).get("ipv4") or "")
                # Mismo criterio para el par de salida: esta via no lo trae.
                egress_hel = str((existing or {}).get("egressHel") or "")
                egress_fsn = str((existing or {}).get("egressFsn") or "")
                ded_hel = str((existing or {}).get("egressDedHel") or "")
                ded_fsn = str((existing or {}).get("egressDedFsn") or "")
            else:
                rdp_flag = bool(server.get("rdp", True))
                samba_flag = bool(server.get("samba", True))
                ssh_flag = bool(server.get("ssh", True))
                net_flag = bool(server.get("internet", True))
                ipv6_flag = server.get("ipv6Enabled") is True
                ipv4_flag = str(server.get("ipv4") or "")
                egress_hel = str(server.get("egressHel") or "")
                egress_fsn = str(server.get("egressFsn") or "")
                ded_hel = str(server.get("egressDedHel") or "")
                ded_fsn = str(server.get("egressDedFsn") or "")
                # Firestore es la verdad de la IP dedicada y garantiza una
                # sola VM por IP (espejo movido en una transaccion). Otra VM
                # que en el estado local aun la tenga es un rebind cuya VM
                # vieja no se ha resincronizado: se le quita YA, para que el
                # mapa nunca la lleve en dos VMs.
                _ded_take_over(desired, vmid, ded_hel, ded_fsn)
            desired[vmid] = _server_entry(
                normalize_ipv6(server["ipv6"]),
                rdp=rdp_flag,
                samba=samba_flag,
                ssh=ssh_flag,
                internet=net_flag,
                ipv6_enabled=ipv6_flag,
                ipv4=ipv4_flag,
                egress_hel=egress_hel,
                egress_fsn=egress_fsn,
                ded_hel=ded_hel,
                ded_fsn=ded_fsn,
            )
        else:
            desired.pop(vmid, None)
            logger.info("proxmoxId=%s not in Firestore; removed from desired map", vmid)

        # Modelo nuevo: la ruta /128 (y la /32 privada) cuelgan del tunel del
        # NODO, asi que una migracion obliga a moverlas. La Cloud Function que
        # reacciona a un cambio de nodo entra POR AQUI, no por el sync completo,
        # y esta via nunca reconciliaba rutas: tras migrar, las dos bases seguian
        # apuntando al tunel del nodo anterior y la VM quedaba inalcanzable
        # aunque su DNAT estuviera perfecto. Medido con la vm 1096 el 2026-08-14.
        ent = desired.get(vmid)
        node_override = (flags_override or {}).get("node") if ipv6_override else None
        if ent and _is_ident(ent.get("ipv6") or ""):
            if node_override and previo:
                # Corte de una migración: el nodo lo dice quien migra y el resto
                # (ipv4, internet, par de salida) ya está en disco. Sin Firestore:
                # aquí cuenta cada décima, y Firestore aún nombra el nodo viejo.
                pass
            elif ipv6_override or not ent.get("nodeId"):
                # El camino de override salta Firestore a proposito (es el
                # rapido), pero sin el nodo no hay ruta que calcular. Se lee
                # SOLO para las VMs del rango de identidad: las unicas con ruta.
                try:
                    fresco = firestore_server_for_vmid(vmid)
                except LecturaIncompleta as e:
                    # Sin dueño cierto no se toca nada salvo la dedicada, que
                    # no se publica si es dudosa.
                    logger.warning("sync %s: lectura incompleta (%s); retiro su dedicada", vmid, e)
                    fresco = None
                    ent["egressDedHel"] = ""
                    ent["egressDedFsn"] = ""
                if fresco:
                    if fresco.get("nodeId"):
                        ent["nodeId"] = fresco["nodeId"]
                    if fresco.get("ipv4"):
                        ent["ipv4"] = fresco["ipv4"]
                    # `internet` tambien, y por el mismo motivo que `ipv4`: el
                    # estado en disco puede ser de antes del cambio. Firestore
                    # es la fuente de verdad porque el disparador escribe ALLI
                    # primero y por eso se ejecuta esto. Si quien llama lo paso
                    # explicitamente, manda quien llama.
                    ent["ipv6Enabled"] = fresco.get("ipv6Enabled") is True
                    if "internet" not in (flags_override or {}):
                        ent["internet"] = bool(fresco.get("internet", True))
                    if ipv6_override and (fresco.get("egressHel") or fresco.get("egressFsn")):
                        ent["egressHel"] = fresco.get("egressHel") or ""
                        ent["egressFsn"] = fresco.get("egressFsn") or ""
                    if ipv6_override:
                        # La dedicada se toma SIEMPRE de Firestore cuando se
                        # ha leido (tambien vacia: una retirada debe verse).
                        ent["egressDedHel"] = fresco.get("egressDedHel") or ""
                        ent["egressDedFsn"] = fresco.get("egressDedFsn") or ""
                        _ded_take_over(desired, vmid, ent["egressDedHel"], ent["egressDedFsn"])
            # Quien migra sabe mejor que Firestore dónde está la VM: el script
            # de migración llama aquí ANTES de escribir el `nodeId` nuevo, y
            # releerlo dejaba la ruta en el túnel del nodo viejo (VM 243,
            # 01/10/2026: `Sync proxmoxId=243 done` y la ruta sin mover).
            if node_override:
                ent["nodeId"] = node_override

        # La dedicada necesita el nodo (su clave lleva el tunel). Solo rellena
        # un nodeId VACIO (modelo viejo / via rapida); el de las VMs IDENT ya
        # lo ha fijado el bloque de arriba y no se toca.
        if ent is not None and not ent.get("nodeId"):
            fuente = server if (server is not None and not ipv6_override) else previo
            if isinstance(fuente, dict) and fuente.get("nodeId"):
                ent["nodeId"] = str(fuente.get("nodeId"))
        reconcile_dynamic_dnat_rules(desired)
        reconcile_vm_routes(desired)
        reconcile_sin_internet(desired)
        reconcile_egress_pools(desired, load_egress_config)
        reconcile_egress_dedicated(desired, load_dedicated_config, load_egress_config)
        reconcile_base_ipv6_policy(desired)
        write_state(_state_payload(desired))
    ded_after_lock()
    if pendiente:
        logger.error("Sync proxmoxId=%s PENDIENTE: red conservada, cambio no aplicado "
                     "(lectura de Firestore incompleta)", vmid)
        return SYNC_PENDIENTE
    logger.info("Sync proxmoxId=%s done (desired=%d)", vmid, len(desired))
    return None


# --- PVE proxy: proxmox_nodes -> nginx map --------------------------------------------


def _nginx_map_escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"')


IPSET_HOSTS_IPV6_HEADER = "[IPSET hosts-ipv6]"


def _firewall_scp_base_args() -> list[str]:
    return [
        "-P",
        FIREWALL_SCP_PORT,
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "UserKnownHostsFile=/dev/null",
        "-o",
        "BatchMode=yes",
    ]


def replace_hosts_ipv6_section(text: str, nodes: dict[str, str]) -> str:
    """
    Keep template intact except [IPSET hosts-ipv6]: one line per unique /64
    from nodes (node_id comment). Dedupe by /64; log duplicate subnets.
    """
    lines = text.splitlines(keepends=True)
    start = None
    for i, line in enumerate(lines):
        if _fw_normalize_header(line.strip()) == IPSET_HOSTS_IPV6_HEADER:
            start = i
            break
    if start is None:
        raise ValueError("cluster.fw: missing [IPSET hosts-ipv6] section")

    end = len(lines)
    for j in range(start + 1, len(lines)):
        stripped = lines[j].strip()
        if stripped.startswith("["):
            end = j
            break

    seen_net: dict[str, str] = {}
    dupes: list[tuple[str, str]] = []
    for node_id in sorted(nodes.keys()):
        ip_s = nodes[node_id].strip()
        try:
            iface = ipaddress.IPv6Interface(f"{ip_s}/64")
            net = iface.network
        except ValueError as e:
            raise ValueError(f"node {node_id!r}: bad IPv6 {ip_s!r}: {e}") from e
        net_s = str(net)
        if net_s in seen_net:
            dupes.append((node_id, seen_net[net_s]))
            continue
        seen_net[net_s] = node_id

    if dupes:
        for node_id, first in dupes:
            logger.warning(
                "sync-firewall: duplicate /64 for node %s (same as %s); skipping duplicate line",
                node_id,
                first,
            )

    body_lines = [f"{net_s} # {seen_net[net_s]}\n" for net_s in sorted(seen_net.keys())]
    new_block = IPSET_HOSTS_IPV6_HEADER + "\n" + "".join(body_lines)
    if end < len(lines) and lines[end].strip().startswith("["):
        if not new_block.endswith("\n"):
            new_block += "\n"
    else:
        new_block += "\n"
    return "".join(lines[:start]) + new_block + "".join(lines[end:])


def serialize_node_state(fn):
    """Lock the whole node-map read/update/apply, independently of VM routing.

    Registering several nodes at once must not overwrite another invocation's
    additions. A separate lock keeps tunnel/nginx updates from delaying the
    short, time-sensitive per-VM NAT cutover lock.
    """
    @functools.wraps(fn)
    def locked(*args, **kwargs):
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with (STATE_DIR / ".pve-nodes.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return fn(*args, **kwargs)
    return locked


def read_pve_nodes_state() -> dict[str, str]:
    if not PVE_NODES_STATE_FILE.is_file():
        return {}
    try:
        raw = json.loads(PVE_NODES_STATE_FILE.read_text())
    except Exception as e:
        logger.warning("PVE state read failed: %s", e)
        return {}
    out: dict[str, str] = {}
    if not isinstance(raw, dict):
        return out
    for k, v in raw.items():
        if not k or not isinstance(v, str):
            continue
        try:
            ipaddress.ip_address(v.strip())
        except ValueError:
            continue
        out[str(k).strip()] = v.strip()
    return out


def write_pve_nodes_state(nodes: dict[str, str]):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    # migrate_vm.sh reads this without the writer lock. Atomic replacement
    # guarantees it sees either complete generation, never a truncated map.
    PVE_NODES_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".pve-nodes-", dir=PVE_NODES_STATE_FILE.parent)
    try:
        with os.fdopen(fd, "w") as output:
            output.write(json.dumps(dict(sorted(nodes.items())), indent=2, sort_keys=True) + "\n")
        os.chmod(temporary, 0o644)
        os.replace(temporary, PVE_NODES_STATE_FILE)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def write_pve_nginx_map(nodes: dict[str, str]):
    lines = [
        "# generated by sync-base-nat.py - do not edit",
        "map $pve_node_from_host $pve_backend_from_host {",
        '    default "";',
    ]
    for node_id in sorted(nodes.keys()):
        ip = nodes[node_id]
        try:
            ipaddress.ip_address(ip)
        except ValueError:
            continue
        backend = f"https://[{ip}]:8006"
        lines.append(
            f'    "{_nginx_map_escape(node_id)}" "{_nginx_map_escape(backend)}";'
        )
    lines.append("}")
    PVE_NGINX_MAP_FILE.parent.mkdir(parents=True, exist_ok=True)
    PVE_NGINX_MAP_FILE.write_text("\n".join(lines) + "\n")
    logger.info("Wrote %s (%d nodes)", PVE_NGINX_MAP_FILE, len(nodes))


def nginx_test_and_reload():
    try:
        subprocess.run(["nginx", "-t"], capture_output=True, text=True, check=True)
    except FileNotFoundError:
        logger.warning("nginx not installed; map written, skip reload")
        return
    except subprocess.CalledProcessError as e:
        logger.error("nginx -t failed: %s", (e.stderr or e.stdout or "").strip())
        sys.exit(1)

    reload_result = subprocess.run(
        ["systemctl", "reload", "nginx"],
        capture_output=True,
        text=True,
        check=False,
    )
    if reload_result.returncode != 0:
        logger.warning(
            "systemctl reload nginx: %s",
            (reload_result.stderr or reload_result.stdout or "failed").strip(),
        )
    else:
        logger.info("nginx reloaded")


def firestore_list_proxmox_nodes() -> dict[str, str]:
    """Document id -> ipv6 from field ip."""
    if not ensure_firebase():
        logger.error("Firebase required for sync nodes")
        sys.exit(1)
    db = firestore.client()
    out: dict[str, str] = {}
    for doc in db.collection("proxmox_nodes").stream():
        node_id = doc.id.strip()
        if not node_id:
            continue
        d = doc.to_dict() or {}
        ip = d.get("ip")
        if not ip:
            logger.warning("Skip proxmox_nodes/%s: missing ip", node_id)
            continue
        s = str(ip).strip()
        try:
            ipaddress.ip_address(s)
        except ValueError:
            logger.warning("Skip proxmox_nodes/%s: bad ip %s", node_id, s)
            continue
        out[node_id] = s
    return out


def firestore_ip_for_proxmox_node(node_id: str) -> str | None:
    if not ensure_firebase():
        return None
    db = firestore.client()
    ref = db.collection("proxmox_nodes").document(node_id)
    snap = ref.get()
    if not snap.exists:
        return None
    d = snap.to_dict() or {}
    ip = d.get("ip")
    if not ip:
        return None
    s = str(ip).strip()
    try:
        ipaddress.ip_address(s)
    except ValueError:
        return None
    return s


def parse_base_hosts() -> dict[str, str]:
    """{alias: ipv6, ...} from BASE_HOSTS env (comma-separated).

    Two entry forms, mixable:
      - "name=ipv6"  -> explicit alias (e.g. "b00=2a01:...", matches the
        b00/b0/b1 DNS naming introduced with the dual-region bases, where
        positional numbering can no longer express the alias set).
        '=' is the separator on purpose: aliases like b0/b00/b1 are valid
        IPv6 hextets, so "b0:2a01:..." would parse as an ADDRESS and a
        colon separator would be ambiguous.
      - "ipv6"       -> positional alias bN by position (legacy behavior).

    Empty/missing -> {}. Keep the same entries on every BASE so the
    aliases map to the same hosts everywhere.
    """
    raw = (os.environ.get("BASE_HOSTS") or "").strip()
    if not raw:
        return {}
    out: dict[str, str] = {}
    idx = 0
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        name = None
        ip = entry
        if "=" in entry:
            name, ip = entry.split("=", 1)
            name = name.strip()
            ip = ip.strip()
            if not name:
                logger.warning("BASE_HOSTS: skip entry with empty name %r", entry)
                continue
        try:
            normalize_ipv6(ip)
        except ValueError:
            logger.warning("BASE_HOSTS: skip invalid IPv6 %r", ip)
            continue
        if name:
            out[name] = ip
        else:
            out[f"b{idx}"] = ip
            idx += 1
    return out


_NODE_NUM_RE = re.compile(r"^0*(\d+)")


def node_short_alias(node_id: str) -> str | None:
    """`p<N>` from the leading digits of a node id, or None when absent.

    "0000002-AX162-R" -> "p2", "0000047-EX44" -> "p47".
    """
    m = _NODE_NUM_RE.match(node_id)
    return f"p{m.group(1)}" if m else None


def _replace_marker_block(text: str, begin: str, end: str, replacement: str) -> str:
    """Replace the begin..end block in text. Append at EOF when missing."""
    lines = text.splitlines(keepends=True)
    start = end_idx = None
    for i, line in enumerate(lines):
        s = line.rstrip("\n")
        if start is None and s == begin:
            start = i
        elif start is not None and s == end:
            end_idx = i
            break
    if start is None or end_idx is None:
        prefix = text if (not text or text.endswith("\n")) else text + "\n"
        return prefix + replacement
    return "".join(lines[:start]) + replacement + "".join(lines[end_idx + 1:])


def write_hosts_block(nodes: dict[str, str], bases: dict[str, str]):
    """Replace the managed block in /etc/hosts with bases + node aliases.

    Each line: `<ipv6>\t<canonical>\t<short>` so `ssh p2` / `ssh b1` work
    on any BASE. The block is rewritten atomically; rest of /etc/hosts is
    untouched.
    """
    if not HOSTS_FILE.is_file():
        logger.warning("hosts: %s missing; skip", HOSTS_FILE)
        return

    out_lines: list[str] = [HOSTS_BLOCK_BEGIN]
    for alias in sorted(bases.keys()):
        ipv6 = bases[alias]
        canonical = f"base-{alias[1:]}" if alias.startswith("b") else alias
        out_lines.append(f"{ipv6}\t{canonical}\t{alias}")
    for node_id in sorted(nodes.keys()):
        ipv6 = nodes[node_id]
        short = node_short_alias(node_id)
        if short:
            out_lines.append(f"{ipv6}\t{node_id}\t{short}")
        else:
            out_lines.append(f"{ipv6}\t{node_id}")
    out_lines.append(HOSTS_BLOCK_END)
    new_block = "\n".join(out_lines) + "\n"

    text = HOSTS_FILE.read_text()
    new_text = _replace_marker_block(text, HOSTS_BLOCK_BEGIN, HOSTS_BLOCK_END, new_block)
    if new_text == text:
        return
    try:
        tmp = HOSTS_FILE.with_suffix(HOSTS_FILE.suffix + ".sync-base-nat.tmp")
        tmp.write_text(new_text)
        os.replace(tmp, HOSTS_FILE)
        logger.info("hosts: updated (%d nodes, %d bases)", len(nodes), len(bases))
    except OSError as e:
        logger.warning("hosts: write %s failed: %s", HOSTS_FILE, e)


TUNNEL_NODES_HEADER = """# generado por sync-base-nat.py - NO editar a mano
#
# Tabla de nodos del lado BASE de los tuneles ip6gre. Cada linea:
#
#   <id>  <ipv6 principal del nodo>  <slot>
#
# El slot reserva un hueco de 16 direcciones dentro del /112 de transito:
# +0/+1 = par FSN, +2/+3 = par HEL. slot = id, determinista y sin registro.
# El hueco 0 esta RESERVADO para las canonicas de las bases (::0 FSN, ::2 HEL).
#
# Estan TODOS los nodos, tambien los que aun no se han convertido: el lado base
# de un tunel cuyo nodo no lo tiene montado es inerte (nada enruta hacia el), y
# tenerlo ya creado convierte la conversion de un nodo en una operacion de UNA
# sola maquina y permite que una VM migre a cualquier nodo ya convertido.
"""


def render_tunnel_nodes(nodes: dict[str, str]) -> str | None:
    """Texto del fichero, o None si el estado no es de fiar.

    Devolver None (y no un fichero corto) es deliberado: quien llama deja el
    fichero anterior intacto. Un fichero vacio borraria de golpe el camino de
    TODA la flota.
    """
    if not nodes:
        logger.warning("tunnel-nodes: estado de nodos vacio; no toco el fichero")
        return None

    lines, vistos = [], {}
    for node_id, ipv6 in sorted(nodes.items()):
        m = _NODE_NUM_RE.match(node_id)
        if not m:
            logger.warning("tunnel-nodes: %s sin numero al principio; lo salto", node_id)
            continue
        num = int(m.group(1))
        if not (TUNNEL_SLOT_MIN <= num <= TUNNEL_SLOT_MAX):
            logger.warning(
                "tunnel-nodes: %s tiene id %d fuera de %d-%d; lo salto (el hueco 0 es "
                "de las canonicas de las bases y por arriba no cabe en el /112)",
                node_id, num, TUNNEL_SLOT_MIN, TUNNEL_SLOT_MAX,
            )
            continue
        if num in vistos:
            # Dos nodos con el mismo numero compartirian direcciones de
            # transito: el segundo se llevaria el trafico del primero.
            logger.error(
                "tunnel-nodes: %s y %s comparten el id %d; me quedo con el primero "
                "y SALTO el segundo — corrige el nombre en Firestore",
                vistos[num], node_id, num,
            )
            continue
        vistos[num] = node_id
        lines.append(f"{num:<5} {ipv6:<28} {num}")

    if not lines:
        logger.warning("tunnel-nodes: ninguna linea valida; no toco el fichero")
        return None
    return TUNNEL_NODES_HEADER + "\n".join(lines) + "\n"


def write_tunnel_nodes(nodes: dict[str, str]) -> None:
    """Escribe la tabla y, SOLO si ha cambiado, relanza la unidad de tuneles.

    Nunca puede tumbar el sync: cualquier fallo aqui es un aviso. Y el disparo
    va condicionado al cambio a proposito — recorrer los ~470 tuneles cuesta
    ~15 s, y el sync se ejecuta muchas veces al dia.
    """
    try:
        nuevo = render_tunnel_nodes(nodes)
        if nuevo is None:
            return
        viejo = TUNNEL_NODES_FILE.read_text() if TUNNEL_NODES_FILE.is_file() else ""
        if nuevo == viejo:
            return

        antes = len([l for l in viejo.splitlines() if l and not l.startswith("#")])
        ahora = len([l for l in nuevo.splitlines() if l and not l.startswith("#")])
        TUNNEL_NODES_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = TUNNEL_NODES_FILE.with_suffix(".tmp")
        tmp.write_text(nuevo)
        tmp.replace(TUNNEL_NODES_FILE)      # atomico: nunca un fichero a medias
        logger.info("tunnel-nodes: %s actualizado (%d -> %d nodos)",
                    TUNNEL_NODES_FILE, antes, ahora)

        # Un nodo que desaparece de Firestore deja su tunel en pie. Es inerte
        # (nada enruta hacia el), asi que se AVISA y no se borra: un borrado
        # automatico sobre un estado mal leido se llevaria por delante el camino
        # de nodos vivos.
        if ahora < antes:
            logger.warning(
                "tunnel-nodes: %d nodo(s) menos que antes — sus tuneles siguen en pie "
                "(inertes). Borralos a mano si la baja es definitiva.", antes - ahora,
            )

        # Comprobacion canonica de "systemd esta al mando": evita importar
        # shutil solo para esto y no depende del PATH.
        if not Path("/run/systemd/system").is_dir():
            return
        r = subprocess.run(["systemctl", "restart", TUNNEL_UNIT],
                           capture_output=True, text=True, check=False)
        if r.returncode == 0:
            logger.info("tunnel-nodes: %s relanzada", TUNNEL_UNIT)
        else:
            logger.warning("tunnel-nodes: no pude relanzar %s: %s",
                           TUNNEL_UNIT, (r.stderr or r.stdout or "").strip()[:200])
    except Exception as e:                        # nunca romper el sync
        logger.warning("tunnel-nodes: fallo generando la tabla: %s", e)


def sync_nodes_apply_state(nodes: dict[str, str], reload_nginx: bool = True):
    write_pve_nodes_state(nodes)
    write_pve_nginx_map(nodes)
    # Hereda gratis la guardia anti-lectura-parcial: sync_nodes_full aborta
    # ANTES de llegar aqui si Firestore devuelve de menos.
    write_tunnel_nodes(nodes)
    write_hosts_block(nodes, parse_base_hosts())
    if reload_nginx:
        nginx_test_and_reload()
    logger.info("PVE nodes map: %d entries", len(nodes))


# A full sync REPLACES the node map. If the Firestore read comes back short --
# a blip, a half-finished pagination, an exception swallowed upstream -- the
# replacement silently strips every missing node from the nginx PVE map, from
# /etc/hosts and from the firewall IPSET.
#
# That is not hypothetical: on 2026-07-29 a full sync on b1 wrote 28 nodes
# instead of 236. The 208 missing ones lost their PVE console (the map's
# `default ""` turns into a bare HTTP 404), and node 0000235 received a
# cluster.fw listing only 28 hosts. Nothing alerted; it surfaced because an
# operator clicked a console link and got a 404.
#
# A real fleet never loses a fifth of its nodes between two runs, so treat a
# large shrink as a bad read and refuse to write. Removing many nodes on
# purpose stays possible with --force.
SHRINK_GUARD_PCT = float(os.environ.get("PVE_MAP_SHRINK_GUARD_PCT", "80"))


@serialize_node_state
def sync_nodes_full(force: bool = False):
    nodes = firestore_list_proxmox_nodes()
    prev = read_pve_nodes_state()
    if prev and not force:
        floor = len(prev) * SHRINK_GUARD_PCT / 100.0
        if len(nodes) < floor:
            logger.error(
                "sync nodes full: REFUSING to write — Firestore returned %d node(s) "
                "but the current state has %d (below the %.0f%% floor of %.0f). "
                "This is almost always a partial read, and writing it would drop "
                "%d node(s) from the PVE map, /etc/hosts and the firewall IPSET. "
                "State left untouched. Re-run when Firestore answers fully, or "
                "pass --force if the removal is intentional.",
                len(nodes), len(prev), SHRINK_GUARD_PCT, floor, len(prev) - len(nodes),
            )
            sys.exit(1)
    sync_nodes_apply_state(nodes)
    logger.info("sync nodes full done (%d from Firestore)", len(nodes))


@serialize_node_state
def sync_nodes_single(node_id: str):
    node_id = node_id.strip()
    if not node_id:
        logger.error("nodeId required")
        sys.exit(2)
    if not ensure_firebase():
        logger.error("Firebase required for sync nodes <nodeId>")
        sys.exit(1)
    ip = firestore_ip_for_proxmox_node(node_id)
    state = read_pve_nodes_state()
    if ip:
        state[node_id] = ip
        logger.info("sync nodes %s -> %s", node_id, ip)
    else:
        state.pop(node_id, None)
        logger.info("sync nodes %s: not in Firestore or bad ip; removed from map", node_id)
    sync_nodes_apply_state(state)


@serialize_node_state
def sync_nodes_add(node_id: str, ipv6: str):
    node_id = node_id.strip()
    ipv6 = ipv6.strip()
    try:
        ipaddress.ip_address(ipv6)
    except ValueError:
        logger.error("Invalid IPv6")
        sys.exit(2)
    state = read_pve_nodes_state()
    state[node_id] = ipv6
    sync_nodes_apply_state(state)
    logger.info("sync nodes add %s -> %s", node_id, ipv6)


@serialize_node_state
def sync_nodes_del(node_id: str):
    node_id = node_id.strip()
    state = read_pve_nodes_state()
    state.pop(node_id, None)
    sync_nodes_apply_state(state)
    logger.info("sync nodes del %s", node_id)


# --- cluster.fw: one writer at a time, validated, atomically replaced -----------------
#
# Every proxmox_nodes write fires `sync nodes sync-firewall` on a BASE. Until
# 25/11/2026 each call did pull -> rewrite [IPSET hosts-ipv6] -> scp straight
# onto the canonical file, with no lock, from whichever BASE the trigger
# picked. On 06/09 seven node docs created in the same second produced
# overlapping writes, and the canonical file kept 228 bytes of an older,
# longer copy after its real end. PVE's parser happened to shrug it off; a
# worse cross could have truncated [RULES] or [IPSET base] and shipped that to
# every node, which with `policy_in: DROP` cuts the BASEs off from SSH.
#
# Now:
#   * the CLI call only queues (a marker file) and starts a detached worker,
#     so the Cloud Function returns in seconds instead of racing its 600 s cut;
#   * workers serialize on a local flock and coalesce: one that gets the lock
#     with no marker left has nothing to do; a failed pass schedules a few
#     spaced retries instead of dropping the request;
#   * the WHOLE pass (read inventory, publish, distribute) runs under a mkdir
#     lock on the Storage Box, so two BASEs never interleave and a node never
#     receives an older generation after a newer one. A stale lock is never
#     broken automatically: it alerts, and a human checks the holder is gone;
#   * the new text is validated before upload (sections as PVE reads them,
#     grammar, the SSH lifeline first and unrestricted, every BASE covered),
#     uploaded under a temporary name, checksummed and renamed into place;
#   * each node receives the validated bytes over SSH, checks the checksum,
#     parses them with PVE's own parser (no warnings, same lifeline checks)
#     and only then replaces /etc/pve/firewall/cluster.fw; a failed restart
#     leaves it "not applied" so the next pass retries.
#
# Rollback of the canonical file = upload the saved copy; nothing else holds
# state. See base/docs/cluster-fw-sync.md.

FW_SYNC_PENDING = STATE_DIR / "fw-sync.pending"
# A request being served. Kept until a pass succeeds, so a worker killed
# mid-pass (SIGKILL, reboot) leaves it for the next worker or for
# base-nat-boot.sh to pick up.
FW_SYNC_INPROGRESS = STATE_DIR / "fw-sync.inprogress"
FW_SYNC_LOCK = STATE_DIR / ".fw-sync.lock"
FW_ALERT_STATE = STATE_DIR / "fw-sync-alerts.json"
FW_REMOTE_LOCK_DIR = os.environ.get(
    "FIREWALL_REMOTE_LOCK_DIR",
    str(Path(FIREWALL_REMOTE_PATH).parent / ".cluster.fw.lock"),
).strip()
# Older than this, the holder is presumed dead (a worker lives at most
# RuntimeMaxSec=3600): alert, but never remove it automatically.
FW_REMOTE_LOCK_STALE_S = int(os.environ.get("FIREWALL_REMOTE_LOCK_STALE_S", "3900"))
FW_REMOTE_LOCK_WAIT_S = int(os.environ.get("FIREWALL_REMOTE_LOCK_WAIT_S", "900"))
FW_LOCAL_LOCK_WAIT_S = int(os.environ.get("FIREWALL_LOCAL_LOCK_WAIT_S", "3000"))
FW_NODE_PARALLEL = int(os.environ.get("FIREWALL_NODE_PARALLEL", "8"))
FW_NODE_TIMEOUT_S = int(os.environ.get("FIREWALL_NODE_TIMEOUT_S", "120"))
FW_MAX_RETRIES = int(os.environ.get("FIREWALL_SYNC_MAX_RETRIES", "3"))
FW_RETRY_BASE_S = int(os.environ.get("FIREWALL_SYNC_RETRY_BASE_S", "600"))
FW_ALERT_REPEAT_S = int(os.environ.get("FIREWALL_ALERT_REPEAT_S", str(6 * 3600)))
FW_MAX_BYTES = 1024 * 1024
FW_ALERT_ENV_FILE = os.environ.get("FIREWALL_ALERT_ENV_FILE", "/etc/neuravps/hw-error-scan.env")

FW_REQUIRED_SECTIONS = ("[OPTIONS]", "[IPSET base]", IPSET_HOSTS_IPV6_HEADER, "[RULES]")
# Same header forms PVE's generic_fw_config_parser accepts (case-insensitive
# keywords; ipset/group names lowercased; only ipset/group take a comment).
_FW_PLAIN_SECTION_RE = re.compile(r"^\[(options|rules|aliases)\]$", re.I)
_FW_NAMED_SECTION_RE = re.compile(r"^\[(ipset|group)\s+(\S+)\]\s*(?:#.*)?$", re.I)
_FW_OPTION_RE = re.compile(r"^[a-z_]+:\s*\S.*$")
_FW_RULE_RE = re.compile(
    r"^\|?\s*(?:(?:IN|OUT)\s+[A-Za-z][A-Za-z0-9_-]*(?:\((?:ACCEPT|DROP|REJECT)\))?"
    r"|GROUP\s+[A-Za-z][A-Za-z0-9_-]*)(?:\s.*)?$"
)
_FW_ALIAS_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*\s+\S+(\s*#.*)?$")
# The lifeline must be exactly this (plus an optional -log level / comment):
# any extra -dest/-dport/-i would narrow it.
_FW_LIFELINE_RE = re.compile(
    r"^IN\s+SSH\(ACCEPT\)\s+-source\s+\+dc/base(?:\s+-log\s+\S+)?\s*(?:#.*)?$"
)
# Anything that could drop the BASEs before the lifeline is reached.
_FW_BLOCKER_RE = re.compile(
    r"^(?:IN\s+(?:DROP|REJECT)\b|IN\s+[A-Za-z0-9_-]+\((?:DROP|REJECT)\)|GROUP\s)"
)


def _fw_normalize_header(line: str) -> str | None:
    m = _FW_PLAIN_SECTION_RE.match(line)
    if m:
        return f"[{m.group(1).upper()}]"
    m = _FW_NAMED_SECTION_RE.match(line)
    if m:
        kind = "IPSET" if m.group(1).lower() == "ipset" else "group"
        return f"[{kind} {m.group(2).lower()}]"
    return None


def _fw_ipset_entry_ok(entry: str) -> bool:
    value = entry.split("#", 1)[0].strip()
    if value.startswith("!"):
        value = value[1:].strip()
    if not value or " " in value:
        return False
    if re.match(r"^(dc/|guest/)?[A-Za-z][A-Za-z0-9_-]*$", value):
        return True  # alias reference
    try:
        net = ipaddress.ip_network(value, strict=False)
    except ValueError:
        return False
    return net.prefixlen > 0  # PVE refuses zero prefixes in ipsets


def parse_cluster_fw_sections(text: str) -> tuple[list[str], dict[str, list[str]], list[str]]:
    """Return (normalized headers in order, {header: content lines}, errors)."""
    headers: list[str] = []
    body: dict[str, list[str]] = {}
    errors: list[str] = []
    current = None
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            header = _fw_normalize_header(line)
            if header is None:
                errors.append(f"line {number}: bad section header {line[:60]!r}")
                current = None
                continue
            if header in body:
                # PVE resets the section on a repeated header: the first copy
                # silently disappears.
                errors.append(f"line {number}: section {header} repeated")
            headers.append(header)
            body.setdefault(header, [])
            current = header
            continue
        if current is None:
            errors.append(f"line {number}: content outside any section {line[:60]!r}")
            continue
        body[current].append(line)
        if current == "[OPTIONS]":
            ok = bool(_FW_OPTION_RE.match(line))
        elif current == "[ALIASES]":
            ok = bool(_FW_ALIAS_RE.match(line))
        elif current.startswith("[IPSET "):
            ok = _fw_ipset_entry_ok(line)
        else:  # [RULES] and [group ...]
            ok = bool(_FW_RULE_RE.match(line))
        if not ok:
            errors.append(f"line {number}: unexpected line in {current}: {line[:60]!r}")
    return headers, body, errors


def validate_cluster_fw(
    text: str,
    expected_hosts: int | None,
    base_ipv6s: list[str],
    previous_text: str | None = None,
) -> list[str]:
    """Structural checks for a cluster.fw before it leaves this BASE.

    Empty list = acceptable. The node repeats the parse with PVE's own parser;
    this is the first gate that keeps a bad file off the Storage Box.
    """
    errors: list[str] = []
    if not text.strip():
        return ["empty file"]
    if len(text.encode()) > FW_MAX_BYTES:
        errors.append(f"too large ({len(text.encode())} bytes)")
    if not text.endswith("\n"):
        errors.append("does not end with a newline (truncated?)")
    headers, body, parse_errors = parse_cluster_fw_sections(text)
    errors.extend(parse_errors)
    for header in FW_REQUIRED_SECTIONS:
        if header not in body:
            errors.append(f"missing section {header}")
    options = {}
    for line in body.get("[OPTIONS]", []):
        k, _, v = line.partition(":")
        options[k.strip()] = v.strip()
    if options.get("enable") != "1":
        errors.append("[OPTIONS] enable is not 1")
    if not options.get("policy_in"):
        errors.append("[OPTIONS] policy_in missing")

    rules = body.get("[RULES]", [])
    lifeline = next((i for i, l in enumerate(rules) if _FW_LIFELINE_RE.match(l)), None)
    blocker = next((i for i, l in enumerate(rules) if _FW_BLOCKER_RE.match(l)), None)
    if lifeline is None:
        errors.append("[RULES] lacks an unrestricted 'IN SSH(ACCEPT) -source +dc/base' (BASEs would lose SSH)")
    elif blocker is not None and blocker < lifeline:
        errors.append(f"[RULES] {rules[blocker]!r} comes before the SSH lifeline")

    base_entries = body.get("[IPSET base]", [])
    nets = []
    for entry in base_entries:
        value = entry.split("#", 1)[0].strip()
        if value.startswith("!"):
            # An exclusion inside an allowed /64 would carve a BASE out of
            # the effective set while the /64 still "covers" it on paper.
            errors.append(f"[IPSET base] must not contain exclusions: {entry!r}")
            continue
        try:
            nets.append(ipaddress.ip_network(value, strict=False))
        except ValueError:
            pass
    if not nets:
        errors.append("[IPSET base] has no usable network")
    if not base_ipv6s:
        errors.append("no BASE addresses to check [IPSET base] against (BASE_HOSTS empty)")
    for ip_s in base_ipv6s:
        ip = ipaddress.ip_address(ip_s)
        if not any(ip.version == n.version and ip in n for n in nets):
            errors.append(f"[IPSET base] does not cover BASE address {ip_s}")

    hosts = body.get(IPSET_HOSTS_IPV6_HEADER, [])
    if expected_hosts is not None and len(hosts) != expected_hosts:
        errors.append(f"[IPSET hosts-ipv6] has {len(hosts)} entries, expected {expected_hosts}")
    if previous_text is not None:
        prev_headers, prev_body, _ = parse_cluster_fw_sections(previous_text)
        for header in prev_headers:
            if header not in body:
                errors.append(f"section {header} present before, missing now")
        prev_hosts = len(prev_body.get(IPSET_HOSTS_IPV6_HEADER, []))
        if prev_hosts and len(hosts) < prev_hosts * SHRINK_GUARD_PCT / 100.0:
            errors.append(
                f"[IPSET hosts-ipv6] would shrink from {prev_hosts} to {len(hosts)} entries"
            )
    return errors


def _fw_alert(subject: str, body: str) -> None:
    """Best-effort email to soporte@ (same SMTP credential as hw-error-scan).

    The same subject+body is sent at most once per FW_ALERT_REPEAT_S so a
    persistent refusal does not mail on every retry.
    """
    import hashlib
    import time

    logger.error("sync-firewall ALERT: %s\n%s", subject, body)
    key = hashlib.sha256(f"{subject}\n{body}".encode()).hexdigest()[:16]
    try:
        sent = json.loads(FW_ALERT_STATE.read_text()) if FW_ALERT_STATE.is_file() else {}
    except Exception:
        sent = {}
    now = time.time()
    if now - float(sent.get(key, 0)) < FW_ALERT_REPEAT_S:
        logger.info("sync-firewall: same alert already emailed recently; not repeating")
        return
    try:
        password = None
        with open(FW_ALERT_ENV_FILE) as fh:
            for line in fh:
                if line.strip().startswith("SMTP_PASSWORD="):
                    password = line.strip().split("=", 1)[1].strip().strip('"').strip("'")
        if not password:
            logger.warning("sync-firewall: no SMTP_PASSWORD in %s; alert not emailed", FW_ALERT_ENV_FILE)
            return
        import smtplib
        from email.mime.text import MIMEText

        host = os.uname().nodename
        msg = MIMEText(f"{body}\n\n-- sync-base-nat.py en {host}\n", "plain", "utf-8")
        msg["Subject"] = f"[NeuraVPS] cluster.fw: {subject} ({host})"
        msg["From"] = "Soporte NeuraVPS <soporte@neuravps.com>"
        msg["To"] = "soporte@neuravps.com"
        server = smtplib.SMTP("smtp.gmail.com", 587, timeout=30)
        try:
            server.starttls()
            server.login("soporte@neuravps.com", password)
            server.sendmail("soporte@neuravps.com", ["soporte@neuravps.com"], msg.as_string())
        finally:
            server.quit()
        sent = {k: v for k, v in sent.items() if now - float(v) < FW_ALERT_REPEAT_S}
        sent[key] = now
        FW_ALERT_STATE.write_text(json.dumps(sent))
    except Exception as e:  # never let the alert path break the sync
        logger.warning("sync-firewall: alert email failed: %s", e)


def _fw_storage_ssh(args: list[str], timeout: int = 60) -> subprocess.CompletedProcess:
    """Run one command of the Storage Box restricted shell (no pipes/redirects)."""
    cmd = ["ssh", "-p", FIREWALL_SCP_PORT, "-o", "StrictHostKeyChecking=no",
           "-o", "UserKnownHostsFile=/dev/null", "-o", "BatchMode=yes",
           "-o", "LogLevel=ERROR", "-o", "ConnectTimeout=20",
           f"{FIREWALL_STORAGE_USER}@{FIREWALL_STORAGE_HOST}", " ".join(args)]
    return subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=timeout)


def _fw_scp(src: str, dst: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["scp", "-q"] + _firewall_scp_base_args() + ["-o", "LogLevel=ERROR", "-o", "ConnectTimeout=20", src, dst],
        capture_output=True, text=True, check=False, timeout=120,
    )


class StorageBoxLockStale(RuntimeError):
    pass


@contextlib.contextmanager
def storage_box_fw_lock():
    """mkdir-based mutual exclusion on the Storage Box, across BASEs.

    Never breaks someone else's lock: two writers holding it at once is the
    exact failure this exists to prevent. A lock older than any worker can
    live raises StorageBoxLockStale (alerted); a human removes it after
    checking no worker is running on either BASE.
    """
    import time

    deadline = time.monotonic() + FW_REMOTE_LOCK_WAIT_S
    owner = f"{os.uname().nodename}-{os.getpid()}-{int(time.time())}"
    while True:
        r = _fw_storage_ssh(["mkdir", FW_REMOTE_LOCK_DIR])
        if r.returncode == 0:
            t = _fw_storage_ssh(["touch", f"{FW_REMOTE_LOCK_DIR}/{owner}"])
            if t.returncode != 0 or owner not in _fw_storage_ssh(["ls", FW_REMOTE_LOCK_DIR]).stdout.split():
                # Without the owner file the release below would refuse to
                # remove the lock: undo now, while we know it is ours.
                _fw_storage_ssh(["rm", "-r", FW_REMOTE_LOCK_DIR])
                raise RuntimeError(f"Storage Box lock: could not register owner: {(t.stderr or t.stdout).strip()}")
            break
        if "exists" not in (r.stderr + r.stdout).lower():
            raise RuntimeError(f"Storage Box lock: mkdir failed: {(r.stderr or r.stdout).strip()}")
        st = _fw_storage_ssh(["stat", "-c", "%Y", FW_REMOTE_LOCK_DIR])
        try:
            age = time.time() - int(st.stdout.strip())
        except ValueError:
            age = 0  # vanished between mkdir and stat: just retry
        if age > FW_REMOTE_LOCK_STALE_S:
            held = _fw_storage_ssh(["ls", FW_REMOTE_LOCK_DIR]).stdout.split()
            raise StorageBoxLockStale(
                f"{FW_REMOTE_LOCK_DIR} lleva {age:.0f} s (titular {held}). Comprueba que no hay "
                f"ningún nv-cluster-fw-sync-* en marcha en b0 ni b1 y bórralo a mano: "
                f"ssh -p23 {FIREWALL_STORAGE_USER}@{FIREWALL_STORAGE_HOST} rm -r {FW_REMOTE_LOCK_DIR}"
            )
        if time.monotonic() > deadline:
            raise TimeoutError(f"Storage Box lock held for {age:.0f} s by another writer")
        time.sleep(10)
    try:
        yield
    finally:
        held = _fw_storage_ssh(["ls", FW_REMOTE_LOCK_DIR]).stdout.split()
        if owner in held:
            r = _fw_storage_ssh(["rm", "-r", FW_REMOTE_LOCK_DIR])
            if r.returncode != 0:
                logger.warning("sync-firewall: could not release Storage Box lock: %s", (r.stderr or r.stdout).strip())
        else:
            logger.error("sync-firewall: Storage Box lock no longer ours (%s); left alone", held)


FW_REQUIRED_BASE_ALIASES = [
    a.strip() for a in os.environ.get("FIREWALL_REQUIRED_BASES", "b0,b1").split(",") if a.strip()
]


def _base_ipv6s_for_validation() -> list[str]:
    """IPv6 of every BASE that must keep SSH to the nodes.

    Every alias in FIREWALL_REQUIRED_BASES (default b0,b1) must be present in
    BASE_HOSTS with a valid IPv6; a partial list would silently weaken the
    lifeline check to "covers whichever BASE is still listed".
    """
    hosts = parse_base_hosts()
    out: list[str] = []
    missing: list[str] = []
    for alias in FW_REQUIRED_BASE_ALIASES:
        ip = hosts.get(alias, "")
        try:
            if ipaddress.ip_address(ip).version != 6:
                raise ValueError
        except ValueError:
            missing.append(f"{alias}={ip!r}")
            continue
        out.append(str(ipaddress.ip_address(ip)))
    if missing or not out:
        raise ValueError(
            f"BASE_HOSTS lacks a valid IPv6 for required BASE(s) {missing or FW_REQUIRED_BASE_ALIASES}; "
            "cannot prove the new cluster.fw keeps SSH from every BASE"
        )
    if len(set(out)) != len(out):
        raise ValueError(f"BASE_HOSTS maps two required BASEs to the same address: {out}")
    return out


def authoritative_fw_inventory() -> dict[str, str]:
    """Node list to publish: Firestore, not this BASE's incremental copy.

    pve_nodes.json is kept by per-event add/del; a BASE that was down for
    one event misses it, and publishing its copy would drop (or resurrect) a
    node in the fleet-wide hosts-ipv6. A short Firestore read is refused the
    same way `sync nodes` refuses it.
    """
    if not ensure_firebase():
        raise RuntimeError("Firebase unavailable: cannot read the authoritative node inventory")
    nodes = firestore_list_proxmox_nodes()
    local = read_pve_nodes_state()
    if not nodes:
        raise RuntimeError("Firestore returned no proxmox_nodes; refusing to publish")
    if local and len(nodes) < len(local) * SHRINK_GUARD_PCT / 100.0:
        raise RuntimeError(
            f"Firestore returned {len(nodes)} node(s) vs {len(local)} in pve_nodes.json "
            f"(below {SHRINK_GUARD_PCT:.0f}%); partial read, refusing to publish"
        )
    only_fs = sorted(set(nodes) - set(local))
    only_local = sorted(set(local) - set(nodes))
    if only_fs or only_local:
        logger.warning("sync-firewall: pve_nodes.json differs from Firestore (missing here %s, extra here %s); "
                       "publishing Firestore's list", only_fs, only_local)
    return nodes


def publish_cluster_fw_locked(nodes: dict[str, str]) -> str:
    """Pull -> rewrite hosts-ipv6 -> validate -> temp upload -> rename.

    Caller holds storage_box_fw_lock(). Returns the text now canonical. Raises
    ValueError on a validation refusal, other exceptions on I/O failure; the
    canonical file is never touched unless the new text passed validation
    and uploaded intact.
    """
    import hashlib

    remote = f"{FIREWALL_STORAGE_USER}@{FIREWALL_STORAGE_HOST}:{FIREWALL_REMOTE_PATH}"
    with tempfile.TemporaryDirectory(prefix="cluster-fw-") as tmpdir:
        tmp = Path(tmpdir) / "cluster.fw"
        pull = _fw_scp(remote, str(tmp))
        if pull.returncode != 0:
            raise RuntimeError(f"scp pull failed: {(pull.stderr or pull.stdout).strip()}")
        text = tmp.read_text()
        new_text = replace_hosts_ipv6_section(text, nodes)
        expected = len({str(ipaddress.IPv6Interface(f"{ip.strip()}/64").network) for ip in nodes.values()})
        errors = validate_cluster_fw(new_text, expected, _base_ipv6s_for_validation(), text)
        if errors:
            raise ValueError("new cluster.fw rejected, Storage Box left as is:\n  " + "\n  ".join(errors))
        if new_text == text:
            logger.info("sync-firewall: Storage Box cluster.fw already current (%d nodes)", len(nodes))
            return new_text
        tmp.write_text(new_text)
        digest = hashlib.sha256(new_text.encode()).hexdigest()
        remote_tmp = f"{FIREWALL_REMOTE_PATH}.tmp-{os.uname().nodename}-{os.getpid()}"
        push = _fw_scp(str(tmp), f"{FIREWALL_STORAGE_USER}@{FIREWALL_STORAGE_HOST}:{remote_tmp}")
        if push.returncode != 0:
            _fw_storage_ssh(["rm", "-f", remote_tmp])
            raise RuntimeError(f"scp push failed: {(push.stderr or push.stdout).strip()}")
        check = _fw_storage_ssh(["sha256sum", remote_tmp])
        if digest not in check.stdout:
            _fw_storage_ssh(["rm", "-f", remote_tmp])
            raise RuntimeError(f"uploaded temp copy has the wrong checksum: {check.stdout.strip()[:120]}")
        _fw_storage_ssh(["chmod", "640", remote_tmp])
        mv = _fw_storage_ssh(["mv", remote_tmp, FIREWALL_REMOTE_PATH])
        if mv.returncode != 0:
            _fw_storage_ssh(["rm", "-f", remote_tmp])
            raise RuntimeError(f"rename into place failed: {(mv.stderr or mv.stdout).strip()}")
        logger.info("sync-firewall: Storage Box cluster.fw updated (%d nodes, sha256 %s)", len(nodes), digest[:12])
        return new_text


# Runs on the node (and in first_boot.sh, which carries an identical copy —
# test_cluster_fw_sync checks they match). PVE's parser must load the file
# with no warning and no ipset entry error, the SSH lifeline must come before
# any DROP/REJECT/GROUP rule and be unrestricted, and every BASE address given
# as an argument must be inside a positive [IPSET base] entry.
NODE_FW_VALIDATOR_PL = r'''
use strict; use warnings;
use PVE::Firewall;
use Net::IP qw(:PROC);
my ($f, @bases) = @ARGV;
die "usage: FILE [BASE_IP...]\n" unless $f;
my @w; local $SIG{__WARN__} = sub { push @w, $_[0] };
my $c = eval { PVE::Firewall::load_clusterfw_conf($f) };
if ($@) { print "parse died: $@"; exit 2 }
if (@w) { print "parser warning: $_" for @w; exit 3 }
my @e;
push @e, "options.enable != 1" unless ($c->{options}{enable} // 0) == 1;
push @e, "policy_in missing" unless $c->{options}{policy_in};
my @rules = @{$c->{rules} || []};
push @e, "no [RULES]" unless @rules;
for my $s ("base", "hosts-ipv6") { push @e, "ipset $s empty" unless @{$c->{ipset}{$s} || []} }
for my $s (sort keys %{$c->{ipset} || {}}) {
  for my $x (@{$c->{ipset}{$s}}) { push @e, "ipset $s entry $x->{cidr} has errors" if $x->{errors} }
}
my ($life, $block);
for my $i (0 .. $#rules) {
  my $r = $rules[$i];
  next unless ($r->{enable} // 1) && ($r->{type} // '') =~ /^(in|group)$/;
  if (!defined $life && $r->{type} eq 'in' && ($r->{macro} // '') eq 'SSH'
      && ($r->{action} // '') eq 'ACCEPT' && ($r->{source} // '') eq '+dc/base'
      && !grep { defined $r->{$_} && $r->{$_} ne '' } qw(dest dport sport proto iface icmp-type)) {
    $life = $i;
  }
  if (!defined $block && ($r->{type} eq 'group' || ($r->{action} // '') =~ /^(DROP|REJECT)$/)) {
    $block = $i;
  }
}
push @e, "no unrestricted SSH ACCEPT from +dc/base" unless defined $life;
push @e, "a DROP/REJECT/GROUP rule comes before the SSH lifeline" if defined $life && defined $block && $block < $life;
push @e, "ipset base must not contain exclusions ($_->{cidr})" for grep { $_->{nomatch} } @{$c->{ipset}{base} || []};
push @e, "no BASE addresses given to check ipset base against" unless @bases;
my @nets = map { Net::IP->new($_->{cidr}) } grep { !$_->{nomatch} } @{$c->{ipset}{base} || []};
for my $b (@bases) {
  my $ip = Net::IP->new($b) or do { push @e, "bad base address $b"; next };
  my $in = grep { $_ && $_->version == $ip->version
                  && (($ip->overlaps($_) // 0) == $IP_A_IN_B_OVERLAP || ($ip->overlaps($_) // 0) == $IP_IDENTICAL) } @nets;
  push @e, "ipset base does not cover $b" unless $in;
}
if (@e) { print "check: $_\n" for @e; exit 4 }
printf "parsed rules=%d base=%d hosts=%d\n", scalar @rules,
  scalar @{$c->{ipset}{base}}, scalar @{$c->{ipset}{'hosts-ipv6'}};
'''

NODE_FW_APPLIED_MARK = "/var/lib/nv-cluster-fw.applied"


def node_fw_apply_script(digest: str, base_ipv6s: list[str]) -> str:
    """Shell run on a node: verify, parse, then replace cluster.fw atomically.

    "Applied" means the bytes are in place AND pve-firewall restarted fine
    with them; until then the next pass retries the restart.
    """
    import base64
    import shlex

    validator = base64.b64encode(NODE_FW_VALIDATOR_PL.encode()).decode()
    bases = " ".join(shlex.quote(str(ipaddress.ip_address(b))) for b in base_ipv6s)
    mark = NODE_FW_APPLIED_MARK
    return (
        # A server still in Hetzner Rescue (new node between its Firestore doc
        # and the end of install.sh) has no PVE at all: nothing to validate or
        # apply, and first_boot.sh installs the canonical file itself. Report it
        # apart instead of as a rejection (25/11: 3 alerts per pass, retries).
        "if ! command -v pve-firewall >/dev/null 2>&1 && [ ! -d /etc/pve ]; then "
        "echo \"NVFW-NOTPVE $(hostname 2>/dev/null)\"; exit 0; fi; "
        "set -u; umask 077; f=/etc/pve/firewall/cluster.fw; "
        "t=$(mktemp /tmp/nv-cluster-fw.XXXXXX) && v=$(mktemp /tmp/nv-fwval.XXXXXX) "
        "|| { echo 'NVFW-FAIL mktemp'; exit 26; }; "
        "trap 'rm -f \"$t\" \"$v\"' EXIT; "
        f"echo {validator} | base64 -d > \"$v\" && [ -s \"$v\" ] || {{ echo 'NVFW-FAIL validator'; exit 26; }}; "
        "cat > \"$t\" || { echo 'NVFW-FAIL read'; exit 26; }; "
        f"[ \"$(sha256sum < \"$t\" | cut -d' ' -f1)\" = {digest} ] || {{ echo 'NVFW-REJECT checksum mismatch'; exit 20; }}; "
        f"out=$(perl \"$v\" \"$t\" {bases} 2>&1) || {{ echo \"NVFW-REJECT $out\"; exit 21; }}; "
        "case \"$out\" in 'parsed rules='*) ;; *) echo \"NVFW-REJECT validator said: $out\"; exit 21;; esac; "
        f"if cmp -s \"$t\" \"$f\" && [ \"$(cat {mark} 2>/dev/null)\" = {digest} ]; then echo NVFW-UNCHANGED; exit 0; fi; "
        "if ! cmp -s \"$t\" \"$f\"; then "
        "  if [ -e \"$f\" ]; then cp -p \"$f\" /root/cluster.fw.prev || { echo 'NVFW-FAIL backup'; exit 24; }; fi; "
        "  cat \"$t\" > \"$f.tmp.$$\" && mv \"$f.tmp.$$\" \"$f\" || { echo 'NVFW-FAIL write'; exit 22; }; "
        "fi; "
        f"rm -f {mark}; "
        "pve-firewall restart >/dev/null 2>&1 || { echo 'NVFW-FAIL pve-firewall restart'; exit 23; }; "
        "pve-firewall status 2>&1 | grep -q 'enabled/running' || { echo \"NVFW-FAIL status: $(pve-firewall status 2>&1 | head -c 200)\"; exit 25; }; "
        f"echo {digest} > {mark}; "
        "echo \"NVFW-UPDATED $out\""
    )


def push_cluster_fw_to_node(node_id: str, ipv6: str, text: str, script: str) -> tuple[str, str]:
    """('updated'|'unchanged'|'not_pve'|'rejected'|'failed', detail)."""
    cmd = ["ssh", "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
           "-o", "BatchMode=yes", "-o", "LogLevel=ERROR", "-o", "ConnectTimeout=15",
           f"root@{ipv6}", script]
    try:
        r = subprocess.run(cmd, input=text, capture_output=True, text=True,
                           check=False, timeout=FW_NODE_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return "failed", f"timeout after {FW_NODE_TIMEOUT_S} s"
    out = (r.stdout or "").strip()
    if r.returncode == 0 and "NVFW-UNCHANGED" in out:
        return "unchanged", ""
    if r.returncode == 0 and "NVFW-UPDATED" in out:
        return "updated", out
    if r.returncode == 0 and "NVFW-NOTPVE" in out:
        return "not_pve", out
    if "NVFW-REJECT" in out:
        return "rejected", out
    return "failed", (out or (r.stderr or "").strip())[:300]


def distribute_cluster_fw(nodes: dict[str, str], text: str) -> dict[str, tuple[str, str]]:
    import hashlib
    from concurrent.futures import ThreadPoolExecutor

    digest = hashlib.sha256(text.encode()).hexdigest()
    script = node_fw_apply_script(digest, _base_ipv6s_for_validation())
    results: dict[str, tuple[str, str]] = {}
    with ThreadPoolExecutor(max_workers=max(1, FW_NODE_PARALLEL)) as pool:
        futures = {nid: pool.submit(push_cluster_fw_to_node, nid, ip, text, script)
                   for nid, ip in sorted(nodes.items())}
        for nid, fut in futures.items():
            try:
                results[nid] = fut.result()
            except Exception as e:
                results[nid] = ("failed", str(e))
    return results


def run_cluster_fw_sync_once() -> bool:
    """One full pass under the Storage Box lock. True when everything is OK."""
    import hashlib

    try:
        with storage_box_fw_lock():
            # Read the inventory INSIDE the lock: the pass that publishes last
            # is also the one that saw the newest node list.
            nodes = authoritative_fw_inventory()
            text = publish_cluster_fw_locked(nodes)
            results = distribute_cluster_fw(nodes, text)
    except ValueError as e:
        _fw_alert("sincronización rechazada", str(e))
        return False
    except Exception as e:
        # Lock stuck, Storage Box unreachable, upload failed: the canonical
        # file is untouched, but nobody reads this log, so say it.
        _fw_alert("no se pudo actualizar el Storage Box", f"{type(e).__name__}: {e}")
        return False

    by_state: dict[str, list[str]] = {}
    for nid, (state, detail) in sorted(results.items()):
        by_state.setdefault(state, []).append(nid)
        if state in ("rejected", "failed"):
            logger.warning("sync-firewall: node %s %s: %s", nid, state, detail)
        elif state == "not_pve":
            logger.info("sync-firewall: node %s has no PVE yet (rescue/installing), skipped: %s", nid, detail)
    logger.info(
        "sync-firewall: done (%d nodes: %d updated, %d unchanged, %d without PVE, %d rejected, %d failed; sha256 %s)",
        len(nodes), len(by_state.get("updated", [])), len(by_state.get("unchanged", [])),
        len(by_state.get("not_pve", [])),
        len(by_state.get("rejected", [])), len(by_state.get("failed", [])),
        hashlib.sha256(text.encode()).hexdigest()[:12],
    )
    if by_state.get("rejected"):
        _fw_alert(
            f"{len(by_state['rejected'])} nodo(s) rechazaron el fichero",
            "Los nodos conservan su cluster.fw anterior.\n\n" + "\n".join(
                f"{nid}: {results[nid][1]}" for nid in by_state["rejected"]),
        )
    return not by_state.get("rejected") and not by_state.get("failed")


def _fw_start_worker(extra: list[str], delay_s: int = 0, unit: str = "") -> str:
    """Start a detached worker through systemd (optionally delayed).

    A fixed `unit` name makes the call idempotent: if that retry is already
    scheduled, systemd refuses the duplicate and the existing one stands.
    """
    import time

    script = str(Path(sys.argv[0]).resolve())
    unit = unit or f"nv-cluster-fw-sync-{int(time.time())}-{os.getpid()}"
    cmd = ["systemd-run", "--quiet", "--collect", f"--unit={unit}"]
    if delay_s:
        cmd += [f"--on-active={delay_s}", f"--timer-property=AccuracySec=30"]
    else:
        cmd += ["--no-block"]
    cmd += ["--property=RuntimeMaxSec=3600", sys.executable, script,
            "sync", "nodes", "sync-firewall"] + extra
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=30)
        if r.returncode == 0:
            return unit
        err = (r.stderr or r.stdout or "").strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        err = str(e)
    if delay_s:
        if "already" in err.lower() or "exists" in err.lower():
            logger.info("sync-firewall: retry %s already scheduled", unit)
            return unit
        logger.error("sync-firewall: could not schedule retry: %s", err)
        return ""
    logger.warning("sync-firewall: systemd-run failed (%s); detaching with setsid", err)
    subprocess.Popen([sys.executable, script, "sync", "nodes", "sync-firewall"] + extra,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)
    return "setsid"


def sync_nodes_sync_firewall_worker(attempt: int = 0) -> int:
    """Drain the queue: serialize on the local lock, run while a request is pending.

    attempt=0: a fresh request (or boot); serves `pending` only, so workers
    left waiting by a burst exit at once instead of re-running a pass that
    just failed. attempt>0: a scheduled retry; serves the in-progress request
    if it is still there, and does nothing if someone already completed it.
    """
    import signal
    import time

    # RuntimeMaxSec / systemctl stop send SIGTERM: unwind so the Storage Box
    # lock is released by its owner instead of going stale.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with FW_SYNC_LOCK.open("a") as lock:
        deadline = time.monotonic() + FW_LOCAL_LOCK_WAIT_S
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    logger.error("sync-firewall: local lock busy for %d s; giving up", FW_LOCAL_LOCK_WAIT_S)
                    return 1
                time.sleep(5)
        ok = True
        ran = False
        # A retry only finishes the in-progress request; a new `pending` belongs
        # to its own fresh worker (attempt 0, full retry budget).
        todo = FW_SYNC_INPROGRESS.exists() if attempt > 0 else FW_SYNC_PENDING.exists()
        try:
            # Promote the marker BEFORE reading state: a request arriving
            # mid-pass leaves a new marker (and its own worker), so nothing is
            # lost; the in-progress marker only goes away after a good pass.
            while todo:
                if attempt == 0:
                    os.replace(FW_SYNC_PENDING, FW_SYNC_INPROGRESS)
                ran = True
                if run_cluster_fw_sync_once():
                    FW_SYNC_INPROGRESS.unlink(missing_ok=True)
                    todo = attempt == 0 and FW_SYNC_PENDING.exists()
                else:
                    ok = False
                    break
        except BaseException:
            # SIGTERM (RuntimeMaxSec, systemctl stop) or a crash: the request
            # stays in-progress; make sure someone comes back for it.
            _fw_schedule_retry(attempt)
            raise
        if not ran:
            logger.info("sync-firewall: request already served by an earlier run")
            return 0
    if not ok:
        _fw_schedule_retry(attempt)
    return 0 if ok else 1


def _fw_schedule_retry(attempt: int) -> None:
    if attempt < FW_MAX_RETRIES:
        delay = FW_RETRY_BASE_S * (2 ** attempt)
        unit = _fw_start_worker([f"--retry={attempt + 1}"], delay_s=delay,
                                unit=f"nv-cluster-fw-retry-{attempt + 1}")
        logger.warning("sync-firewall: pass not completed; retry %d/%d in %d s (%s)",
                       attempt + 1, FW_MAX_RETRIES, delay, unit or "NOT scheduled")
    else:
        _fw_alert("la sincronización sigue fallando",
                  f"{FW_MAX_RETRIES} reintentos agotados; ver /var/log/sync-base-nat.log. "
                  "La petición queda pendiente (fw-sync.inprogress) para la próxima llamada o el "
                  "próximo arranque de la base. Los nodos inalcanzables conservan su cluster.fw anterior.")


def sync_nodes_sync_firewall(wait: bool = False, attempt: int = 0):
    """Queue a sync and start a detached worker (or run inline with --wait/--retry)."""
    import time

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if attempt:
        # A scheduled retry is not a new request: it only finishes the one
        # still in progress (if any).
        sys.exit(sync_nodes_sync_firewall_worker(attempt))
    FW_SYNC_PENDING.write_text(f"{time.time():.0f}\n")
    if wait:
        sys.exit(sync_nodes_sync_firewall_worker())
    unit = _fw_start_worker(["--worker"])
    logger.info("sync-firewall: queued (worker %s)", unit)
    print(f"sync-firewall: queued (worker {unit}); progress in {LOG_FILE}")


def main_sync_nodes():
    args = sys.argv[3:]
    force = False
    if "--force" in args:
        force = True
        args = [a for a in args if a != "--force"]
    if not args:
        sync_nodes_full(force=force)
        return
    if args[0] == "add":
        if len(args) < 3:
            print(
                "Usage: sync-base-nat.py sync nodes add <nodeId> <ipv6>",
                file=sys.stderr,
            )
            sys.exit(2)
        sync_nodes_add(args[1], args[2])
        return
    if args[0] == "del":
        if len(args) < 2:
            print(
                "Usage: sync-base-nat.py sync nodes del <nodeId>",
                file=sys.stderr,
            )
            sys.exit(2)
        sync_nodes_del(args[1])
        return
    if args[0] == "sync-firewall":
        extra = args[1:]
        retry = re.fullmatch(r"--retry=(\d+)", extra[0]) if len(extra) == 1 else None
        if extra not in ([], ["--wait"], ["--worker"]) and not retry:
            print(
                "Usage: sync-base-nat.py sync nodes sync-firewall [--wait|--worker|--retry=N]",
                file=sys.stderr,
            )
            sys.exit(2)
        if extra == ["--worker"]:
            sys.exit(sync_nodes_sync_firewall_worker())
        sync_nodes_sync_firewall(wait=extra == ["--wait"], attempt=int(retry.group(1)) if retry else 0)
        return
    if len(args) != 1:
        print(
            "Usage: sync-base-nat.py sync nodes [--force]\n"
            "       sync-base-nat.py sync nodes <nodeId>\n"
            "       sync-base-nat.py sync nodes add <nodeId> <ipv6>\n"
            "       sync-base-nat.py sync nodes del <nodeId>\n"
            "       sync-base-nat.py sync nodes sync-firewall [--wait]",
            file=sys.stderr,
        )
        sys.exit(2)
    sync_nodes_single(args[0])


_FLAG_TRUE = {"1", "true", "yes", "on"}
_FLAG_FALSE = {"0", "false", "no", "off"}


_NODE_ID_ARG_RE = re.compile(r"^[0-9]+-[A-Za-z0-9-]+$")


def _parse_flag_args(extra: list[str]) -> dict:
    """Parse `key=value` args into a flag override dict.

    Accepts `rdp`, `samba` and `ssh` keys with boolean-ish values. Unknown
    keys or unparseable values are a hard error so a typo never silently
    leaves DNAT in a wrong state.
    """
    out: dict = {}
    for arg in extra:
        if "=" not in arg:
            logger.error("Unexpected argument %r (expected key=value)", arg)
            sys.exit(2)
        k, _, v = arg.partition("=")
        k = k.strip().lower()
        if k == "node":
            node = v.strip()
            if not _NODE_ID_ARG_RE.match(node):
                logger.error("Invalid node id %r", node)
                sys.exit(2)
            out["node"] = node
            continue
        v = v.strip().lower()
        if k not in ("rdp", "samba", "ssh", "internet"):
            logger.error("Unknown flag %r (allowed: rdp, samba, ssh, internet, node)", k)
            sys.exit(2)
        if v in _FLAG_TRUE:
            out[k] = True
        elif v in _FLAG_FALSE:
            out[k] = False
        else:
            logger.error("Invalid value for %s: %r", k, v)
            sys.exit(2)
    return out


def main():
    if len(sys.argv) < 2 or sys.argv[1] != "sync":
        print(
            "Usage: sync-base-nat.py sync\n"
            "       sync-base-nat.py sync <proxmoxId>\n"
            "       sync-base-nat.py sync <proxmoxId> <ipv6> [rdp=0|1] [samba=0|1] [ssh=0|1] [internet=0|1] [node=<nodeId>]\n"
            "       sync-base-nat.py sync <proxmoxId> del\n"
            "       sync-base-nat.py sync egress\n"
            "       sync-base-nat.py sync policy\n"
            "       sync-base-nat.py sync nodes ... (incl. sync-firewall)",
            file=sys.stderr,
        )
        sys.exit(2)

    if len(sys.argv) >= 3 and sys.argv[2] == "nodes":
        main_sync_nodes()
        return

    args = sys.argv[2:]
    if "--require-ipv6-policy" in args:
        args.remove("--require-ipv6-policy")
        require_base_ipv6_policy()
    require_smb_policy = "--require-smb-policy" in args
    if require_smb_policy:
        args.remove("--require-smb-policy")
        if args != ["policy"]:
            raise RuntimeError("--require-smb-policy is only valid with: sync policy")
        # Check feature availability before starting any sync.  The live table
        # is checked after reconciliation, which lets a cold audit bootstrap
        # become concrete but never acknowledge an enforce staging pass.
        require_base_smb_policy(live=False)
    validate_config()
    if not args:
        sync_full()
        return

    if args[0] == "egress":
        sync_egress()
        return

    if args[0] == "policy":
        with state_lock():
            reconcile_base_smb_policy(required=require_smb_policy)
        return

    try:
        vmid = int(args[0])
    except ValueError:
        logger.error("proxmoxId must be int (or use: sync nodes <nodeId>)")
        sys.exit(2)

    if vmid < 0 or vmid > VMID_MAX:
        logger.error(
            "proxmoxId must be in [0, %s] (SMB %s-%s, RDP %s-%s)",
            VMID_MAX,
            SAMBA_PORT_BASE,
            SAMBA_PORT_END,
            RDP_PORT_BASE,
            RDP_PORT_END,
        )
        sys.exit(2)

    is_del = len(args) >= 2 and args[1].lower() == "del"
    if is_del:
        sync_single_vmid(vmid, None, delete_only=True)
        return

    if len(args) >= 2:
        ipv6 = args[1].strip()
        try:
            normalize_ipv6(ipv6)
        except ValueError:
            logger.error("Invalid IPv6")
            sys.exit(2)
        # Override path: caller wins on ipv6 (and on whichever flags it
        # supplies). Flags not passed are preserved from the on-disk
        # state so an IPv6-only refresh doesn't clobber a user toggle.
        flags_override = _parse_flag_args(args[2:])
        sync_single_vmid(
            vmid,
            _server_entry(ipv6, rdp=True, samba=True),
            delete_only=False,
            ipv6_override=True,
            flags_override=flags_override or None,
        )
        return

    # Read Firestore INSIDE the lock (server_loader) so concurrent syncs
    # for the same vmid each converge to the freshest doc state.
    r = sync_single_vmid(
        vmid,
        None,
        delete_only=False,
        ipv6_override=False,
        server_loader=lambda: firestore_server_for_vmid(vmid),
    )
    if r == SYNC_PENDIENTE:
        sys.exit(EXIT_PENDIENTE)


if __name__ == "__main__":
    main()
