"""Firestore REAL en SOLO LECTURA -> <dir>/firestore.json (tipos etiquetados).

Solo get/stream (ninguna escritura). Colecciones que leen las bases:
servers (completos, para que el doble respete `select` de verdad), users
(solo linkedAccountIds, lo que proyecta la política SMB), egressDedicatedSlots,
egressDedicatedOrders, proxmox_nodes y config/{egressPools, egressDedicated,
smbPolicy}. Al terminar QUITA credenciales (scrub.py): serverPassword,
recoveryOperation y cualquier clave que parezca secreto, a cualquier
profundidad. El fichero contiene datos de clientes: FUERA de git.

Uso: GOOGLE_APPLICATION_CREDENTIALS=... fs_snapshot.py <dir>"""
import json, sys, datetime, os
from pathlib import Path
import firebase_admin
from firebase_admin import firestore
firebase_admin.initialize_app()
db = firestore.client()

def enc(v):
    if isinstance(v, datetime.datetime):
        return {"__ts__": v.isoformat()}
    if isinstance(v, bytes):
        return {"__bytes__": v.hex()}
    if isinstance(v, dict):
        return {k: enc(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [enc(x) for x in v]
    if hasattr(v, "path") and hasattr(v, "id"):          # DocumentReference
        return {"__ref__": v.path}
    if hasattr(v, "latitude"):
        return {"__geo__": [v.latitude, v.longitude]}
    return v

out = {}
def coll(name, fields=None):
    q = db.collection(name)
    if fields:
        q = q.select(list(fields))
    out[name] = {s.id: enc(s.to_dict() or {}) for s in q.stream()}
coll("servers")
coll("users", ["linkedAccountIds"])
coll("egressDedicatedSlots")
coll("egressDedicatedOrders")
coll("proxmox_nodes")
out["config"] = {}
for d in ("egressPools", "egressDedicated", "smbPolicy"):
    s = db.collection("config").document(d).get()
    if s.exists:
        out["config"][d] = enc(s.to_dict() or {})
dst = Path(sys.argv[1]); dst.mkdir(parents=True, exist_ok=True)
(dst / "firestore.json").write_text(json.dumps(out, sort_keys=True))
os.chmod(dst / "firestore.json", 0o600)
print({k: len(v) for k, v in out.items()})
import subprocess  # noqa: E402
subprocess.run([sys.executable, str(Path(__file__).with_name("scrub.py")), str(dst / "firestore.json")],
               check=True)
