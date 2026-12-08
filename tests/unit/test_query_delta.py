"""Query delta (design §7.3b): a change of a view's definition, maintained like a change of its data.

Oracle: the states were built with the OLD definition; after the definition change plus a random data change,
the maintained result equals SQLite's evaluation of the NEW definition over the changed inputs, and the root
delta equals new result - old result (as bags).
"""
import random
from collections import Counter

import pytest
from test_algebraic_ivm import POOL, T, engine_bag, oracle, rand_row

from dejima.mapping import sql_affinity
from dejima.sqlalg import Unsupported, compile_sql
from dejima.zset import Engine, definition_changes

AFF = {t: {c: sql_affinity(ty) for c, ty in cols.items()} for t, cols in T.items()}

PUBLISHED = ("WITH f AS (SELECT * FROM r WHERE x IS NOT NULL AND x <= CAST(:M AS INTEGER)) "
             "SELECT k, g, x FROM f WHERE d = (SELECT MAX(d) FROM f q WHERE q.g = f.g)")

# (old sql, old params, new sql, new params, number of changed selections)
CHANGES = [
    ("SELECT k, x FROM r WHERE x <= :M", {"M": 1}, "SELECT k, x FROM r WHERE x <= :M", {"M": 3}, 1),
    ("SELECT k, x FROM r WHERE x <= :M", {"M": 3}, "SELECT k, x FROM r WHERE x <= :M", {"M": 0}, 1),
    ("SELECT k, x FROM r WHERE x > 1", {}, "SELECT k, x FROM r WHERE x > 2", {}, 1),      # literal edit
    ("SELECT k, x FROM r WHERE x > 1", {}, "SELECT k, x FROM r WHERE g = 'a' OR x IS NULL", {}, 1),
    ("SELECT k, x FROM r WHERE x <= :M", {"M": None}, "SELECT k, x FROM r WHERE x <= :M", {"M": 2}, 1),  # NULL-safe
    (PUBLISHED, {"M": "1"}, PUBLISHED, {"M": "2"}, 2),     # the filter of a CTE used twice
    (PUBLISHED, {"M": "2"}, PUBLISHED.replace("CAST(:M AS INTEGER)", "1"), {}, 2),
    ("SELECT r.k, s.y FROM r JOIN s ON r.k = s.k WHERE s.y > :M", {"M": 0},
     "SELECT r.k, s.y FROM r JOIN s ON r.k = s.k WHERE s.y > :M", {"M": 2}, 1),
    ("SELECT g, COUNT(*) AS n FROM r GROUP BY g HAVING COUNT(*) > :M", {"M": 0},
     "SELECT g, COUNT(*) AS n FROM r GROUP BY g HAVING COUNT(*) > :M", {"M": 1}, 1),
    ("SELECT g, SUM(x) AS sx FROM r WHERE x < :M GROUP BY g", {"M": 2},
     "SELECT g, SUM(x) AS sx FROM r WHERE x < :M GROUP BY g", {"M": 4}, 1),
    ("SELECT k, x FROM r WHERE x > :M", {"M": 1, "UNUSED": 1}, "SELECT k, x FROM r WHERE x > :M",
     {"M": 1, "UNUSED": 2}, 0),                            # nothing the query uses changed
]


def random_delta(rng, data):
    deltas = {t: [] for t in T}
    for t, cols in T.items():
        for _ in range(rng.randint(0, 3)):
            op = rng.choice(["ins", "del", "upd"])
            if op == "ins" or not data[t]:
                r = rand_row(rng, cols)
                data[t].append(dict(r))
                deltas[t].append((dict(r), 1))
            elif op == "del":
                deltas[t].append((data[t].pop(rng.randrange(len(data[t]))), -1))
            else:
                i = rng.randrange(len(data[t]))
                old, new = data[t][i], dict(data[t][i])
                c = rng.choice(list(cols))
                new[c] = rng.choice(POOL[cols[c]])
                data[t][i] = new
                deltas[t] += [(old, -1), (new, 1)]
    return deltas


@pytest.mark.parametrize("old_sql,old_p,new_sql,new_p,n_changed", CHANGES)
@pytest.mark.parametrize("with_data_delta", [False, True])
def test_query_delta_equals_recomputation_with_the_new_definition(old_sql, old_p, new_sql, new_p, n_changed,
                                                                  with_data_delta):
    for seed in range(8):
        rng = random.Random(seed)
        data = {t: [rand_row(rng, cols) for _ in range(rng.randint(0, 7))] for t, cols in T.items()}
        old_root = compile_sql(old_sql, AFF)[0]
        old_eng = Engine(old_root, T, old_p)
        before = engine_bag(old_eng.full(data))
        states = old_eng.dump_states()
        old_eng.close()
        deltas = random_delta(rng, data) if with_data_delta else {}
        new_root = compile_sql(new_sql, AFF)[0]
        changed = definition_changes(old_root, new_root, old_p, new_p)
        assert len(changed) == n_changed
        eng = Engine(new_root, T, new_p)
        try:
            eng.load_states(states)
            d = eng.delta(deltas, redefined=changed, old_params=old_p)
            after = oracle(new_sql, data, T, new_p)
            assert engine_bag(eng.state[len(eng.ops) - 1]) == after, f"seed {seed}"
            expect = Counter(after)
            expect.subtract(before)
            assert {k: v for k, v in engine_bag(d).items() if v} == {k: v for k, v in expect.items() if v}, \
                f"seed {seed}"
        finally:
            eng.close()


def test_only_the_rows_entering_the_selection_are_emitted():
    """Raising the bound 1 -> 2 emits exactly the rows with x = 2 (no recomputation of the others)."""
    data = {"r": [{"k": f"k{i}", "g": "a", "x": i, "d": "1"} for i in range(5)], "s": []}
    sql = "SELECT k, x FROM r WHERE x <= CAST(:M AS INTEGER)"
    root = compile_sql(sql, AFF)[0]
    e0 = Engine(root, T, {"M": "1"})
    e0.full(data)
    states = e0.dump_states()
    e0.close()
    root2 = compile_sql(sql, AFF)[0]
    e = Engine(root2, T, {"M": "2"})
    e.load_states(states)
    d = e.delta({}, redefined=definition_changes(root, root2, {"M": "1"}, {"M": "2"}), old_params={"M": "1"})
    e.close()
    assert [(r, m) for r, m in d.rows()] == [(("k2", 2), 1)]


@pytest.mark.parametrize("old_sql,new_sql,old_p,new_p", [
    ("SELECT k, x * 2 AS y FROM r", "SELECT k, x * 3 AS y FROM r", {}, {}),            # projection
    ("SELECT k, x + :M AS y FROM r", "SELECT k, x + :M AS y FROM r", {"M": 1}, {"M": 2}),  # parameter in a projection
    ("SELECT k, x FROM r WHERE x > 1", "SELECT k, x FROM r", {}, {}),                   # selection removed
    ("SELECT k, x FROM r", "SELECT k, x FROM r WHERE x > 1", {}, {}),                   # selection added
    ("SELECT r.k, s.y FROM r JOIN s ON r.k = s.k", "SELECT r.k, s.y FROM r JOIN s ON r.g = s.k", {}, {}),  # join
    ("SELECT g, COUNT(*) AS n FROM r GROUP BY g", "SELECT g, SUM(x) AS n FROM r GROUP BY g", {}, {}),
    ("SELECT k, x FROM r WHERE x > 1", "SELECT k, x, g FROM r WHERE x > 1", {}, {}),     # output columns
])
def test_other_definition_changes_are_detected(old_sql, new_sql, old_p, new_p):
    with pytest.raises(Unsupported):
        definition_changes(compile_sql(old_sql, AFF)[0], compile_sql(new_sql, AFF)[0], old_p, new_p)
