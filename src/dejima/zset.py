"""Evaluation and delta rules over Z-relations (design §7.3a).

A relation is a Z-set: row -> multiplicity m (int). A state is a Z-set with m > 0; a delta has any non-zero
m (insert +1, delete -1, update = -old +new, duplicates m >= 2). Every operator of :mod:`sqlalg` is evaluated
by SQLite over temporary tables (so expressions behave exactly as in the full recomputation), and the
operator states are kept so that a later change is propagated by the delta rules:

  σ, π, ⊎     : applied to the delta
  ⋈ (inner)   : ΔL ⋈ R_old  ⊎  L_new ⋈ ΔR
  ⟕ (left)    : recompute the affected left rows A (rows of ΔL, left rows matching a row of ΔR):
                (L_new|A ⟕ R_new) ⊖ (L_old|A ⟕ R_old)
  γ           : affected groups K = π_g(Δ): γ(child_new ⋉ K) ⊖ (stored output ⋉ K)
  δ           : multiplicity crossing zero

A *definition change* (query delta, design §7.3b) is propagated the same way when the old and the new operator
trees have the same shape and differ only in selection predicates (their text or the values of the parameters
they use): a changed σ emits  σ_new(Δchild) ⊎ σ_{new ∧ ¬old}(child_old) ⊖ σ_{old ∧ ¬new}(child_old), and the
operators above it apply their ordinary delta rules. Any other difference raises Unsupported (the caller
rebuilds from the inputs instead).

Nothing here is application specific. Errors carry no row values.
"""
from __future__ import annotations

import json
import re
from collections.abc import Iterable

from .mapping import connect, create_table
from .sqlalg import Aggregate, Distinct, Join, Node, Project, Scan, Select, Union, Unsupported, render_renamed


class NeedFull(Exception):
    """Algebraic maintenance cannot continue for this refresh (e.g. a scalar subquery returned 2 rows)."""


class StateError(Exception):
    """A maintained state became inconsistent (negative multiplicity): rebuild from scratch."""


def tkey(row: tuple) -> tuple:
    """Exact identity of a row: 1, 1.0 and '1' are different values."""
    return tuple((type(v).__name__, v) for v in row)


class ZSet(dict):
    """typed key -> [row tuple, multiplicity]"""

    def add(self, row: tuple, m: int) -> None:
        if m == 0:
            return
        k = tkey(row)
        cur = self.get(k)
        if cur is None:
            self[k] = [row, m]
        else:
            cur[1] += m
            if cur[1] == 0:
                del self[k]

    def plus(self, other: "ZSet") -> "ZSet":
        out = ZSet({k: [r, m] for k, (r, m) in self.items()})
        for r, m in other.values():
            out.add(r, m)
        return out

    def minus(self, other: "ZSet") -> "ZSet":
        out = ZSet({k: [r, m] for k, (r, m) in self.items()})
        for r, m in other.values():
            out.add(r, -m)
        return out

    def rows(self) -> Iterable[tuple[tuple, int]]:
        return ((r, m) for r, m in self.values())

    def size(self) -> int:
        return sum(m for _, m in self.values())

    def check_positive(self, where: str) -> None:
        if any(m < 0 for _, m in self.values()):
            raise StateError(f"negative multiplicity in {where}")

    @staticmethod
    def of(pairs) -> "ZSet":
        z = ZSet()
        for r, m in pairs:
            z.add(tuple(r), m)
        return z

    def dump(self) -> str:
        return json.dumps([[list(r), m] for r, m in self.values()], ensure_ascii=False)

    @staticmethod
    def load(s: str) -> "ZSet":
        return ZSet.of((tuple(r), m) for r, m in json.loads(s))


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _decl(aff) -> str:
    return aff or ""


_PARAM = re.compile(r":([A-Za-z_][A-Za-z0-9_]*)")
OLD_PREFIX = "__old_"


def _shape(n: Node) -> tuple:
    """What must be identical for a stored operator state to stay meaningful under a new definition."""
    extra: tuple = ()
    if isinstance(n, Scan):
        extra = (n.table.lower(), tuple(n.src_cols))
    elif isinstance(n, Join):
        extra = (n.kind, n.scalar)
    elif isinstance(n, Aggregate):
        extra = (len(n.groups), len(n.aggs))
    elif isinstance(n, Union):
        extra = (len(n.parts),)
    return (type(n).__name__, tuple(n.cols), tuple(sorted((k, v or "") for k, v in n.aff.items())), extra)


def _sql_of(n: Node) -> list[str]:
    if isinstance(n, Select):
        return [n.pred]
    if isinstance(n, Project):
        return list(n.exprs)
    if isinstance(n, Join):
        return [n.cond or ""]
    if isinstance(n, Aggregate):
        return list(n.groups) + list(n.aggs)
    return []


def definition_changes(old_root: Node, new_root: Node, old_params: dict, new_params: dict) -> dict[int, Node]:
    """Operator id -> old operator, for every σ whose predicate changed (text or parameter values).
    Raises Unsupported for any other difference between the two trees."""
    old_ops, new_ops = number(old_root), number(new_root)
    if len(old_ops) != len(new_ops):
        raise Unsupported("the operator tree changed shape")
    changed = {}
    for i, (o, n) in enumerate(zip(old_ops, new_ops)):
        if _shape(o) != _shape(n) or len(o.children) != len(n.children):
            raise Unsupported(f"operator {i} ({type(n).__name__}) changed shape")
        so, sn = _sql_of(o), _sql_of(n)
        used = {p for x in so + sn for p in _PARAM.findall(x)}
        if so == sn and all(old_params.get(p) == new_params.get(p) for p in used):
            continue
        if not isinstance(n, Select) or o.pexpr is None or n.pexpr is None:
            raise Unsupported(f"definition change in a {type(n).__name__} operator (only selection predicates "
                              "are maintained incrementally)")
        changed[i] = o
    return changed


def number(root: Node) -> list[Node]:
    """Operators in a stable post-order (children first): the index is the operator's id."""
    out = []

    def go(n):
        for c in n.children:
            go(c)
        out.append(n)
    go(root)
    return out


class Engine:
    """Maintains one SQL statement over input tables. `types` = {input table: {column: view type}}."""

    def __init__(self, root: Node, types: dict[str, dict[str, str]], params: dict):
        self.root = root
        self.ops = number(root)
        self.id = {id(n): i for i, n in enumerate(self.ops)}
        self.types = {k.lower(): (k, v) for k, v in types.items()}
        self.params = dict(params)
        self.state: dict[int, ZSet] = {}
        self.con = connect()
        self._tmp = 0

    def close(self):
        self.con.close()

    # ------------------------------------------------------------------ tables
    def _table(self, cols: list[str], aff: dict, z: ZSet | None = None, *, with_m=True, expand=False,
               values=None) -> str:
        """A temporary table holding a Z-set: the columns with their affinities (+ __m)."""
        self._tmp += 1
        name = f"t{self._tmp}"
        defs = [f"{_q(c)} {_decl(aff.get(c))}" for c in cols]
        if with_m:
            defs.append('"__m" INTEGER')
        self.con.execute(f"CREATE TEMP TABLE {name} ({', '.join(defs)})")
        rows = []
        if z is not None:
            for r, m in z.rows():
                if expand:
                    if m < 0:
                        raise StateError("negative multiplicity in an aggregate input")
                    rows.extend([tuple(r)] * m)
                else:
                    rows.append(tuple(r) + ((m,) if with_m else ()))
        if values is not None:
            rows = values
        if rows:
            ph = ", ".join("?" for _ in range(len(cols) + (1 if with_m else 0)))
            self.con.executemany(f"INSERT INTO {name} VALUES ({ph})", rows)
        return name

    def _drop(self, *names):
        for n in names:
            self.con.execute(f"DROP TABLE IF EXISTS {n}")

    def _run(self, sql: str) -> list[tuple]:
        try:
            return self.con.execute(sql, self.params).fetchall()
        except Exception as e:  # noqa: BLE001 - the SQL text holds no data values
            raise NeedFull(f"SQLite: {type(e).__name__}: {e}") from None

    def _zrun(self, sql: str) -> ZSet:
        """Rows whose last column is the multiplicity -> consolidated Z-set."""
        z = ZSet()
        for r in self._run(sql):
            z.add(tuple(r[:-1]), int(r[-1]))
        return z

    def _cols(self, n: Node, alias: str | None = None) -> str:
        return ", ".join((f"{alias}." if alias else "") + _q(c) for c in n.cols)

    # ------------------------------------------------------------------ inputs
    def normalise(self, table: str, rows: list[dict], ms: list[int] | None = None) -> list[tuple]:
        """Input rows as the full recomputation stores them: through a table with the view's column types."""
        tname, types = self.types[table.lower()]
        self._tmp += 1
        name = f"in{self._tmp}"
        create_table(self.con, name, types, rows)
        cols = list(types)
        got = self.con.execute(f"SELECT {', '.join(_q(c) for c in cols)} FROM {name} ORDER BY rowid").fetchall()
        self._drop(name)
        return [tuple(r) for r in got]

    def _scan_rows(self, n: Scan, rows: list[tuple], types_cols: list[str]) -> list[tuple]:
        idx = [types_cols.index(c) for c in n.src_cols]
        return [tuple(r[i] for i in idx) for r in rows]

    # ------------------------------------------------------------------ full evaluation
    def full(self, inputs: dict[str, list[dict]]) -> ZSet:
        """Evaluate every operator from scratch (initial build); returns the root's state."""
        norm = {}
        for t, rows in inputs.items():
            if t.lower() in self.types:
                norm[t.lower()] = self.normalise(t, rows)
        self.state = {}
        for i, n in enumerate(self.ops):
            self.state[i] = self._eval(n, norm)
        return self.state[len(self.ops) - 1]

    def _eval(self, n: Node, norm) -> ZSet:
        st = self.state
        if isinstance(n, Scan):
            _, types = self.types[n.table.lower()]
            return ZSet.of((r, 1) for r in self._scan_rows(n, norm.get(n.table.lower(), []), list(types)))
        if isinstance(n, Select):
            return self._select(n, st[self.id[id(n.child)]])
        if isinstance(n, Project):
            return self._project(n, st[self.id[id(n.child)]])
        if isinstance(n, Distinct):
            return ZSet.of((r, 1) for r, m in st[self.id[id(n.child)]].rows() if m > 0)
        if isinstance(n, Union):
            out = ZSet()
            for p in n.parts:
                for r, m in st[self.id[id(p)]].rows():
                    out.add(r, m)
            return out
        if isinstance(n, Join):
            L, R = st[self.id[id(n.left)]], st[self.id[id(n.right)]]
            self._scalar_check(n, R)
            return self._join(n, L, R)
        if isinstance(n, Aggregate):
            return self._aggregate(n, st[self.id[id(n.child)]], None)
        raise NeedFull(f"operator {type(n).__name__}")

    # ------------------------------------------------------------------ operators
    def _select(self, n: Select, z: ZSet) -> ZSet:
        if not z:
            return ZSet()
        t = self._table(n.child.cols, n.child.aff, z)
        try:
            return self._zrun(f"SELECT {self._cols(n.child)}, \"__m\" FROM {t} WHERE {n.pred}")
        finally:
            self._drop(t)

    def _project(self, n: Project, z: ZSet) -> ZSet:
        if not z:
            return ZSet()
        t = self._table(n.child.cols, n.child.aff, z)
        try:
            exprs = ", ".join(f"{e} AS {_q(c)}" for e, c in zip(n.exprs, n.cols))
            return self._zrun(f"SELECT {exprs}, \"__m\" FROM {t}")
        finally:
            self._drop(t)

    def _join(self, n: Join, L: ZSet, R: ZSet) -> ZSet:
        if not L or (not R and n.kind == "inner"):
            return ZSet()
        lt = self._table(n.left.cols, n.left.aff, L)
        rt = self._table(n.right.cols, n.right.aff, R)
        try:
            cond = n.cond or "1"
            if n.kind == "inner":
                sql = (f"SELECT {self._cols(n.left, 'l')}, {self._cols(n.right, 'r')}, l.\"__m\" * r.\"__m\" "
                       f"FROM {lt} AS l JOIN {rt} AS r ON {cond}")
            else:
                sql = (f"SELECT {self._cols(n.left, 'l')}, {self._cols(n.right, 'r')}, "
                       f"l.\"__m\" * COALESCE(r.\"__m\", 1) FROM {lt} AS l LEFT JOIN {rt} AS r ON {cond}")
            return self._zrun(sql)
        finally:
            self._drop(lt, rt)

    def _scalar_check(self, n: Join, R: ZSet) -> None:
        if n.scalar and R.size() > 1:
            raise NeedFull("a scalar subquery returned more than one row")

    def _aggregate(self, n: Aggregate, child: ZSet, keys: list[tuple] | None) -> ZSet:
        """γ over the child state (expanded to a bag), optionally only for the groups `keys`."""
        global_ = not n.groups
        if not child and not global_:
            return ZSet()
        t = self._table(n.child.cols, n.child.aff, child, with_m=False, expand=True)
        kt = None
        try:
            sel = ", ".join([f"{g} AS {_q(c)}" for g, c in zip(n.groups, n.cols)] +
                            [f"{a} AS {_q(c)}" for a, c in zip(n.aggs, n.cols[len(n.groups):])])
            where = ""
            if keys is not None and not global_:
                kcols = [f"k{i}" for i in range(len(n.groups))]
                kt = self._table(kcols, {}, None, with_m=False, values=keys)
                match = " AND ".join(f"k.{_q(k)} IS ({g})" for k, g in zip(kcols, n.groups))
                where = f" WHERE EXISTS (SELECT 1 FROM {kt} AS k WHERE {match})"
            group = f" GROUP BY {', '.join(n.groups)}" if n.groups else ""
            return ZSet.of((r, 1) for r in self._run(f"SELECT {sel} FROM {t}{where}{group}"))
        finally:
            self._drop(t)
            if kt:
                self._drop(kt)

    # ------------------------------------------------------------------ delta propagation
    def delta(self, input_deltas: dict[str, list[tuple[dict, int]]], *, redefined: dict[int, Node] | None = None,
              old_params: dict | None = None) -> ZSet:
        """Propagate the input deltas {table: [(row, ±m)]} through every operator; updates the states and
        returns the root's delta. `redefined` (from definition_changes) = the σ operators whose predicate changed
        since the states were computed, `old_params` the parameter values they were computed with."""
        redefined = redefined or {}
        if redefined:  # the old values are bound under other names in the same statement
            self.params.update({OLD_PREFIX + k: v for k, v in (old_params or {}).items()})
        nd = {}
        for t, pairs in input_deltas.items():
            if t.lower() in self.types and pairs:
                rows = self.normalise(t, [r for r, _ in pairs])
                nd[t.lower()] = ZSet.of(zip(rows, [m for _, m in pairs]))
        deltas: dict[int, ZSet] = {}
        old: dict[int, ZSet] = {}
        for i, n in enumerate(self.ops):
            if i in redefined:
                c = self.id[id(n.child)]
                d = self._redefined_select(n, redefined[i], old_params or {}, old[c], deltas[c])
            else:
                d = self._delta(n, nd, deltas, old)
            deltas[i] = d
            old[i] = self.state[i]
            if d:
                new = self.state[i].plus(d)
                new.check_positive(f"operator {i} ({type(n).__name__})")
                self.state[i] = new
        return deltas[len(self.ops) - 1]

    def _delta(self, n: Node, nd, deltas, old) -> ZSet:
        cid = lambda c: self.id[id(c)]  # noqa: E731
        if isinstance(n, Scan):
            d = nd.get(n.table.lower())
            if not d:
                return ZSet()
            _, types = self.types[n.table.lower()]
            cols = list(types)
            return ZSet.of((self._scan_rows(n, [r], cols)[0], m) for r, m in d.rows())
        if isinstance(n, Select):
            return self._select(n, deltas[cid(n.child)])
        if isinstance(n, Project):
            return self._project(n, deltas[cid(n.child)])
        if isinstance(n, Union):
            out = ZSet()
            for p in n.parts:
                for r, m in deltas[cid(p)].rows():
                    out.add(r, m)
            return out
        if isinstance(n, Distinct):
            dc, oc = deltas[cid(n.child)], old[cid(n.child)]
            out = ZSet()
            for k, (r, m) in dc.items():
                mo = oc[k][1] if k in oc else 0
                mn = mo + m
                if mo <= 0 < mn:
                    out.add(r, 1)
                elif mo > 0 >= mn:
                    out.add(r, -1)
            return out
        if isinstance(n, Join):
            li, ri = cid(n.left), cid(n.right)
            dl, dr = deltas[li], deltas[ri]
            if not dl and not dr:
                return ZSet()
            lo, ro = old[li], old[ri]
            ln, rn = self.state[li], self.state[ri]  # children already updated
            self._scalar_check(n, rn)
            if n.kind == "inner":
                out = ZSet()
                for r, m in self._join(n, dl, ro).rows():
                    out.add(r, m)
                for r, m in self._join(n, ln, dr).rows():
                    out.add(r, m)
                return out
            return self._left_delta(n, dl, dr, lo, ln, ro, rn)
        if isinstance(n, Aggregate):
            dc = deltas[cid(n.child)]
            if not dc:
                return ZSet()
            child_new = self.state[cid(n.child)]
            mine = self.state[self.id[id(n)]]
            if not n.groups:
                return self._aggregate(n, child_new, None).minus(mine)
            keys = self._group_keys(n, dc)
            new = self._aggregate(n, child_new, keys)
            prev = self._restrict_groups(n, mine, keys)
            return new.minus(prev)
        raise NeedFull(f"operator {type(n).__name__}")

    def _redefined_select(self, n: Select, o: Select, old_params: dict, child_old: ZSet, dchild: ZSet) -> ZSet:
        """Query delta of a σ whose predicate changed from o.pred to n.pred:
        σ_new(child_new) ⊖ σ_old(child_old) = σ_new(Δchild) ⊎ σ_{new ∧ ¬old}(child_old) ⊖ σ_{old ∧ ¬new}(child_old)."""
        out = self._select(n, dchild) if dchild else ZSet()
        if not child_old:
            return out
        old_pred = render_renamed(o.pexpr, {p: OLD_PREFIX + p for p in old_params})
        now_ = f"(CASE WHEN {n.pred} THEN 1 ELSE 0 END)"
        was = f"(CASE WHEN {old_pred} THEN 1 ELSE 0 END)"
        t = self._table(n.child.cols, n.child.aff, child_old)
        try:
            for r, m in self._zrun(f"SELECT {self._cols(n.child)}, \"__m\" * ({now_} - {was}) FROM {t} "
                                   f"WHERE {now_} <> {was}").rows():
                out.add(r, m)
        finally:
            self._drop(t)
        return out

    def _left_delta(self, n: Join, dl, dr, lo, ln, ro, rn) -> ZSet:
        """(L_new|A ⟕ R_new) ⊖ (L_old|A ⟕ R_old), A = rows of ΔL ∪ left rows matching a row of ΔR."""
        A = {k for k in dl}
        if dr:
            if n.cond is None:  # ON 1 (scalar subquery): every left row is affected
                A |= set(lo) | set(ln)
            else:
                both = ZSet({k: [r, 1] for k, (r, _) in list(lo.items()) + list(ln.items())})
                lt = self._table(n.left.cols, n.left.aff, both)
                rt = self._table(n.right.cols, n.right.aff, ZSet({k: [r, 1] for k, (r, _) in dr.items()}))
                try:
                    for r in self._run(f"SELECT DISTINCT {self._cols(n.left, 'l')} FROM {lt} AS l "
                                       f"JOIN {rt} AS r ON {n.cond}"):
                        A.add(tkey(tuple(r)))
                finally:
                    self._drop(lt, rt)
        if not A:
            return ZSet()
        lnA = ZSet({k: v for k, v in ln.items() if k in A})
        loA = ZSet({k: v for k, v in lo.items() if k in A})
        return self._join(n, lnA, rn).minus(self._join(n, loA, ro))

    def _group_keys(self, n: Aggregate, dc: ZSet) -> list[tuple]:
        t = self._table(n.child.cols, n.child.aff, ZSet({k: [r, 1] for k, (r, _) in dc.items()}), with_m=False)
        try:
            return [tuple(r) for r in self._run(f"SELECT DISTINCT {', '.join(n.groups)} FROM {t}")]
        finally:
            self._drop(t)

    def _restrict_groups(self, n: Aggregate, mine: ZSet, keys: list[tuple]) -> ZSet:
        if not mine:
            return ZSet()
        g = len(n.groups)
        t = self._table(n.cols, n.aff, mine)
        kcols = [f"k{i}" for i in range(g)]
        kt = self._table(kcols, {}, None, with_m=False, values=keys)
        try:
            match = " AND ".join(f"k.{_q(k)} IS s.{_q(c)}" for k, c in zip(kcols, n.cols[:g]))
            return self._zrun(f"SELECT {self._cols(n, 's')}, s.\"__m\" FROM {t} AS s "
                              f"WHERE EXISTS (SELECT 1 FROM {kt} AS k WHERE {match})")
        finally:
            self._drop(t, kt)

    # ------------------------------------------------------------------ persistence
    def dump_states(self) -> dict[int, str]:
        return {i: z.dump() for i, z in self.state.items()}

    def load_states(self, states: dict[int, str]) -> None:
        if set(states) != set(range(len(self.ops))):
            raise StateError("stored operator states do not match the operator tree")
        self.state = {i: ZSet.load(s) for i, s in states.items()}
