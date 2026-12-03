"""Quita credenciales del snapshot (en sitio): cualquier clave que parezca
secreto, a cualquier profundidad, y recoveryOperation entero. Imprime lo quitado
(solo nombres de clave y recuentos, nunca valores)."""
import json, re, sys, collections, os
p = sys.argv[1]
d = json.load(open(p))
DENY = re.compile(r"(password|passwd|pwd|secret|token|credential|private|apikey|api_key|cert)", re.I)
KEEP = {"lastServerPasswordUpdate"}            # fecha, no secreto
DROP_WHOLE = {"recoveryOperation"}
gone = collections.Counter()
def clean(v, path=""):
    if isinstance(v, dict):
        out = {}
        for k, x in v.items():
            if k.startswith("__"):
                out[k] = x
            elif k in DROP_WHOLE or (DENY.search(k) and k not in KEEP):
                gone[path + k] += 1
            else:
                out[k] = clean(x, path + k + ".")
        return out
    if isinstance(v, list):
        return [clean(x, path) for x in v]
    return v
d = {c: {i: clean(doc, c + ".") for i, doc in docs.items()} for c, docs in d.items()}
json.dump(d, open(p + ".tmp", "w"), sort_keys=True)
os.replace(p + ".tmp", p); os.chmod(p, 0o600)
for k, n in sorted(gone.items()):
    print("quitado", k, n)
