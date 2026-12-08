"""CLE -> KOAN end to end on the structure mock (synthetic, anonymised students only; design §12).

Real definitions: cle_grades -> exercise_columns / final_grades (derived, TEST_ONLY formula) -> cle_to_koan (delta)
-> koan_grades (update_batch: fill the changed rows, "保存・登録内容チェック画面へ", 一時保存 once). The KOAN check
screen was surveyed (structure only); the confirmation after its save button was not observed: the mock asks
one (koan_confirm), and the save accepts it only if it speaks of 一時保存. Finalisation (確定) never happens.
"""
import pytest
from conftest import REAL_CONFIGS
from mock_real import RealMockServer, default_state

from dejima.executor import ApprovalError

HOSTS = ("https://www.cle.osaka-u.ac.jp", "https://koan.osaka-u.ac.jp")
MOCK_ONLY: dict = {}  # every KOAN selector used here is the surveyed real one (2026-12-07)

@pytest.fixture
def g(make_ws, tmp_path):
    st = default_state(12)
    st.koan_code = "000001"
    st.koan_rows = [(sid, name, "", "", False, False) for _, sid, name in st.students[:-1]]  # last one not in KOAN
    with RealMockServer(st) as srv:
        params = {"MATERIALS_ROOT": str(tmp_path / "m"), "CLE_COURSE_ID": st.course,
                  "LECTURE_TITLE_REGEX": r"^第(\d+)回 講義資料$", "LECTURE_FILE_REGEX": r"^第(\d+)回", "LECTURE_UP_TO": "4", "NEW_LECTURE_VISIBILITY": "VISIBLE",
                  "KOAN_YEAR": "2026", "KOAN_TIMETABLE_CODE": "000001", "KOAN_COURSE_ID": "2026:000001"}
        ws = make_ws(config_src=REAL_CONFIGS, selectors=REAL_CONFIGS / "selectors", params=params)
        for f in (ws.cfg / "selectors").glob("*.yaml"):
            t = f.read_text(encoding="utf-8")
            for h in HOSTS:
                t = t.replace(h, srv.base)
            f.write_text(t.replace("https://ou-idp.auth.osaka-u.ac.jp", srv.transit), encoding="utf-8")
        ws.reload()
        ws.site = st
        yield ws


def resolve(ws):
    ws.edit_yaml("flows/cle_to_koan.yaml", lambda d: d["policy"].update(production_enabled=True))


def koan(st):
    return {sid: (g, sv) for sid, _, g, sv, *_ in st.koan_rows}


def test_production_gate_refuses_to_write(g):
    g.edit_yaml("flows/cle_to_koan.yaml", lambda d: d["policy"].update(production_enabled=False))
    p = g.plan("cle_to_koan")
    assert len(p["ops"]) == 11
    with pytest.raises(ApprovalError):  # production gate (production_enabled: false)
        g.apply(p)
    assert g.site.koan_saves == 0


def test_batch_save_then_only_changed_students(g):
    resolve(g)
    st = g.site
    p = g.plan("cle_to_koan")
    assert len(p["ops"]) == 11 and all(o["kind"] == "update" for o in p["ops"])
    r = g.apply(p)
    assert r["status"] == "applied", [x.get("message") for x in r["results"]][:2]
    assert st.koan_saves == 1 and st.koan_finalize_pressed == 0          # one 一時保存 (temporary save) for the whole batch
    assert all("verified by readback (batch of 11)" in x["message"] for x in r["results"])
    before = koan(st)
    assert all(g_ and g_ == sv for g_, sv in before.values())            # every grade stored (as draft)
    assert g.plan("cle_to_koan")["status"] == "noop"
    u3, c1 = st.students[2][0], st.columns[0][0]
    st.cells[(u3, c1)] = ("0", "Dummy Person 3 の提出物 採点済")         # one regrade in CLE
    q = g.plan("cle_to_koan")
    assert [o["key"]["student_id"] for o in q["ops"]] == [st.students[2][1]]
    assert q["ivm"]["changed_rows"]["final_grades"] == 1
    assert g.apply(q)["status"] == "applied" and st.koan_saves == 2
    after = koan(st)
    changed = {sid for sid in after if after[sid] != before[sid]}
    assert changed == {st.students[2][1]}                                # nobody else touched


def test_a_conflicting_row_means_nothing_is_written(g):
    resolve(g)
    st = g.site
    p = g.plan("cle_to_koan")
    sid0 = st.koan_rows[0][0]
    st.koan_rows[0] = (sid0, st.koan_rows[0][1], "77", "77", False, False)  # entered by hand after the plan
    r = g.apply(p)
    assert r["status"] == "stopped"
    statuses = {x["status"] for x in r["results"]}
    assert statuses <= {"CONFLICT", "NOT_APPLIED"} and "CONFLICT" in statuses
    assert st.koan_saves == 0 and koan(st)[sid0] == ("77", "77")
    assert all(g_ == "" for s, (g_, _) in koan(st).items() if s != sid0)


def test_held_and_locked_students_are_never_written(g):
    resolve(g)
    st = g.site
    u2, c1 = st.students[1][0], st.columns[0][0]
    st.cells[(u2, c1)] = ("-", None)                                     # not graded -> held by final_grades
    sid4 = st.koan_rows[3][0]
    st.koan_rows[3] = (*st.koan_rows[3][:4], True, False)                # individually finalised in KOAN
    p = g.plan("cle_to_koan")
    held = {h["key"]["student_id"] for h in p["holds"]}
    assert {st.students[1][1], sid4} <= held
    assert g.apply(p)["status"] == "applied"
    k = koan(st)
    assert k[st.students[1][1]] == ("", "") and k[sid4] == ("", "") and st.koan_finalize_pressed == 0


def test_save_is_refused_unless_temporary_save_is_selected(g):
    resolve(g)
    st = g.site
    st.koan_default_method = "7"                                         # 確定 (finalize) preselected: never press save
    r = g.apply(g.plan("cle_to_koan"))
    assert r["status"] == "stopped"
    assert st.koan_saves == 0 and st.koan_finalize_pressed == 0
    assert all(g_ == "" for g_, _ in koan(st).values())


def test_an_unexpected_confirmation_is_cancelled(g):
    resolve(g)
    st = g.site
    st.koan_confirm = "成績を確定します。よろしいですか？"
    r = g.apply(g.plan("cle_to_koan"))
    assert r["status"] == "stopped"
    assert st.koan_saves == 0 and st.koan_finalize_pressed == 0


def test_switching_ivm_methods_proposes_no_write(g):
    """Saved under the partition method, then maintained algebraically: nothing to write, KOAN not read."""
    resolve(g)
    g.ivm = "partition"
    assert g.apply(g.plan("cle_to_koan"))["status"] == "applied"
    saves = g.site.koan_saves
    g.ivm = "algebraic"
    q = g.plan("cle_to_koan")
    assert q["status"] == "noop" and q["ops"] == [] and g.site.koan_saves == saves
    st = g.site
    st.cells[(st.students[2][0], st.columns[0][0])] = ("0", "Dummy Person 3 の提出物 採点済")
    r = g.plan("cle_to_koan")
    assert r["ivm"]["views"]["final_grades"] == "algebraic", r["ivm"]["stats"].get("final_grades")
    assert r["ivm"]["changed_rows"]["final_grades"] == 1
    assert [o["key"]["student_id"] for o in r["ops"]] == [st.students[2][1]]
