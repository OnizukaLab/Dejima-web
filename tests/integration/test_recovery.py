"""Compensation and recovery of multi-stage writes (design §9), on a fictional target defined only in YAML.

The "shelf" system behaves like the CLE document editor: creating an item makes an empty placeholder at
once (stage create), its content is filled in a second step (stage content), and it is published in a
third (stage publish). A failure is injected before / after every stage; the write is then resumed from
the journal (forward recovery) or compensated (approved), and the oracle is: exactly one item in the
desired state (or none after compensation), never a duplicate.
"""
import json

import pytest
import yaml
from conftest import FICTIONAL

from dejima.dsl import DSLError, load_project
from dejima.executor import ApprovalError, compensate_op

APP = "${SHELF_STORE}"
SHELF = {
    "version": 1, "view": "shelf_items", "description": "fictional item store with multi-step creation",
    "schema": {"columns": {"isbn": {"type": "string", "nullable": False},
                           "item_id": {"type": "string", "nullable": True},
                           "title": {"type": "string", "nullable": False},
                           "price_jpy": {"type": "decimal", "nullable": True},
                           "state": {"type": "string", "nullable": True}},
               "primary_key": ["isbn"]},
    "capabilities": ["read", "insert", "update"],
    "scope": {"kind": "fixed", "id": "shelf"},
    "identity": {"external_key": ["isbn"], "native_key": "item_id", "claim": {"match": ["title"]}},
    "read": {"driver": "mock", "steps": [{"op": "mock_select", "app": APP, "table": "items", "into": "rows"}]},
    "write": {
        "insert": {"stages": [
            {"name": "create", "creates": True,
             "steps": [{"op": "mock_insert", "app": APP, "table": "items",
                        "values": {"title": "ctx.PLACEHOLDER", "state": "ctx.HIDDEN"}}],
             "post": [{"op": "mock_assert", "app": APP, "table": "items", "where": {"item_id": "cap.item_id"}}],
             "compensate": [{"op": "mock_delete", "app": APP, "table": "items", "where": {"item_id": "cap.item_id"}}]},
            {"name": "content", "retry": "safe",
             "steps": [{"op": "mock_update", "app": APP, "table": "items", "where": {"item_id": "cap.item_id"},
                        "values": {"title": "new.title", "price_jpy": "new.price_jpy"}}],
             "post": [{"op": "mock_assert", "app": APP, "table": "items", "where": {"item_id": "cap.item_id"},
                       "values": {"title": "new.title"}}],
             "compensate": [{"op": "mock_update", "app": APP, "table": "items", "where": {"item_id": "cap.item_id"},
                             "values": {"title": "ctx.PLACEHOLDER"}}]},
            {"name": "publish",
             "steps": [{"op": "mock_update", "app": APP, "table": "items", "where": {"item_id": "cap.item_id"},
                        "values": {"state": "new.state"}}],
             "post": [{"op": "mock_assert", "app": APP, "table": "items", "where": {"item_id": "cap.item_id"},
                       "values": {"state": "new.state"}}],
             "compensate": [{"op": "mock_update", "app": APP, "table": "items", "where": {"item_id": "cap.item_id"},
                             "values": {"state": "ctx.HIDDEN"}}]},
        ]},
        "update": {"steps": [{"op": "mock_update", "app": APP, "table": "items", "where": {"item_id": "old.item_id"},
                              "values": {"title": "new.title", "price_jpy": "new.price_jpy"}}]},
        "update_batch": {"max_rows": 2, "steps": [
            {"op": "for_each_op", "steps": [
                {"op": "mock_update", "app": APP, "table": "items", "where": {"item_id": "old.item_id"},
                 "values": {"title": "new.title", "price_jpy": "new.price_jpy"}}]}]},
    },
}
FLOW = {
    "version": 1, "flow": "catalog_to_shelf", "sources": ["book_catalog"], "target": "shelf_items",
    "mapping": {"sql": "SELECT isbn, title, price AS price_jpy, 'VISIBLE' AS state FROM book_catalog",
                "key": ["isbn"], "managed_columns": ["title", "price_jpy", "state"]},
    "policy": {"insert": "approve", "update": "approve"},
}


def _dump(path, data):
    path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")


@pytest.fixture
def shelf(make_ws, tmp_path):
    csv = tmp_path / "catalog.csv"
    store = tmp_path / "shelf.json"
    csv.write_text("isbn,title,price\n0001,Alpha,1000\n", encoding="utf-8")
    store.write_text(json.dumps({"items": [], "_meta": {"items": {"_auto_id": 0, "id_column": "item_id", "prefix": "S"}}}),
                     encoding="utf-8")
    ws = make_ws(FICTIONAL, selectors=None, params={
        "CATALOG_CSV": str(csv), "LIBRARY_STORE": str(tmp_path / "unused.json"), "LIBRARY_ID": "L1",
        "SHELF_STORE": str(store), "PLACEHOLDER": "(new item)", "HIDDEN": "HIDDEN", "VISIBLE": "VISIBLE"})
    _dump(ws.cfg / "views" / "shelf_items.yaml", SHELF)
    _dump(ws.cfg / "flows" / "catalog_to_shelf.yaml", FLOW)
    ws.reload()
    ws.csv, ws.shelf = csv, store
    return ws


def items(ws):
    return json.loads(ws.shelf.read_text(encoding="utf-8"))["items"]


def stages(ws, op_id):
    return {k: v["status"] for k, v in ws.store.stages(op_id).items() if k != "_meta"}


DESIRED = {"title": "Alpha", "price_jpy": "1000", "state": "VISIBLE"}


def desired_item(it):
    return {k: it.get(k) for k in DESIRED}


def test_staged_insert_without_failure(shelf):
    p = shelf.plan("catalog_to_shelf")
    r = shelf.apply(p)
    assert r["status"] == "applied", r
    assert len(items(shelf)) == 1 and items(shelf)[0]["title"] == "Alpha" and items(shelf)[0]["state"] == "VISIBLE"
    assert stages(shelf, p["ops"][0]["op_id"]) == {"create": "DONE", "content": "DONE", "publish": "DONE"}
    assert shelf.plan("catalog_to_shelf")["status"] == "noop"


@pytest.mark.parametrize("stage", ["create", "content", "publish"])
@pytest.mark.parametrize("when", ["before", "after"])
def test_failure_at_every_stage_is_resumed_to_exactly_one_item(shelf, stage, when):
    p = shelf.plan("catalog_to_shelf")
    shelf.fault_injection["stage_fail"] = {f"insert:{stage}": when}
    r = shelf.apply(p)
    res = r["results"][0]
    if stage == "create" and when == "before":  # nothing happened at all
        assert res["status"] == "FAILED" and items(shelf) == []
        p = shelf.plan("catalog_to_shelf")  # a plain retry
    else:
        assert r["status"] == "stopped" and res["status"] == "PARTIAL", res
        assert len(items(shelf)) == 1  # the placeholder exists ...
        assert shelf.store.binding_for_key("shelf_items", "shelf", {"isbn": "0001"})  # ... and is bound at once
        q = shelf.plan("catalog_to_shelf")  # a new plan never creates a second item
        if (stage, when) == ("publish", "after"):  # every stage landed: D = T observed, the write is settled
            assert q["status"] == "noop" and q["conflicts"] == []
        else:
            assert [(c["kind"], c["key"]) for c in q["conflicts"]] == [("unfinished_operation", {"isbn": "0001"})]
        assert q["ops"] == []
    r = shelf.apply(p)  # forward recovery: same approved plan, from the first unfinished stage
    assert r["status"] == "applied", r
    assert len(items(shelf)) == 1 and desired_item(items(shelf)[0]) == DESIRED
    q = shelf.plan("catalog_to_shelf")
    assert q["status"] == "noop" and q["conflicts"] == []


def test_interrupted_stage_without_postcondition_is_not_rerun(shelf):
    shelf.edit_yaml("views/shelf_items.yaml", lambda d: d["write"]["insert"]["stages"][2].pop("post"))
    p = shelf.plan("catalog_to_shelf")
    shelf.fault_injection["stage_fail"] = {"insert:publish": "after"}
    assert shelf.apply(p)["results"][0]["status"] == "PARTIAL"
    r = shelf.apply(p)  # outcome of 'publish' not observable and retry: never -> stays PARTIAL
    assert r["results"][0]["status"] == "PARTIAL" and "not observable" in r["results"][0]["message"]
    assert len(items(shelf)) == 1


def test_compensation_needs_approval_and_undoes_finished_stages(shelf):
    p = shelf.plan("catalog_to_shelf")
    shelf.fault_injection["stage_fail"] = {"insert:publish": "before"}
    res = shelf.apply(p)["results"][0]
    assert res["status"] == "PARTIAL" and items(shelf)[0]["title"] == "Alpha"
    with shelf.ctx() as c, pytest.raises(ApprovalError, match="explicit approval"):
        compensate_op(shelf.proj, shelf.store, shelf.gen, c, res["op_id"], None)
    assert len(items(shelf)) == 1  # nothing undone without approval
    with shelf.ctx() as c:
        r = compensate_op(shelf.proj, shelf.store, shelf.gen, c, res["op_id"], res["op_id"][:8])
    assert r["status"] == "COMPENSATED" and r["stages"] == ["content", "create"]  # reverse order
    assert items(shelf) == [] and not shelf.store.binding_for_key("shelf_items", "shelf", {"isbn": "0001"})
    assert shelf.apply(p)["results"][0]["status"] == "COMPENSATED"  # the old plan cannot run it again
    q = shelf.plan("catalog_to_shelf")  # not propagated: proposed again
    assert [o["kind"] for o in q["ops"]] == ["insert"] and q["conflicts"] == []
    assert shelf.apply(q)["status"] == "applied" and len(items(shelf)) == 1


def test_compensation_refused_when_a_stage_declares_none(shelf):
    shelf.edit_yaml("views/shelf_items.yaml", lambda d: d["write"]["insert"]["stages"][0].pop("compensate"))
    p = shelf.plan("catalog_to_shelf")
    shelf.fault_injection["stage_fail"] = {"insert:content": "before"}
    res = shelf.apply(p)["results"][0]
    with shelf.ctx() as c, pytest.raises(ApprovalError, match="declares no compensation"):
        compensate_op(shelf.proj, shelf.store, shelf.gen, c, res["op_id"], res["op_id"][:8])
    assert len(items(shelf)) == 1  # nothing was undone half-way


def test_crash_during_a_stage_is_resumed_by_observation(shelf):
    """The process dies mid-stage: the op stays INTENT with a STARTED stage. Re-apply decides by the postcondition."""
    p = shelf.plan("catalog_to_shelf")
    shelf.fault_injection["stage_fail"] = {"insert:content": "after"}
    op_id = shelf.apply(p)["results"][0]["op_id"]
    shelf.store.journal_result(op_id, "INTENT")  # as if the run had been killed
    shelf.store.set_stage(op_id, 1, "content", "STARTED", shelf.store.stages(op_id)["content"]["captured"])
    assert shelf.apply(p)["status"] == "applied"
    assert len(items(shelf)) == 1 and desired_item(items(shelf)[0]) == DESIRED


def test_batch_update_one_read_one_write_one_readback(shelf):
    shelf.csv.write_text("isbn,title,price\n0001,Alpha,1000\n0002,Beta,10\n0003,Gamma,500\n", encoding="utf-8")
    assert shelf.apply(shelf.plan("catalog_to_shelf"))["status"] == "applied"
    shelf.csv.write_text("isbn,title,price\n0001,Alpha 2,1000\n0002,Beta 2,10\n0003,Gamma 2,500\n", encoding="utf-8")
    p = shelf.plan("catalog_to_shelf")
    assert [o["kind"] for o in p["ops"]] == ["update"] * 3
    r = shelf.apply(p)
    assert r["status"] == "applied" and {x["status"] for x in r["results"]} == {"APPLIED"}
    assert all("batch of" in x["message"] for x in r["results"])  # max_rows 2: batches of 2 and 1
    assert sorted(it["title"] for it in items(shelf)) == ["Alpha 2", "Beta 2", "Gamma 2"]


def test_batch_with_a_conflicting_row_writes_nothing(shelf):
    shelf.csv.write_text("isbn,title,price\n0001,Alpha,1000\n0002,Beta,10\n", encoding="utf-8")
    shelf.apply(shelf.plan("catalog_to_shelf"))
    shelf.csv.write_text("isbn,title,price\n0001,Alpha 2,1000\n0002,Beta 2,10\n", encoding="utf-8")
    p = shelf.plan("catalog_to_shelf")
    data = json.loads(shelf.shelf.read_text(encoding="utf-8"))
    data["items"][1]["title"] = "Beta (edited meanwhile)"
    shelf.shelf.write_text(json.dumps(data), encoding="utf-8")
    r = shelf.apply(p)
    assert sorted(x["status"] for x in r["results"]) == ["CONFLICT", "NOT_APPLIED"] and r["status"] == "stopped"
    assert items(shelf)[0]["title"] == "Alpha"  # the screen was not saved


def test_batch_lost_response_is_unknown_for_the_whole_batch(shelf):
    shelf.csv.write_text("isbn,title,price\n0001,Alpha,1000\n0002,Beta,10\n", encoding="utf-8")
    shelf.apply(shelf.plan("catalog_to_shelf"))
    shelf.csv.write_text("isbn,title,price\n0001,Alpha 2,1000\n0002,Beta 2,10\n", encoding="utf-8")
    p = shelf.plan("catalog_to_shelf")
    shelf.fault_injection["mock_fail_after_write"] = 1
    r = shelf.apply(p)
    assert [x["status"] for x in r["results"]] == ["UNKNOWN", "UNKNOWN"]


def test_stage_definitions_are_checked(shelf):
    bad = json.loads(json.dumps(SHELF))
    bad["write"]["insert"]["stages"][1]["steps"][0]["where"] = {"item_id": "cap.nothing"}
    _dump(shelf.cfg / "views" / "shelf_items.yaml", bad)
    with pytest.raises(DSLError, match="no stage captures 'nothing'"):
        load_project(shelf.cfg)
    bad = json.loads(json.dumps(SHELF))
    bad["write"]["insert"]["stages"][1]["post"] = [bad["write"]["insert"]["stages"][1]["steps"][0]]
    _dump(shelf.cfg / "views" / "shelf_items.yaml", bad)
    with pytest.raises(DSLError, match="side-effect free"):
        load_project(shelf.cfg)
    bad = json.loads(json.dumps(SHELF))
    bad["write"]["update"] = {"stages": [{"name": "x", "creates": True, "steps": bad["write"]["update"]["steps"]}]}
    _dump(shelf.cfg / "views" / "shelf_items.yaml", bad)
    with pytest.raises(DSLError, match="only an insert can create"):
        load_project(shelf.cfg)
    bad = json.loads(json.dumps(SHELF))
    bad["write"]["update_batch"]["steps"].insert(
        0, {"op": "mock_assert", "app": APP, "table": "items", "where": {"isbn": "new.isbn"}})
    _dump(shelf.cfg / "views" / "shelf_items.yaml", bad)
    with pytest.raises(DSLError, match="only available inside for_each_op"):
        load_project(shelf.cfg)
