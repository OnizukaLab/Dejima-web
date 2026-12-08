"""The real view definitions (configs/) against mocks of the *surveyed* CLE / KOAN structures.

Only the hosts are rewritten (real origins -> local mock); views, flows and manifests are the
shipped ones. Synthetic data only.
"""
import json
import os
from pathlib import Path

import pytest
from conftest import REAL_CONFIGS
from mock_real import RealMockServer, default_state

from dejima.adapter import ReadFailure, ScopeMismatch
from dejima.cli import main
from dejima.compiler import load_adapter
from dejima.executor import ApprovalError  # noqa: F401
from dejima.planner import PlanStopped, attach_views, init_delta

HOSTS = ("https://www.cle.osaka-u.ac.jp", "https://koan.osaka-u.ac.jp")


def make_files(root, names):
    root.mkdir(parents=True, exist_ok=True)
    for n in names:
        (root / n).write_bytes(("content of " + n).encode("utf-8"))
    return root


@pytest.fixture
def real(make_ws, tmp_path):
    st = default_state(30)
    st.koan_code = "000001"
    st.koan_rows = [(sid, name, "", "", False, False) for _, sid, name in st.students[:-1]]  # last one not in KOAN
    st.koan_rows.append(("00X99999", "Dummy Extra", "", "", False, False))  # in KOAN only
    with RealMockServer(st) as srv:
        params = {
            "MATERIALS_ROOT": str(tmp_path / "materials"),
            "CLE_COURSE_ID": st.course,
            "LECTURE_TITLE_REGEX": r"^第(\d+)回 講義資料$",
            "KOAN_YEAR": "2026", "KOAN_TIMETABLE_CODE": "000001", "KOAN_COURSE_ID": "2026:000001",
            "LECTURE_FILE_REGEX": r"^第(\d+)回", "LECTURE_UP_TO": "4", "NEW_LECTURE_VISIBILITY": "VISIBLE",
        }
        ws = make_ws(config_src=REAL_CONFIGS, selectors=REAL_CONFIGS / "selectors", params=params)
        for f in (ws.cfg / "selectors").glob("*.yaml"):
            t = f.read_text(encoding="utf-8")
            for h in HOSTS:
                t = t.replace(h, srv.base)
            t = t.replace("https://ou-idp.auth.osaka-u.ac.jp", srv.transit)
            f.write_text(t, encoding="utf-8")
        ws.reload()
        ws.site = st
        ws.srv = srv
        yield ws


def pull(ws, view):
    with ws.ctx() as c:
        return load_adapter(ws.proj, view, ws.gen).read(c)


# ------------------------------------------------------------------ CLE materials
def test_outline_load_more_and_lecture_documents(real):
    s = pull(real, "cle_lectures")
    assert s.complete, s.diagnostics
    assert sorted((r["lecture_no"], r["document_id"]) for r in s.rows) == [
        (1, "_201_1"), (2, "_202_1"), (3, "_203_1"), (4, "_204_1")]  # folder / assessments / info doc excluded


def test_file_blocks_inside_documents(real):
    s = pull(real, "cle_materials")
    assert s.complete and s.rows == ()  # nothing bound yet
    got = sorted((u["lecture_no"], u["filename"], u["block_id"]) for u in s.unmanaged)
    assert got == [(1, "第1回：1-2章.pdf", "bbml-editor-id_aaaa-1"), (2, "第2回：2-3章.pdf", "bbml-editor-id_aaaa-2"),
                   (4, "extra.pdf", "bbml-editor-id_aaaa-5"), (4, "第4回：4章.pdf", "bbml-editor-id_aaaa-4")]


def test_late_rendering_outline_and_documents_are_read_completely(real):
    real.site.stagger = True
    s = pull(real, "cle_materials")
    assert s.complete, s.diagnostics
    assert len(s.unmanaged) == 4  # incl. the 2nd block of _204_1 that arrives 1.4 s after the panel
    assert len(pull(real, "cle_lectures").rows) == 4  # "load more" shown late / hidden while loading



def test_load_more_covered_by_add_content_overlay(real):
    # observed after login: a hover-only "add content" button lies over the load button.
    # A pointer click would hit it (or time out); dispatch delivers the click to the load button only.
    real.site.overlay = True
    s = pull(real, "cle_lectures")
    assert s.complete and len(s.rows) == 4
    assert real.site.overlay_clicks == 0
    real.edit_yaml("selectors/cle.yaml", lambda d: d["tables"]["cle.outline.items"]["pagination"].update(click="pointer"))
    with pytest.raises(ReadFailure, match="intercepts pointer events"):
        pull(real, "cle_lectures")
    assert real.site.overlay_clicks == 0


def test_item_with_release_conditions_has_an_extra_link(real):
    real.site.conditional = {"_203_1", "_301_1"}  # observed: a conditionalRelease link inside the item row
    s = pull(real, "cle_lectures")
    assert s.complete and len(s.rows) == 4


def test_real_title_form_and_unmatched_title_pattern(real):
    real.site.outline = [(c, k, t.replace("第", "").replace("回", ""), v) for c, k, t, v in real.site.outline]
    real.params["LECTURE_TITLE_REGEX"] = r"^(?:第)?(\d+)(?:回)? 講義資料$"  # the shipped default
    s = pull(real, "cle_lectures")
    assert s.complete and sorted(r["lecture_no"] for r in s.rows) == [1, 2, 3, 4]
    real.params["LECTURE_TITLE_REGEX"] = r"^第(\d+)回 講義資料$"  # matches nothing: must not read as "no lectures"
    s = pull(real, "cle_lectures")
    assert not s.complete and any("LECTURE_TITLE_REGEX" in d for d in s.diagnostics)

def test_login_redirect_stops_unless_interactive_login(real):
    real.site.require_login = True
    with pytest.raises(ScopeMismatch):  # landed on the login page: never read as data
        pull(real, "cle_lectures")
    with real.ctx(login_wait_s=20) as c:  # --login: wait for the manual login, then read
        s = load_adapter(real.proj, "cle_lectures", real.gen).read(c)
    assert s.complete and len(s.rows) == 4


def test_fs_to_cle_publishes_only_the_increment(real, tmp_path):
    """Base view (all lectures) -> derived view (lectures <= LECTURE_UP_TO, newest PDF) -> CLE lecture
    documents, propagated incrementally: raising the bound adds exactly one lecture document."""
    root = make_files(tmp_path / "materials", ["第1回：1-2章.pdf", "第1回：1-2章.pptx", "第2回：2-3章.pdf",
                                               "第3回：3章.pdf", "第4回：4章.pdf", "第4回：4章v2.pdf",
                                               "第5回：5章.pdf", "演習一覧.pdf"])
    os.utime(root / "第4回：4章.pdf", (1_700_000_000, 1_700_000_000))  # v2 is the newer one
    real.site.documents["_204_1"] = [("bbml-editor-id_aaaa-4", "第4回：4章v2.pdf")]
    real.params.update(LECTURE_UP_TO="4", LECTURE_TITLE_REGEX=r"^(?:第)?(\d+)(?:回)? 講義資料$")
    with real.ctx() as c:
        attach_views(c, real.proj, real.gen)
        pub = load_adapter(real.proj, "published_materials", real.gen).read(c)
    assert {r["lecture_no"]: r["filename"] for r in pub.rows} == {
        1: "第1回：1-2章.pdf", 2: "第2回：2-3章.pdf", 3: "第3回：3章.pdf", 4: "第4回：4章v2.pdf"}
    # lectures 1-4 are in CLE already (by hand, titled as in the real course: "N 講義資料")
    real.site.outline = [(c, k, t.replace("第", "").replace("回", ""), v) for c, k, t, v in real.site.outline]
    with real.ctx() as c:  # verified initialization: compare D with what CLE shows
        r = init_delta(real.proj, "fs_to_cle", real.store, real.gen, c)
    assert r["keys"] == [] and len(r["bound"]) == 4  # the 4 documents are bound by title (local state only)
    assert r["mismatched"] == [{"key": {"lecture_no": 3}, "columns": ["filename"]}]  # lecture 3 holds no PDF
    assert [u["key"] for u in r["unobservable"]] == [{"lecture_no": n} for n in (1, 2, 4)]  # sha256: not shown
    with real.ctx() as c:  # accept that the content of the matching PDFs cannot be checked
        r = init_delta(real.proj, "fs_to_cle", real.store, real.gen, c, accept_unobservable=True)
    assert r["keys"] == ['{"lecture_no": 1}', '{"lecture_no": 2}', '{"lecture_no": 4}'] and r["bound"] == []
    p = real.plan("fs_to_cle")  # lecture 3 is not treated as propagated: pending, and the folder is the master
    assert p["delta"]["added"] == [{"lecture_no": 3}] and p["delta"]["unchanged"] == 3
    assert [(o["kind"], o["key"], o["reason"]) for o in p["ops"]] == [("update", {"lecture_no": 3}, "source_is_master")]
    real.site.documents["_203_1"] = [("bbml-editor-id_aaaa-3", "第3回：3章.pdf")]  # fixed by hand
    p = real.plan("fs_to_cle")  # the file name matches now, but its content cannot be observed: still an update
    assert [(o["kind"], o["key"]) for o in p["ops"]] == [("update", {"lecture_no": 3})] and p["conflicts"] == []
    with real.ctx() as c:  # the operator accepts it explicitly (provenance asserted)
        r = init_delta(real.proj, "fs_to_cle", real.store, real.gen, c, accept_unobservable=True)
    assert len(r["keys"]) == 4
    p = real.plan("fs_to_cle")
    assert p["status"] == "noop" and p["delta"]["unchanged"] == 4 and p["conflicts"] == []
    real.params["LECTURE_UP_TO"] = "5"  # the course progresses
    p = real.plan("fs_to_cle")
    assert [len(p["delta"][k]) for k in ("added", "changed", "removed")] == [1, 0, 0]
    assert [(o["kind"], o["key"], o["after"]["title"], o["after"]["filename"], o["after"]["visibility"])
            for o in p["ops"]] == [("insert", {"lecture_no": 5}, "5 講義資料", "第5回：5章.pdf", "VISIBLE")]
    # a lecture-5 document made by hand meanwhile: never a second one
    real.site.outline.insert(1, ("_205_1", "document", "5 講義資料", "HIDDEN"))
    real.site.documents["_205_1"] = []
    p = real.plan("fs_to_cle")
    assert [(c["kind"], c["key"]) for c in p["conflicts"]] == [("unmanaged_duplicate", {"lecture_no": 5})]
    # two newest PDFs of one lecture: the derived view is incomplete -> nothing is planned
    os.utime(root / "第4回：4章.pdf", (os.stat(root / "第4回：4章v2.pdf").st_mtime,) * 2)
    with pytest.raises(PlanStopped, match="several newest PDFs"):
        real.plan("fs_to_cle")


def test_only_the_surveyed_cle_write_path_is_enabled(real):
    blocked = real.proj.blocked.get("cle_lecture_docs", [])
    assert not [b for b in blocked if b.startswith("write: [insert]")]  # surveyed and used 2026-12-07
    assert not [b for b in blocked if b.startswith("write: [update]")]  # replace surveyed, used for lecture 6
    assert not [b for b in blocked if b.startswith("recovery:")]        # deletion surveyed on _3108394_1
    assert any(b.startswith("write:") for b in real.proj.blocked["cle_materials"])  # file replacement: unsurveyed


# ------------------------------------------------------------------ CLE gradebook
def test_virtualised_grid_is_read_completely_without_names(real):
    st = real.site
    u2, u3 = st.students[1][0], st.students[2][0]
    c1, c2 = st.columns[0][0], st.columns[1][0]
    st.cells[(u2, c2)] = ("-", "Dummy Person 2 の提出物 要採点")
    st.cells[(u3, c1)] = ("-", None)
    s = pull(real, "cle_grades")
    assert s.complete, s.diagnostics
    assert len(s.rows) == 30 * 3 and len({r["student_id"] for r in s.rows}) == 30
    by = {(r["student_id"], r["assessment_id"]): r for r in s.rows}
    assert by[("00X00002", c2)]["status"] == "unknown" and by[("00X00002", c2)]["score"] is None
    assert by[("00X00003", c1)]["status"] == "unknown"
    assert by[("00X00001", c1)]["status"] == "graded" and str(by[("00X00001", c1)]["score"]) == "2"
    assert {r["assessment_title"] for r in s.rows} == {t for _, t in st.columns}
    assert "Dummy" not in json.dumps([dict(r) for r in s.rows], default=str, ensure_ascii=False)


def test_missing_cell_makes_snapshot_incomplete(real):
    st = real.site
    st.drop_cell = (st.students[10][0], st.columns[2][0])
    s = pull(real, "cle_grades")
    assert not s.complete
    assert any("every column" in d for d in s.diagnostics)
    assert not any("00X" in d for d in s.diagnostics)  # diagnostics carry counts, not ids


# ------------------------------------------------------------------ KOAN
def test_koan_iframe_flow_read(real):
    real.site.koan_rows[5] = (*real.site.koan_rows[5][:4], True, False)   # individually finalised
    real.site.koan_rows[6] = (real.site.koan_rows[6][0], "x", "", "70", False, False)  # saved earlier
    s = pull(real, "koan_grades")
    assert s.complete, s.diagnostics
    assert len(s.rows) == 30 and all(r["course_id"] == "2026:000001" for r in s.rows)
    st = {r["student_id"]: r["registration_status"] for r in s.rows}
    assert st["00X00006"] == "locked" and st["00X00007"] == "draft" and st["00X00001"] == "unregistered"


def test_sso_bounce_is_passed_through(real):
    real.site.sso = "bounce"
    s = pull(real, "koan_grades")
    assert s.complete and len(s.rows) == 30


def test_sso_login_page_stops_the_read(real):
    from dejima.adapter import ReadFailure

    real.site.sso = "stuck"
    with pytest.raises(ReadFailure, match="sign-in"):
        pull(real, "koan_grades")


def test_koan_wrong_year_is_scope_mismatch(real):
    real.site.koan_year = "2025"
    with pytest.raises(ScopeMismatch):
        pull(real, "koan_grades")


def test_koan_paged_form_is_incomplete(real):
    real.site.koan_display = "20"
    s = pull(real, "koan_grades")
    assert not s.complete and any("display count" in d for d in s.diagnostics)


def test_cle_to_koan_plan(real):
    st = real.site
    u4, u5 = st.students[3][0], st.students[4][0]
    c1, c2, c3 = (c for c, _ in st.columns)
    st.cells[(u4, c1)] = ("-", None)                                    # ungraded -> hold
    for c, v in ((c1, "99"), (c2, "9"), (c3, "9")):                      # 117/30 -> 390 -> outside 0-100 -> hold
        st.cells[(u5, c)] = (v, "Dummy Person 5 の提出物 採点済")
    st.koan_rows[5] = (*st.koan_rows[5][:4], True, False)                # locked -> hold
    p = real.plan("cle_to_koan")
    assert p["status"] == "ready"
    holds = {h["key"]["student_id"]: h["reason"] for h in p["holds"]}
    assert "not all graded" in holds["00X00004"]
    assert "not accepted" in holds["00X00005"] and "117" not in holds["00X00005"]
    assert "not writable" in holds["00X00006"]
    assert "insert not permitted" in holds["00X00030"]                   # in CLE, not in KOAN
    assert p["unmanaged_target"] == []  # delta flow: only keys whose final grade changed are looked at
    assert len(p["ops"]) == 30 - 4 and all(o["kind"] == "update" for o in p["ops"])
    assert p["ivm"]["views"]["final_grades"] == "full" and p["ivm"]["flow"] == "full"
    real.edit_yaml("flows/cle_to_koan.yaml", lambda d: d["policy"].update(production_enabled=False))
    with pytest.raises(ApprovalError):  # production gate (production_enabled: false); the plan is also stale now
        real.apply(p)


def test_grades_are_converted_to_100_points(real):
    st = real.site
    c1, c2, c3 = (c for c, _ in st.columns)
    st.max_points = {c1: 10, c2: 18, c3: 17}                             # 最高点 (maximum points) of the gradable-item list: 45
    u1 = st.students[0][0]
    for c, v in ((c1, "7"), (c2, "13"), (c3, "11.5")):                   # 31.5 / 45 = 70.0
        st.cells[(u1, c)] = (v, "Dummy Person 1 の提出物 採点済")
    u2 = st.students[1][0]
    for c, v in ((c1, "1"), (c2, "1"), (c3, "1")):                       # 3 / 45 = 6.666.. -> 7 (half up)
        st.cells[(u2, c)] = (v, "Dummy Person 2 の提出物 採点済")
    u3 = st.students[2][0]
    for c, v in ((c1, "4"), (c2, "5"), (c3, "6.25")):                    # 15.25 / 45 = 33.888.. -> 34
        st.cells[(u3, c)] = (v, "Dummy Person 3 の提出物 採点済")
    p = real.plan("cle_to_koan")
    new = {o["key"]["student_id"]: o["after"]["grade"] for o in p["ops"]}
    assert new[st.students[0][1]] == "70" and new[st.students[1][1]] == "7" and new[st.students[2][1]] == "34"
    st.max_points = {c1: 10, c2: 18, c3: 20}                             # 最高点 changed in CLE: everyone recomputed
    q = real.plan("cle_to_koan")
    assert {o["key"]["student_id"]: o["after"]["grade"] for o in q["ops"]}[st.students[0][1]] == "66"  # 31.5/48


def test_missing_maximum_points_holds_everybody(real):
    st = real.site
    st.max_points = {st.columns[0][0]: ""}                               # 最高点 not shown
    p = real.plan("cle_to_koan")
    assert p["ops"] == [] and all("no maximum points" in h["reason"] or "insert not permitted" in h["reason"]
                                  or "not writable" in h["reason"] for h in p["holds"])


@pytest.mark.parametrize("ivm", ["algebraic", "partition"])
def test_final_grades_are_maintained_per_student(real, ivm):
    real.ivm = ivm
    inc = "algebraic" if ivm == "algebraic" else "incremental"
    st = real.site
    p = real.plan("cle_to_koan")
    assert len(p["ops"]) == 29
    u7 = st.students[6][0]
    c1 = st.columns[0][0]
    st.cells[(u7, c1)] = ("5", "Dummy Person 7 の提出物 採点済")  # one regrade
    q = real.plan("cle_to_koan")
    assert q["ivm"]["views"]["final_grades"] == inc and q["ivm"]["changed_rows"]["final_grades"] == 1
    assert q["ivm"]["changed_rows"]["exercise_columns"] == 0  # recomputed (not partitioned), no delta
    assert len(q["ops"]) == 29  # nothing was written yet: every key is still pending
    st.columns.append(("_74_1", "第4回 演習課題"))  # a new exercise column: every student is recomputed
    for upk, _, _ in st.students:
        st.cells[(upk, "_74_1")] = ("-", None)  # not graded yet
    r = real.plan("cle_to_koan")
    # partition: the exercise columns are a broadcast input -> full; algebraic: the new column is a delta
    assert r["ivm"]["views"]["final_grades"] == ("algebraic" if ivm == "algebraic" else "full") and r["ops"] == []
    assert sum("not all graded" in h["reason"] for h in r["holds"]) == 30
    with real.ctx() as c:
        from dejima.ivm import Maintainer
        from dejima.planner import attach_views

        attach_views(c, real.proj, real.gen)
        assert Maintainer(real.proj, real.store, real.gen, c).check("final_grades") == []


def test_koan_batch_saves_only_with_temporary_save_selected(real):
    a = load_adapter(real.proj, "koan_grades", real.gen)
    assert a.BATCH and a.BATCH["max_rows"] == 300 and not a.BLOCKED_WRITE
    src = (REAL_CONFIGS / "views" / "koan_grades.yaml").read_text(encoding="utf-8")
    write = src.split("write:", 1)[1]
    assert "koan.grades.finalize" not in write and "finalize_method" not in write  # 確定 (finalize) is never part of a write
    batch = write.split("update_batch:", 1)[1]
    assert batch.index("koan.check.temporary_save_selected") < batch.index("koan.check.save")


def test_cli_plan_output_hides_ids_and_grades(real, capsys, monkeypatch):
    for k, v in real.params.items():
        monkeypatch.setenv(f"DEJIMA_PARAM_{k}", v)
    monkeypatch.setenv("DEJIMA_HOME", str(real.home))
    rc = main(["--config", str(real.cfg), "--selectors", str(real.selectors), "--generated", str(real.gen),
               "plan", "--flow", "cle_to_koan"])
    o = capsys.readouterr()
    assert rc == 0, o.err
    assert "00X" not in o.out + o.err and "Dummy" not in o.out + o.err
    assert "ops: 29" in o.out


def test_cli_refresh_and_ivm_check_hide_ids_and_grades(real, capsys, monkeypatch):
    make_files(Path(real.params["MATERIALS_ROOT"]), ["第1回：1-2章.pdf"])
    for k, v in real.params.items():
        monkeypatch.setenv(f"DEJIMA_PARAM_{k}", v)
    monkeypatch.setenv("DEJIMA_HOME", str(real.home))
    base = ["--config", str(real.cfg), "--selectors", str(real.selectors), "--generated", str(real.gen)]
    for cmd in (["refresh", "--view", "final_grades"], ["ivm-check"], ["ivm-check", "--view", "final_grades"]):
        rc = main(base + cmd)
        o = capsys.readouterr()
        assert rc == 0, (cmd, o.err)
        assert "00X" not in o.out + o.err and "Dummy" not in o.out + o.err, cmd
        assert "final_grades" in o.out
