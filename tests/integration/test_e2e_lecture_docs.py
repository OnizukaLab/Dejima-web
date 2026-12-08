"""Filesystem -> CLE lecture documents, end to end on the mock of the surveyed CLE editor (design §11).

The real definitions are used (configs/), with the hosts rewritten to the local mock. Insert, update (delete the
file block, upload, save) and resume were surveyed on the real site (2026-12-07, hidden test document) and run
here with the real selectors. Compensation (deleting a half-made document) was surveyed by deleting the hidden test document.
"""
import os

import pytest
import yaml
from conftest import REAL_CONFIGS
from mock_real import RealMockServer, default_state

from dejima.executor import ApprovalError, compensate_op
from dejima.planner import init_delta

HOSTS = ("https://www.cle.osaka-u.ac.jp", "https://koan.osaka-u.ac.jp")
MOCK_ONLY: dict = {}  # every selector used here is the surveyed real one (2026-12-07)


def make_files(root, names):
    root.mkdir(parents=True, exist_ok=True)
    for n in names:
        (root / n).write_bytes(("content of " + n).encode("utf-8"))
    return root


@pytest.fixture
def cle(make_ws, tmp_path):
    st = default_state(3)
    st.outline = [(c, k, t.replace("第", "").replace("回", ""), v) for c, k, t, v in st.outline]  # "N 講義資料"
    st.documents["_203_1"] = [("bbml-editor-id_aaaa-3", "第3回：3章.pdf")]
    st.documents["_204_1"] = [("bbml-editor-id_aaaa-4", "第4回：4章.pdf")]
    root = make_files(tmp_path / "materials", ["第1回：1-2章.pdf", "第2回：2-3章.pdf", "第3回：3章.pdf", "第4回：4章.pdf",
                                               "第5回：5章.pdf"])
    with RealMockServer(st) as srv:
        params = {"MATERIALS_ROOT": str(root), "CLE_COURSE_ID": st.course,
                  "LECTURE_TITLE_REGEX": r"^(?:第)?(\d+)(?:回)? 講義資料$", "LECTURE_FILE_REGEX": r"^第(\d+)回",
                  "LECTURE_UP_TO": "4", "NEW_LECTURE_VISIBILITY": "VISIBLE", "KOAN_YEAR": "2026", "KOAN_TIMETABLE_CODE": "000001",
                  "KOAN_COURSE_ID": "2026:000001"}
        ws = make_ws(config_src=REAL_CONFIGS, selectors=REAL_CONFIGS / "selectors", params=params)
        for f in (ws.cfg / "selectors").glob("*.yaml"):
            t = f.read_text(encoding="utf-8")
            for h in HOSTS:
                t = t.replace(h, srv.base)
            f.write_text(t.replace("https://ou-idp.auth.osaka-u.ac.jp", srv.transit), encoding="utf-8")
        ws.reload()
        ws.site, ws.root = st, root
        with ws.ctx() as c:  # lectures 1-4 are in CLE already: verified initialization (PDF content unobservable)
            r = init_delta(ws.proj, "fs_to_cle", ws.store, ws.gen, c, accept_unobservable=True)
        assert len(r["keys"]) == 4, r
        yield ws


def resolve_mock_only(ws, names=MOCK_ONLY):
    def fn(d):
        for k in names:
            d["locators"][k] = dict(MOCK_ONLY[k])
    ws.edit_yaml("selectors/cle.yaml", fn)


def files(st, did):
    return [f for _, f in st.documents.get(did, [])]


def lecture_docs(st, n):
    return [(c, v, [f for _, f in st.documents.get(c, [])]) for c, k, t, v in st.outline
            if k == "document" and t == f"{n} 講義資料"]


def test_insert_new_lecture_then_noop(cle):
    cle.params["LECTURE_UP_TO"] = "5"
    p = cle.plan("fs_to_cle")
    assert [(o["kind"], o["key"]) for o in p["ops"]] == [("insert", {"lecture_no": 5})]
    r = cle.apply(p)
    assert r["status"] == "applied", r["results"][0]["message"]
    assert lecture_docs(cle.site, 5) == [(cle.site.created_docs[0], "VISIBLE", ["第5回：5章.pdf"])]
    assert cle.site.outline[0][0] == cle.site.created_docs[0]  # at the top of the content
    q = cle.plan("fs_to_cle")
    assert q["status"] == "noop" and q["delta"]["unchanged"] == 5



def test_insert_new_lecture_hidden(cle):
    # NEW_LECTURE_VISIBILITY=HIDDEN: the new document is created hidden from students; the others are untouched
    cle.params["LECTURE_UP_TO"] = "5"
    cle.params["NEW_LECTURE_VISIBILITY"] = "HIDDEN"
    p = cle.plan("fs_to_cle")
    assert [(o["kind"], o["key"]) for o in p["ops"]] == [("insert", {"lecture_no": 5})]
    r = cle.apply(p)
    assert r["status"] == "applied", r["results"][0]["message"]
    assert lecture_docs(cle.site, 5) == [(cle.site.created_docs[0], "HIDDEN", ["第5回：5章.pdf"])]
    assert all(v == "VISIBLE" for c, k, t, v in cle.site.outline if k == "document" and c != cle.site.created_docs[0])
    q = cle.plan("fs_to_cle")
    assert q["status"] == "noop" and q["delta"]["unchanged"] == 5

def test_new_version_and_changed_content_are_updates(cle):
    # a newer version of lecture 4: the derived view picks it, one update replaces the PDF
    make_files(cle.root, ["第4回：4章v2.pdf"])
    os.utime(cle.root / "第4回：4章.pdf", (1_700_000_000, 1_700_000_000))
    p = cle.plan("fs_to_cle")
    assert p["delta"]["changed"] == [{"lecture_no": 4}] and p["conflicts"] == []
    assert [(o["kind"], o["key"], o["reason"], o["after"]["filename"]) for o in p["ops"]] == [
        ("update", {"lecture_no": 4}, "source_changed", "第4回：4章v2.pdf")]
    r = cle.apply(p)
    assert r["status"] == "applied", r["results"][0]["message"]
    assert files(cle.site, "_204_1") == ["第4回：4章v2.pdf"]  # replaced in the same document
    assert r["results"][0]["verification"] == "partial"  # filename observed; content asserted
    # the same file name with new content: an update that the target cannot verify (asserted)
    (cle.root / "第2回：2-3章.pdf").write_bytes(b"revised slides")
    p = cle.plan("fs_to_cle")
    assert [(o["kind"], o["key"]) for o in p["ops"]] == [("update", {"lecture_no": 2})]
    r = cle.apply(p)
    assert r["status"] == "applied" and r["results"][0]["verification"] == "asserted"
    assert "NOT verified" in r["results"][0]["message"]
    uploads = cle.site.uploads
    q = cle.plan("fs_to_cle")  # re-run: nothing to do, nothing uploaded, CLE not even read
    assert q["status"] == "noop" and cle.site.uploads == uploads and not q["target_read"]
    assert len(lecture_docs(cle.site, 4)) == 1 and len(lecture_docs(cle.site, 2)) == 1  # no new documents


def test_update_keeps_title_and_release_condition(cle):
    st = cle.site
    st.outline = [(c, k, t, "PARTIALLY_VISIBLE" if c == "_204_1" else v) for c, k, t, v in st.outline]
    make_files(cle.root, ["第4回：4章v2.pdf"])
    os.utime(cle.root / "第4回：4章.pdf", (1_700_000_000, 1_700_000_000))
    r = cle.apply(cle.plan("fs_to_cle"))
    assert r["status"] == "applied", r["results"][0]["message"]
    assert lecture_docs(st, 4) == [("_204_1", "PARTIALLY_VISIBLE", ["第4回：4章v2.pdf"])]


def test_mismatch_found_by_init_is_updated(cle):
    """Lecture 6-like case: CLE holds an older file than the folder's newest; no sync history (D39 + overwrite)."""
    cle.site.documents["_204_1"] = [("bbml-editor-id_aaaa-4", "第4回：4章old.pdf")]
    with cle.ctx() as c:
        r = init_delta(cle.proj, "fs_to_cle", cle.store, cle.gen, c, accept_unobservable=True)
    assert r["mismatched"] == [{"key": {"lecture_no": 4}, "columns": ["filename"]}] and len(r["asserted"]) == 3
    p = cle.plan("fs_to_cle")
    assert [(o["kind"], o["key"], o["reason"]) for o in p["ops"]] == [("update", {"lecture_no": 4}, "source_is_master")]
    assert cle.apply(p)["status"] == "applied"
    assert files(cle.site, "_204_1") == ["第4回：4章.pdf"] and cle.plan("fs_to_cle")["status"] == "noop"


def test_update_interrupted_before_save_changes_nothing_and_is_retried(cle):
    make_files(cle.root, ["第4回：4章v2.pdf"])
    os.utime(cle.root / "第4回：4章.pdf", (1_700_000_000, 1_700_000_000))
    p = cle.plan("fs_to_cle")
    cle.fault_injection["stage_fail"] = {"update:replace": "before"}
    r = cle.apply(p)
    assert r["status"] == "stopped" and files(cle.site, "_204_1") == ["第4回：4章.pdf"]
    r = cle.apply(p)  # the same approved plan again
    assert r["status"] == "applied", r["results"][0]["message"]
    assert files(cle.site, "_204_1") == ["第4回：4章v2.pdf"]


def test_update_saved_but_response_lost_is_settled_by_observation(cle):
    make_files(cle.root, ["第4回：4章v2.pdf"])
    os.utime(cle.root / "第4回：4章.pdf", (1_700_000_000, 1_700_000_000))
    p = cle.plan("fs_to_cle")
    cle.fault_injection["stage_fail"] = {"update:replace": "after"}
    r = cle.apply(p)
    assert r["status"] == "stopped" and files(cle.site, "_204_1") == ["第4回：4章v2.pdf"]  # it did land
    uploads = cle.site.uploads
    q = cle.plan("fs_to_cle")  # D = T observed: settled, nothing written again
    assert q["status"] == "noop" and q["conflicts"] == []
    assert cle.site.uploads == uploads


def test_interrupted_insert_is_resumed_without_a_second_document(cle):
    cle.params["LECTURE_UP_TO"] = "5"
    p = cle.plan("fs_to_cle")
    cle.fault_injection["stage_fail"] = {"insert:content": "before"}  # e.g. the browser crashed after "ドキュメント" (document)
    r = cle.apply(p)
    res = r["results"][0]
    assert res["status"] == "PARTIAL" and res["stages"]["create"]["status"] == "DONE"
    did = cle.site.created_docs[0]
    assert lecture_docs(cle.site, 5) == [] and cle.site.outline[0][:2] == (did, "document")  # hidden, empty
    assert cle.store.binding_for_key("cle_lecture_docs", f"{cle.site.course}:lecture-docs", {"lecture_no": 5})["native_id"] == did
    q = cle.plan("fs_to_cle")
    assert [(c["kind"], c["key"]) for c in q["conflicts"]] == [("unfinished_operation", {"lecture_no": 5})]
    r = cle.apply(p)  # resume: reopen the created document by id (real selectors), fill it in
    assert r["status"] == "applied", r["results"][0]["message"]
    assert cle.site.created_docs == [did]  # never a second document
    assert lecture_docs(cle.site, 5) == [(did, "VISIBLE", ["第5回：5章.pdf"])]
    assert cle.plan("fs_to_cle")["status"] == "noop"


def test_interrupted_insert_is_compensated_with_approval(cle):
    cle.params["LECTURE_UP_TO"] = "5"
    p = cle.plan("fs_to_cle")
    cle.fault_injection["stage_fail"] = {"insert:content": "before"}
    res = cle.apply(p)["results"][0]
    assert res["status"] == "PARTIAL"
    others = [x[0] for x in cle.site.outline if x[0] != cle.site.created_docs[0]]
    with cle.ctx() as c, pytest.raises(ApprovalError):
        compensate_op(cle.proj, cle.store, cle.gen, c, res["op_id"], "wrongid0")  # approval = the operation id
    with cle.ctx() as c:
        r = compensate_op(cle.proj, cle.store, cle.gen, c, res["op_id"], res["op_id"][:8])
    assert r["stages"] == ["create"]
    assert [x[0] for x in cle.site.outline] == others  # exactly the half-made document is gone
    q = cle.plan("fs_to_cle")
    assert [(o["kind"], o["key"]) for o in q["ops"]] == [("insert", {"lecture_no": 5})]


def test_compensation_never_deletes_a_visible_document(cle):
    cle.params["LECTURE_UP_TO"] = "5"
    p = cle.plan("fs_to_cle")
    cle.fault_injection["stage_fail"] = {"insert:content": "before"}
    res = cle.apply(p)["results"][0]
    did = cle.site.created_docs[0]
    # meanwhile someone published that document by hand: compensation must not delete it
    cle.site.outline = [(c, k, t, "VISIBLE" if c == did else v) for c, k, t, v in cle.site.outline]
    with cle.ctx() as c, pytest.raises(Exception):
        compensate_op(cle.proj, cle.store, cle.gen, c, res["op_id"], res["op_id"][:8])
    assert did in [x[0] for x in cle.site.outline]


def test_applying_the_same_plan_twice_writes_once(cle):
    make_files(cle.root, ["第4回：4章v2.pdf"])
    os.utime(cle.root / "第4回：4章.pdf", (1_700_000_000, 1_700_000_000))
    p = cle.plan("fs_to_cle")
    assert cle.apply(p)["status"] == "applied"
    uploads, saves = cle.site.uploads, cle.site.saves
    r = cle.apply(p)  # e.g. the command run again: the journal says it is done
    assert cle.site.uploads == uploads and cle.site.saves == saves
    assert all(x["status"] in ("APPLIED", "ALREADY_APPLIED") for x in r["results"]), r


def test_switching_ivm_methods_proposes_no_write(cle):
    """Materialized under the partition method, then maintained algebraically: no spurious delta (a wrong
    delta here would propose CLE writes). Then a new version propagates as an algebraic delta."""
    cle.ivm = "partition"
    cle.params["LECTURE_UP_TO"] = "5"
    assert cle.apply(cle.plan("fs_to_cle"))["status"] == "applied"
    cle.ivm = "algebraic"
    q = cle.plan("fs_to_cle")  # operator states are built (target read once to confirm): nothing to write
    assert q["status"] == "noop" and q["ops"] == []
    q = cle.plan("fs_to_cle")
    assert q["status"] == "noop" and not q["target_read"]
    make_files(cle.root, ["第4回：4章v2.pdf"])
    r = cle.plan("fs_to_cle")
    assert r["ivm"]["views"]["published_materials"] == "algebraic"
    assert r["ivm"]["flow"] == "algebraic", r["ivm"]["flow_stats"]
    assert [(o["kind"], o["key"]) for o in r["ops"]] == [("update", {"lecture_no": 4})]
