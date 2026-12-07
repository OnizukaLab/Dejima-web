"""Incremental view maintenance (design §7) on fictional definitions only.

Oracle (§7.3): after every change of a random change sequence, the incrementally maintained
materialization equals a full recomputation. Also: affected partitions only, broadcast / undeclared
inputs recompute in full, parameter changes recompute in full, nothing changed -> nothing recomputed and
the target is not read, filesystem stat cache (no re-hash), API change log (cursor) with fallback.
"""
import json
import os
import random
from pathlib import Path

import pytest
import yaml
from conftest import FICTIONAL

from dejima.dsl import DSLError, load_project
from dejima.ivm import IncompleteView, Maintainer
from dejima.planner import attach_views

# base: scores(student, assessment, score) from CSV; derived: totals per student (aggregation, partition
# student), passed (selection over totals), and a non-local view (rank over all students)
SCORES = {"version": 1, "view": "scores", "schema": {"columns": {
    "student": {"type": "string", "nullable": False}, "assessment": {"type": "string", "nullable": False},
    "score": {"type": "decimal", "nullable": True}}, "primary_key": ["student", "assessment"]},
    "capabilities": ["read"], "scope": {"kind": "fixed", "id": "s"},
    "read": {"driver": "csv", "path": "${SCORES_CSV}"}}
EXAMS = {"version": 1, "view": "exams", "schema": {"columns": {
    "student": {"type": "string", "nullable": False}, "exam": {"type": "decimal", "nullable": True}},
    "primary_key": ["student"]}, "capabilities": ["read"], "scope": {"kind": "fixed", "id": "e"},
    "read": {"driver": "csv", "path": "${EXAMS_CSV}"}}
TOTALS = {"version": 1, "view": "totals", "schema": {"columns": {
    "student": {"type": "string", "nullable": False}, "total": {"type": "decimal", "nullable": True},
    "exam": {"type": "decimal", "nullable": True}, "n": {"type": "integer", "nullable": False}},
    "primary_key": ["student"]}, "capabilities": ["read"], "scope": {"kind": "fixed", "id": "t"},
    "read": {"driver": "view", "steps": [{"op": "read_view", "view": "scores", "into": "s"},
                                         {"op": "read_view", "view": "exams", "into": "e"}],
             "transform": {"sql": "SELECT s.student, dsum(s.score) AS total, e.exam, COUNT(*) AS n "
                                  "FROM s LEFT JOIN e ON e.student = s.student "
                                  "WHERE s.score IS NOT NULL GROUP BY s.student, e.exam"}},
    "incremental": {"partition_by": {"scores": "student", "exams": "student"}, "output": "student"}}
PASSED = {"version": 1, "view": "passed", "schema": {"columns": {
    "student": {"type": "string", "nullable": False}, "total": {"type": "decimal", "nullable": True}},
    "primary_key": ["student"]}, "capabilities": ["read"], "scope": {"kind": "fixed", "id": "p"},
    "read": {"driver": "view", "steps": [{"op": "read_view", "view": "totals", "into": "t"}],
             "transform": {"sql": "SELECT student, total FROM t WHERE dcmp(total, :PASS_MARK) >= 0"}},
    "incremental": {"partition_by": {"totals": "student"}, "output": "student"}}
MARKS = {"version": 1, "view": "marks", "schema": {"columns": {   # one row: the pass mark (broadcast input)
    "id": {"type": "string", "nullable": False}, "mark": {"type": "decimal", "nullable": False}},
    "primary_key": ["id"]}, "capabilities": ["read"], "scope": {"kind": "fixed", "id": "m"},
    "read": {"driver": "csv", "path": "${MARKS_CSV}"}}
GRADED = {"version": 1, "view": "graded", "schema": {"columns": {
    "student": {"type": "string", "nullable": False}, "ok": {"type": "integer", "nullable": False}},
    "primary_key": ["student"]}, "capabilities": ["read"], "scope": {"kind": "fixed", "id": "gr"},
    "read": {"driver": "view", "steps": [{"op": "read_view", "view": "totals", "into": "t"},
                                         {"op": "read_view", "view": "marks", "into": "m"}],
             "transform": {"sql": "SELECT t.student, CASE WHEN dcmp(t.total, m.mark) >= 0 THEN 1 ELSE 0 END AS ok "
                                  "FROM t JOIN m ON m.id = 'pass'"}},
    "incremental": {"partition_by": {"totals": "student", "marks": "*"}, "output": "student"}}
RANKED = {"version": 1, "view": "ranked", "schema": {"columns": {
    "student": {"type": "string", "nullable": False}, "better": {"type": "integer", "nullable": False}},
    "primary_key": ["student"]}, "capabilities": ["read"], "scope": {"kind": "fixed", "id": "r"},
    "read": {"driver": "view", "steps": [{"op": "read_view", "view": "totals", "into": "t"}],
             "transform": {"sql": "SELECT a.student, (SELECT COUNT(*) FROM t b WHERE dcmp(b.total, a.total) > 0) "
                                  "AS better FROM t a"}}}  # not partition local: no incremental declaration


def _dump(path, data):
    path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")


def write_csv(path, header, rows):
    path.write_text(header + "\n" + "".join(",".join(r) + "\n" for r in rows), encoding="utf-8")


@pytest.fixture
def g(make_ws, tmp_path):
    ws = make_ws(FICTIONAL, selectors=None, params={
        "CATALOG_CSV": str(tmp_path / "c.csv"), "LIBRARY_STORE": str(tmp_path / "l.json"), "LIBRARY_ID": "L1",
        "SCORES_CSV": str(tmp_path / "scores.csv"), "EXAMS_CSV": str(tmp_path / "exams.csv"), "PASS_MARK": "10",
        "MARKS_CSV": str(tmp_path / "marks.csv")})
    write_csv(tmp_path / "marks.csv", "id,mark", [("pass", "12")])
    for d in (SCORES, EXAMS, TOTALS, PASSED, RANKED, MARKS, GRADED):
        _dump(ws.cfg / "views" / f"{d['view']}.yaml", d)
    ws.reload()
    ws.scores, ws.exams = tmp_path / "scores.csv", tmp_path / "exams.csv"
    ws.ivm = "partition"  # these tests are about the declared partition method (§7.3); algebraic: test_algebraic.py
    return ws


def mt(ws, full=False):
    c = ws.ctx()
    attach_views(c, ws.proj, ws.gen)
    return Maintainer(ws.proj, ws.store, ws.gen, c, full=full), c


def full_rows(ws, name):
    """The oracle: the view computed from scratch in a separate state directory."""
    from dejima.store import Store

    d = ws.tmp / f"oracle-{random.random()}"
    d.mkdir()
    st = Store(d)
    try:
        with ws.ctx(ivm="full") as c:  # independent of any delta rule
            attach_views(c, ws.proj, ws.gen)
            return Maintainer(ws.proj, st, ws.gen, c).refresh(name).rows
    finally:
        st.close()


def test_random_changes_incremental_equals_full_recomputation(g):
    rnd = random.Random(7)
    students = [f"s{i:02d}" for i in range(12)]
    assessments = ["a1", "a2", "a3"]
    scores = {(s, a): str(rnd.randint(0, 9)) for s in students for a in assessments}
    exams = {s: str(rnd.randint(0, 50)) for s in students[:8]}
    modes = []
    for step in range(25):
        if step:
            k = rnd.choice(["score", "score", "drop", "add", "exam", "param", "mark"])
            if k == "score":
                scores[rnd.choice(sorted(scores))] = str(rnd.randint(0, 9))
            elif k == "drop" and scores:
                scores.pop(rnd.choice(sorted(scores)))
            elif k == "add":
                scores[(f"s{rnd.randint(0, 15):02d}", rnd.choice(assessments))] = str(rnd.randint(0, 9))
            elif k == "exam":
                exams[rnd.choice(students)] = str(rnd.randint(0, 50))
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
            modes.append((m.done["totals"].mode, m.done["passed"].mode, m.done["ranked"].mode,
                          len(m.done["totals"].changed), m.done["graded"].mode))
            for v in ("totals", "passed", "ranked", "graded"):
                assert m.check(v) == [], (step, v)
        for v in ("totals", "passed", "ranked", "graded"):
            assert m.done[v].rows == full_rows(g, v), (step, v)
    assert modes[0][:3] == ("full", "full", "full")
    assert any(t == "incremental" for t, *_ in modes[1:])          # affected partitions only
    assert all(r in ("full", "none") for _, _, r, _, _ in modes)  # non-local view: full or nothing
    assert {gm for *_, gm in modes[1:]} >= {"incremental", "full"}  # broadcast input: given whole / full


def test_only_affected_partitions_are_recomputed(g):
    write_csv(g.scores, "student,assessment,score", [(f"s{i}", "a1", "5") for i in range(50)])
    write_csv(g.exams, "student,exam", [])
    m, c = mt(g)
    with c:
        m.refresh("passed")
    write_csv(g.scores, "student,assessment,score", [(f"s{i}", "a1", "5" if i else "6") for i in range(50)])
    m, c = mt(g)
    with c:
        r = m.refresh("totals")
        assert r.mode == "incremental" and r.changed == {'{"student": "s0"}'}
        assert m.check("totals") == []
    m, c = mt(g)  # passed did not see that delta (totals was refreshed alone): full, never stale
    with c:
        assert m.refresh("passed").mode == "full" and m.done["totals"].mode == "none"
    m, c = mt(g)  # nothing changed: nothing recomputed
    with c:
        assert m.refresh("passed").mode == "none" and m.done["totals"].mode == "none"


def test_wrong_partition_declaration_is_detected(g):
    bad = json.loads(json.dumps(TOTALS))
    bad["read"]["transform"]["sql"] = "SELECT 'all' AS student, dsum(score) AS total, NULL AS exam, COUNT(*) AS n FROM s"
    _dump(g.cfg / "views" / "totals.yaml", bad)
    g.reload()
    write_csv(g.scores, "student,assessment,score", [("s1", "a1", "1"), ("s2", "a1", "2")])
    write_csv(g.exams, "student,exam", [])
    m, c = mt(g)
    with c:
        m.refresh("totals")
    write_csv(g.scores, "student,assessment,score", [("s1", "a1", "3"), ("s2", "a1", "2")])
    m, c = mt(g)
    with c, pytest.raises(IncompleteView, match="partition_by is wrong"):
        m.refresh("totals")


def test_incremental_definitions_are_checked(g):
    bad = json.loads(json.dumps(TOTALS))
    bad["incremental"]["partition_by"] = {"scores": "student"}
    _dump(g.cfg / "views" / "totals.yaml", bad)
    with pytest.raises(DSLError, match="no partition declared for source"):
        load_project(g.cfg)
    bad["incremental"]["partition_by"] = {"scores": "nope", "exams": "student"}
    _dump(g.cfg / "views" / "totals.yaml", bad)
    with pytest.raises(DSLError, match="column 'nope' not in view 'scores'"):
        load_project(g.cfg)
    s = json.loads(json.dumps(SCORES))
    s["read"]["delta"] = {"method": "notify"}
    _dump(g.cfg / "views" / "totals.yaml", TOTALS)
    _dump(g.cfg / "views" / "scores.yaml", s)
    with pytest.raises(DSLError, match="not implemented"):
        load_project(g.cfg)


# ------------------------------------------------------------------ flows: pending keys, no target read
def lib_ws(make_ws, tmp_path, incremental=True):
    csv = tmp_path / "catalog.csv"
    store = tmp_path / "library.json"
    write_csv(csv, "isbn,title,price", [(f"{i:04d}", f"T{i}", str(i)) for i in range(1, 21)])
    store.write_text(json.dumps({"books": []}), encoding="utf-8")
    ws = make_ws(FICTIONAL, selectors=None, params={"CATALOG_CSV": str(csv), "LIBRARY_STORE": str(store), "LIBRARY_ID": "L1"})

    def fn(d):
        d["policy"]["propagation"] = "delta"
        if incremental:
            d["mapping"]["incremental"] = {"partition_by": {"book_catalog": "isbn"}, "output": "isbn"}
    ws.edit_yaml("flows/catalog_to_library.yaml", fn)
    ws.csv, ws.lib = csv, store
    ws.ivm = "partition"
    return ws


def test_nothing_pending_means_the_target_is_not_read(make_ws, tmp_path):
    ws = lib_ws(make_ws, tmp_path)
    p = ws.plan("catalog_to_library")
    assert len(p["ops"]) == 20 and p["target_read"] and p["ivm"]["flow"] == "full"
    assert ws.apply(p)["status"] == "applied"
    q = ws.plan("catalog_to_library")
    assert q["status"] == "noop" and not q["target_read"] and q["ivm"]["flow"] == "none"
    rows = [(f"{i:04d}", f"T{i}" + ("!" if i == 7 else ""), str(i)) for i in range(1, 21)]
    write_csv(ws.csv, "isbn,title,price", rows)
    q = ws.plan("catalog_to_library")
    assert q["ivm"]["flow"] == "incremental" and q["delta"]["changed"] == [{"isbn": "0007"}]
    assert [(o["kind"], o["key"]) for o in q["ops"]] == [("update", {"isbn": "0007"})]


def test_held_or_conflicting_keys_stay_pending(make_ws, tmp_path):
    ws = lib_ws(make_ws, tmp_path)
    ws.apply(ws.plan("catalog_to_library"))
    data = json.loads(ws.lib.read_text(encoding="utf-8"))
    data["books"][2]["title"] = "edited by hand"  # 0003
    ws.lib.write_text(json.dumps(data), encoding="utf-8")
    rows = [(f"{i:04d}", f"T{i}" + ("!" if i == 3 else ""), str(i)) for i in range(1, 21)]
    write_csv(ws.csv, "isbn,title,price", rows)
    q = ws.plan("catalog_to_library")
    assert [(c["kind"], c["key"]) for c in q["conflicts"]] == [("concurrent", {"isbn": "0003"})]
    q = ws.plan("catalog_to_library")  # no new source change, but 0003 is still pending: reported again
    assert q["ivm"]["flow"] == "none" and [c["key"] for c in q["conflicts"]] == [{"isbn": "0003"}]


def test_pending_equals_full_comparison_over_random_changes(make_ws, tmp_path):
    ws = lib_ws(make_ws, tmp_path)
    ws.apply(ws.plan("catalog_to_library"))
    rnd = random.Random(3)
    cat = {f"{i:04d}": (f"T{i}", str(i)) for i in range(1, 21)}
    for _ in range(10):
        k = rnd.choice(sorted(cat))
        cat[k] = (cat[k][0] + "~", cat[k][1])
        if rnd.random() < 0.3:
            cat[f"{rnd.randint(21, 40):04d}"] = ("new", "1")
        write_csv(ws.csv, "isbn,title,price", [(i, t, p) for i, (t, p) in sorted(cat.items())])
        q = ws.plan("catalog_to_library")
        # oracle: the keys whose desired row differs from the library (everything is applied each round)
        lib = {b["isbn"]: b for b in json.loads(ws.lib.read_text(encoding="utf-8"))["books"]}
        want = sorted(i for i, (t, p) in cat.items() if i not in lib or lib[i]["title"] != t)
        assert sorted(o["key"]["isbn"] for o in q["ops"]) == want
        assert ws.apply(q)["status"] in ("applied", "noop") or not q["ops"]


# ------------------------------------------------------------------ base view delta acquisition
FILES = {"version": 1, "view": "files", "schema": {"columns": {
    "relative_path": {"type": "string", "nullable": False}, "sha256": {"type": "sha256", "nullable": False}},
    "primary_key": ["relative_path"]}, "capabilities": ["read"], "scope": {"kind": "fixed", "id": "f"},
    "read": {"driver": "filesystem", "root": "${FILES_ROOT}", "include": ["*.pdf"],
             "emit": {"relative_path": {"from": "relative_path"}, "sha256": {"from": "sha256"}},
             "delta": {"method": "stat"}}}


def test_stat_cache_hashes_only_new_or_changed_files(g, tmp_path):
    root = tmp_path / "files"
    root.mkdir()
    for i in range(30):
        (root / f"{i:02d}.pdf").write_bytes(b"x" * i)
    g.params["FILES_ROOT"] = str(root)
    _dump(g.cfg / "views" / "files.yaml", FILES)
    g.reload()
    m, c = mt(g)
    with c:
        r = m.refresh("files")
    assert r.stats == {"hashed": 30, "reused": 0} and len(r.changed) == 30
    m, c = mt(g)
    with c:
        r = m.refresh("files")
    assert r.stats == {"hashed": 0, "reused": 30} and r.changed == set()
    (root / "05.pdf").write_bytes(b"changed")
    (root / "30.pdf").write_bytes(b"new")
    os.remove(root / "07.pdf")
    m, c = mt(g)
    with c:
        r = m.refresh("files")
    assert r.stats == {"hashed": 2, "reused": 28}
    assert r.changed == {'{"relative_path": "05.pdf"}', '{"relative_path": "30.pdf"}', '{"relative_path": "07.pdf"}'}
    m, c = mt(g, full=True)  # --full: every file hashed again
    with c:
        assert m.refresh("files").stats["hashed"] == 30


LOGGED = {"version": 1, "view": "logged", "schema": {"columns": {
    "id": {"type": "string", "nullable": False}, "v": {"type": "string", "nullable": True}},
    "primary_key": ["id"]}, "capabilities": ["read"], "scope": {"kind": "fixed", "id": "x"},
    "read": {"driver": "mock", "steps": [{"op": "mock_select", "app": "${LOG_STORE}", "table": "t", "into": "rows"}],
             "delta": {"method": "changes", "source": {"op": "mock_changes", "app": "${LOG_STORE}", "table": "t"}}}}


def test_change_log_cursor_and_fallback(g, tmp_path):
    store = tmp_path / "log.json"
    data = {"t": [{"id": "1", "v": "a"}, {"id": "2", "v": "b"}], "_changes": {"t": [{"seq": 1, "op": "upsert", "row": {"id": "1", "v": "a"}},
                                                                                   {"seq": 2, "op": "upsert", "row": {"id": "2", "v": "b"}}]}}
    store.write_text(json.dumps(data), encoding="utf-8")
    g.params["LOG_STORE"] = str(store)
    _dump(g.cfg / "views" / "logged.yaml", LOGGED)
    g.reload()
    m, c = mt(g)
    with c:
        assert m.refresh("logged").mode == "read"  # first time: full read, cursor = head
    data["t"] = [{"id": "1", "v": "A"}, {"id": "3", "v": "c"}]
    data["_changes"]["t"] += [{"seq": 3, "op": "upsert", "row": {"id": "1", "v": "A"}},
                              {"seq": 4, "op": "delete", "row": {"id": "2"}},
                              {"seq": 5, "op": "upsert", "row": {"id": "3", "v": "c"}}]
    store.write_text(json.dumps(data), encoding="utf-8")
    m, c = mt(g)
    with c:
        r = m.refresh("logged")
    assert r.mode == "changes" and r.stats == {"changes": 3}
    assert {json.loads(k)["id"]: (v or {}).get("v") for k, v in r.old.items()} == {"1": "a", "2": "b", "3": None}
    assert sorted((x["id"], x["v"]) for x in r.rows.values()) == [("1", "A"), ("3", "c")]
    data["_changes"]["t"] = [{"seq": 9, "op": "upsert", "row": {"id": "3", "v": "c"}}]  # log truncated
    data["t"].append({"id": "4", "v": "d"})
    store.write_text(json.dumps(data), encoding="utf-8")
    m, c = mt(g)
    with c:
        r = m.refresh("logged")
    assert r.mode == "read" and r.changed == {'{"id": "4"}'}  # snapshot fallback, still a delta downstream


# ------------------------------------------------------------------ deltas are never consumed by someone else
COUNTS = {"version": 1, "view": "counts", "schema": {"columns": {   # a second consumer of scores
    "student": {"type": "string", "nullable": False}, "n": {"type": "integer", "nullable": False}},
    "primary_key": ["student"]}, "capabilities": ["read"], "scope": {"kind": "fixed", "id": "c"},
    "read": {"driver": "view", "steps": [{"op": "read_view", "view": "scores", "into": "s"}],
             "transform": {"sql": "SELECT student, COUNT(*) AS n FROM s GROUP BY student"}},
    "incremental": {"partition_by": {"scores": "student"}, "output": "student"}}


def _scores(g, rows):
    write_csv(g.scores, "student,assessment,score", rows)
    write_csv(g.exams, "student,exam", [])


def test_a_source_refreshed_alone_does_not_swallow_the_consumers_delta(g):
    _scores(g, [("s1", "a1", "1"), ("s2", "a1", "2")])
    m, c = mt(g)
    with c:
        m.refresh("passed")
    _scores(g, [("s1", "a1", "11"), ("s2", "a1", "2"), ("s3", "a1", "30")])
    m, c = mt(g)
    with c:
        assert m.refresh("scores").changed  # e.g. `dejima refresh --view scores` or ivm-check on the base
    m, c = mt(g)
    with c:
        r = m.refresh("passed")
    assert m.done["totals"].mode == "full" and r.rows == full_rows(g, "passed")
    assert {json.loads(k)["student"] for k in r.rows} == {"s1", "s3"}


def test_two_consumers_of_one_source_both_see_the_change(g):
    _dump(g.cfg / "views" / "counts.yaml", COUNTS)
    g.reload()
    _scores(g, [("s1", "a1", "1")])
    m, c = mt(g)
    with c:
        m.refresh("totals")
        m.refresh("counts")
    _scores(g, [("s1", "a1", "1"), ("s1", "a2", "4"), ("s2", "a1", "5")])
    m, c = mt(g)
    with c:
        m.refresh("totals")  # consumes the delta of scores
    m, c = mt(g)
    with c:
        r = m.refresh("counts")
    assert r.rows == full_rows(g, "counts") and len(r.rows) == 2


def test_a_failure_after_the_source_was_saved_is_recovered(g, monkeypatch):
    _scores(g, [("s1", "a1", "1"), ("s2", "a1", "2")])
    m, c = mt(g)
    with c:
        m.refresh("totals")
    _scores(g, [("s1", "a1", "7"), ("s2", "a1", "2")])
    m, c = mt(g)
    boom = {"n": 1}
    real = Maintainer._eval_derived

    def flaky(self, a, inputs):
        if boom["n"]:
            boom["n"] -= 1
            raise RuntimeError("crash while computing the derived view")
        return real(self, a, inputs)

    monkeypatch.setattr(Maintainer, "_eval_derived", flaky)
    with c, pytest.raises(RuntimeError):
        m.refresh("totals")  # scores already saved with its new rows
    m, c = mt(g)
    with c:
        r = m.refresh("totals")
    assert r.mode == "full" and r.rows == full_rows(g, "totals")


def test_refresh_alone_then_plan_still_propagates(make_ws, tmp_path):
    ws = lib_ws(make_ws, tmp_path)
    ws.apply(ws.plan("catalog_to_library"))
    rows = [(f"{i:04d}", f"T{i}" + ("!" if i == 5 else ""), str(i)) for i in range(1, 21)]
    write_csv(ws.csv, "isbn,title,price", rows)
    m, c = mt(ws)
    with c:
        assert m.refresh("book_catalog").changed
    q = ws.plan("catalog_to_library")
    assert q["ivm"]["flow"] == "full" and [o["key"] for o in q["ops"]] == [{"isbn": "0005"}]


def test_error_messages_carry_no_key_values(g):
    bad = json.loads(json.dumps(TOTALS))
    bad["read"]["transform"]["sql"] = "SELECT 'zz-secret' AS student, 1 AS total, NULL AS exam, 1 AS n FROM s"
    _dump(g.cfg / "views" / "totals.yaml", bad)
    g.reload()
    _scores(g, [("s1", "a1", "1")])
    m, c = mt(g)
    with c:
        m.refresh("totals")
    _scores(g, [("s1", "a1", "2")])
    m, c = mt(g)
    with c, pytest.raises(IncompleteView) as e:
        m.refresh("totals")
    assert "zz-secret" not in str(e.value) and "s1" not in str(e.value)
