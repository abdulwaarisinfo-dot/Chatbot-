"""In-memory stand-in for the small slice of the pymongo API that app/mongo_sql.py uses.

THIS IS A MOCK. Passing tests against it proves the adapter's logic and the app's call sites, NOT real MongoDB
behaviour (index/partial-index semantics, transaction isolation, write conflicts, replica-set requirements).
Transactions here are emulated with a global lock + snapshot rollback.
"""
from __future__ import annotations

import copy
import re
import threading
import uuid


class DuplicateKeyError(Exception):  # same class name pymongo uses; the adapter matches on the name
    pass


class _Missing:
    pass


MISSING = _Missing()


def _get(doc: dict, key: str):
    return doc.get(key, None)


def _cmp_ok(val, op, arg) -> bool:
    if op == "$eq":
        return val == arg
    if op == "$ne":
        return val != arg
    if op == "$in":
        return val in arg
    if op == "$nin":
        return val not in arg
    if op == "$exists":
        return (val is not None) == bool(arg)  # fake: missing and null treated alike except below
    if op == "$type":
        return {"string": isinstance(val, str), "int": isinstance(val, int) and not isinstance(val, bool),
                "number": isinstance(val, (int, float)) and not isinstance(val, bool)}.get(arg, False)
    if val is None:
        return False
    if op == "$gt":
        return val > arg
    if op == "$gte":
        return val >= arg
    if op == "$lt":
        return val < arg
    if op == "$lte":
        return val <= arg
    raise NotImplementedError(op)


def matches(doc: dict, flt: dict) -> bool:
    for k, cond in flt.items():
        if k == "$and":
            if not all(matches(doc, c) for c in cond):
                return False
        elif k == "$or":
            if not any(matches(doc, c) for c in cond):
                return False
        else:
            val = _get(doc, k)
            if isinstance(cond, dict) and cond and all(x.startswith("$") for x in cond):
                for op, arg in cond.items():
                    if op == "$regex":
                        flags = re.I if "i" in cond.get("$options", "") else 0
                        if not isinstance(val, str) or not re.search(arg, val, flags | re.S):
                            return False
                    elif op == "$options":
                        continue
                    elif not _cmp_ok(val, op, arg):
                        return False
            elif val != cond:
                return False
    return True


class _Result:
    def __init__(self, matched=0, modified=0, deleted=0, upserted=None):
        self.matched_count, self.modified_count, self.deleted_count, self.upserted_id = matched, modified, deleted, upserted


class _Cursor:
    def __init__(self, docs):
        self._docs = docs

    def sort(self, spec):
        for key, direction in reversed(spec):
            self._docs.sort(key=lambda d, k=key: (d.get(k) is None, d.get(k)), reverse=(direction < 0))
        return self

    def limit(self, n):
        if n:
            self._docs = self._docs[:n]
        return self

    def __iter__(self):
        return iter(self._docs)


def _project(doc: dict, proj):
    if not proj:
        return {k: v for k, v in doc.items() if k != "_id"}
    inc = {k for k, v in proj.items() if v}
    if inc and inc != {"_id"}:
        return {k: doc.get(k) for k in inc if k != "_id"}
    return {k: v for k, v in doc.items() if k != "_id" and proj.get(k, 1)}


def _locked(fn):
    def w(self, *a, **k):
        with self.db.lock:
            return fn(self, *a, **k)
    return w


class FakeCollection:
    def __init__(self, db: FakeDB, name: str):
        self.db, self.name = db, name
        self.docs: list[dict] = []
        self.indexes: list[dict] = []

    def create_index(self, keys, unique=False, name=None, partialFilterExpression=None, **kw):
        if not any(i["name"] == name for i in self.indexes):  # idempotent like the real server
            self.indexes.append({"keys": [k for k, _ in keys], "unique": unique, "partial": partialFilterExpression, "name": name})
        return name

    def drop_index(self, name):
        self.indexes[:] = [i for i in self.indexes if i["name"] != name]

    def index_information(self):
        out = {"_id_": {"key": [("_id", 1)], "unique": True}}
        for i in self.indexes:
            out[i["name"]] = {"key": [(k, 1) for k in i["keys"]], "unique": bool(i["unique"]), **({"partialFilterExpression": i["partial"]} if i["partial"] else {})}
        return out

    def _log(self, session, entry):
        if session is not None:
            session.undo.append((self, *entry))

    def _check_unique(self, doc: dict, ignore: dict | None = None):
        for ix in self.indexes:
            if not ix["unique"]:
                continue
            if ix["partial"] and not matches(doc, ix["partial"]):
                continue
            key = tuple(doc.get(k) for k in ix["keys"])
            for other in self.docs:
                if other is ignore:
                    continue
                if ix["partial"] and not matches(other, ix["partial"]):
                    continue
                if tuple(other.get(k) for k in ix["keys"]) == key:
                    raise DuplicateKeyError(f"E11000 duplicate key {ix['name']}")

    @_locked
    def insert_one(self, doc, session=None):
        doc = copy.deepcopy(doc)
        doc.setdefault("_id", uuid.uuid4().hex)
        self._check_unique(doc)
        self.docs.append(doc)
        self._log(session, ("ins", doc["_id"]))
        return _Result()

    @_locked
    def insert_many(self, docs, ordered=True, session=None):
        for d in docs:
            self.insert_one(d)
        return _Result()

    @_locked
    def find_one(self, flt=None, projection=None, sort=None, session=None):
        cur = self.find(flt, projection, session=session)
        if sort:
            cur.sort(sort)
        for d in cur:
            return d
        return None

    @_locked
    def find(self, flt=None, projection=None, session=None):
        out = [_project(copy.deepcopy(d), projection) | ({"_id": d["_id"]} if projection and projection.get("_id") else {})
               for d in self.docs if matches(d, flt or {})]
        # sort keys must survive projection; keep full copies for sorting by re-attaching missing keys is unnecessary: adapter projects sort keys
        return _Cursor(out)

    @_locked
    def count_documents(self, flt, session=None):
        return sum(1 for d in self.docs if matches(d, flt))

    def _apply(self, doc: dict, upd: dict):
        new = copy.deepcopy(doc)
        for op, body in upd.items():
            if op == "$set":
                new.update(body)
            elif op == "$inc":
                for k, v in body.items():
                    new[k] = (new.get(k) or 0) + v
            elif op == "$unset":
                for k in body:
                    new.pop(k, None)
            elif op == "$setOnInsert":
                continue
            else:
                raise NotImplementedError(op)
        return new

    @_locked
    def update_one(self, flt, upd, upsert=False, session=None):
        for i, d in enumerate(self.docs):
            if matches(d, flt):
                new = self._apply(d, upd)
                self._check_unique(new, ignore=d)
                self._log(session, ("rep", copy.deepcopy(d)))
                self.docs[i] = new
                return _Result(1, 1)
        if upsert:
            base = {k: v for k, v in flt.items() if not k.startswith("$") and not isinstance(v, dict)}
            new = self._apply(base, upd)
            new.update(upd.get("$setOnInsert", {}))
            new.setdefault("_id", uuid.uuid4().hex)
            self._check_unique(new)
            self.docs.append(new)
            self._log(session, ("ins", new["_id"]))
            return _Result(0, 0, upserted=new["_id"])
        return _Result(0, 0)

    @_locked
    def update_many(self, flt, upd, session=None):
        n = 0
        for i, d in enumerate(list(self.docs)):
            if matches(d, flt):
                new = self._apply(d, upd)
                self._check_unique(new, ignore=d)
                self._log(session, ("rep", copy.deepcopy(d)))
                self.docs[i] = new
                n += 1
        return _Result(n, n)

    @_locked
    def find_one_and_update(self, flt, upd, upsert=False, return_document=None, session=None):
        self.update_one(flt, upd, upsert=upsert, session=session)
        return self.find_one(flt)

    @_locked
    def delete_many(self, flt, session=None):
        keep = [d for d in self.docs if not matches(d, flt)]
        for d in self.docs:
            if matches(d, flt):
                self._log(session, ("del", copy.deepcopy(d)))
        n = len(self.docs) - len(keep)
        self.docs[:] = keep
        return _Result(deleted=n)

    delete_one = delete_many


class FakeDB:
    def __init__(self, lock):
        self.lock = lock
        self.cols: dict[str, FakeCollection] = {}

    def __getitem__(self, name: str) -> FakeCollection:
        if name not in self.cols:
            self.cols[name] = FakeCollection(self, name)
        return self.cols[name]

    def list_collection_names(self):
        return list(self.cols)

    def create_collection(self, name):
        return self[name]


class FakeSession:
    """Transaction = global lock + per-document undo log (so concurrent non-transactional writers are not rolled back)."""

    def __init__(self, client: FakeClient):
        self.client, self.undo, self._held = client, [], False

    def start_transaction(self, **kw):
        self.client.lock.acquire()
        self._held = True
        self.undo = []

    def commit_transaction(self):
        self.undo = []
        self._release()

    def abort_transaction(self):
        for coll, kind, payload in reversed(self.undo):
            if kind == "ins":
                coll.docs[:] = [d for d in coll.docs if d["_id"] != payload]
            elif kind == "rep":
                coll.docs[:] = [payload if d["_id"] == payload["_id"] else d for d in coll.docs]
            elif kind == "del":
                coll.docs.append(payload)
        self.undo = []
        self._release()

    def _release(self):
        if self._held:
            self._held = False
            self.client.lock.release()

    def end_session(self):
        self._release()


class FakeClient:
    def __init__(self):
        self.dbs: dict[str, FakeDB] = {}
        self.lock = threading.RLock()

    def __getitem__(self, name: str) -> FakeDB:
        return self.dbs.setdefault(name, FakeDB(self.lock))

    def get_default_database(self, default=None):
        return self[default or "mosaic"]

    def start_session(self):
        return FakeSession(self)

    def close(self):
        pass


_CLIENTS: dict[str, FakeClient] = {}


def client_for(uri: str) -> FakeClient:
    """One shared in-memory server per fakemongo:// URI (so the app and test helpers see the same data)."""
    return _CLIENTS.setdefault(uri, FakeClient())
