"""In-memory Firestore double, faithful where the base scripts depend on it.

- select(fields): to_dict() returns ONLY the projected fields (nested a.b too);
- where: ==, !=, in, not-in, array-contains, <, <=, >, >= with Firestore type
  rules (an int never equals a str, a bool never equals an int; 5 == 5.0);
  FieldFilter or the positional form; limit(n); results ordered by doc id;
- get / get_all / stream (transaction= accepted), set / update / create /
  delete, batch with write_option(last_update_time=...) preconditions
  (FailedPrecondition), transactions (transactional decorator);
- update field paths with backticks (FieldPath.to_api_repr), DELETE_FIELD,
  SERVER_TIMESTAMP -> {"__ts__": "SERVER_TIMESTAMP"} (normalized time);
- faults (GATE_FAULT, comma separated):
    fs_down            every call raises ServiceUnavailable
    text_query         a query whose value is (or contains) a str raises
    type_flip:<vmid>   after the first query on proxmoxId == / in that
                       vmid, the matching docs flip int <-> str
Store: GATE_FS_STORE (JSON, types tagged {"__ts__": iso}); writes log:
GATE_FS_LOG (JSONL); read log (collections/queries): GATE_FS_RLOG.
"""
from __future__ import annotations

import atexit
import copy
import datetime as _dt
import json
import os

from google.api_core import exceptions as gexc
from google.cloud.firestore_v1 import DELETE_FIELD, SERVER_TIMESTAMP
from google.cloud.firestore_v1.field_path import FieldPath, split_field_path

_STORE = None
_VER = {}
_DIRTY = False
_FAULTS = [f for f in os.environ.get("GATE_FAULT", "").split(",") if f]
_FLIPPED = set()
EPOCH = _dt.datetime(2026, 1, 1, tzinfo=_dt.timezone.utc)


def _dec(v):
    if isinstance(v, dict):
        if set(v) == {"__ts__"}:
            s = v["__ts__"]
            return _dt.datetime.fromisoformat(s) if s != "SERVER_TIMESTAMP" else v
        return {k: _dec(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_dec(x) for x in v]
    return v


def _enc(v):
    if isinstance(v, _dt.datetime):
        return {"__ts__": v.isoformat()}
    if isinstance(v, dict):
        return {k: _enc(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_enc(x) for x in v]
    return v


def _load():
    global _STORE
    if _STORE is None:
        with open(os.environ["GATE_FS_STORE"]) as fh:
            raw = json.load(fh)
        _STORE = {}
        for coll, docs in raw.items():
            for i, d in docs.items():
                _STORE[(coll, i)] = _dec(d)
    return _STORE


def _save():
    if not _DIRTY:
        return
    out = {}
    for (c, i), d in _STORE.items():
        out.setdefault(c, {})[i] = _enc(d)
    tmp = os.environ["GATE_FS_STORE"] + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(out, fh, sort_keys=True)
    os.replace(tmp, os.environ["GATE_FS_STORE"])


atexit.register(_save)


def _log(kind, rec):
    p = os.environ.get(kind)
    if p:
        with open(p, "a") as fh:
            fh.write(json.dumps(_enc(rec), sort_keys=True, default=str) + "\n")


def _down():
    if "fs_down" in _FAULTS:
        raise gexc.ServiceUnavailable("gate: firestore down")


def _utime(path):
    return EPOCH + _dt.timedelta(microseconds=_VER.get(path, 0))


def _bump(path):
    _VER[path] = _VER.get(path, 0) + 1


# --- values -----------------------------------------------------------------

def _rank(v):
    if v is None:
        return 0
    if isinstance(v, bool):
        return 1
    if isinstance(v, (int, float)):
        return 2
    if isinstance(v, _dt.datetime):
        return 3
    if isinstance(v, str):
        return 4
    if isinstance(v, list):
        return 6
    if isinstance(v, dict):
        return 7
    return 9


def _eq(a, b):
    return _rank(a) == _rank(b) and a == b


def _cmp_ok(a, op, b):
    if _rank(a) != _rank(b):
        return False
    try:
        return {"<": a < b, "<=": a <= b, ">": a > b, ">=": a >= b}[op]
    except TypeError:
        return False


_MISSING = object()


def _get_path(d, parts):
    cur = d
    for p in parts:
        if not isinstance(cur, dict) or p not in cur:
            return _MISSING
        cur = cur[p]
    return cur


def _parts(field):
    if isinstance(field, FieldPath):
        return list(field.parts)
    return list(split_field_path(field)) if "`" in field else field.split(".")


def _project(d, fields):
    if fields is None:
        return copy.deepcopy(d)
    out = {}
    for f in fields:
        parts = _parts(f)
        v = _get_path(d, parts)
        if v is _MISSING:
            continue
        cur = out
        for p in parts[:-1]:
            cur = cur.setdefault(p, {})
        cur[parts[-1]] = copy.deepcopy(v)
    return out


# --- snapshots / refs -----------------------------------------------------------

class Snapshot:
    def __init__(self, ref, data, fields=None):
        self.reference = ref
        self.id = ref.id
        self._data = None if data is None else _project(data, fields)
        self.exists = data is not None
        self.update_time = _utime(ref._path) if data is not None else None
        self.create_time = EPOCH if data is not None else None
        self.read_time = EPOCH

    def to_dict(self):
        return copy.deepcopy(self._data) if self.exists else None

    def get(self, field):
        v = _get_path(self._data or {}, _parts(field))
        if v is _MISSING:
            raise KeyError(field)
        return copy.deepcopy(v)


class DocumentReference:
    def __init__(self, coll, doc_id):
        self._coll, self.id = coll, str(doc_id)
        self._path = (coll, self.id)
        self.path = f"{coll}/{self.id}"
        self.parent = CollectionReference(coll)

    def get(self, field_paths=None, transaction=None, **_kw):
        _down()
        _log("GATE_FS_RLOG", {"get": self.path})
        if transaction is not None:
            transaction._reads.add(self._path)
        return Snapshot(self, _load().get(self._path), field_paths)

    def set(self, data, merge=False):
        _commit([("set", self, data, {"merge": merge})])

    def update(self, data, option=None):
        _commit([("update", self, data, {"option": option})])

    def create(self, data):
        _commit([("create", self, data, {})])

    def delete(self, option=None):
        _commit([("delete", self, None, {"option": option})])

    def collection(self, name):
        return CollectionReference(f"{self.path}/{name}")


class Query:
    def __init__(self, coll, filters=(), fields=None, lim=None):
        self._coll, self._filters, self._fields, self._limit = coll, list(filters), fields, lim

    def _clone(self, **kw):
        q = Query(self._coll, self._filters, self._fields, self._limit)
        for k, v in kw.items():
            setattr(q, k, v)
        return q

    def where(self, field_path=None, op_string=None, value=None, *, filter=None):  # noqa: A002
        if filter is not None:
            field_path, op_string, value = filter.field_path, filter.op_string, filter.value
        return self._clone(_filters=self._filters + [(field_path, op_string, value)])

    def select(self, field_paths):
        return self._clone(_fields=list(field_paths))

    def limit(self, n):
        return self._clone(_limit=int(n))

    def order_by(self, *_a, **_k):
        raise NotImplementedError("gate fake: order_by not used by the bases")

    def _match(self, d):
        for f, op, val in self._filters:
            v = _get_path(d, _parts(f))
            if op == "==":
                ok = v is not _MISSING and _eq(v, val)
            elif op == "!=":
                ok = v is not _MISSING and v is not None and not _eq(v, val)
            elif op == "in":
                ok = v is not _MISSING and any(_eq(v, x) for x in val)
            elif op == "not-in":
                ok = v is not _MISSING and v is not None and not any(_eq(v, x) for x in val)
            elif op == "array_contains":
                ok = isinstance(v, list) and any(_eq(x, val) for x in v)
            elif op in ("<", "<=", ">", ">="):
                ok = v is not _MISSING and _cmp_ok(v, op, val)
            else:
                raise NotImplementedError(op)
            if not ok:
                return False
        return True

    def stream(self, transaction=None, **_kw):
        _down()
        vals = [x for _, _, v in self._filters for x in (v if isinstance(v, (list, tuple)) else [v])]
        if "text_query" in _FAULTS and any(isinstance(x, str) for x in vals):
            raise gexc.ServiceUnavailable("gate: text query failed")
        _log("GATE_FS_RLOG", {"query": self._coll, "filters": [list(map(str, f)) for f in self._filters],
                              "select": self._fields, "limit": self._limit})
        store = _load()
        docs = sorted(((i, d) for (c, i), d in store.items() if c == self._coll), key=lambda x: x[0])
        out = [(i, d) for i, d in docs if self._match(d)]
        if self._limit is not None:
            out = out[: self._limit]
        res = [Snapshot(DocumentReference(self._coll, i), d, self._fields) for i, d in out]
        self._maybe_flip()
        return iter(res)

    def get(self, transaction=None, **kw):
        return list(self.stream(transaction=transaction, **kw))

    def _maybe_flip(self):
        for f in _FAULTS:
            if not f.startswith("type_flip:"):
                continue
            vmid = int(f.split(":", 1)[1])
            if vmid in _FLIPPED:
                continue
            if not any(fp == "proxmoxId" and (_eq(val, vmid) or _eq(val, str(vmid)) or
                                              (isinstance(val, (list, tuple)) and
                                               any(_eq(x, vmid) or _eq(x, str(vmid)) for x in val)))
                       for fp, _op, val in self._filters):
                continue
            _FLIPPED.add(vmid)
            for (c, i), d in _load().items():
                if c == "servers" and d.get("proxmoxId") in (vmid, str(vmid)) \
                        and not isinstance(d.get("proxmoxId"), bool):
                    d["proxmoxId"] = str(vmid) if isinstance(d["proxmoxId"], int) else vmid


class CollectionReference(Query):
    def __init__(self, name):
        super().__init__(name)
        self.id = name.rsplit("/", 1)[-1]

    def document(self, doc_id=None):
        return DocumentReference(self._coll, doc_id)

    def list_documents(self):
        return [DocumentReference(self._coll, i) for (c, i) in sorted(_load()) if c == self._coll]


# --- writes ---------------------------------------------------------------------

class _WriteOption:
    def __init__(self, last_update_time=None, exists=None):
        self.last_update_time, self.exists = last_update_time, exists


def _resolve(v):
    if v is SERVER_TIMESTAMP:
        return {"__ts__": "SERVER_TIMESTAMP"}
    if isinstance(v, dict):
        return {k: _resolve(x) for k, x in v.items() if x is not DELETE_FIELD}
    if isinstance(v, (list, tuple)):
        return [_resolve(x) for x in v]
    return copy.deepcopy(v)


def _apply_update(doc, data):
    for k, v in data.items():
        parts = _parts(k)
        cur = doc
        for p in parts[:-1]:
            if not isinstance(cur.get(p), dict):
                cur[p] = {}
            cur = cur[p]
        if v is DELETE_FIELD:
            cur.pop(parts[-1], None)
        else:
            cur[parts[-1]] = _resolve(v)


def _merge(doc, data):
    for k, v in data.items():
        if v is DELETE_FIELD:
            doc.pop(k, None)
        elif isinstance(v, dict) and isinstance(doc.get(k), dict):
            _merge(doc[k], v)
        else:
            doc[k] = _resolve(v)


def _commit(ops):
    global _DIRTY
    _down()
    store = _load()
    for kind, ref, data, kw in ops:                     # preconditions first: all or nothing
        opt = kw.get("option")
        cur = store.get(ref._path)
        if opt is not None and getattr(opt, "last_update_time", None) is not None:
            if cur is None or _utime(ref._path) != opt.last_update_time:
                raise gexc.FailedPrecondition(f"gate: {ref.path} changed since read")
        if kind == "update" and cur is None:
            raise gexc.NotFound(f"gate: {ref.path} does not exist")
        if kind == "create" and cur is not None:
            raise gexc.AlreadyExists(f"gate: {ref.path} exists")
    for kind, ref, data, kw in ops:
        cur = store.get(ref._path)
        if kind == "delete":
            store.pop(ref._path, None)
        elif kind == "update":
            doc = copy.deepcopy(cur)
            _apply_update(doc, data)
            store[ref._path] = doc
        elif kind == "set" and kw.get("merge") and cur is not None:
            doc = copy.deepcopy(cur)
            _merge(doc, data)
            store[ref._path] = doc
        else:
            store[ref._path] = _resolve(data)
        _bump(ref._path)
        _DIRTY = True
        _log("GATE_FS_LOG", {"op": kind, "path": ref.path,
                             "data": None if data is None else
                             {str(k): ("<DELETE_FIELD>" if v is DELETE_FIELD else _resolve(v))
                              for k, v in data.items()},
                             "merge": bool(kw.get("merge"))})


class WriteBatch:
    def __init__(self):
        self._ops = []

    def set(self, ref, data, merge=False):
        self._ops.append(("set", ref, data, {"merge": merge}))

    def update(self, ref, data, option=None):
        self._ops.append(("update", ref, data, {"option": option}))

    def create(self, ref, data):
        self._ops.append(("create", ref, data, {}))

    def delete(self, ref, option=None):
        self._ops.append(("delete", ref, None, {"option": option}))

    def commit(self):
        ops, self._ops = self._ops, []
        if ops:
            _commit(ops)
        return []


class Transaction(WriteBatch):
    def __init__(self):
        super().__init__()
        self._reads = set()
        self._read_ver = {}


def transactional(fn):
    def run(txn, *a, **k):
        _down()
        res = fn(txn, *a, **k)
        txn.commit()
        return res
    return run


class Client:
    def collection(self, name):
        return CollectionReference(name)

    def document(self, path):
        c, i = path.rsplit("/", 1)
        return DocumentReference(c, i)

    def batch(self):
        return WriteBatch()

    def transaction(self, **_kw):
        return Transaction()

    def get_all(self, refs, field_paths=None, transaction=None):
        _down()
        refs = list(refs)
        _log("GATE_FS_RLOG", {"get_all": len(refs)})
        return [Snapshot(r, _load().get(r._path), field_paths) for r in refs]

    @staticmethod
    def write_option(**kw):
        return _WriteOption(**kw)


_CLIENT = Client()


def client(app=None):
    return _CLIENT
