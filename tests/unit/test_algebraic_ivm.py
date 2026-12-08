"""Algebraic IVM (design §7.3a): SQL -> relational algebra -> delta rules over Z-relations.

Oracle: after every random change (insert / delete / update, duplicate rows included), the maintained result
equals SQLite's evaluation of the original SQL over the changed inputs (exact values and types, as a bag).
"""
import random
from collections import Counter
from pathlib import Path

import pytest

from dejima.dsl import load_project
from dejima.mapping import run_select, sql_affinity
from dejima.sqlalg import Unsupported, compile_sql
from dejima.zset import Engine, NeedFull, ZSet, tkey

ROOT = Path(__file__).resolve().parents[2]

# ---------------------------------------------------------------- hand-made corpus over two tables
T = {"r": {"k": "string", "g": "string", "x": "integer", "d": "decimal"},
     "s": {"k": "string", "y": "integer", "label": "string"}}
CORPUS = [
    "SELECT k, x FROM r WHERE x > 1",
    "SELECT k, x * 2 AS x2, d FROM r",
    "SELECT DISTINCT g FROM r",
    "SELECT DISTINCT g, x FROM r WHERE x IS NOT NULL",
    "SELECT r.k, r.x, s.y FROM r JOIN s ON r.k = s.k",
    "SELECT r.k, s.y FROM r, s WHERE r.x = s.y",
    "SELECT r.k, r.x, s.label FROM r LEFT JOIN s ON s.k = r.k",
    "SELECT r.k, s.label FROM r LEFT JOIN s ON s.k = r.k AND s.y > 1 WHERE r.x IS NOT NULL",
    "SELECT g, COUNT(*) AS n, SUM(x) AS sx, MIN(x) AS mn, MAX(d) AS mx FROM r GROUP BY g",
    "SELECT g, COUNT(DISTINCT k) AS nk, dsum(d) AS total FROM r GROUP BY g HAVING COUNT(*) > 1",
    "SELECT COUNT(*) AS n, dsum(d) AS total, MAX(x) AS mx FROM r",
    "SELECT g, AVG(x) AS a, total(x) AS t FROM r GROUP BY g",
    "SELECT k, x FROM r UNION ALL SELECT k, y FROM s",
    "SELECT k, x FROM r WHERE x = (SELECT MAX(x) FROM r q WHERE q.g = r.g)",
    "SELECT k, (SELECT COUNT(*) FROM s WHERE s.k = r.k) AS n FROM r",
    "SELECT k, x - (SELECT MIN(y) FROM s) AS dx FROM r",
    "WITH a AS (SELECT k, SUM(x) AS sx FROM r GROUP BY k), b AS (SELECT k, COUNT(*) AS n FROM s GROUP BY k) "
    "SELECT a.k, a.sx, b.n FROM a LEFT JOIN b ON b.k = a.k",
    "WITH n AS (SELECT COUNT(*) AS c FROM s) SELECT k, CASE WHEN x < (SELECT c FROM n) THEN 'lo' ELSE 'hi' END AS band FROM r",
    "SELECT g, COUNT(*) AS n FROM (SELECT DISTINCT g, k FROM r) t GROUP BY g",
    "SELECT r.g, COUNT(s.k) AS matched FROM r LEFT JOIN s ON s.k = r.k GROUP BY r.g",
    "SELECT k, COALESCE(label, '-') AS l, CAST(y AS TEXT) AS ys FROM s WHERE label LIKE 'a%' OR y IN (1, 3)",
    "SELECT k, x FROM r WHERE x BETWEEN 1 AND 3 AND g NOT IN ('a')",
    "SELECT g, dcmp(dsum(d), 5) AS c FROM r GROUP BY g",
    "SELECT t.g, t.n FROM (SELECT g, COUNT(*) AS n FROM r GROUP BY g) t WHERE t.n >= 2",
    "SELECT r.k, s.y FROM r JOIN s ON r.k = s.k WHERE s.y = (SELECT MAX(y) FROM s z WHERE z.k = s.k)",
]

UNSUPPORTED = [
    "SELECT k FROM r ORDER BY k LIMIT 1",
    "SELECT k, ROW_NUMBER() OVER (ORDER BY k) AS n FROM r",
    "SELECT k FROM r UNION SELECT k FROM s",
    "SELECT k FROM r WHERE k IN (SELECT k FROM s)",
    "SELECT k FROM r WHERE EXISTS (SELECT 1 FROM s WHERE s.k = r.k)",
    "SELECT g, k FROM r GROUP BY g",                       # bare column k
    "SELECT k, x + 1 FROM r",                              # unaliased expression
    "SELECT r.k FROM r RIGHT JOIN s ON s.k = r.k",
    "SELECT k, (SELECT COUNT(*) FROM s WHERE s.y > r.x) AS n FROM r",  # non-equality correlation
    "SELECT g, group_concat(k) AS ks FROM r GROUP BY g",
    "SELECT k, random() AS z FROM r",
    "WITH RECURSIVE t AS (SELECT 1 AS n) SELECT n FROM t",
]

POOL = {"string": ["a", "b", "c", "ab", None], "integer": [0, 1, 2, 3, None], "decimal": ["0", "1", "2.5", "10", None],
        "path": ["p/1.pdf", "p/2.pdf", None], "sha256": ["a" * 64, "b" * 64, None],
        "datetime": ["2026-01-01T00:00:00+00:00", "2026-01-02T00:00:00+00:00", None], "boolean": [True, False, None]}


def rand_row(rng, cols):
    return {c: rng.choice(POOL[t]) for c, t in cols.items()}


def as_bag(names, rows):
    return Counter(tkey(tuple(r[n] for n in names)) for r in rows)


def engine_bag(z: ZSet):
    c = Counter()
    for r, m in z.rows():
        c[tkey(r)] += m
    return c


def zs(z):
    return {tkey(r): m for r, m in z.rows()}


def zs_of(pairs):
    return {tkey(r): m for r, m in pairs}


def oracle(sql, data, types, params):
    names, out = run_select(sql, {t: (types[t], rows) for t, rows in data.items()}, params)
    return as_bag(names, out)


def run_random(sql, types, params=None, seed=0, steps=25, dup=True):
    rng = random.Random(seed)
    params = params or {}
    node, names, _ = compile_sql(sql, {t: {c: sql_affinity(ty) for c, ty in cols.items()} for t, cols in types.items()})
    data = {t: [rand_row(rng, cols) for _ in range(rng.randint(0, 6))] for t, cols in types.items()}
    eng = Engine(node, types, params)
    try:
        try:
            got = engine_bag(eng.full(data))
        except NeedFull:
            return "needfull"
        assert got == oracle(sql, data, types, params), "initial build"
        for step in range(steps):
            deltas = {t: [] for t in types}
            for t, cols in types.items():
                for _ in range(rng.randint(0, 3)):
                    op = rng.choice(["ins", "del", "upd", "dupins"] if dup else ["ins", "del", "upd"])
                    if op in ("ins", "dupins") or not data[t]:
                        r = rng.choice(data[t]) if op == "dupins" and data[t] else rand_row(rng, cols)
                        data[t].append(dict(r))
                        deltas[t].append((dict(r), 1))
                    elif op == "del":
                        r = data[t].pop(rng.randrange(len(data[t])))
                        deltas[t].append((r, -1))
                    else:
                        i = rng.randrange(len(data[t]))
                        old, new = data[t][i], dict(data[t][i])
                        c = rng.choice(list(cols))
                        new[c] = rng.choice(POOL[cols[c]])
                        data[t][i] = new
                        deltas[t] += [(old, -1), (new, 1)]
            if step == steps // 2:  # persistence round trip of the operator states
                saved = eng.dump_states()
                eng.close()
                eng = Engine(node, types, params)
                eng.load_states(saved)
            try:
                eng.delta(deltas)
            except NeedFull:
                return "needfull"
            assert engine_bag(eng.state[len(eng.ops) - 1]) == oracle(sql, data, types, params), f"step {step}"
        return "ok"
    finally:
        eng.close()


@pytest.mark.parametrize("sql", CORPUS)
def test_delta_equals_full_recomputation(sql):
    results = [run_random(sql, T, seed=s) for s in range(6)]
    assert results == ["ok"] * 6, results


def test_scalar_subquery_with_zero_one_or_more_rows():
    """Non-aggregate uncorrelated scalar subquery: 0 rows -> NULL, 1 row -> its value (by deltas),
    2 rows -> NeedFull (the refresh falls back; SQLite would pick an arbitrary row)."""
    sql = "SELECT k, (SELECT y FROM s WHERE label = 'a') AS v FROM r"
    results = [run_random(sql, T, seed=s) for s in range(12)]
    assert "ok" in results and set(results) <= {"ok", "needfull"}, results


@pytest.mark.parametrize("sql", UNSUPPORTED)
def test_unsupported_sql_is_detected(sql):
    with pytest.raises(Unsupported):
        compile_sql(sql, {t: {c: sql_affinity(ty) for c, ty in cols.items()} for t, cols in T.items()})


def test_duplicates_and_partial_deletes():
    types = {"r": {"k": "string", "x": "integer"}}
    node, _, _ = compile_sql("SELECT k, x FROM r WHERE x > 0", {"r": {"k": "TEXT", "x": "INTEGER"}})
    eng = Engine(node, types, {})
    eng.full({"r": [{"k": "a", "x": 1}] * 3})
    root = len(eng.ops) - 1
    assert [m for _, m in eng.state[root].rows()] == [3]
    d = eng.delta({"r": [({"k": "a", "x": 1}, -2)]})
    assert [m for _, m in d.rows()] == [-2] and [m for _, m in eng.state[root].rows()] == [1]


def test_update_moves_a_row_between_groups_and_empties_one():
    types = {"r": {"k": "string", "g": "string", "x": "integer"}}
    sql = "SELECT g, COUNT(*) AS n, SUM(x) AS s FROM r GROUP BY g"
    node, _, _ = compile_sql(sql, {"r": {"k": "TEXT", "g": "TEXT", "x": "INTEGER"}})
    eng = Engine(node, types, {})
    eng.full({"r": [{"k": "1", "g": "a", "x": 1}, {"k": "2", "g": None, "x": 2}]})
    d = eng.delta({"r": [({"k": "1", "g": "a", "x": 1}, -1), ({"k": "1", "g": None, "x": 1}, 1)]})
    assert zs(d) == zs_of([(("a", 1, 1), -1), ((None, 1, 2), -1), ((None, 2, 3), 1)])


def test_left_row_losing_its_last_match():
    types = {"r": {"k": "string"}, "s": {"k": "string", "v": "integer"}}
    node, _, _ = compile_sql("SELECT r.k, s.v FROM r LEFT JOIN s ON s.k = r.k",
                             {"r": {"k": "TEXT"}, "s": {"k": "TEXT", "v": "INTEGER"}})
    eng = Engine(node, types, {})
    eng.full({"r": [{"k": "a"}], "s": [{"k": "a", "v": 1}]})
    d = eng.delta({"s": [({"k": "a", "v": 1}, -1)]})
    assert zs(d) == zs_of([(("a", 1), -1), (("a", None), 1)])


def test_global_aggregate_over_empty_input():
    types = {"r": {"x": "integer"}}
    node, _, _ = compile_sql("SELECT COUNT(*) AS n, MAX(x) AS m FROM r", {"r": {"x": "INTEGER"}})
    eng = Engine(node, types, {})
    assert list(eng.full({"r": []}).rows()) == [((0, None), 1)]
    d = eng.delta({"r": [({"x": 5}, 1)]})
    assert zs(d) == zs_of([((0, None), -1), ((1, 5), 1)])


def _project_sql(cfg: Path):
    proj = load_project(cfg, None)

    def cols(vn):
        return {c: d.type for c, d in proj.views[vn].schema_.columns.items()}
    out = []
    for name, v in proj.views.items():
        if v.read.driver != "view":
            continue
        ins = {st.into: cols(st.view) for st in v.read.steps if st.op == "read_view"}
        out.append((f"{name}:transform", v.read.transform.sql, ins))
        for i, c in enumerate((v.read.completeness.checks if v.read.completeness else None) or []):
            out.append((f"{name}:check{i}", c.sql, ins))
    for fname, f in proj.flows.items():
        ins = {s: cols(s) for s in f.sources}
        out.append((f"{fname}:mapping", f.mapping.sql, ins))
        if f.mapping.holds:
            out.append((f"{fname}:holds", f.mapping.holds.sql, ins))
    return out


REAL = _project_sql(ROOT / "configs")
PARAMS = {"LECTURE_UP_TO": "2", "new_visibility": "HIDDEN", "course_id": "2026:000001", "KOAN_COURSE_ID": "2026:000001"}


@pytest.mark.parametrize("label,sql,types", REAL, ids=[r[0] for r in REAL])
def test_real_definitions_are_maintained_algebraically(label, sql, types):
    """Every SQL of the shipped views and flows compiles and its deltas equal the full recomputation."""
    pools = dict(POOL)
    POOL["string"] = ["a", "b", "1 演習課題", "2 演習課題", "graded", "unknown", None]
    try:
        results = [run_random(sql, types, PARAMS, seed=s, steps=15, dup=False) for s in range(4)]
    finally:
        POOL.update(pools)
    assert results == ["ok"] * 4, results
