"""MongoDB backend for Mosaic.

The application's data access is written against a tiny SQL dialect (`conn.execute(sql, params)`), used in ~130 places
including credits, ledger and sessions. Rather than rewrite every call site blind, this module executes exactly that
dialect against MongoDB: each statement is parsed and translated to native pymongo operations (filters, $inc, unique
indexes, find_one_and_update guards). Nothing is sent to MongoDB as SQL and no SQL engine is involved.

Supported dialect (anything else raises NotSupported at the first call, never silently misbehaves):
  SELECT [DISTINCT] cols|aggregates FROM t [WHERE ...] [ORDER BY c [DESC],...] [LIMIT n]
  INSERT [OR IGNORE] INTO t(cols) VALUES (...) [ON CONFLICT(cols) DO UPDATE SET c=excluded.c|literal,...]
  UPDATE t SET c=?|literal|NULL|c+?|c-?|MAX(0,c+?) [, ...] WHERE ...
  DELETE FROM t WHERE ...   (ON DELETE CASCADE / SET NULL from app/mongo_schema.py are applied)
  WHERE: = != <> < <= > >= IS [NOT] NULL, IS NOT <literal>, IN (...), LIKE [ESCAPE], AND, OR, parentheses.
Aggregates (no GROUP BY): COUNT(*), COUNT(DISTINCT c), SUM/MIN/MAX/AVG, COALESCE(SUM(x),0). Grouping is done in Python by callers.

STATUS: IMPLEMENTED. Verified only against tests/fakemongo.py (a mock). Never run against a real mongod in this repo.
"""
from __future__ import annotations

import os
import re
import sqlite3
import threading
from collections.abc import Iterable
from typing import Any, Optional

from .mongo_schema import SCHEMA_VERSION
from .mongo_schema import TABLES as _TABLES

TABLES: dict[str, Any] = _TABLES  # type: ignore[assignment]

IntegrityError = sqlite3.IntegrityError  # app-wide integrity error type (callers already catch it)


class NotSupported(Exception):
    pass


class TxExhausted(Exception):
    """Transient write conflicts persisted through every bounded retry. Nothing was committed by this operation: the caller may report 503 + Retry-After."""


class CommitUnknown(Exception):
    """The commit's outcome could not be confirmed (UnknownTransactionCommitResult after the commit-only retries). The body must NOT be re-run:
    it may already have been applied. Callers surface a 503 and rely on idempotency keys / reconciliation."""


def _count(name: str) -> None:
    try:
        from . import metrics
        metrics.inc(name)
    except Exception:  # metrics must never break a database operation
        pass


def guard_loop(what: str = "transaction") -> None:
    """Database writes (and their retry back-off) must run in a worker thread, never on the asyncio event loop thread.
    Always counted (`db_tx_on_event_loop_total`). MOSAIC_STRICT_LOOP=1 (tests) raises so an un-offloaded call site cannot go unnoticed;
    MOSAIC_STRICT_LOOP=record appends the calling frames to the file named by MOSAIC_LOOP_LOG (discovery only)."""
    import asyncio
    import os
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    _count("db_tx_on_event_loop_total")
    mode = os.environ.get("MOSAIC_STRICT_LOOP", "")
    if mode == "1":
        raise RuntimeError(f"{what} started on the event loop thread; run it with db.atx / asyncio.to_thread")
    if mode == "record":
        import traceback
        fr = [f"{f.filename.split('/mosaic/')[-1]}:{f.lineno}" for f in traceback.extract_stack()[:-1] if "/mosaic/app/" in f.filename]
        with open(os.environ.get("MOSAIC_LOOP_LOG", "/tmp/loop_violations.txt"), "a") as fh:
            fh.write(" <- ".join(reversed(fr[-5:])) + "\n")


def _pause(n: int, cap: float = 0.25) -> None:
    """Exponential backoff with equal jitter (half fixed, half random) so conflicting writers spread out instead of retrying in lockstep."""
    import random
    import time
    d = min(cap, 0.01 * (2 ** n))
    import asyncio
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        time.sleep(d / 2 + random.random() * d / 2)
        return
    _count("db_backoff_skipped_on_loop_total")  # never stall the event loop, even if a caller violated the rule (guard_loop already counted it)


class TxRetry(Exception):
    """The transaction was aborted server-side (duplicate-key race); run_tx re-runs the body, which then sees the winner's row."""
    def has_error_label(self, label: str) -> bool:
        return label == "TransientTransactionError"


def _is_dup(e: BaseException) -> bool:
    return type(e).__name__ == "DuplicateKeyError"


def _is_transient(e: BaseException) -> bool:
    """Only TransientTransactionError means "nothing was committed, run the whole body again" (PyMongo's with_transaction does the same).
    UnknownTransactionCommitResult is NOT in this list: the commit may have succeeded, so re-running the body could apply it twice.
    That label is handled by retrying only the commit (see _Tx.__exit__); if that is exhausted the error surfaces to the caller."""
    labels = getattr(e, "has_error_label", None)
    return bool(labels and labels("TransientTransactionError"))


# ---------------------------------------------------------------- rows / cursors
class Row:
    """sqlite3.Row look-alike: row["col"], row[0], dict(row), row.keys(), tuple-unpacking."""
    __slots__ = ("_k", "_v")

    def __init__(self, keys: list[str], values: list[Any]):
        self._k, self._v = keys, values

    def keys(self) -> list[str]:
        return list(self._k)

    def __getitem__(self, i):
        if isinstance(i, int):
            return self._v[i]
        try:
            return self._v[self._k.index(i)]
        except ValueError:
            raise IndexError(f"No item with that key: {i}") from None

    def __iter__(self):
        return iter(self._v)

    def __len__(self):
        return len(self._v)


class Cursor:
    def __init__(self, rows: list[Row], rowcount: int = -1):
        self._rows, self.rowcount, self._i = rows, rowcount, 0

    def fetchone(self):
        if self._i < len(self._rows):
            self._i += 1
            return self._rows[self._i - 1]
        return None

    def fetchall(self):
        r = self._rows[self._i:]
        self._i = len(self._rows)
        return r

    def __iter__(self):
        return iter(self.fetchall())


# ---------------------------------------------------------------- tokenizer / WHERE parser
_TOK = re.compile(r"\s*(?:(?P<str>'(?:[^']|'')*')|(?P<num>-?\d+(?:\.\d+)?)|(?P<id>[A-Za-z_][A-Za-z0-9_\.]*)|(?P<op><=|>=|<>|!=|=|<|>|\(|\)|,|\?|\*|\+|-))")


def _tokens(sql: str) -> list[tuple[str, str]]:
    out, pos, sql = [], 0, sql.strip().rstrip(";")
    while pos < len(sql):
        m = _TOK.match(sql, pos)
        if not m or m.end() == pos:
            raise NotSupported(f"cannot tokenize near: {sql[pos:pos + 30]!r}")
        pos = m.end()
        kind = m.lastgroup or ""
        out.append((kind, m.group(kind)))
    return out


_NEVER: dict = {"_id": {"$exists": False}}  # matches nothing (every stored document has an _id)


def _col(name: str) -> str:
    name = name.split(".")[-1]
    return "_rowid" if name.lower() == "rowid" else name


class _P:
    def __init__(self, toks: list[tuple[str, str]], params: Iterable[Any]):
        self.t, self.i, self.params, self.pi = toks, 0, list(params), 0
        self.conn: Optional[MongoConn] = None

    def peek(self, off: int = 0):
        return self.t[self.i + off] if self.i + off < len(self.t) else (None, None)

    def kw(self, *words: str) -> bool:
        k, v = self.peek()
        return k == "id" and v is not None and v.upper() in words

    def eat_kw(self, *words: str) -> Optional[str]:
        if self.kw(*words):
            v = self.t[self.i][1].upper()
            self.i += 1
            return v
        return None

    def eat_op(self, op: str) -> bool:
        if self.peek() == ("op", op):
            self.i += 1
            return True
        return False

    def expect_op(self, op: str) -> None:
        if not self.eat_op(op):
            raise NotSupported(f"expected {op!r} at token {self.i}: {self.peek()}")

    def ident(self) -> str:
        k, v = self.peek()
        if k != "id" or v is None:
            raise NotSupported(f"expected identifier, got {self.peek()}")
        self.i += 1
        return v

    def value(self) -> Any:
        k, v = self.peek()
        if (k, v) == ("op", "(") and self.peek(1)[0] == "id" and (self.peek(1)[1] or "").upper() == "SELECT" and self.conn is not None:
            depth, j = 0, self.i
            while True:  # scalar subquery: find the matching paren, run it, use its first value
                kk, vv = self.t[j]
                depth += (vv == "(" and kk == "op") - (vv == ")" and kk == "op")
                j += 1
                if depth == 0:
                    break
            sub = _P(self.t[self.i + 1:j - 1], self.params)
            sub.pi, sub.conn = self.pi, self.conn
            rows = self.conn._select(sub).fetchall()
            self.pi = sub.pi
            self.i = j
            return rows[0][0] if rows else None
        if k == "op" and v == "?":
            self.i += 1
            val = self.params[self.pi]
            self.pi += 1
            return val
        if k == "num":
            self.i += 1
            return float(v) if "." in v else int(v)  # type: ignore[arg-type]
        if k == "str":
            self.i += 1
            return v[1:-1].replace("''", "'")  # type: ignore[index]
        if k == "id" and v is not None and v.upper() == "NULL":
            self.i += 1
            return None
        raise NotSupported(f"expected a value, got {self.peek()}")

    def at_end(self) -> bool:
        return self.i >= len(self.t)

    # ---- WHERE
    def or_expr(self) -> dict:
        parts = [self.and_expr()]
        while self.eat_kw("OR"):
            parts.append(self.and_expr())
        return parts[0] if len(parts) == 1 else {"$or": parts}

    def and_expr(self) -> dict:
        parts = [self.atom()]
        while self.eat_kw("AND"):
            parts.append(self.atom())
        return parts[0] if len(parts) == 1 else {"$and": parts}

    def atom(self) -> dict:
        if self.eat_op("("):
            e = self.or_expr()
            self.expect_op(")")
            return e
        col = _col(self.ident())
        if self.eat_kw("IS"):
            neg = bool(self.eat_kw("NOT"))
            if self.eat_kw("NULL"):
                return {col: {"$ne": None}} if neg else {col: None}
            v = self.value()  # SQLite null-safe "IS NOT 'x'" / "IS 'x'": NULL counts as different, so $ne (which matches null/missing) is right
            return {col: {"$ne": v}} if neg else {col: v}
        neg = bool(self.eat_kw("NOT"))
        if self.eat_kw("IN"):
            self.expect_op("(")
            vals = [self.value()]
            while self.eat_op(","):
                vals.append(self.value())
            self.expect_op(")")
            vals = [x for x in vals if x is not None]  # NULL never equals anything in SQL
            if neg:  # SQL: NULL NOT IN (...) is unknown, so NULL/missing rows are excluded (Mongo's $nin would include them)
                return {col: {"$nin": [*vals, None]}}
            return {col: {"$in": vals}} if vals else _NEVER
        if self.eat_kw("LIKE"):
            pat = self.value()
            esc = None
            if self.eat_kw("ESCAPE"):
                esc = self.value()
            rx = _like_to_regex(str(pat), esc)
            cond = {"$regex": rx, "$options": "i"}
            return {"$nor": [{col: cond}]} if neg else {col: cond}  # NOT LIKE unused in the app
        if neg:
            raise NotSupported("NOT before a comparison")
        k, op = self.peek()
        ops = {"=": None, "!=": "$ne", "<>": "$ne", "<": "$lt", "<=": "$lte", ">": "$gt", ">=": "$gte"}
        if k != "op" or op not in ops:
            raise NotSupported(f"bad comparison operator {self.peek()}")
        self.i += 1
        v = self.value()
        if v is None:  # col = NULL, col < NULL, col != NULL are never true in SQL (only IS NULL is)
            return _NEVER
        if op == "=":
            return {col: v}
        if op in ("!=", "<>"):  # SQL: NULL != 'x' is unknown (row excluded); Mongo $ne would include null/missing rows
            return {col: {"$nin": [v, None]}}
        return {col: {ops[op]: v}}

    def where(self) -> dict:
        return self.or_expr() if self.eat_kw("WHERE") else {}


def _like_to_regex(pat: str, esc: Optional[str]) -> str:
    out, i = [], 0
    while i < len(pat):
        ch = pat[i]
        if esc and ch == esc and i + 1 < len(pat):
            out.append(re.escape(pat[i + 1]))
            i += 2
            continue
        out.append(".*" if ch == "%" else "." if ch == "_" else re.escape(ch))
        i += 1
    return "^" + "".join(out) + "$"


# ---------------------------------------------------------------- the connection
class MongoConn:
    def __init__(self, db: Any, session: Any = None, client: Any = None):
        self.db, self.session, self.client = db, session, client
        self.dead = False  # set when a duplicate-key error aborted the server-side transaction

    # ---- helpers
    def _c(self, table: str):
        if table not in TABLES:
            raise NotSupported(f"unknown table {table}")
        return self.db[table]

    def _kw(self) -> dict:
        return {"session": self.session} if self.session is not None else {}

    def _next(self, table: str) -> int:
        """Monotonic per-table counter (AUTOINCREMENT / rowid). Deliberately OUTSIDE the transaction so concurrent
        inserts do not write-conflict on one hot document; gaps after an abort are fine (as in SQLite AUTOINCREMENT)."""
        doc = self.db["_counters"].find_one_and_update({"_id": table}, {"$inc": {"n": 1}}, upsert=True, return_document=True)
        return int(doc["n"])

    # ---- entry point
    def execute(self, sql: str, params: Iterable[Any] = ()) -> Cursor:
        flat = " ".join(sql.split())
        try:
            toks = _tokens(flat)
            head = toks[0][1].upper()
            p = _P(toks, params)
            p.conn = self
            if head == "SELECT":
                return self._select(p)
            if head == "INSERT":
                return self._insert(p)
            if head == "UPDATE":
                return self._update(p)
            if head == "DELETE":
                return self._delete_stmt(p)
            raise NotSupported(head)
        except NotSupported as e:
            raise NotSupported(f"{e} -- in: {flat[:160]}") from None

    def executemany(self, sql: str, seq: Iterable[Iterable[Any]]) -> Cursor:
        n = 0
        for params in seq:
            n += max(0, self.execute(sql, params).rowcount)
        return Cursor([], n)

    # ---- SELECT
    def _select(self, p: _P) -> Cursor:
        p.i += 1
        distinct = bool(p.eat_kw("DISTINCT"))
        items: list[list[tuple[str, str]]] = [[]]
        depth = 0
        while not p.kw("FROM") or depth:
            k, v = p.peek()
            if k is None:
                if depth == 0 and not items[-1]:
                    raise NotSupported("SELECT without FROM")
                break
            if (k, v) == ("op", "("):
                depth += 1
            elif (k, v) == ("op", ")"):
                depth -= 1
            if (k, v) == ("op", ",") and depth == 0:
                items.append([])
            else:
                items[-1].append((k, v))  # type: ignore[arg-type]
            p.i += 1
        if p.at_end():  # "SELECT 1"
            return Cursor([Row(["1"], [1])])
        p.eat_kw("FROM")
        table = p.ident()
        if p.peek()[0] == "id" and not p.kw("WHERE", "ORDER", "LIMIT", "GROUP", "JOIN"):
            p.i += 1  # table alias; column qualifiers are stripped, which is only valid for single-table statements
        if p.kw("JOIN", "GROUP"):
            raise NotSupported("JOIN / GROUP BY are not supported; aggregate in Python")
        flt = p.where()
        order: list[tuple[str, int]] = []
        if p.eat_kw("ORDER"):
            p.eat_kw("BY")
            while True:
                c = _col(p.ident())
                d = -1 if p.eat_kw("DESC") else 1
                p.eat_kw("ASC")
                order.append((c, d))
                if not p.eat_op(","):
                    break
        limit = 0
        if p.eat_kw("LIMIT"):
            limit = int(p.value())
        coll = self._c(table)
        parsed = [self._sel_item(it) for it in items]
        if any(x[0] == "agg" for x in parsed):
            if not all(x[0] == "agg" for x in parsed):
                raise NotSupported("mixing aggregates and columns without GROUP BY")
            return self._aggregate(coll, flt, parsed)
        names: list[str] = []
        cols: list[str] = []
        for kind, src, alias in parsed:
            if kind == "star":
                for c in TABLES[table]["cols"]:
                    names.append(c)
                    cols.append(c)
            else:
                names.append(alias or src)
                cols.append(src)
        proj = {c: 1 for c in set(cols) | {c for c, _ in order}} | {"_id": 0}
        cur = coll.find(flt, proj, **self._kw())
        if order:
            if not any(c == "_rowid" for c, _ in order):
                order = [*order, ("_rowid", 1)]  # deterministic pagination: ties break by insertion order, like SQLite's rowid scan
            proj["_rowid"] = 1
            cur = cur.sort(order)
        if limit:
            cur = cur.limit(limit)
        rows = [Row(names, [d.get(c) for c in cols]) for d in cur]
        if distinct:
            seen, uniq = set(), []
            for r in rows:
                key = tuple(r)
                if key not in seen:
                    seen.add(key)
                    uniq.append(r)
            rows = uniq
        return Cursor(rows)

    def _sel_item(self, toks: list[tuple[str, str]]):
        alias = None
        up = [v.upper() if k == "id" else v for k, v in toks]
        if len(toks) >= 3 and up[-2] == "AS":
            alias = toks[-1][1]
            toks = toks[:-2]
            up = up[:-2]
        elif len(toks) >= 2 and toks[-1][0] == "id" and up[-2] not in ("(", ",", "-", "DISTINCT", "+", "*"):
            alias = toks[-1][1]
            toks = toks[:-1]
            up = up[:-1]
        text = " ".join(v for _, v in toks)
        if up == ["*"] or (len(up) == 1 and toks[0][0] == "id" and toks[0][1].endswith(".*")):
            return ("star", "*", None)
        if len(toks) == 1 and toks[0][0] == "id" and toks[0][1].split(".")[-1] == "*":
            return ("star", "*", None)
        if len(toks) == 1 and toks[0][0] == "id":
            return ("col", _col(toks[0][1]), alias)
        if len(toks) == 1 and toks[0][0] == "num":
            return ("lit", toks[0][1], alias)
        negate = bool(toks and toks[0][1] == "-" and len(toks) > 1)
        if negate:
            toks, up = toks[1:], up[1:]
        coalesce = up and up[0] == "COALESCE"
        inner = toks[2:-1] if coalesce else toks
        iup = [v.upper() if k == "id" else v for k, v in inner]
        if coalesce:  # COALESCE(<agg>, 0)
            depth, cut = 0, None
            for n, (_k, v) in enumerate(inner):
                depth += (v == "(") - (v == ")")
                if v == "," and depth == 0:
                    cut = n
            if cut is None:
                raise NotSupported(text)
            inner, iup = inner[:cut], iup[:cut]
        if iup and iup[0] in ("COUNT", "SUM", "MAX", "MIN", "AVG") and inner[1][1] == "(":
            fn = iup[0]
            arg = inner[2:-1]
            neg = False
            dist = False
            if arg and arg[0][1].upper() == "DISTINCT":
                dist, arg = True, arg[1:]
            if arg and arg[0][1] == "-":
                neg, arg = True, arg[1:]
            col = "*" if arg and arg[0][1] == "*" else _col(arg[0][1]) if arg else "*"
            return ("agg", (fn, col, neg != negate if neg else negate, dist, bool(coalesce)), alias or text)
        raise NotSupported(f"select item: {text}")

    def _aggregate(self, coll, flt: dict, parsed) -> Cursor:
        need = {a[1] for _, a, _ in parsed if a[1] != "*"}
        if all(a[0] == "COUNT" and a[1] == "*" for _, a, _ in parsed):
            docs = None
            count = coll.count_documents(flt, **self._kw())
        else:
            docs = list(coll.find(flt, {c: 1 for c in need} | {"_id": 0}, **self._kw()))
            count = len(docs)
        vals, names = [], []
        for _, (fn, col, neg, dist, coal), name in parsed:
            names.append(name)
            if fn == "COUNT":
                if col == "*":
                    vals.append(count)
                else:
                    xs = [d.get(col) for d in docs or [] if d.get(col) is not None]
                    vals.append(len(set(xs)) if dist else len(xs))
                continue
            xs = [d.get(col) for d in docs or [] if d.get(col) is not None]
            if neg:
                xs = [-x for x in xs]
            if not xs:
                v = 0 if coal and fn == "SUM" else None
            elif fn == "SUM":
                v = sum(xs)
            elif fn == "MAX":
                v = max(xs)
            elif fn == "MIN":
                v = min(xs)
            else:
                v = sum(xs) / len(xs)
            vals.append(v)
        return Cursor([Row(names, vals)])

    # ---- INSERT
    def _doc_defaults(self, table: str, doc: dict) -> dict:
        meta = TABLES[table]
        out: dict = {}
        for c, m in meta["cols"].items():
            if c in doc:
                out[c] = doc[c]
            elif m["default"] is not None and not isinstance(m["default"], dict):
                out[c] = m["default"]
            else:
                out[c] = None
            if out[c] is None and m["notnull"] and not m["pk"] and meta["autoinc"] != c:
                raise IntegrityError(f"NOT NULL constraint failed: {table}.{c}")
        return out

    def _insert(self, p: _P) -> Cursor:
        p.i += 1
        ignore = False
        if p.eat_kw("OR"):
            if not p.eat_kw("IGNORE"):
                raise NotSupported("INSERT OR <other>")
            ignore = True
        p.eat_kw("INTO")
        table = p.ident()
        if p.peek() == ("op", "("):
            p.expect_op("(")
            cols = [p.ident()]
            while p.eat_op(","):
                cols.append(p.ident())
            p.expect_op(")")
        else:  # INSERT INTO t VALUES (...): every column, in table order
            cols = list(self._c(table) and TABLES[table]["cols"])
        p.eat_kw("VALUES")
        p.expect_op("(")
        vals = [p.value()]
        while p.eat_op(","):
            vals.append(p.value())
        p.expect_op(")")
        sets: Optional[list[tuple[str, Any, bool]]] = None
        conflict: list[str] = []
        if p.eat_kw("ON"):
            p.eat_kw("CONFLICT")
            p.expect_op("(")
            conflict = [p.ident()]
            while p.eat_op(","):
                conflict.append(p.ident())
            p.expect_op(")")
            p.eat_kw("DO")
            p.eat_kw("UPDATE")
            p.eat_kw("SET")
            sets = []
            while True:
                c = p.ident()
                p.expect_op("=")
                k, v = p.peek()
                if k == "id" and v is not None and v.lower().startswith("excluded."):
                    p.i += 1
                    sets.append((c, v.split(".", 1)[1], True))
                else:
                    sets.append((c, p.value(), False))
                if not p.eat_op(","):
                    break
        meta = TABLES[table]
        for c in cols:
            if c not in meta["cols"]:
                raise IntegrityError(f"table {table} has no column {c}")
        doc = self._doc_defaults(table, dict(zip(cols, vals)))
        coll = self._c(table)
        if sets is not None:
            fl = {c: doc[c] for c in conflict}
            upd = {c: (doc[v] if is_col else v) for c, v, is_col in sets}
            r = coll.update_one(fl, {"$set": upd}, **self._kw())
            if r.matched_count:
                return Cursor([], 1)
        for ucols in meta["unique"]:  # pre-check: a server-side duplicate-key error would abort a MongoDB transaction
            key = {c: doc.get(c) for c in ucols}
            if any(v is None for v in key.values()):
                continue
            if coll.find_one(key, {"_id": 1}, **self._kw()):
                if ignore:
                    return Cursor([], 0)
                raise IntegrityError(f"UNIQUE constraint failed: {table}")
        for fk in meta["fks"]:  # MongoDB enforces no foreign keys; SQLite does. A child of an already-deleted parent is refused, as in SQLite
            v = doc.get(fk["col"])
            if v is not None and not self._c(fk["parent"]).find_one({fk["pcol"]: v}, {"_id": 1}, **self._kw()):
                raise IntegrityError(f"FOREIGN KEY constraint failed: {table}.{fk['col']}")
        rid = self._next(table)
        doc["_rowid"] = rid
        if meta["autoinc"] and doc.get(meta["autoinc"]) is None:
            doc[meta["autoinc"]] = rid
        try:
            coll.insert_one(doc, **self._kw())
        except Exception as e:
            if _is_dup(e):  # lost a race after the pre-check; inside a transaction the server has now aborted it
                if self.session is not None:
                    self.dead = True
                if ignore:
                    return Cursor([], 0)
                raise IntegrityError(f"UNIQUE constraint failed: {table}") from e
            raise
        cur = Cursor([], 1)
        cur.lastrowid = rid  # type: ignore[attr-defined]
        return cur

    # ---- UPDATE
    def _update(self, p: _P) -> Cursor:
        p.i += 1
        table = p.ident()
        p.eat_kw("SET")
        sets: dict = {}
        incs: dict = {}
        floor_zero: Optional[tuple[str, Any]] = None
        while True:
            col = p.ident()
            p.expect_op("=")
            k, v = p.peek()
            if k == "id" and v is not None and v.upper() == "MAX":  # MAX(0, col + ?)
                p.i += 1
                p.expect_op("(")
                zero = p.value()
                p.expect_op(",")
                c2 = p.ident()
                p.expect_op("+")
                amt = p.value()
                p.expect_op(")")
                if zero != 0 or c2 != col:
                    raise NotSupported("only MAX(0, col + ?) on the same column is supported")
                floor_zero = (col, amt)
            elif k == "id" and v is not None and v.upper() != "NULL":
                c2 = p.ident()
                if c2 != col:
                    raise NotSupported("column-to-column assignment")
                sign = 1 if p.eat_op("+") else -1 if p.eat_op("-") else 0
                if not sign:
                    k2, v2 = p.peek()
                    if k2 == "num" and (v2 or "").startswith("-"):  # "col-7200" tokenises as col, -7200
                        incs[col] = incs.get(col, 0) + p.value()
                        if not p.eat_op(","):
                            break
                        continue
                    raise NotSupported("expected + or -")
                incs[col] = incs.get(col, 0) + sign * p.value()
            else:
                sets[col] = p.value()
            if not p.eat_op(","):
                break
        flt = p.where()
        coll = self._c(table)
        meta = TABLES[table]
        for c in list(sets) + list(incs):
            if c not in meta["cols"]:
                raise IntegrityError(f"table {table} has no column {c}")
        if floor_zero:
            col, amt = floor_zero
            n = 0
            for d in list(coll.find(flt, {col: 1, "_id": 0, **{c: 1 for c in meta["unique"][0]}}, **self._kw())):
                for _ in range(5):  # compare-and-set: no pipeline updates needed
                    cur_v = d.get(col) or 0
                    r = coll.update_one({**flt, col: d.get(col)}, {"$set": {col: max(0, cur_v + amt)}}, **self._kw())
                    if r.matched_count:
                        n += 1
                        break
                    d = coll.find_one(flt, {col: 1, "_id": 0}, **self._kw()) or {}
                    if not d:
                        break
            return Cursor([], n)
        upd: dict = {}
        if sets:
            upd["$set"] = sets
        if incs:
            upd["$inc"] = incs
        try:
            r = coll.update_many(flt, upd, **self._kw())
        except Exception as e:
            if _is_dup(e):
                raise IntegrityError(f"UNIQUE constraint failed: {table}") from e
            raise
        return Cursor([], r.matched_count)

    # ---- DELETE (with ON DELETE CASCADE / SET NULL)
    def _delete_stmt(self, p: _P) -> Cursor:
        p.i += 1
        p.eat_kw("FROM")
        table = p.ident()
        flt = p.where()
        return Cursor([], self._delete(table, flt))

    def _delete(self, table: str, flt: dict) -> int:
        coll = self._c(table)
        children = [(ct, fk) for ct, cm in TABLES.items() for fk in cm["fks"] if fk["parent"] == table]
        pcols = {fk["pcol"] for _, fk in children}
        docs = list(coll.find(flt, {c: 1 for c in pcols} | {"_id": 0}, **self._kw())) if pcols else []
        n = coll.delete_many(flt, **self._kw()).deleted_count
        for ct, fk in children:
            vals = [d[fk["pcol"]] for d in docs if d.get(fk["pcol"]) is not None]
            if not vals:
                continue
            if fk["on_delete"] == "CASCADE":
                self._delete(ct, {fk["col"]: {"$in": vals}})
            elif fk["on_delete"] == "SET NULL":
                self._c(ct).update_many({fk["col"]: {"$in": vals}}, {"$set": {fk["col"]: None}}, **self._kw())
        return n

    # sqlite3.Connection compatibility used by a few call sites
    def close(self) -> None:
        pass


# ---------------------------------------------------------------- client management, migrate, tx
_clients: dict[str, Any] = {}
_lock = threading.Lock()
_factories: dict[str, Any] = {}  # scheme -> callable(uri) -> client (tests register fakemongo://)


def register_client_factory(scheme: str, fn) -> None:
    _factories[scheme] = fn


def is_mongo_uri(path: str) -> bool:
    return path.startswith(("mongodb://", "mongodb+srv://")) or any(path.startswith(s) for s in _factories)


def _client(uri: str):
    with _lock:
        if uri not in _clients:
            for scheme, fn in _factories.items():
                if uri.startswith(scheme):
                    _clients[uri] = fn(uri)
                    break
            else:
                try:
                    from pymongo import MongoClient  # type: ignore[import-not-found]
                except ImportError as e:  # pragma: no cover - environment without the driver
                    raise RuntimeError("pymongo is required for MongoDB (pip install 'pymongo>=4.7')") from e
                _clients[uri] = MongoClient(uri, tz_aware=True, retryWrites=True, w="majority", readConcernLevel="majority",
                                            serverSelectionTimeoutMS=5000, maxPoolSize=int(os.environ.get("MONGODB_MAX_POOL", "50")), appName="mosaic")
        return _clients[uri]


def _dbname(uri: str) -> str:
    return os.environ.get("MONGODB_DB", "mosaic")


def database(uri: str):
    return _client(uri)[_dbname(uri)]


def connect(uri: str) -> MongoConn:
    return MongoConn(database(uri), None, _client(uri))


def _unique_kwargs(table: str, cols: list[str]) -> dict:
    """SQL UNIQUE treats NULLs as distinct; MongoDB treats null as a value. Index only rows where every nullable key is set."""
    meta = TABLES[table]["cols"]
    pf = {c: {"$type": "string" if meta[c]["type"] in ("TEXT", "") else "number"} for c in cols if not meta[c]["notnull"] and not meta[c]["pk"]}
    return {"partialFilterExpression": pf} if pf else {}


EXTRA_INDEXES: list[tuple[str, list[str]]] = [
    ("messages", ["user_id", "conversation_id"]),   # per-user message search
    ("usage_events", ["created_at"]), ("provider_calls", ["created_at"]),  # admin finance windows
    ("ledger", ["kind", "status", "created_at"]),    # stale-reserve reaper
    ("sessions", ["expires_at"]), ("rate_hits", ["ts"]), ("users", ["created_at"]),
]


def close_all() -> None:
    """Close pooled clients (application shutdown / tests)."""
    with _lock:
        for c in _clients.values():
            try:
                c.close()
            except Exception:
                pass
        _clients.clear()


def migrate(uri: str) -> None:
    """Idempotent: create collections + indexes, record the schema version. Refuses to start on a newer on-disk schema."""
    db = database(uri)
    meta = db["_meta"]
    row = meta.find_one({"_id": "schema"})
    if row and int(row.get("version", 0)) > SCHEMA_VERSION:
        raise RuntimeError(f"database schema version {row['version']} is newer than this code ({SCHEMA_VERSION})")
    existing = set(db.list_collection_names())
    for t, m in TABLES.items():
        if t not in existing:  # explicit creation: multi-document transactions cannot create collections implicitly
            try:
                db.create_collection(t)
            except Exception as e:  # concurrent creator or already exists
                if "already exists" not in str(e) and "NamespaceExists" not in type(e).__name__ + str(e):
                    raise
        coll = db[t]
        for cols in m["unique"]:
            coll.create_index([(c, 1) for c in cols], unique=True, name="u_" + "_".join(cols), **_unique_kwargs(t, cols))
        for cols in m["index"]:
            coll.create_index([(c, 1) for c in cols], name="i_" + "_".join(cols))
        coll.create_index([("_rowid", 1)], unique=True, name="u__rowid")
    for t, cols in EXTRA_INDEXES:  # access paths the SQLite schema never needed (search, admin windows, reaper)
        declared = TABLES.get(t, {}).get("index", []) + TABLES.get(t, {}).get("unique", [])
        if any(list(d) == list(cols) for d in declared):
            continue  # real MongoDB refuses a second index on the same key pattern under another name (IndexOptionsConflict, code 85)
        db[t].create_index([(c, 1) for c in cols], name="x_" + "_".join(cols))
    meta.update_one({"_id": "schema"}, {"$set": {"version": SCHEMA_VERSION}}, upsert=True)


class _Tx:
    """Context manager used by db.tx(); real MongoDB needs a replica set / sharded cluster for transactions."""

    def __init__(self, uri: str):
        self.uri = uri
        self.session: Any = None
        self.conn: Optional[MongoConn] = None

    def __enter__(self) -> MongoConn:
        guard_loop()
        client = _client(self.uri)
        self.session = client.start_session()
        self.session.start_transaction(**_txn_options())
        self.conn = MongoConn(client[_dbname(self.uri)], self.session, client)
        return self.conn

    def __exit__(self, et, ev, tb) -> None:
        s = self.session
        try:
            if et is None and self.conn is not None and self.conn.dead:
                s.abort_transaction()
                raise TxRetry()
            if et is None:
                for attempt in range(4):  # commit is retryable when the outcome is unknown (network blip / failover)
                    try:
                        s.commit_transaction()
                        break
                    except Exception as e:
                        lab = getattr(e, "has_error_label", None)
                        if lab and lab("UnknownTransactionCommitResult"):
                            if attempt < 3:
                                continue
                            _count("db_commit_unknown_total")
                            raise CommitUnknown("commit outcome unknown after retries; not re-running the operation") from e
                        raise
            else:
                s.abort_transaction()
        finally:
            s.end_session()
        return None


def _txn_options() -> dict:
    """Snapshot reads + majority writes inside transactions (real driver only; the mock takes no options)."""
    try:
        from pymongo import ReadConcern, WriteConcern  # type: ignore[import-not-found]
    except ImportError:
        return {}
    return {"read_concern": ReadConcern("snapshot"), "write_concern": WriteConcern("majority")}


def tx(uri: str) -> _Tx:
    return _Tx(uri)


def run_tx(uri: str, fn, attempts: int = 8):
    """Run fn(conn) in a transaction, re-running it ONLY on TransientTransactionError (nothing was committed; PyMongo's own rule). Bounded,
    jittered. fn must be free of side effects other than database writes. Raises TxExhausted when every attempt conflicted and CommitUnknown
    when the commit's outcome is unknown (never re-run in that case)."""
    last: Optional[BaseException] = None
    for n in range(attempts):
        try:
            with tx(uri) as c:
                return fn(c)
        except Exception as e:
            if _is_transient(e):
                last = e
                _count("db_tx_retries_total")
                if n < attempts - 1:
                    _pause(n, 0.4)
                continue
            raise
    _count("db_tx_exhausted_total")
    raise TxExhausted("transaction kept conflicting") from last


class _Attempts:
    """`for a in attempts(uri): with a as c: ...` -- the with-body is re-run on a transient conflict, at most `max` times. Same rules as run_tx."""

    def __init__(self, uri: str, maximum: int):
        self.uri, self.max, self.n, self.done = uri, maximum, 0, False

    def __iter__(self):
        return self

    def __next__(self):
        if self.done:
            raise StopIteration
        if self.n:
            _count("db_tx_retries_total")
            _pause(self.n - 1)
        self.n += 1
        return _Attempt(self)


class _Attempt:
    def __init__(self, owner: _Attempts):
        self.o = owner
        self.t = _Tx(owner.uri)

    def __enter__(self) -> MongoConn:
        return self.t.__enter__()

    def __exit__(self, et, ev, tb):
        new: Optional[Exception] = None
        try:
            self.t.__exit__(et, ev, tb)  # aborts on an exception, commits otherwise (may raise)
        except Exception as e:
            new = e
        exc = new if new is not None else ev
        if exc is None:
            self.o.done = True
            return False
        if _is_transient(exc):
            if self.o.n >= self.o.max:
                _count("db_tx_exhausted_total")
                raise TxExhausted("transaction kept conflicting") from exc
            return True  # swallow: the loop runs the body again
        if new is not None:
            raise new
        return False


def attempts(uri: str, maximum: int = 6) -> _Attempts:
    return _Attempts(uri, maximum)


def read(uri: str):
    from contextlib import contextmanager

    @contextmanager
    def _r():
        yield connect(uri)
    return _r()
