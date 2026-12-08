"""Make-like synchronization (design §7.8) with data deltas, query deltas (§7.3b) and resumption (§7.7).

Part 1 uses the real fs_to_cle definitions on the mock of the surveyed CLE editor (lectures 1-4 published,
files of lectures 1-5 in the folder). Part 2 uses the fictional CSV catalogue -> library pair with a two-level
chain of derived views, to change definitions in the middle of the chain.
"""
import json
import os

import pytest
import yaml
from conftest import FICTIONAL
from test_e2e_lecture_docs import cle, files, lecture_docs, make_files  # noqa: F401 - the `cle` fixture

from dejima.cli import main
from dejima.sync import sync as run_sync


def sync(ws, flow="fs_to_cle", yes=True, **kw):
    return run_sync(ws.proj, ws.store, ws.gen, ws.ctx, flow, confirm=(lambda p: yes), **kw)


def ops(plan):
    return [(o["kind"], o["key"]) for o in plan["ops"]]


def views_of(plan):
    return plan["ivm"]["views"], plan["ivm"]["stats"]


def history(ws, flow="fs_to_cle"):
    scope = f"{ws.site.course}:lecture-docs"
    return ws.store.flow_inputs(flow, scope), ws.store.baselines(flow, scope)


def older(ws, name):
    os.utime(ws.root / name, (1_700_000_000, 1_700_000_000))


# ------------------------------------------------------------------------------------------- fs_to_cle
def test_nothing_changed_is_noop_without_reading_the_target(cle):
    r = sync(cle)
    assert r.status == "noop" and not r.plan["target_read"] and r.plan["ops"] == []
    assert sync(cle).status == "noop"


def test_file_added_is_propagated_then_noop(cle):
    make_files(cle.root, ["第4回：4章v2.pdf"])  # a newer version of lecture 4 is added to the folder
    older(cle, "第4回：4章.pdf")
    r = sync(cle)
    assert r.status == "applied", r.report
    assert ops(r.plan) == [("update", {"lecture_no": 4})]
    assert files(cle.site, "_204_1") == ["第4回：4章v2.pdf"]
    assert r.verify["status"] == "noop"
    views, stats = views_of(r.plan)
    assert views["published_materials"] == "algebraic" and "definition_delta" not in stats["published_materials"]
    again = sync(cle)
    assert again.status == "noop" and not again.plan["target_read"]


def test_file_modified_is_propagated(cle):
    (cle.root / "第2回：2-3章.pdf").write_bytes(b"revised slides")
    r = sync(cle)
    assert r.status == "applied" and ops(r.plan) == [("update", {"lecture_no": 2})]
    assert sync(cle).status == "noop"


def test_raising_the_published_range_propagates_only_the_new_lecture(cle):
    before_p, before_b = history(cle)
    uploads = cle.site.uploads
    cle.params["LECTURE_UP_TO"] = "5"
    r = sync(cle)
    assert r.status == "applied", r.report
    assert ops(r.plan) == [("insert", {"lecture_no": 5})]
    views, stats = views_of(r.plan)
    pm = stats["published_materials"]
    assert views["published_materials"] == "algebraic"            # not a full recomputation
    assert pm["change"] == {"parameters": ["LECTURE_UP_TO"]}
    assert pm["definition_delta"].startswith("query delta: 4 changed selection(s)")  # CTE used twice, x2 (check)
    assert pm["delta_out"] == 1 and r.plan["ivm"]["changed_rows"]["fs_materials"] == 0
    assert r.plan["ivm"]["flow"] == "algebraic" and r.plan["delta"]["added"] == [{"lecture_no": 5}]
    assert cle.site.uploads == uploads + 1
    assert lecture_docs(cle.site, 5)[0][2] == ["第5回：5章.pdf"]
    # the propagation history survives the definition change: the earlier keys are untouched
    after_p, after_b = history(cle)
    assert {k: v for k, v in after_p.items() if k != '{"lecture_no": 5}'} == before_p
    assert {k: v for k, v in after_b.items() if k != '{"lecture_no": 5}'} == before_b
    assert sync(cle).status == "noop"


def test_literal_edit_of_the_view_sql_is_a_query_delta(cle):
    def edit(d):
        d["read"]["transform"]["sql"] = d["read"]["transform"]["sql"].replace("CAST(:LECTURE_UP_TO AS INTEGER)", "5")
        for c in d["read"]["completeness"]["checks"]:
            c["sql"] = c["sql"].replace("CAST(:LECTURE_UP_TO AS INTEGER)", "5")
    cle.edit_yaml("views/published_materials.yaml", edit)
    r = sync(cle)
    assert r.status == "applied" and ops(r.plan) == [("insert", {"lecture_no": 5})]
    views, stats = views_of(r.plan)
    assert views["published_materials"] == "algebraic"
    assert stats["published_materials"]["change"]["definition"] is True
    assert stats["published_materials"]["definition_delta"].startswith("query delta")


def test_lowering_the_range_removes_nothing_from_the_target(cle):
    cle.params["LECTURE_UP_TO"] = "3"
    r = sync(cle)
    assert r.plan["delta"]["removed"] == [{"lecture_no": 4}]
    assert r.plan["ops"] == [] and r.status in ("noop", "blocked")  # policy delete: never
    assert len(lecture_docs(cle.site, 4)) == 1


def test_file_added_and_range_raised_at_once(cle):
    make_files(cle.root, ["第3回：3章v2.pdf", "第5回：5章v2.pdf"])
    older(cle, "第3回：3章.pdf")
    older(cle, "第5回：5章.pdf")
    cle.params["LECTURE_UP_TO"] = "5"
    r = sync(cle)
    assert r.status == "applied", r.report
    assert ops(r.plan) == [("update", {"lecture_no": 3}), ("insert", {"lecture_no": 5})]
    assert {o["key"]["lecture_no"]: o["after"]["filename"] for o in r.plan["ops"]} == {
        3: "第3回：3章v2.pdf", 5: "第5回：5章v2.pdf"}
    views, stats = views_of(r.plan)
    assert views["published_materials"] == "algebraic" and stats["published_materials"]["delta_in"] > 0
    assert stats["published_materials"]["definition_delta"].startswith("query delta")
    assert sync(cle).status == "noop"


def test_failed_update_is_resumed_by_the_next_sync(cle):
    cle.params["LECTURE_UP_TO"] = "5"
    cle.fault_injection["stage_fail"] = {"insert:content": "before"}
    r = sync(cle)
    assert r.status == "failed" and r.report["results"][0]["status"] == "PARTIAL"
    did = cle.site.created_docs[0]
    cle.fault_injection.clear()
    r = sync(cle)  # the new plan is blocked by the unfinished insert: that plan is resumed
    assert r.status == "applied" and r.resumed is not None, r
    assert cle.site.created_docs == [did]  # no second document
    assert lecture_docs(cle.site, 5) == [(did, "VISIBLE", ["第5回：5章.pdf"])]
    assert sync(cle).status == "noop"


def test_without_approval_nothing_is_written(cle):
    cle.params["LECTURE_UP_TO"] = "5"
    uploads = cle.site.uploads
    r = sync(cle, yes=False)
    assert r.status == "not_approved" and cle.site.uploads == uploads
    r = sync(cle, yes=False, approve=r.plan["plan_hash"][:12])  # the reviewed plan, approved by its hash
    assert r.status == "applied" and cle.site.uploads == uploads + 1


def test_failure_between_view_saves_resumes_from_the_change_log(cle, monkeypatch):
    """The source view was saved, then the run failed before the flow mapping: the next run takes the
    unseen delta from the change log instead of rebuilding."""
    from dejima import ivm

    make_files(cle.root, ["第4回：4章v2.pdf"])
    older(cle, "第4回：4章.pdf")
    orig = ivm.Maintainer.refresh_flow

    def boom(self, flow, target):
        for s in flow.sources:
            self.refresh(s)
        raise RuntimeError("crash after the views were saved")
    monkeypatch.setattr(ivm.Maintainer, "refresh_flow", boom)
    with pytest.raises(RuntimeError):
        sync(cle)
    monkeypatch.setattr(ivm.Maintainer, "refresh_flow", orig)
    r = sync(cle, dry_run=True)
    assert ops(r.plan) == [("update", {"lecture_no": 4})]
    assert r.plan["ivm"]["flow"] == "algebraic"
    assert r.plan["ivm"]["flow_stats"]["resumed_inputs"] == ["published_materials"]
    assert r.plan["ivm"]["views"]["published_materials"] == "none"


def test_cli_sync_noop_and_non_interactive_refusal(cle, capsys, monkeypatch):
    args = ["--config", str(cle.cfg), "--generated", str(cle.gen), "--selectors", str(cle.selectors)]
    monkeypatch.setenv("DEJIMA_HOME", str(cle.home))
    for k, v in cle.params.items():
        monkeypatch.setenv(f"DEJIMA_PARAM_{k}", v)
    cle.store.close()
    assert main(args + ["sync", "--flow", "fs_to_cle"]) == 0
    out = capsys.readouterr().out
    assert "NOOP: fs_to_cle is up to date (target not read)" in out
    assert "view:published_materials" in out
    monkeypatch.setenv("DEJIMA_PARAM_LECTURE_UP_TO", "5")
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    assert main(args + ["sync", "--flow", "fs_to_cle"]) == 1  # no terminal, no --approve: nothing applied
    out = capsys.readouterr().out
    assert "parameters changed: LECTURE_UP_TO" in out and "--approve" in out
    assert lecture_docs(cle.site, 5) == []
    assert main(args + ["status", "--flow", "fs_to_cle"]) == 0
    assert "pending keys=1" in capsys.readouterr().out


# --------------------------------------------------------------- two-level chain (fictional application)
CHEAP = {
    "version": 1, "view": "cheap_books", "description": "books up to MAX_PRICE",
    "schema": {"columns": {"isbn": {"type": "string", "nullable": False},
                           "title": {"type": "string", "nullable": False},
                           "price": {"type": "decimal", "nullable": True}},
               "primary_key": ["isbn"]},
    "capabilities": ["read"], "scope": {"kind": "fixed", "id": "cheap"},
    "read": {"driver": "view", "steps": [{"op": "read_view", "view": "book_catalog", "into": "books"}],
             "transform": {"sql": "SELECT isbn, title, price FROM books "
                                  "WHERE CAST(price AS REAL) <= CAST(:MAX_PRICE AS REAL)"}},
}
SHORT = {
    "version": 1, "view": "short_cheap_books", "description": "cheap books with a short title",
    "schema": {"columns": {"isbn": {"type": "string", "nullable": False},
                           "title": {"type": "string", "nullable": False},
                           "price": {"type": "decimal", "nullable": True}},
               "primary_key": ["isbn"]},
    "capabilities": ["read"], "scope": {"kind": "fixed", "id": "short"},
    "read": {"driver": "view", "steps": [{"op": "read_view", "view": "cheap_books", "into": "c"}],
             "transform": {"sql": "SELECT isbn, title, price FROM c WHERE length(title) <= CAST(:MAX_LEN AS INTEGER)"}},
}
FLOW = {
    "version": 1, "flow": "short_to_library", "sources": ["short_cheap_books"], "target": "library_books",
    "mapping": {"sql": "SELECT isbn, title, price AS price_jpy FROM short_cheap_books",
                "key": ["isbn"], "managed_columns": ["title", "price_jpy"]},
    "policy": {"insert": "approve", "update": "approve", "propagation": "delta"},
}


@pytest.fixture
def chain(make_ws, tmp_path):
    csv = tmp_path / "catalog.csv"
    lib = tmp_path / "library.json"
    csv.write_text("isbn,title,price\n0001,Alpha,1000\n0002,Beta,10\n0003,Gamma,500\n0004,Epsilon,550\n"
                   "0005,Eta,800\n", encoding="utf-8")
    lib.write_text(json.dumps({"books": []}), encoding="utf-8")
    ws = make_ws(FICTIONAL, selectors=None, params={"CATALOG_CSV": str(csv), "LIBRARY_STORE": str(lib),
                                                    "LIBRARY_ID": "L1", "MAX_PRICE": "600", "MAX_LEN": "5"})
    for d, name in ((CHEAP, "views/cheap_books.yaml"), (SHORT, "views/short_cheap_books.yaml"),
                    (FLOW, "flows/short_to_library.yaml")):
        (ws.cfg / name).write_text(yaml.safe_dump(d, allow_unicode=True, sort_keys=False), encoding="utf-8")
    ws.reload()
    ws.csv, ws.lib = csv, lib
    r = sync(ws, "short_to_library")
    assert r.status == "applied" and ops(r.plan) == [("insert", {"isbn": "0002"}), ("insert", {"isbn": "0003"})]
    return ws


def library(ws):
    return sorted(b["isbn"] for b in json.loads(ws.lib.read_text(encoding="utf-8"))["books"])


def test_upstream_definition_change_cascades_through_the_chain(chain):
    chain.params["MAX_PRICE"] = "1000"  # Alpha (1000) and Eta (800) enter cheap_books; both have short titles
    r = sync(chain, "short_to_library")
    assert r.status == "applied", r.report
    assert ops(r.plan) == [("insert", {"isbn": "0001"}), ("insert", {"isbn": "0005"})]
    views, stats = views_of(r.plan)
    assert stats["cheap_books"]["definition_delta"].startswith("query delta")
    assert views["short_cheap_books"] == "algebraic" and "change" not in stats["short_cheap_books"]
    assert stats["short_cheap_books"]["delta_in"] == 2  # its own definition is unchanged: plain data delta
    assert library(chain) == ["0001", "0002", "0003", "0005"]
    assert sync(chain, "short_to_library").status == "noop"


def test_downstream_definition_change_leaves_upstream_untouched(chain):
    chain.params["MAX_LEN"] = "7"  # Epsilon (550, 7 letters) enters
    r = sync(chain, "short_to_library")
    assert r.status == "applied" and ops(r.plan) == [("insert", {"isbn": "0004"})]
    views, stats = views_of(r.plan)
    assert views["cheap_books"] == "none"
    assert stats["short_cheap_books"]["change"] == {"parameters": ["MAX_LEN"]}
    assert stats["short_cheap_books"]["definition_delta"].startswith("query delta: 1")


def test_definition_change_without_effect_stops_the_cascade(chain):
    chain.params["MAX_PRICE"] = "580"  # no book priced between 580 and 600
    r = sync(chain, "short_to_library")
    assert r.status == "noop" and not r.plan["target_read"]
    views, stats = views_of(r.plan)
    assert views["cheap_books"] == "algebraic" and stats["cheap_books"]["delta_out"] == 0
    assert views["short_cheap_books"] == "none" and r.plan["ivm"]["flow"] == "none"


def test_data_and_definition_change_in_the_chain_at_once(chain):
    chain.csv.write_text(chain.csv.read_text(encoding="utf-8") + "0006,Zeta,700\n", encoding="utf-8")
    chain.params["MAX_PRICE"] = "750"
    chain.params["MAX_LEN"] = "7"
    r = sync(chain, "short_to_library")
    assert r.status == "applied", r.report
    assert ops(r.plan) == [("insert", {"isbn": "0004"}), ("insert", {"isbn": "0006"})]
    assert sync(chain, "short_to_library").status == "noop"
    with chain.ctx() as c:  # oracle: the maintained views equal their full recomputation
        from dejima.ivm import Maintainer
        mt = Maintainer(chain.proj, chain.store, chain.gen, c)
        assert mt.check("cheap_books") == [] and mt.check("short_cheap_books") == []


def test_unsupported_definition_change_rebuilds_safely(chain):
    def edit(d):
        d["read"]["transform"]["sql"] = ("SELECT isbn, upper(title) AS title, price FROM c "
                                         "WHERE length(title) <= CAST(:MAX_LEN AS INTEGER)")
    chain.edit_yaml("views/short_cheap_books.yaml", edit)
    r = sync(chain, "short_to_library")
    views, stats = views_of(r.plan)
    assert stats["short_cheap_books"]["definition_delta"].startswith("rebuilt: operator 2 (Project)")
    assert r.status == "applied" and ops(r.plan) == [("update", {"isbn": "0002"}), ("update", {"isbn": "0003"})]
    assert sync(chain, "short_to_library").status == "noop"
