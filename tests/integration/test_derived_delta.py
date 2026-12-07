"""Derived views (view driver: SQL over other views) and incremental propagation
(policy.propagation: delta), on the fictional CSV catalogue -> mock library pair.

Mirrors the lecture case: base view = the whole catalogue, derived view = the part published so far
(price <= MAX_PRICE, like lecture_no <= LECTURE_UP_TO); raising the bound adds rows, and only those
rows are propagated."""
import json

import pytest
import yaml
from conftest import FICTIONAL

from dejima.dsl import DSLError, load_project
from dejima.planner import init_delta

DERIVED = {
    "version": 1, "view": "cheap_books", "description": "books up to MAX_PRICE",
    "schema": {"columns": {"isbn": {"type": "string", "nullable": False},
                           "title": {"type": "string", "nullable": False},
                           "price": {"type": "decimal", "nullable": True}},
               "primary_key": ["isbn"]},
    "capabilities": ["read"], "scope": {"kind": "fixed", "id": "cheap"},
    "read": {"driver": "view",
             "steps": [{"op": "read_view", "view": "book_catalog", "into": "books"}],
             "transform": {"sql": "SELECT isbn, title, price FROM books "
                                  "WHERE CAST(price AS REAL) <= CAST(:MAX_PRICE AS REAL)"}},
}
FLOW = {
    "version": 1, "flow": "cheap_to_library", "sources": ["cheap_books"], "target": "library_books",
    "mapping": {"sql": "SELECT isbn, title, price AS price_jpy FROM cheap_books",
                "key": ["isbn"], "managed_columns": ["title", "price_jpy"]},
    "policy": {"insert": "approve", "update": "approve", "propagation": "delta"},
}


def _dump(path, data):
    path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")


@pytest.fixture
def lib(make_ws, tmp_path):
    csv = tmp_path / "catalog.csv"
    store = tmp_path / "library.json"
    csv.write_text("isbn,title,price\n0001,Alpha,1000\n0002,Beta,10\n0003,Gamma,500\n", encoding="utf-8")
    # the target already holds what was published by hand (Beta with a locally edited title, Gamma)
    store.write_text(json.dumps({"books": [{"isbn": "0002", "title": "Beta (hand made)", "price_jpy": "10"},
                                           {"isbn": "0003", "title": "Gamma", "price_jpy": "500"}]}),
                     encoding="utf-8")
    ws = make_ws(FICTIONAL, selectors=None, params={"CATALOG_CSV": str(csv), "LIBRARY_STORE": str(store),
                                                    "LIBRARY_ID": "L1", "MAX_PRICE": "600"})
    _dump(ws.cfg / "views" / "cheap_books.yaml", DERIVED)
    _dump(ws.cfg / "flows" / "cheap_to_library.yaml", FLOW)
    ws.reload()
    ws.csv, ws.lib = csv, store
    return ws


def books(ws):
    return {b["isbn"]: b for b in json.loads(ws.lib.read_text(encoding="utf-8"))["books"]}


def init(ws):
    with ws.ctx() as c:
        return init_delta(ws.proj, "cheap_to_library", ws.store, ws.gen, c)


def test_derived_view_is_sql_over_the_base_view(lib):
    from dejima.compiler import load_adapter
    from dejima.planner import attach_views

    with lib.ctx() as c:
        attach_views(c, lib.proj, lib.gen)
        s = load_adapter(lib.proj, "cheap_books", lib.gen).read(c)
    assert s.complete and sorted(r["isbn"] for r in s.rows) == ["0002", "0003"]
    assert {r["isbn"]: r["price"] for r in s.rows}["0002"] == "10"  # typed as in the base view (decimal)


def set_title(ws, isbn, title):
    data = json.loads(ws.lib.read_text(encoding="utf-8"))
    for bk in data["books"]:
        if bk["isbn"] == isbn:
            bk["title"] = title
    ws.lib.write_text(json.dumps(data), encoding="utf-8")


def test_verified_init_records_only_rows_observed_equal(lib):
    r = init(lib)  # Gamma is in the library as desired; Beta's title was edited by hand
    assert r["keys"] == ['{"isbn": "0003"}']
    assert r["mismatched"] == [{"key": {"isbn": "0002"}, "columns": ["title"]}] and r["pending"] == 1
    p = lib.plan("cheap_to_library")  # the unverified row is not treated as propagated: it is pending
    assert p["delta"]["added"] == [{"isbn": "0002"}] and p["delta"]["unchanged"] == 1
    assert [(c["kind"], c["key"]) for c in p["conflicts"]] == [("initial_adoption", {"isbn": "0002"})]
    lib.params["MAX_PRICE"] = "5"  # Gamma leaves D; Beta stays pending; nothing missing is invented
    lib.csv.write_text("isbn,title,price\n0001,Alpha,1000\n0002,Beta,4\n0003,Gamma,500\n", encoding="utf-8")
    assert init(lib)["keys"] == [] and lib.store.flow_inputs("cheap_to_library", "library:L1") == {}


def test_verified_init_reports_missing_rows(lib):
    lib.lib.write_text(json.dumps({"books": [{"isbn": "0003", "title": "Gamma", "price_jpy": "500"}]}), encoding="utf-8")
    r = init(lib)
    assert r["missing"] == [{"isbn": "0002"}] and r["keys"] == ['{"isbn": "0003"}']
    p = lib.plan("cheap_to_library")
    assert [(o["kind"], o["key"]) for o in p["ops"]] == [("insert", {"isbn": "0002"})]


def test_raising_the_bound_propagates_only_the_new_row(lib):
    set_title(lib, "0002", "Beta")
    r = init(lib)  # Beta and Gamma are in the library as desired: verified and recorded as propagated
    assert r["keys"] == ['{"isbn": "0002"}', '{"isbn": "0003"}'] and r["mismatched"] == []
    p = lib.plan("cheap_to_library")
    assert p["status"] == "noop" and p["delta"]["unchanged"] == 2
    set_title(lib, "0002", "Beta (hand made)")  # a later manual edit of a propagated row: not looked at
    p = lib.plan("cheap_to_library")
    assert p["status"] == "noop" and p["conflicts"] == [] and p["kept"] == []
    lib.params["MAX_PRICE"] = "2000"  # the course progresses: Alpha is published now
    p = lib.plan("cheap_to_library")
    assert [len(p["delta"][k]) for k in ("added", "changed", "removed")] == [1, 0, 0]
    assert [(o["kind"], o["key"]) for o in p["ops"]] == [("insert", {"isbn": "0001"})]
    assert lib.apply(p)["status"] == "applied"
    assert books(lib)["0001"] == {"isbn": "0001", "title": "Alpha", "price_jpy": "1000"}
    assert books(lib)["0002"]["title"] == "Beta (hand made)"  # untouched
    p = lib.plan("cheap_to_library")
    assert p["status"] == "noop" and p["delta"]["unchanged"] == 3 and not p["delta"]["added"]


def test_a_changed_published_row_is_propagated(lib):
    set_title(lib, "0002", "Beta")
    init(lib)
    lib.csv.write_text("isbn,title,price\n0001,Alpha,1000\n0002,Beta,10\n0003,Gamma,550\n", encoding="utf-8")
    p = lib.plan("cheap_to_library")
    assert p["delta"]["changed"] == [{"isbn": "0003"}]
    # verified init recorded the observed equality as the baseline: an ordinary source change
    assert p["conflicts"] == [] and [(o["kind"], o["key"], o["reason"]) for o in p["ops"]] == [
        ("update", {"isbn": "0003"}, "source_changed")]
    assert lib.apply(p)["status"] == "applied" and books(lib)["0003"]["price_jpy"] == "550"
    assert lib.plan("cheap_to_library")["delta"]["changed"] == []


def test_removal_is_reported_once_and_never_deleted(lib):
    set_title(lib, "0002", "Beta")
    init(lib)
    lib.params["MAX_PRICE"] = "100"
    p = lib.plan("cheap_to_library")
    assert p["delta"]["removed"] == [{"isbn": "0003"}] and p["ops"] == []
    assert "0003" in books(lib)
    assert lib.plan("cheap_to_library")["delta"]["removed"] == []


def test_without_init_every_row_is_new(lib):
    p = lib.plan("cheap_to_library")
    assert len(p["delta"]["added"]) == 2  # Beta differs in the target: reported, not silently skipped
    assert p["status"] in ("ready", "blocked")


def test_init_delta_only_for_delta_flows(lib):
    from dejima.planner import PlanStopped

    with lib.ctx() as c, pytest.raises(PlanStopped, match="propagation: delta"):
        init_delta(lib.proj, "catalog_to_library", lib.store, lib.gen, c)


def test_derived_view_definitions_are_checked(lib):
    bad = json.loads(json.dumps(DERIVED))
    bad["read"]["steps"][0]["view"] = "no_such_view"
    _dump(lib.cfg / "views" / "cheap_books.yaml", bad)
    with pytest.raises(DSLError, match="unknown view 'no_such_view'"):
        load_project(lib.cfg)
    bad["read"]["steps"][0]["view"] = "cheap_books"  # reads itself
    _dump(lib.cfg / "views" / "cheap_books.yaml", bad)
    with pytest.raises(DSLError, match="cycle"):
        load_project(lib.cfg)
    sens = yaml.safe_load((lib.cfg / "views" / "book_catalog.yaml").read_text(encoding="utf-8"))
    sens["safety"] = {"sensitive": True}
    _dump(lib.cfg / "views" / "book_catalog.yaml", sens)
    _dump(lib.cfg / "views" / "cheap_books.yaml", DERIVED)
    with pytest.raises(DSLError, match="must be declared safety.sensitive"):
        load_project(lib.cfg)


def test_duplicate_yaml_keys_are_rejected(lib):
    p = lib.cfg / "views" / "cheap_books.yaml"
    p.write_text(p.read_text(encoding="utf-8") + "description: twice\n", encoding="utf-8")
    with pytest.raises(DSLError, match="duplicate key 'description'"):
        load_project(lib.cfg)
