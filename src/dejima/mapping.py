"""Side-effect free SQL evaluation over view snapshots.

Only a single ``SELECT`` / ``WITH ... SELECT`` statement is accepted. The
statement runs against a private in-memory SQLite database that contains the
input snapshots as tables; an authorizer denies everything except reading
those tables and calling whitelisted functions, and ``PRAGMA query_only`` is
set. No file access (ATTACH), no PRAGMA, no user-defined Python expressions.

Decimals are stored as canonical TEXT. SQLite's own SUM/AVG return floats, so
decimal-safe helpers are provided: ``dec(x)``, ``dadd(a,b)``, ``dsub(a,b)``,
``dmul(a,b)``, ``ddiv(a,b,n)`` (a/b rounded half-up to n places; NULL when b is 0), ``dround(x,n)``, ``dcmp(a,b)``, aggregate ``dsum(x)``,
``dmax(x)``, ``dmin(x)``. A float result for a decimal output column is
rejected rather than silently rounded.
"""
from __future__ import annotations

import re
import sqlite3
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from .types import TypeErrorValue, canon_decimal, coerce


class SQLError(Exception):
    pass


_ALLOWED_FUNCS = {
    # core scalar
    "abs", "coalesce", "ifnull", "iif", "length", "lower", "upper", "trim", "ltrim", "rtrim",
    "replace", "substr", "substring", "instr", "printf", "format", "round", "nullif", "typeof",
    "like", "glob", "max", "min", "unicode", "char", "hex", "quote", "concat", "concat_ws",
    # core aggregate
    "count", "sum", "total", "avg", "group_concat", "string_agg",
    # window helpers
    "row_number", "rank", "dense_rank",
    # decimal helpers (registered below)
    "dec", "dadd", "dsub", "dmul", "ddiv", "dround", "dcmp", "dsum", "dmax", "dmin",
    # regex helpers (registered below)
    "regex_extract", "regex_match",
}


def _regex_extract(text, pattern):
    """First capture group (or whole match) of `pattern` in `text`; NULL if no match."""
    if text is None or pattern is None:
        return None
    m = re.search(pattern, str(text))
    if not m:
        return None
    return m.group(1) if m.groups() else m.group(0)


def _regex_match(text, pattern):
    if text is None or pattern is None:
        return None
    return 1 if re.search(pattern, str(text)) else 0

_SQL_TYPE = {
    "string": "TEXT", "path": "TEXT", "sha256": "TEXT", "datetime": "TEXT", "decimal": "TEXT",
    "integer": "INTEGER", "boolean": "INTEGER",
}

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _d(x):
    return None if x is None else Decimal(canon_decimal(x))


def _dec(x):
    return None if x is None else canon_decimal(x)


def _dadd(a, b):
    return None if a is None or b is None else canon_decimal(_d(a) + _d(b))


def _dsub(a, b):
    return None if a is None or b is None else canon_decimal(_d(a) - _d(b))


def _dmul(a, b):
    return None if a is None or b is None else canon_decimal(_d(a) * _d(b))


def _ddiv(a, b, n):
    if a is None or b is None or _d(b) == 0:
        return None
    from decimal import localcontext

    with localcontext() as c:
        c.prec = 50
        return canon_decimal((_d(a) / _d(b)).quantize(Decimal(1).scaleb(-int(n)), rounding=ROUND_HALF_UP))


def _dround(x, n=0):
    if x is None:
        return None
    q = Decimal(1).scaleb(-int(n))
    return canon_decimal(_d(x).quantize(q, rounding=ROUND_HALF_UP))


def _dcmp(a, b):
    if a is None or b is None:
        return None
    da, db = _d(a), _d(b)
    return (da > db) - (da < db)


class _DSum:
    def __init__(self):
        self.acc = None

    def step(self, x):
        if x is not None:
            self.acc = _d(x) if self.acc is None else self.acc + _d(x)

    def finalize(self):
        return None if self.acc is None else canon_decimal(self.acc)


class _DMax:
    sign = 1

    def __init__(self):
        self.acc = None

    def step(self, x):
        if x is None:
            return
        v = _d(x)
        if self.acc is None or (v - self.acc) * self.sign > 0:
            self.acc = v

    def finalize(self):
        return None if self.acc is None else canon_decimal(self.acc)


class _DMin(_DMax):
    sign = -1


def _authorizer(action, arg1, arg2, dbname, source):
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_RECURSIVE):
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_FUNCTION:
        return sqlite3.SQLITE_OK if (arg2 or "").lower() in _ALLOWED_FUNCS else sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_DENY


def _strip_comments(sql: str) -> str:
    sql = re.sub(r"--[^\n]*", " ", sql)
    return re.sub(r"/\*.*?\*/", " ", sql, flags=re.S)


def check_statement(sql: str) -> None:
    head = _strip_comments(sql).strip().lower()
    if not (head.startswith("select") or head.startswith("with")):
        raise SQLError("only a single SELECT / WITH ... SELECT statement is allowed")


def run_select(
    sql: str,
    tables: dict[str, tuple[dict[str, str], list[dict]]],
    params: dict[str, Any] | None = None,
) -> tuple[list[str], list[dict]]:
    """Evaluate ``sql`` over ``tables`` = {name: (column->type, rows)}.

    Returns (output column names, rows as dicts).
    """
    check_statement(sql)
    con = connect()
    try:
        for name, (cols, rows) in tables.items():
            create_table(con, name, cols, rows)
        con.commit()
        con.execute("PRAGMA query_only = ON")
        con.set_authorizer(_authorizer)
        try:
            cur = con.execute(sql, params or {})
        except sqlite3.Error as e:
            raise SQLError(f"{type(e).__name__}: {e}") from None
        except sqlite3.Warning as e:  # e.g. more than one statement
            raise SQLError(str(e)) from None
        names = [d[0] for d in cur.description]
        if len(set(names)) != len(names):
            raise SQLError(f"duplicate output column names: {names}")
        out = [dict(zip(names, r)) for r in cur.fetchall()]
        return names, out
    finally:
        con.close()


def create_table(con, name: str, cols: dict[str, str], rows: list[dict]) -> None:
    """An input table as the SQL of a view sees it: declared column types (hence SQLite affinities) from the
    view types."""
    if not _IDENT.match(name) or not all(_IDENT.match(c) for c in cols):
        raise SQLError(f"invalid table/column identifier in {name}")
    coldefs = ", ".join(f'"{c}" {_SQL_TYPE[t]}' for c, t in cols.items())
    con.execute(f'CREATE TABLE "{name}" ({coldefs})')
    if rows:
        names = list(cols)
        ph = ", ".join("?" for _ in names)
        con.executemany(f'INSERT INTO "{name}" VALUES ({ph})',
                        [tuple(_to_sql(r.get(c), cols[c]) for c in names) for r in rows])


def sql_affinity(t: str) -> str:
    """The SQLite declared type of a view column type."""
    return _SQL_TYPE[t]


def connect() -> sqlite3.Connection:
    """A private in-memory database with the whitelisted decimal / regex functions registered."""
    con = sqlite3.connect(":memory:")
    con.create_function("dec", 1, _dec, deterministic=True)
    con.create_function("dadd", 2, _dadd, deterministic=True)
    con.create_function("dsub", 2, _dsub, deterministic=True)
    con.create_function("dmul", 2, _dmul, deterministic=True)
    con.create_function("ddiv", 3, _ddiv, deterministic=True)
    con.create_function("dround", 2, _dround, deterministic=True)
    con.create_function("dround", 1, _dround, deterministic=True)
    con.create_function("dcmp", 2, _dcmp, deterministic=True)
    con.create_function("regex_extract", 2, _regex_extract, deterministic=True)
    con.create_function("regex_match", 2, _regex_match, deterministic=True)
    con.create_aggregate("dsum", 1, _DSum)
    con.create_aggregate("dmax", 1, _DMax)
    con.create_aggregate("dmin", 1, _DMin)
    return con


def _to_sql(v, t):
    if v is None:
        return None
    if t == "boolean":
        return 1 if v else 0
    return v


def coerce_output(rows: list[dict], types: dict[str, str]) -> list[dict]:
    """Coerce SQL output to view types; floats for decimal columns are refused."""
    out = []
    for r in rows:
        o = {}
        for c, t in types.items():
            v = r.get(c)
            if t == "decimal" and isinstance(v, float):
                raise SQLError(
                    f"column {c}: SQL produced a float ({v!r}) for a decimal column; "
                    "use dsum()/dadd()/dec() instead of SUM()/+/CAST"
                )
            try:
                o[c] = coerce(v, t, column=c)
            except TypeErrorValue as e:
                raise SQLError(str(e)) from None
        out.append(o)
    return out
