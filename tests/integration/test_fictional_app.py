"""A fictional application pair (CSV catalogue -> mock library system) defined only
by YAML under tests/fixtures/fictional: proves a new system needs no core change,
and exercises the planner/executor decision table and approval gates."""
import json
from datetime import timedelta

import pytest
from conftest import FICTIONAL

from dejima.adapter import now
from dejima.executor import ApprovalError


@pytest.fixture
def lib(make_ws, tmp_path):
    csv = tmp_path / "catalog.csv"
    store = tmp_path / "library.json"
    csv.write_text("isbn,title,price\n0001,Alpha,1000\n0002,Beta,10\n", encoding="utf-8")
    store.write_text(json.dumps({"books": []}), encoding="utf-8")
    ws = make_ws(FICTIONAL, selectors=None,
                 params={"CATALOG_CSV": str(csv), "LIBRARY_STORE": str(store), "LIBRARY_ID": "L1"})
    ws.csv, ws.lib = csv, store
    return ws


def books(ws):
    return {b["isbn"]: b for b in json.loads(ws.lib.read_text(encoding="utf-8"))["books"]}


def test_insert_then_rerun_is_noop(lib):
    p = lib.plan("catalog_to_library")
    assert p["status"] == "ready" and [o["kind"] for o in p["ops"]] == ["insert", "insert"]
    r = lib.apply(p)
    assert r["status"] == "applied"
    assert books(lib)["0001"] == {"isbn": "0001", "title": "Alpha", "price_jpy": "1100"}  # leading zeros kept
    p2 = lib.plan("catalog_to_library")
    assert p2["status"] == "noop" and p2["ops"] == []


def test_only_changed_row_is_updated(lib):
    lib.apply(lib.plan("catalog_to_library"))
    lib.csv.write_text("isbn,title,price\n0001,Alpha,1000\n0002,Beta,20\n", encoding="utf-8")
    p = lib.plan("catalog_to_library")
    assert [(o["kind"], o["key"]) for o in p["ops"]] == [("update", {"isbn": "0002"})]
    assert lib.apply(p)["status"] == "applied"
    assert books(lib)["0002"]["price_jpy"] == "22"


def test_manual_target_change_is_kept_not_overwritten(lib):
    lib.apply(lib.plan("catalog_to_library"))
    data = json.loads(lib.lib.read_text(encoding="utf-8"))
    data["books"][0]["title"] = "Alpha (edited by librarian)"
    lib.lib.write_text(json.dumps(data), encoding="utf-8")
    p = lib.plan("catalog_to_library")
    assert p["ops"] == [] and len(p["kept"]) == 1


def test_concurrent_change_is_conflict(lib):
    lib.apply(lib.plan("catalog_to_library"))
    data = json.loads(lib.lib.read_text(encoding="utf-8"))
    data["books"][0]["title"] = "Alpha (edited)"
    lib.lib.write_text(json.dumps(data), encoding="utf-8")
    lib.csv.write_text("isbn,title,price\n0001,Alpha 2nd ed.,1000\n0002,Beta,10\n", encoding="utf-8")
    p = lib.plan("catalog_to_library")
    assert p["status"] == "blocked" and p["conflicts"][0]["kind"] == "concurrent"
    with pytest.raises(ApprovalError, match="status"):
        lib.apply(p)


def test_initial_adoption_requires_explicit_adopt(lib):
    lib.lib.write_text(json.dumps({"books": [{"isbn": "0002", "title": "Beta", "price_jpy": "5"}]}), encoding="utf-8")
    p = lib.plan("catalog_to_library")
    assert p["status"] == "blocked" and p["conflicts"][0]["kind"] == "initial_adoption"
    p = lib.plan("catalog_to_library", adopt=True)
    assert {o["reason"] for o in p["ops"]} == {"new", "initial_adoption"}


def test_source_row_removed_is_reported_not_deleted(lib):
    lib.apply(lib.plan("catalog_to_library"))
    lib.csv.write_text("isbn,title,price\n0001,Alpha,1000\n", encoding="utf-8")
    p = lib.plan("catalog_to_library")
    assert p["ops"] == [] and p["source_removed"][0]["key"] == {"isbn": "0002"}
    assert "0002" in books(lib)


def test_approval_is_bound_to_plan_hash(lib):
    p = lib.plan("catalog_to_library")
    with pytest.raises(ApprovalError, match="explicit approval"):
        lib.apply(p, approve=None)
    with pytest.raises(ApprovalError, match="explicit approval"):
        lib.apply(p, approve="0000000000")
    with pytest.raises(ApprovalError):
        lib.apply(p, approve=p["plan_hash"][:4])  # too short
    assert books(lib) == {}


def test_expired_plan_rejected(lib):
    p = lib.plan("catalog_to_library")
    p["expires_at"] = (now() - timedelta(minutes=1)).isoformat()
    lib.store.save_plan(p)
    with pytest.raises(ApprovalError, match="expired"):
        lib.apply(p)


def test_config_change_after_plan_rejected(lib):
    p = lib.plan("catalog_to_library")
    lib.edit_yaml("flows/catalog_to_library.yaml", lambda d: d["mapping"]["params"].update(tax_rate="1.08"))
    with pytest.raises(ApprovalError, match="configuration changed"):
        lib.apply(p)


def test_target_changed_between_plan_and_apply_stops(lib):
    lib.apply(lib.plan("catalog_to_library"))
    lib.csv.write_text("isbn,title,price\n0001,Alpha,1000\n0002,Beta,20\n", encoding="utf-8")
    p = lib.plan("catalog_to_library")
    data = json.loads(lib.lib.read_text(encoding="utf-8"))
    for b in data["books"]:
        if b["isbn"] == "0002":
            b["price_jpy"] = "999"
    lib.lib.write_text(json.dumps(data), encoding="utf-8")
    r = lib.apply(p)
    assert r["status"] == "stopped" and r["results"][0]["status"] == "CONFLICT"
    assert books(lib)["0002"]["price_jpy"] == "999"


def test_lost_response_is_unknown_and_never_retried(lib):
    p = lib.plan("catalog_to_library")
    lib.fault_injection["mock_fail_after_write"] = 1
    r = lib.apply(p)
    assert r["status"] == "stopped" and r["results"][0]["status"] == "UNKNOWN"
    assert len(books(lib)) == 1  # the write happened, the response was lost
    r2 = lib.apply(p)  # resume same plan: no automatic retry of the UNKNOWN op
    assert r2["results"][0]["status"] == "UNKNOWN"
    assert len(books(lib)) == 1
    # a fresh plan sees the row already present and equal -> noop for it, insert only the other
    p2 = lib.plan("catalog_to_library")
    assert [o["key"] for o in p2["ops"]] == [{"isbn": "0002"}]


def test_baseline_established_by_noop_plan(lib):
    """D = T without any apply: the baseline is recorded at plan time, so a later
    source change is a plain update (not adoption / concurrent conflict)."""
    lib.lib.write_text(json.dumps({"books": [
        {"isbn": "0001", "title": "Alpha", "price_jpy": "1100"},
        {"isbn": "0002", "title": "Beta", "price_jpy": "11"}]}), encoding="utf-8")
    assert lib.plan("catalog_to_library")["status"] == "noop"
    lib.csv.write_text("isbn,title,price\n0001,Alpha,1000\n0002,Beta,20\n", encoding="utf-8")
    p = lib.plan("catalog_to_library")
    assert p["status"] == "ready" and [o["reason"] for o in p["ops"]] == ["source_changed"]


def test_landed_lost_update_then_new_change_is_not_conflict(lib):
    lib.apply(lib.plan("catalog_to_library"))
    lib.csv.write_text("isbn,title,price\n0001,Alpha,1000\n0002,Beta,20\n", encoding="utf-8")
    p = lib.plan("catalog_to_library")
    lib.fault_injection["mock_fail_after_write"] = 1
    assert lib.apply(p)["results"][0]["status"] == "UNKNOWN"   # write landed, response lost
    assert lib.plan("catalog_to_library")["status"] == "noop"   # D = T -> baseline refreshed
    lib.csv.write_text("isbn,title,price\n0001,Alpha,1000\n0002,Beta,30\n", encoding="utf-8")
    p3 = lib.plan("catalog_to_library")
    assert p3["status"] == "ready" and p3["conflicts"] == []


def test_resolve_unknown_update_by_observation(lib):
    from dejima.executor import resolve_unknown

    lib.apply(lib.plan("catalog_to_library"))
    lib.csv.write_text("isbn,title,price\n0001,Alpha,1000\n0002,Beta,20\n", encoding="utf-8")
    p = lib.plan("catalog_to_library")
    lib.fault_injection["mock_fail_after_write"] = 1
    op = lib.apply(p)["results"][0]
    assert op["status"] == "UNKNOWN"
    with lib.ctx() as c:
        r = resolve_unknown(lib.proj, lib.store, lib.gen, c, op["op_id"])
    assert r["status"] == "APPLIED"
    assert lib.store.op_status(op["op_id"])["status"] == "APPLIED"


def test_resolve_unknown_update_not_applied(lib):
    from dejima.executor import resolve_unknown

    lib.apply(lib.plan("catalog_to_library"))
    lib.csv.write_text("isbn,title,price\n0001,Alpha,1000\n0002,Beta,20\n", encoding="utf-8")
    p = lib.plan("catalog_to_library")
    lib.fault_injection["mock_fail_after_write"] = 1
    op = lib.apply(p)["results"][0]
    data = json.loads(lib.lib.read_text(encoding="utf-8"))   # simulate: the write did not land
    for b in data["books"]:
        if b["isbn"] == "0002":
            b["price_jpy"] = "11"
    lib.lib.write_text(json.dumps(data), encoding="utf-8")
    with lib.ctx() as c:
        r = resolve_unknown(lib.proj, lib.store, lib.gen, c, op["op_id"])
    assert r["status"] == "NOT_APPLIED"
    assert [o["kind"] for o in lib.plan("catalog_to_library")["ops"]] == ["update"]


def test_duplicate_source_key_stops(lib):
    lib.csv.write_text("isbn,title,price\n0001,Alpha,1000\n0001,Alpha again,5\n", encoding="utf-8")
    from dejima.planner import PlanStopped

    with pytest.raises(PlanStopped, match="duplicate key"):
        lib.plan("catalog_to_library")


def test_duplicate_mapping_key_stops(lib):
    from dejima.planner import PlanStopped

    lib.edit_yaml("flows/catalog_to_library.yaml", lambda d: d["mapping"].update(
        sql="SELECT '0001' AS isbn, title, dec(price) AS price_jpy FROM book_catalog"))
    with pytest.raises(PlanStopped, match="duplicate key"):
        lib.plan("catalog_to_library")


def test_duplicate_target_key_stops(lib):
    from dejima.planner import PlanStopped

    lib.lib.write_text(json.dumps({"books": [{"isbn": "0001", "title": "A", "price_jpy": "1"},
                                             {"isbn": "0001", "title": "B", "price_jpy": "2"}]}), encoding="utf-8")
    with pytest.raises(PlanStopped, match="duplicate key"):
        lib.plan("catalog_to_library")
