"""Executor: approved plan -> journaled, verified writes (design §8.1).

Order per operation: journal intent -> precondition read -> apply -> readback
-> binding/baseline commit. The first non-success stops the run. An outcome
that cannot be determined (lost response) is journaled as UNKNOWN and is never
retried automatically; ``resolve`` records the operator's decision.

No atomicity or exactly-once is claimed: the external UI has no
compare-and-swap, so a race between precondition and apply remains.
"""
from __future__ import annotations

import json
from datetime import datetime

from .adapter import ApplyStatus, Blocked, Context, DejimaError, Mutation, ReadFailure, now
from .compiler import load_adapter
from .dsl import Project
from .planner import attach_views
from .runtime import StageJournal
from .store import Store, apply_lock, key_json


class ApprovalError(Exception):
    pass


class ApplyStopped(Exception):
    pass


def check_approval(proj: Project, plan: dict, approve: str | None) -> None:
    flow = proj.flows.get(plan["flow_id"])
    if flow is None:
        raise ApprovalError("flow no longer exists")
    if plan["status"] not in ("ready", "stopped"):  # 'stopped' = resume; finished ops are skipped by op_id
        raise ApprovalError(f"plan status is '{plan['status']}', only 'ready' (or resumable 'stopped') plans can be applied")
    if not approve or len(approve) < 8 or not plan["plan_hash"].startswith(approve.lower()):
        raise ApprovalError(
            f"explicit approval required: pass --approve with at least the first 8 characters of the plan hash "
            f"({plan['plan_hash'][:8]}...) after reviewing the plan"
        )
    if datetime.fromisoformat(plan["expires_at"]) < now():
        raise ApprovalError("plan expired; run plan again and re-approve")
    if proj.flow_hash(plan["flow_id"]) != plan["config_hash"]:
        raise ApprovalError("configuration changed since the plan was made; re-plan and re-approve")
    tv = proj.views[flow.target]
    if tv.safety.production_gate and flow.policy.production_enabled is not True:
        raise ApprovalError(
            f"target {flow.target} is production-gated and flow {flow.flow} has production_enabled: false"
        )
    for op in plan["ops"]:
        if getattr(flow.policy, op["kind"], "never") != "approve":
            raise ApprovalError(f"policy does not permit {op['kind']}")


def _managed(row, cols):
    return None if row is None else {c: row.get(c) for c in cols}


class StoreJournal(StageJournal):
    """Stage journal persisted in the local store right away (design §9.2): survives a crash mid-write.
    Binding the created item is recorded at once, so a re-plan never creates a second one."""

    def __init__(self, store: Store, op_id: str, target, scope: str, key: dict):
        super().__init__()
        self.store, self.op_id, self.target, self.scope, self.key = store, op_id, target, scope, key

    def get(self):
        return {k: v for k, v in self.store.stages(self.op_id).items() if k != "_meta"}

    def set(self, idx, name, status, captured=None, message=""):
        self.store.set_stage(self.op_id, idx, name, status, captured, message)

    def get_meta(self):
        return self.store.stages(self.op_id).get("_meta", {}).get("captured", {})

    def set_meta(self, meta):
        self.store.set_stage(self.op_id, -1, "_meta", "META", meta)

    def bind(self, native_id):
        if self.target.IDENTITY and not self.store.binding_for_key(self.target.VIEW_ID, self.scope, self.key):
            self.store.put_binding(self.target.VIEW_ID, self.scope, self.key, native_id,
                                   {c: None for c in self.target.IDENTITY["recorded_columns"]}, verified=False)


def _blocked_for_plan(target, ops) -> list[str]:
    kinds = {o["kind"] for o in ops}
    reasons = list(target.BLOCKED_READ)
    for k in sorted(kinds):
        reasons += target.blocked_write_for("update_batch" if (k == "update" and target.BATCH) else k)
    return reasons


def apply_plan(proj: Project, store: Store, gen_dir, ctx: Context, plan_id: str, approve: str | None) -> dict:
    plan = store.load_plan(plan_id)
    if plan is None:
        raise ApprovalError(f"plan {plan_id} not found (or prefix ambiguous)")
    check_approval(proj, plan, approve)
    flow = proj.flows[plan["flow_id"]]
    target = load_adapter(proj, flow.target, gen_dir)
    blocked = _blocked_for_plan(target, plan["ops"])
    if blocked:
        raise ApprovalError(f"{flow.target} is not writable yet: " + "; ".join(blocked))
    if target.scope_id(ctx) != plan["target_scope"]:
        raise ApprovalError("target scope differs from the plan's scope")
    managed = plan["managed_columns"]
    asserted = set(target.IDENTITY["recorded_columns"]) if target.IDENTITY else set()
    observed_cols = [c for c in managed if c not in asserted]

    def eq(a, b, cols):
        if a is None or b is None:
            return a is b
        return all(target.compare_value(c, a.get(c)) == target.compare_value(c, b.get(c)) for c in cols)

    attach_views(ctx, proj, gen_dir)
    # upload roots: roots of filesystem source views (also those read through derived views)
    roots = []
    for s in sorted({b for src in flow.sources for b in proj.base_views(src)}):
        for st in proj.views[s].read.steps:
            if st.op == "scan_files" and st.root:
                from .dsl import substitute

                roots.append(substitute(st.root, ctx.params))
    from pathlib import Path

    ctx.upload_roots = tuple(Path(r).resolve() for r in roots)
    ctx.bindings = store

    report = {"plan_id": plan["plan_id"], "results": [], "status": "running"}
    run_id = store.new_run("apply", flow.flow, plan["plan_id"], plan["config_hash"])
    pk = list(target.PRIMARY_KEY)
    with apply_lock(store.home):
        try:
            singles = [(seq, op) for seq, op in enumerate(plan["ops"]) if not (target.BATCH and op["kind"] == "update")]
            batched = [(seq, op) for seq, op in enumerate(plan["ops"]) if target.BATCH and op["kind"] == "update"]
            groups = [[x] for x in singles]
            n = target.BATCH["max_rows"] if target.BATCH else 1
            groups += [batched[i:i + n] for i in range(0, len(batched), n)]
            for group in groups:
                if len(group) == 1 and not (target.BATCH and group[0][1]["kind"] == "update"):
                    seq, op = group[0]
                    results = [_apply_one(store, target, ctx, flow, plan, op, seq, run_id, managed, observed_cols, asserted, eq)]
                else:
                    results = _apply_batch(store, target, ctx, flow, plan, group, run_id, managed, observed_cols, eq)
                report["results"].extend(results)
                for (seq, op), res in zip(group, results):
                    if flow.policy.propagation == "delta" and res["status"] in ("APPLIED", "ALREADY_APPLIED"):
                        store.commit_input(flow.flow, plan["target_scope"], key_json(op["key"], pk), _managed(op["after"], managed))
                bad = [r for r in results if r["status"] not in ("APPLIED", "ALREADY_APPLIED")]
                if bad:
                    r = bad[0]
                    hint = ("; re-run apply to resume, or `dejima compensate --op ...` (approval needed)"
                            if r["status"] == "PARTIAL" else "")
                    raise ApplyStopped(f"stopped at {r['kind']} {r['key']}: {r['status']} {r['message']}{hint}")
            # final verification: collateral changes + baselines for noops
            snap = target.read(ctx)
            if not snap.complete:
                raise ApplyStopped(f"final read incomplete: {snap.diagnostics}")
            T = {key_json(r, pk): r for r in snap.rows}
            touched = {key_json(op["key"], pk) for op in plan["ops"]}
            collateral = []
            for kj, before in plan["target_managed"].items():
                if kj in touched:
                    continue
                now_row = _managed(T.get(kj), managed)
                if not eq(now_row, before, observed_cols):
                    collateral.append({"key": json.loads(kj), "before": before, "now": now_row})
            report["collateral_changes"] = collateral
            for n in plan["noops"]:
                kj = key_json(n["key"], pk)
                cur, des = _managed(T.get(kj), managed), plan["desired_managed"].get(kj)
                if des is not None and eq(cur, des, managed):
                    store.commit_baseline(flow.flow, plan["target_scope"], kj, des)
            if collateral:
                raise ApplyStopped(f"rows not in the plan changed during apply: {collateral}")
            report["status"] = "applied"
            store.set_plan_status(plan["plan_id"], "applied")
            store.finish_run(run_id, "ok")
        except (ApplyStopped, DejimaError) as e:
            report["status"] = "stopped"
            report["message"] = str(e)
            store.set_plan_status(plan["plan_id"], "stopped")
            store.finish_run(run_id, "stopped", str(e))
        finally:
            ctx.close()
    return report


def _apply_one(store, target, ctx, flow, plan, op, seq, run_id, managed, observed_cols, asserted, eq) -> dict:
    scope = plan["target_scope"]
    key, kind = op["key"], op["kind"]
    prior = store.op_status(op["op_id"])
    base = {"op_id": op["op_id"], "kind": kind, "key": key}
    if prior and prior["status"] in ("APPLIED", "ALREADY_APPLIED"):
        return {**base, "status": prior["status"], "message": "done in an earlier run"}
    staged = kind in target.STAGES and any(k != "_meta" for k in store.stages(op["op_id"]))
    if prior and prior["status"] in ("UNKNOWN", "INTENT") and not staged:
        return {**base, "status": "UNKNOWN",
                "message": "outcome of an earlier attempt is unknown; inspect and run `dejima resolve` (no automatic retry)"}
    if prior and prior["status"] == "COMPENSATED":
        return {**base, "status": "COMPENSATED", "message": "this operation was compensated; re-plan"}
    journal = StoreJournal(store, op["op_id"], target, scope, key)
    if prior and (prior["status"] == "PARTIAL" or staged):  # forward recovery: first unfinished stage (§9.3)
        store.journal_intent(op, plan["plan_id"], run_id, seq)
        return _run_write(store, target, ctx, flow, plan, op, managed, observed_cols, asserted, eq, journal,
                          op.get("before"), resumed=True)
    store.journal_intent(op, plan["plan_id"], run_id, seq)
    if op.get("adopt_native_id") and not store.binding_for_key(target.VIEW_ID, scope, key):
        try:  # local state only: bind the planned existing item, then update it like any bound row
            target.adopt_binding(op["adopt_native_id"], op["after"], key, ctx)
        except (ReadFailure, Blocked) as e:
            store.journal_result(op["op_id"], "CONFLICT", f"adoption: {e}", type(e).__name__)
            return {**base, "status": "CONFLICT", "message": f"adoption refused: {e}"}
    try:
        cur = target.read_key(key, ctx)
    except (ReadFailure, Blocked) as e:
        store.journal_result(op["op_id"], "FAILED", f"precondition read: {e}", type(e).__name__)
        return {**base, "status": "FAILED", "message": f"precondition read failed: {e}"}
    after_m, before_m = _managed(op["after"], managed), _managed(op["before"], managed)
    cur_m = _managed(cur, managed)
    if kind == "insert":
        if cur is not None:
            st = "ALREADY_APPLIED" if eq(cur_m, after_m, managed) else "CONFLICT"
            store.journal_result(op["op_id"], st, "row exists at precondition")
            return {**base, "status": st, "message": "target row already exists"}
        if target.IDENTITY and store.binding_for_key(target.VIEW_ID, scope, key):
            store.journal_result(op["op_id"], "CONFLICT", "bound item missing from target")
            return {**base, "status": "CONFLICT", "message": "a bound item for this key disappeared from the target"}
    else:
        if cur is None:
            store.journal_result(op["op_id"], "CONFLICT", "row vanished")
            return {**base, "status": "CONFLICT", "message": "target row vanished since plan"}
        if eq(cur_m, after_m, managed):
            store.journal_result(op["op_id"], "ALREADY_APPLIED")
            store.commit_baseline(flow.flow, scope, key_json(key, list(key)), after_m)
            return {**base, "status": "ALREADY_APPLIED", "message": ""}
        if not eq(cur_m, before_m, managed):
            store.journal_result(op["op_id"], "CONFLICT", "target changed since plan")
            return {**base, "status": "CONFLICT", "message": f"target changed since plan: {cur_m} != {before_m}"}
        ok, why = target.guard_ok(kind, cur)
        if not ok:
            store.journal_result(op["op_id"], "CONFLICT", why)
            return {**base, "status": "CONFLICT", "message": why}
    return _run_write(store, target, ctx, flow, plan, op, managed, observed_cols, asserted, eq, journal, cur)


def _run_write(store, target, ctx, flow, plan, op, managed, observed_cols, asserted, eq, journal, cur, resumed=False) -> dict:
    scope = plan["target_scope"]
    key, kind = op["key"], op["kind"]
    base = {"op_id": op["op_id"], "kind": kind, "key": key}
    after_m, before_m = _managed(op["after"], managed), _managed(op["before"], managed)
    mutation = Mutation(op["op_id"], target.VIEW_ID, kind, key, cur, op["after"])
    try:
        res = target.apply(mutation, ctx, journal)
    except Exception as e:  # noqa: BLE001
        res = None
        store.journal_result(op["op_id"], "UNKNOWN", f"{type(e).__name__}: {e}", type(e).__name__)
        return {**base, "status": "UNKNOWN", "message": f"{type(e).__name__}: {e}"}
    if res.status == ApplyStatus.PARTIAL:
        store.journal_result(op["op_id"], "PARTIAL", res.message, None, res.native_id)
        return {**base, "status": "PARTIAL", "message": res.message, "stages": journal.get()}
    if res.status != ApplyStatus.APPLIED:
        extra = ""
        if res.status == ApplyStatus.UNKNOWN and target.IDENTITY and kind == "insert":
            try:
                c = target.find_claim_candidates(op["after"], ctx)
                extra = f"; candidates={[r[target.IDENTITY['native_key']] for r in c]}"
            except DejimaError as e:
                extra = f"; candidate lookup failed: {e}"
        store.journal_result(op["op_id"], res.status.value, res.message + extra)
        return {**base, "status": res.status.value, "message": res.message + extra}
    if res.native_id is not None:
        recorded = {c: op["after"].get(c) for c in target.IDENTITY["recorded_columns"]}
        store.put_binding(target.VIEW_ID, scope, key, res.native_id, recorded, verified=False)
    # readback
    try:
        rb = target.read_key(key, ctx)
    except (ReadFailure, Blocked) as e:
        store.journal_result(op["op_id"], "UNKNOWN", f"readback failed: {e}", type(e).__name__, res.native_id)
        return {**base, "status": "UNKNOWN", "message": f"applied but readback failed: {e}"}
    if not eq(_managed(rb, managed), after_m, observed_cols):
        store.journal_result(op["op_id"], "FAILED", f"readback mismatch: {_managed(rb, managed)}", None, res.native_id)
        return {**base, "status": "FAILED", "message": f"readback mismatch: got {_managed(rb, managed)}, want {after_m}"}
    if target.IDENTITY:
        store.update_recorded(target.VIEW_ID, scope, key, {c: op["after"].get(c) for c in asserted})
    store.commit_baseline(flow.flow, scope, key_json(key, list(key)), after_m)
    changed = [c for c in managed if before_m is None or
               target.compare_value(c, before_m.get(c)) != target.compare_value(c, after_m.get(c))]
    unobservable = [c for c in changed if c in asserted]
    if unobservable and len(unobservable) == len(changed):
        verification = "asserted"
        msg = f"applied; changed column(s) {unobservable} are not observable in the target: NOT verified by readback"
    elif unobservable:
        verification = "partial"
        msg = f"verified by readback except {unobservable} (not observable, asserted)"
    else:
        verification, msg = "observed", "verified by readback"
    if resumed:
        msg = "resumed: " + msg
    store.journal_result(op["op_id"], "APPLIED", msg, None, res.native_id)
    return {**base, "status": "APPLIED", "message": msg, "verification": verification, "native_id": res.native_id}


def _apply_batch(store, target, ctx, flow, plan, group, run_id, managed, observed_cols, eq) -> list[dict]:
    """Screen-level batch update (design §9.5): one precondition read, one write, one readback."""
    scope = plan["target_scope"]
    pk = list(target.PRIMARY_KEY)
    out: dict[str, dict] = {}
    todo = []
    for seq, op in group:
        base = {"op_id": op["op_id"], "kind": op["kind"], "key": op["key"]}
        prior = store.op_status(op["op_id"])
        if prior and prior["status"] in ("APPLIED", "ALREADY_APPLIED"):
            out[op["op_id"]] = {**base, "status": prior["status"], "message": "done in an earlier run"}
        elif prior and prior["status"] in ("UNKNOWN", "INTENT"):
            out[op["op_id"]] = {**base, "status": "UNKNOWN", "message": "outcome of an earlier attempt is unknown; run `dejima resolve`"}
        else:
            store.journal_intent(op, plan["plan_id"], run_id, seq)
            todo.append(op)
    results = lambda: [out[op["op_id"]] for _, op in group]  # noqa: E731
    if not todo:
        return results()
    try:
        snap = target.read(ctx)
        if not snap.complete:
            raise ReadFailure(f"incomplete: {list(snap.diagnostics)}")
    except (ReadFailure, Blocked) as e:
        for op in todo:
            store.journal_result(op["op_id"], "FAILED", f"precondition read: {e}", type(e).__name__)
            out[op["op_id"]] = {"op_id": op["op_id"], "kind": op["kind"], "key": op["key"], "status": "FAILED",
                                "message": f"precondition read failed: {e}"}
        return results()
    T = {key_json(r, pk): r for r in snap.rows}
    write, conflict = [], False
    for op in todo:
        base = {"op_id": op["op_id"], "kind": op["kind"], "key": op["key"]}
        cur = T.get(key_json(op["key"], pk))
        cm, am, bm = _managed(cur, managed), _managed(op["after"], managed), _managed(op["before"], managed)
        if cur is None:
            st, msg = "CONFLICT", "target row vanished since plan"
        elif eq(cm, am, managed):
            st, msg = "ALREADY_APPLIED", ""
            store.commit_baseline(flow.flow, scope, key_json(op["key"], pk), am)
        elif not eq(cm, bm, managed):
            st, msg = "CONFLICT", "target changed since plan"
        elif not target.guard_ok("update", cur)[0]:
            st, msg = "CONFLICT", target.guard_ok("update", cur)[1]
        else:
            write.append((op, cur))
            continue
        conflict = conflict or st == "CONFLICT"
        store.journal_result(op["op_id"], st, msg)
        out[op["op_id"]] = {**base, "status": st, "message": msg}
    if conflict:  # never save a screen while one of its rows is in doubt
        for op, _ in write:
            store.journal_result(op["op_id"], "NOT_APPLIED", "batch not written: a row of the batch is in conflict")
            out[op["op_id"]] = {"op_id": op["op_id"], "kind": op["kind"], "key": op["key"], "status": "NOT_APPLIED",
                                "message": "batch not written: a row of the batch is in conflict"}
        return results()
    if not write:
        return results()
    res = target.apply_batch([Mutation(op["op_id"], target.VIEW_ID, "update", op["key"], cur, op["after"])
                              for op, cur in write], ctx)
    if res.status != ApplyStatus.APPLIED:
        for op, _ in write:
            store.journal_result(op["op_id"], res.status.value, "batch: " + res.message)
            out[op["op_id"]] = {"op_id": op["op_id"], "kind": op["kind"], "key": op["key"],
                                "status": res.status.value, "message": "batch: " + res.message}
        return results()
    try:
        rb = target.read(ctx)
        if not rb.complete:
            raise ReadFailure(f"incomplete: {list(rb.diagnostics)}")
    except (ReadFailure, Blocked) as e:
        for op, _ in write:
            store.journal_result(op["op_id"], "UNKNOWN", f"batch saved but readback failed: {e}", type(e).__name__)
            out[op["op_id"]] = {"op_id": op["op_id"], "kind": op["kind"], "key": op["key"], "status": "UNKNOWN",
                                "message": f"batch saved but readback failed: {e}"}
        return results()
    R = {key_json(r, pk): r for r in rb.rows}
    for op, _ in write:
        base = {"op_id": op["op_id"], "kind": op["kind"], "key": op["key"]}
        got, am = _managed(R.get(key_json(op["key"], pk)), managed), _managed(op["after"], managed)
        if eq(got, am, observed_cols):
            store.commit_baseline(flow.flow, scope, key_json(op["key"], pk), am)
            store.journal_result(op["op_id"], "APPLIED", f"verified by readback (batch of {len(write)})")
            out[op["op_id"]] = {**base, "status": "APPLIED", "message": f"verified by readback (batch of {len(write)})",
                                "verification": "observed"}
        else:
            store.journal_result(op["op_id"], "FAILED", f"readback mismatch: {got}")
            out[op["op_id"]] = {**base, "status": "FAILED", "message": f"readback mismatch: got {got}, want {am}"}
    return results()


def compensate_op(proj: Project, store: Store, gen_dir, ctx: Context, op_id: str, approve: str | None) -> dict:
    """Undo the finished stages of a PARTIAL multi-stage write (design §9.4). Explicit approval with the
    operation id; never automatic. The key is not recorded as propagated: the next plan proposes it again."""
    rows = store.con.execute("SELECT * FROM operations WHERE op_id LIKE ?", (op_id + "%",)).fetchall()
    if len(rows) != 1:
        raise ApprovalError("operation not found / ambiguous")
    op = dict(rows[0])
    if op["status"] != "PARTIAL":
        raise ApprovalError(f"operation status is {op['status']}; only PARTIAL operations can be compensated")
    if not approve or len(approve) < 8 or not op["op_id"].startswith(approve.lower()):
        raise ApprovalError(f"explicit approval required: --approve with at least the first 8 characters of the "
                            f"operation id ({op['op_id'][:8]}...) after inspecting the target")
    plan = store.load_plan(op["plan_id"])
    flow = proj.flows[plan["flow_id"]]
    target = load_adapter(proj, flow.target, gen_dir)
    if proj.flow_hash(flow.flow) != plan["config_hash"]:
        raise ApprovalError("configuration changed since the plan was made; compensate by hand")
    ctx.bindings = store
    attach_views(ctx, proj, gen_dir)
    key, after = json.loads(op["key_json"]), json.loads(op["after_json"])
    before = json.loads(op["before_json"]) if op["before_json"] else None
    scope = plan["target_scope"]
    journal = StoreJournal(store, op["op_id"], target, scope, key)
    try:
        with apply_lock(store.home):
            names = target.compensate(op["kind"], Mutation(op["op_id"], target.VIEW_ID, op["kind"], key, before, after),
                                      ctx, journal)
    except Blocked as e:
        raise ApprovalError(f"cannot compensate automatically: {e}; undo by hand, then `dejima resolve`") from None
    finally:
        ctx.close()
    if target.IDENTITY and op["kind"] == "insert":
        store.delete_binding(target.VIEW_ID, scope, key)
    store.journal_result(op["op_id"], "COMPENSATED", f"compensated stages {names}", "Compensated")
    return {"op_id": op["op_id"], "status": "COMPENSATED", "stages": names}


def resolve_unknown(proj: Project, store: Store, gen_dir, ctx: Context, op_id: str, *,
                    native_id: str | None = None, not_created: bool = False) -> dict:
    """Settle an UNKNOWN operation after the operator has inspected the target.

    * identity insert: ``native_id`` (the item that was created) or ``not_created``;
    * everything else: decided by observation — target equals the op's new value
      -> APPLIED (baseline committed); equals the old value -> NOT_APPLIED (re-plan
      to retry); anything else -> refused (manual investigation).
    """
    row = store.con.execute("SELECT * FROM operations WHERE op_id LIKE ?", (op_id + "%",)).fetchall()
    if len(row) != 1:
        raise ApprovalError("operation not found / ambiguous")
    op = dict(row[0])
    if op["status"] not in ("UNKNOWN", "INTENT"):
        raise ApprovalError(f"operation status is {op['status']}, nothing to resolve")
    plan = store.load_plan(op["plan_id"])
    flow = proj.flows[plan["flow_id"]]
    target = load_adapter(proj, flow.target, gen_dir)
    ctx.bindings = store
    attach_views(ctx, proj, gen_dir)
    key, after = json.loads(op["key_json"]), json.loads(op["after_json"])
    before = json.loads(op["before_json"]) if op["before_json"] else None
    scope = plan["target_scope"]
    managed = plan["managed_columns"]
    asserted = set(target.IDENTITY["recorded_columns"]) if target.IDENTITY else set()
    observed = [c for c in managed if c not in asserted]

    def same(a, b, cols):
        if a is None or b is None:
            return a is b
        return all(target.compare_value(c, a.get(c)) == target.compare_value(c, b.get(c)) for c in cols)

    def settle_applied(native=None):
        want = _managed(after, managed)
        rb = target.read_key(key, ctx)
        if rb is None or not same(_managed(rb, managed), want, observed):
            raise ApprovalError(f"readback does not match the operation: {_managed(rb, managed)}")
        store.commit_baseline(flow.flow, scope, key_json(key, list(key)), want)
        if flow.policy.propagation == "delta":
            store.commit_input(flow.flow, scope, key_json(key, list(key)), want)
        store.journal_result(op["op_id"], "APPLIED", "resolved: applied (confirmed by readback)", "Resolved", native)
        return {"op_id": op["op_id"], "status": "APPLIED"}

    try:
        identity_insert = bool(target.IDENTITY) and op["kind"] == "insert"
        if not_created:
            if target.read_key(key, ctx) is not None:
                raise ApprovalError("target row exists; cannot mark as not created")
            if identity_insert and target.find_claim_candidates(after, ctx):
                raise ApprovalError("unbound matching item(s) exist; bind one with --native-id or remove it manually first")
            store.journal_result(op["op_id"], "NOT_APPLIED", "resolved: not created", "Resolved")
            return {"op_id": op["op_id"], "status": "NOT_APPLIED", "message": "re-plan to retry"}
        if identity_insert:
            if not native_id:
                raise ApprovalError("identity insert: pass --native-id <created item> or --not-created")
            cands = target.find_claim_candidates(after, ctx)
            if native_id not in [c[target.IDENTITY["native_key"]] for c in cands]:
                raise ApprovalError(f"{native_id} is not an unbound item matching the operation")
            recorded = {c: after.get(c) for c in target.IDENTITY["recorded_columns"]}
            store.put_binding(target.VIEW_ID, scope, key, native_id, recorded, verified=True)
            return settle_applied(native_id)
        if native_id:
            raise ApprovalError("--native-id only applies to inserts into identity-bound targets")
        cur = target.read_key(key, ctx)
        cm = _managed(cur, managed)
        if cur is not None and same(cm, _managed(after, managed), observed):
            if asserted & set(managed) and before is not None and same(cm, _managed(before, managed), observed):
                raise ApprovalError("cannot tell applied from not applied: the changed columns are not observable")
            return settle_applied()
        if (cur is None and op["kind"] == "insert") or (before is not None and same(cm, _managed(before, managed), observed)):
            store.journal_result(op["op_id"], "NOT_APPLIED", "resolved: target still has the old value", "Resolved")
            return {"op_id": op["op_id"], "status": "NOT_APPLIED", "message": "re-plan to retry"}
        raise ApprovalError(f"target value {cm} matches neither the old nor the new value; investigate manually")
    finally:
        ctx.close()
