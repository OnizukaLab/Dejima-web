"""Algebraic IVM integrated in the maintainer (design §7.3a), on fictional definitions.

No partition declarations are used: the delta rules are derived from the SQL. Oracle: after every random
change the maintained views equal a full recomputation (ivm=full, run_select over the materialized inputs).
"""
import json
import random
from pathlib import Path

import pytest
from test_ivm import EXAMS, GRADED, MARKS, PASSED, RANKED, SCORES, TOTALS, _dump, full_rows, lib_ws, write_csv

from dejima.ivm import Maintainer
from dejima.planner import attach_views

VIEWS = ("totals", "passed", "ranked", "graded")


@pytest.fixture
def g(make_ws, tmp_path):
    from conftest import FICTIONAL

    ws = make_ws(FICTIONAL, selectors=None, params={
        "CATALOG_CSV": str(tmp_path / "c.csv"), "LIBRARY_STORE": str(tmp_path / "l.json"), "LIBRARY_ID": "L1",
        "SCORES_CSV": str(tmp_path / "scores.csv"), "EXAMS_CSV": str(tmp_path / "exams.csv"), "PASS_MARK": "10",
        "MARKS_CSV": str(tmp_path / "marks.csv")})
    write_csv(tmp_path / "marks.csv", "id,mark", [("pass", "12")])
    for d in (SCORES, EXAMS, TOTALS, PASSED, RANKED, MARKS, GRADED):
        d = json.loads(json.dumps(d))
        d.pop("incremental", None)  # nothing declared: the algebra is derived from the SQL
        _dump(ws.cfg / "views" / f"{d['view']}.yaml", d)
    ws.reload()
    ws.scores, ws.exams = tmp_path / "scores.csv", tmp_path / "exams.csv"
    return ws


def mt(ws, full=False, ivm=None):
    c = ws.ctx(**({"ivm": ivm} if ivm else {}))
    attach_views(c, ws.proj, ws.gen)
    return Maintainer(ws.proj, ws.store, ws.gen, c, full=full), c


def test_random_changes_algebraic_equals_full_recomputation(g):
    rnd = random.Random(11)
    students = [f"s{i:02d}" for i in range(12)]
    assessments = ["a1", "a2", "a3"]
    scores = {(s, a): str(rnd.randint(0, 9)) for s in students for a in assessments}
    exams = {s: str(rnd.randint(0, 50)) for s in students[:8]}
    modes = []
    for step in range(30):
        if step:
            k = rnd.choice(["score", "score", "drop", "add", "exam", "dropexam", "param", "mark"])
            if k == "score":
                scores[rnd.choice(sorted(scores))] = rnd.choice([str(rnd.randint(0, 9)), ""])
            elif k == "drop" and scores:
                scores.pop(rnd.choice(sorted(scores)))
            elif k == "add":
                scores[(f"s{rnd.randint(0, 15):02d}", rnd.choice(assessments))] = str(rnd.randint(0, 9))
            elif k == "exam":
                exams[rnd.choice(students)] = str(rnd.randint(0, 50))
            elif k == "dropexam" and exams:
                exams.pop(rnd.choice(sorted(exams)))
            elif k == "mark":
                write_csv(Path(g.params["MARKS_CSV"]), "id,mark", [("pass", str(rnd.randint(5, 20)))])
            else:
                g.params["PASS_MARK"] = str(rnd.randint(5, 20))
        write_csv(g.scores, "student,assessment,score", [(s, a, v) for (s, a), v in sorted(scores.items())])
        write_csv(g.exams, "student,exam", sorted(exams.items()))
        m, c = mt(g)
        with c:
            for v in ("passed", "ranked", "graded"):
                m.refresh(v)
            modes.append({v: m.done[v].mode for v in VIEWS})
            for v in VIEWS:
                assert m.check(v) == [], (step, v)
        for v in VIEWS:
            assert m.done[v].rows == full_rows(g, v), (step, v)
    later = modes[1:]
    for v in ("totals", "passed", "graded"):  # join, aggregation, selection, broadcast join: by delta rules
        assert any(md[v] == "algebraic" for md in later), v
        assert all(md[v] in ("algebraic", "none", "full") for md in later)
    # a parameter change rebuilds (state hash); everything else is propagated as deltas
    assert sum(md["totals"] == "algebraic" for md in later) >= 10
    # ranked uses a non-equality correlated subquery: detected, recomputed by the fallback
    assert all(md["ranked"] in ("full", "none") for md in modes)


def test_ranked_fallback_reason_is_recorded(g):
    write_csv(g.scores, "student,assessment,score", [("s1", "a1", "1")])
    write_csv(g.exams, "student,exam", [])
    m, c = mt(g)
    with c:
        r = m.refresh("ranked")
    assert "Unsupported" in r.stats["algebraic_fallback"] and "correlat" in r.stats["algebraic_fallback"]


def test_chain_propagates_only_the_producers_delta(g):
    rows = [(f"s{i:02d}", a, "5") for i in range(40) for a in ("a1", "a2")]
    write_csv(g.scores, "student,assessment,score", rows)
    write_csv(g.exams, "student,exam", [])
    m, c = mt(g)
    with c:
        m.refresh("passed")
    rows[0] = ("s00", "a1", "9")
    write_csv(g.scores, "student,assessment,score", rows)
    m, c = mt(g)
    with c:
        p = m.refresh("passed")
        t = m.done["totals"]
    assert t.mode == "algebraic" and t.stats["delta_in"] == 2 and t.changed == {'{"student": "s00"}'}
    assert p.mode == "algebraic" and p.stats["delta_in"] == 2  # -old total, +new total of s00 only
    assert p.rows == full_rows(g, "passed")


def test_switching_methods_needs_no_delta(g):
    write_csv(g.scores, "student,assessment,score", [(f"s{i}", "a1", str(i)) for i in range(20)])
    write_csv(g.exams, "student,exam", [("s1", "3")])
    m, c = mt(g, ivm="partition")
    with c:
        for v in ("passed", "graded"):
            m.refresh(v)
    m, c = mt(g)  # algebraic: no operator states yet -> built from scratch, the result is unchanged
    with c:
        for v in ("passed", "graded"):
            r = m.refresh(v)
            assert r.mode == "full" and r.changed == set()
    m, c = mt(g)
    with c:
        assert m.refresh("passed").mode == "none"


def test_corrupted_operator_state_is_rebuilt(g):
    write_csv(g.scores, "student,assessment,score", [("s1", "a1", "1"), ("s2", "a1", "2")])
    write_csv(g.exams, "student,exam", [])
    m, c = mt(g)
    with c:
        m.refresh("totals")
    g.store.con.execute("UPDATE ivm_state SET zset_json='[]' WHERE view_id='totals'")  # lost states
    write_csv(g.scores, "student,assessment,score", [("s1", "a1", "4"), ("s2", "a1", "2")])
    m, c = mt(g)
    with c:
        r = m.refresh("totals")
    assert r.rows == full_rows(g, "totals")
    assert r.mode == "full" or "algebraic_fallback" in r.stats  # never a wrong delta


def test_flow_mapping_is_maintained_algebraically(make_ws, tmp_path):
    ws = lib_ws(make_ws, tmp_path, incremental=False)
    ws.ivm = "algebraic"
    p = ws.plan("catalog_to_library")
    assert len(p["ops"]) == 20 and p["ivm"]["flow"] == "full"
    ws.apply(p)
    q = ws.plan("catalog_to_library")
    assert q["status"] == "noop" and q["ivm"]["flow"] == "none" and not q["target_read"]
    rows = [(f"{i:04d}", f"T{i}" + ("!" if i == 7 else ""), str(i)) for i in range(1, 21) if i != 3]
    write_csv(ws.csv, "isbn,title,price", rows)
    q = ws.plan("catalog_to_library")
    assert q["ivm"]["flow"] == "algebraic"
    assert q["delta"]["changed"] == [{"isbn": "0007"}] and q["delta"]["removed"] == [{"isbn": "0003"}]


def test_scalar_subquery_returning_two_rows_falls_back_for_that_refresh(g):
    top = {"version": 1, "view": "top", "schema": {"columns": {
        "student": {"type": "string", "nullable": False}, "top": {"type": "string", "nullable": True}},
        "primary_key": ["student"]}, "capabilities": ["read"], "scope": {"kind": "fixed", "id": "tp"},
        "read": {"driver": "view", "steps": [{"op": "read_view", "view": "totals", "into": "t"}],
                 "transform": {"sql": "SELECT student, (SELECT z.student FROM t z WHERE dcmp(z.total, '9') = 0) "
                                      "AS top FROM t"}}}
    _dump(g.cfg / "views" / "top.yaml", top)
    g.reload()
    write_csv(g.exams, "student,exam", [])
    seq = [[("s1", "a1", "9"), ("s2", "a1", "1")],   # one row with total 9
           [("s1", "a1", "9"), ("s2", "a1", "2")],   # delta
           [("s1", "a1", "9"), ("s2", "a1", "9")],   # two rows: NeedFull -> fallback
           [("s1", "a1", "9"), ("s2", "a1", "3")],   # rebuilt (no states saved by the fallback)
           [("s1", "a1", "9"), ("s2", "a1", "4")]]   # delta again
    modes = []
    for rows in seq:
        write_csv(g.scores, "student,assessment,score", rows)
        m, c = mt(g)
        with c:
            r = m.refresh("top")
        modes.append((r.mode, "NeedFull" in (r.stats or {}).get("algebraic_fallback", "")))
        assert r.rows == full_rows(g, "top")
    assert modes == [("full", False), ("algebraic", False), ("full", True), ("full", False), ("algebraic", False)]
