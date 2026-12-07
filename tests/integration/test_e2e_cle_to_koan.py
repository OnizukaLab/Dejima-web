"""Example B end-to-end: (mock) CLE gradebook -> (mock) KOAN with the TEST_ONLY formula.

Synthetic, anonymised students only. Covers: multiple assessments, ungraded,
not submitted, late grading, ID mismatch both ways, manual KOAN edit,
confirmed rows, missing gradebook page, decimal exactness and all gates.
"""
import pytest
from mock_sites import MockServer, MockState

from dejima.executor import ApprovalError
from dejima.planner import PlanStopped

GRADES = {
    "S001": {"A1": ("graded", "8"), "A2": ("graded", "9.5")},          # -> 17.5
    "S002": {"A1": ("graded", "7"), "A2": ("needs_grading", "")},      # hold (late grading later)
    "S003": {"A1": ("graded", "10"), "A2": ("not_submitted", "")},     # hold, never zeroed
    "S004": {"A1": ("graded", "0.1"), "A2": ("graded", "0.2")},        # -> 0.3 exactly
    "S005": {"A1": ("graded", "5"), "A2": ("graded", "5")},            # KOAN row confirmed -> not writable
    "S006": {"A1": ("graded", "6"), "A2": ("graded", "6")},            # not registered in KOAN
    "S008": {"A1": ("graded", "1"), "A2": ("graded", "1")},            # -> 2
}
KOAN = {
    "S001": {"grade": "", "status": "unregistered"},
    "S002": {"grade": "", "status": "unregistered"},
    "S003": {"grade": "", "status": "unregistered"},
    "S004": {"grade": "", "status": "unregistered"},
    "S005": {"grade": "S", "status": "confirmed"},
    "S007": {"grade": "", "status": "unregistered"},  # in KOAN, not in CLE
    "S008": {"grade": "", "status": "unregistered"},
}


@pytest.fixture
def koan(make_ws):
    st = MockState(course="_T1")
    st.grades = {k: dict(v) for k, v in GRADES.items()}
    st.koan = {k: dict(v) for k, v in KOAN.items()}
    st.grades_page_size = 3  # 7 students -> 3 pages
    with MockServer(st) as srv:
        ws = make_ws(params={"MOCK_BASE": srv.base, "CLE_COURSE_ID": "_T1",
                             "KOAN_COURSE_SCOPE": "TEST-SCOPE-2026", "KOAN_COURSE_ID": "TEST_ONLY"})
        ws.site = srv.state
        yield ws


def enable_production(ws):
    ws.edit_yaml("flows/cle_to_koan.yaml", lambda d: d["policy"].update(production_enabled=True))


def keys(items):
    return sorted(x["key"]["student_id"] for x in items)


def test_plan_classification(koan):
    p = koan.plan("cle_to_koan")
    assert p["status"] == "ready"
    ops = {o["key"]["student_id"]: o["after"]["grade"] for o in p["ops"]}
    assert ops == {"S001": "17.5", "S004": "0.3", "S008": "2"}
    holds = {h["key"]["student_id"]: h["reason"] for h in p["holds"]}
    assert set(holds) == {"S002", "S003", "S005", "S006"}
    assert "A2=needs_grading" in holds["S002"] and "A2=not_submitted" in holds["S003"]
    assert "not writable" in holds["S005"] and "insert not permitted" in holds["S006"]
    assert keys(p["unmanaged_target"]) == ["S007"]


def test_production_gate_blocks_shipped_config(koan):
    p = koan.plan("cle_to_koan")
    with pytest.raises(ApprovalError, match="production"):
        koan.apply(p)
    assert all(r["grade"] in ("", "S") for r in koan.site.koan.values())
    assert koan.site.koan_saves == 0


def test_apply_writes_only_approved_rows_and_never_finalizes(koan):
    enable_production(koan)
    p = koan.plan("cle_to_koan")
    r = koan.apply(p)
    assert r["status"] == "applied", r
    assert r["collateral_changes"] == []
    k = koan.site.koan
    assert (k["S001"]["grade"], k["S004"]["grade"], k["S008"]["grade"]) == ("17.5", "0.3", "2")
    assert k["S001"]["status"] == "draft"
    for sid in ("S002", "S003", "S007"):
        assert k[sid] == {"grade": "", "status": "unregistered"}  # held / unknown students untouched, not zeroed
    assert k["S005"] == {"grade": "S", "status": "confirmed"}
    assert koan.site.koan_finalize_pressed == 0
    assert koan.plan("cle_to_koan")["status"] == "noop"


def test_late_grading_produces_exactly_one_update(koan):
    enable_production(koan)
    koan.apply(koan.plan("cle_to_koan"))
    koan.site.grades["S002"]["A2"] = ("graded", "6")
    p = koan.plan("cle_to_koan")
    assert [(o["kind"], o["key"]["student_id"], o["after"]["grade"]) for o in p["ops"]] == [("update", "S002", "13")]
    assert koan.apply(p)["status"] == "applied"
    assert koan.site.koan["S002"]["grade"] == "13"


def test_regrade_updates_and_manual_koan_edit_is_kept(koan):
    enable_production(koan)
    koan.apply(koan.plan("cle_to_koan"))
    koan.site.koan["S001"]["grade"] = "18"     # teacher adjusted in KOAN by hand
    koan.site.grades["S004"]["A2"] = ("graded", "0.7")  # regrade in CLE
    p = koan.plan("cle_to_koan")
    assert [(o["key"]["student_id"], o["before"]["grade"], o["after"]["grade"]) for o in p["ops"]] == [("S004", "0.3", "0.8")]
    assert keys(p["kept"]) == ["S001"]
    koan.apply(p)
    assert koan.site.koan["S001"]["grade"] == "18"


def test_missing_gradebook_page_stops_planning(koan):
    koan.site.grades_drop_page = 2
    with pytest.raises(PlanStopped, match="incomplete"):
        koan.plan("cle_to_koan")


def test_existing_koan_value_without_baseline_is_adoption_conflict(koan):
    koan.site.koan["S001"] = {"grade": "17", "status": "draft"}
    p = koan.plan("cle_to_koan")
    assert p["status"] == "blocked"
    assert [(c["kind"], c["key"]["student_id"]) for c in p["conflicts"]] == [("initial_adoption", "S001")]


def test_wrong_koan_scope_stops(koan):
    koan.site.koan_scope = "OTHER-COURSE"
    with pytest.raises(PlanStopped, match="scope"):
        koan.plan("cle_to_koan")


def test_row_confirmed_between_plan_and_apply_is_not_written(koan):
    enable_production(koan)
    p = koan.plan("cle_to_koan")
    koan.site.koan["S001"]["status"] = "confirmed"
    r = koan.apply(p)
    assert r["status"] == "stopped"
    assert koan.site.koan["S001"]["grade"] == ""


def test_plan_allowed_but_apply_refused_when_only_write_is_blocked(koan):
    enable_production(koan)
    koan.edit_yaml("mock_selectors/koan.yaml", lambda d: d["locators"]["koan.grades.save_draft"].update(status="unresolved"))
    p = koan.plan("cle_to_koan")  # read side is resolved: dry-run works
    assert p["status"] == "ready"
    with pytest.raises(ApprovalError, match="not writable"):
        koan.apply(p)
    assert koan.site.koan_saves == 0
