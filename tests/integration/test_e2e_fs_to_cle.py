"""Example A end-to-end: filesystem -> (mock) CLE via the generated Playwright adapter.

Uses the real configs/views + flows; only the locator manifest is the mock one.
"""
import hashlib

import pytest
from mock_sites import MockServer, MockState

from dejima.adapter import Context, SafetyViolation
from dejima.compiler import load_adapter
from dejima.executor import resolve_unknown
from dejima.planner import PlanStopped


@pytest.fixture
def cle(make_ws, tmp_path):
    root = tmp_path / "materials"
    root.mkdir()
    (root / "第1回：1-2章.pdf").write_bytes(b"lecture-1 pdf")
    (root / "第1回：1-2章.pptx").write_bytes(b"lecture-1 pptx")  # same stem, different file
    with MockServer(MockState(course="_T1")) as srv:
        ws = make_ws(params={"MATERIALS_ROOT": str(root), "MOCK_BASE": srv.base, "CLE_COURSE_ID": "_T1"})
        ws.root, ws.site = root, srv.state
        yield ws


def site_items(ws):
    return {(m.title, m.filename): m for m in ws.site.materials.values()}


def test_create_rerun_noop_then_update_one(cle):
    p = cle.plan("fs_to_cle")
    assert p["status"] == "ready" and sorted(o["kind"] for o in p["ops"]) == ["insert", "insert"]
    assert any("not observable" in w for w in p["warnings"])  # sha256 provenance = asserted
    r = cle.apply(p)
    assert r["status"] == "applied", r
    items = site_items(cle)
    assert set(items) == {("第1回：1-2章", "第1回：1-2章.pdf"), ("第1回：1-2章", "第1回：1-2章.pptx")}
    assert items[("第1回：1-2章", "第1回：1-2章.pdf")].sha256 == hashlib.sha256(b"lecture-1 pdf").hexdigest()
    assert all(m.visibility == "hidden" for m in items.values())
    assert cle.site.creates == 2

    p2 = cle.plan("fs_to_cle")
    assert p2["status"] == "noop" and p2["ops"] == []
    assert cle.site.creates == 2

    (cle.root / "第1回：1-2章.pdf").write_bytes(b"lecture-1 pdf (fixed typo)")
    p3 = cle.plan("fs_to_cle")
    assert [(o["kind"], o["key"]["source_key"]) for o in p3["ops"]] == [("update", "第1回：1-2章.pdf")]
    assert cle.apply(p3)["status"] == "applied"
    items = site_items(cle)
    assert items[("第1回：1-2章", "第1回：1-2章.pdf")].sha256 == hashlib.sha256(b"lecture-1 pdf (fixed typo)").hexdigest()
    assert cle.site.creates == 2  # replaced, not re-created
    assert cle.plan("fs_to_cle")["status"] == "noop"


def test_same_named_unmanaged_item_is_conflict(cle):
    cle.site.add_material("第1回：1-2章", "第1回：1-2章.pdf", b"uploaded by hand")
    p = cle.plan("fs_to_cle")
    assert p["status"] == "blocked"
    assert [c["kind"] for c in p["conflicts"]] == ["unmanaged_duplicate"]
    assert len(p["unmanaged_items"]) == 1



def folder_is_master(ws):
    ws.edit_yaml("flows/fs_to_cle.yaml",
                 lambda d: d["policy"].update(on_target_change="overwrite", unmanaged_duplicate="adopt"))


def test_hand_upload_is_adopted_and_replaced_only_with_explicit_adopt(cle):
    folder_is_master(cle)
    mid = cle.site.add_material("第1回：1-2章", "第1回：1-2章.pdf", b"uploaded by hand (old version)")
    p = cle.plan("fs_to_cle")  # without --adopt: still a conflict
    assert [c["kind"] for c in p["conflicts"]] == ["unmanaged_duplicate"]
    p = cle.plan("fs_to_cle", adopt=True)
    ops = {o["key"]["source_key"]: o for o in p["ops"]}
    assert ops["第1回：1-2章.pdf"]["kind"] == "update" and ops["第1回：1-2章.pdf"]["reason"] == "adopt_unmanaged"
    assert ops["第1回：1-2章.pdf"]["adopt_native_id"] == mid
    assert ops["第1回：1-2章.pptx"]["kind"] == "insert"
    r = cle.apply(p)
    assert r["status"] == "applied", r
    m = cle.site.materials[mid]  # the hand-uploaded item itself now holds the local file
    assert m.sha256 == hashlib.sha256(b"lecture-1 pdf").hexdigest()
    assert cle.site.creates == 1  # only the pptx was created; no duplicate pdf
    assert cle.plan("fs_to_cle")["status"] == "noop"


def test_adoption_refused_if_the_item_disappeared_after_planning(cle):
    folder_is_master(cle)
    mid = cle.site.add_material("第1回：1-2章", "第1回：1-2章.pdf", b"by hand")
    p = cle.plan("fs_to_cle", adopt=True)
    del cle.site.materials[mid]
    r = cle.apply(p)
    assert r["status"] == "stopped" and "adoption refused" in r["message"]
    assert cle.site.creates == 0


def test_manual_change_in_target_is_overwritten_when_folder_is_master(cle):
    folder_is_master(cle)
    assert cle.apply(cle.plan("fs_to_cle"))["status"] == "applied"
    item = next(m for m in cle.site.materials.values() if m.filename.endswith(".pdf"))
    item.title = "renamed in CLE"
    p = cle.plan("fs_to_cle")
    assert [(o["kind"], o["reason"]) for o in p["ops"]] == [("update", "source_is_master")]
    assert cle.apply(p)["status"] == "applied"
    assert item.title == "第1回：1-2章"

def test_lost_response_no_duplicate_and_operator_resolution(cle):
    p = cle.plan("fs_to_cle")
    cle.site.drop_next_create = True
    r = cle.apply(p)
    assert r["status"] == "stopped"
    first = r["results"][0]
    assert first["status"] == "UNKNOWN" and "candidates=" in first["message"]
    assert cle.site.creates == 1

    r2 = cle.apply(p)  # resuming does not retry the UNKNOWN create
    assert r2["results"][0]["status"] == "UNKNOWN" and cle.site.creates == 1

    p2 = cle.plan("fs_to_cle")  # the UNKNOWN write is unsettled -> conflict with the orphan as candidate, no second create
    assert p2["status"] == "blocked" and p2["conflicts"][0]["kind"] == "unfinished_operation"
    assert p2["conflicts"][0]["status"] == "UNKNOWN" and len(p2["conflicts"][0]["candidates"]) == 1

    native = p2["conflicts"][0]["candidates"][0]["remote_id"]
    with cle.ctx() as c:
        res = resolve_unknown(cle.proj, cle.store, cle.gen, c, first["op_id"], native_id=native, not_created=False)
    assert res["status"] == "APPLIED"
    p3 = cle.plan("fs_to_cle")
    assert [o["kind"] for o in p3["ops"]] == ["insert"]  # only the second file remains
    assert cle.apply(p3)["status"] == "applied"
    assert cle.site.creates == 2 and len(cle.site.materials) == 2


def test_item_deleted_in_target_is_not_recreated(cle):
    cle.apply(cle.plan("fs_to_cle"))
    victim = next(iter(cle.site.materials))
    del cle.site.materials[victim]
    p = cle.plan("fs_to_cle")
    assert p["status"] == "blocked" and p["conflicts"][0]["kind"] == "target_missing"


def test_upload_outside_source_root_refused(cle, tmp_path):
    outside = tmp_path / "secret.txt"
    outside.write_text("x")
    a = load_adapter(cle.proj, "cle_materials", cle.gen)
    from dejima.drivers.browser import open_runtime

    with Context(params=cle.params, upload_roots=(cle.root.resolve(),)) as c:
        rt = open_runtime(c, a)
        rt.navigate(page={"url": cle.params["MOCK_BASE"] + "/ultra/courses/_T1/outline/new"})
        with pytest.raises(SafetyViolation):
            rt.upload(locator={"label": "File"}, path=str(outside), args={})


def test_navigation_outside_allowed_origins_refused(cle):
    a = load_adapter(cle.proj, "cle_materials", cle.gen)
    from dejima.drivers.browser import open_runtime

    with Context(params=cle.params) as c:
        rt = open_runtime(c, a)
        with pytest.raises(SafetyViolation):
            rt.navigate(page={"url": "https://example.com/"})


def test_wrong_course_scope_stops(cle):
    cle.site.course = "_OTHER"  # the mock now serves another course; our URL 404s / scope mismatch
    with pytest.raises(PlanStopped):
        cle.plan("fs_to_cle")


def test_discover_smoke_against_mock(cle, capsys):
    from dejima.discover import discover

    rc = discover(cle.proj, "cle_materials", cle.home, params=cle.params, headless=True, wait=lambda: "")
    assert rc == 0
    out = capsys.readouterr().out
    files = list((cle.home / "discovery").glob("cle_materials-*.aria.yaml"))
    assert len(files) == 1 and "Add content" in files[0].read_text(encoding="utf-8")
    assert "第1回" not in out  # screen content is saved locally, not printed


def test_discover_url_uses_param_defaults(tmp_path):
    """Regression: the CLI path must load configs/params.defaults.yaml (no browser is opened here)."""
    from conftest import CONFIGS

    from dejima.cli import load_params
    from dejima.discover import discovery_url
    from dejima.dsl import load_project

    url = discovery_url(load_project(CONFIGS), "cle_materials", load_params(tmp_path, CONFIGS))
    assert url.endswith("/ultra/courses/_238207_1/outline")


def test_content_only_update_is_reported_as_asserted(cle):
    cle.apply(cle.plan("fs_to_cle"))
    (cle.root / "第1回：1-2章.pdf").write_bytes(b"new content")
    p = cle.plan("fs_to_cle")
    cle.site.ignore_file_replacement = True  # the site silently keeps the old file
    r = cle.apply(p)
    res = r["results"][0]
    assert res["status"] == "APPLIED" and res["verification"] == "asserted"
    assert "NOT verified" in res["message"]


def test_file_changed_after_plan_is_not_uploaded(cle):
    p = cle.plan("fs_to_cle")
    (cle.root / "第1回：1-2章.pdf").write_bytes(b"edited after planning")
    r = cle.apply(p)
    assert r["status"] == "stopped"
    assert "sha256 mismatch" in r["results"][0]["message"]
    assert cle.site.creates == 0
