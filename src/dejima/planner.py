"""Propagation planner (design §8).

For each run: source snapshots S -> mapping result D (desired target rows),
target snapshot T, last verified baseline B. Classification per key, only on
``managed_columns``:

=====================================  =====================================
condition                              outcome
=====================================  =====================================
D = T                                  noop (baseline (re)established at plan time)
D != T, T = B                          update  (source changed)
D = B, T != B                          kept    (manual target change; policy keep|stop)
D != B, T != B, D != T                 conflict: concurrent
no baseline, T managed values all NULL  update (fill_empty)
no baseline, T has a value, D != T     conflict: initial_adoption (``--adopt`` turns into update)
D = B, T != B, on_target_change=overwrite  update (source is the master)
D, no T, unbound item matches         conflict: unmanaged_duplicate (policy adopt + ``--adopt``:
                                       bind that item and update it)
D, no T, no B                          insert if policy allows, else hold
D, no T, B exists                      conflict: target_missing (never auto re-create)
no D, T                                hold / unmanaged (never delete)
=====================================  =====================================

By default (``policy.propagation: full``) this is *external delta propagation*:
everything is recomputed from complete snapshots and only the difference is written.

With ``policy.propagation: delta`` the flow propagates *changes of its source* (design §7.5):
D is maintained incrementally from the deltas of the source views (ivm.Maintainer), and only the
*pending* keys -- D differs from the result last propagated P (``flow_inputs``, committed per key when
its write was verified, or at plan time when nothing had to be written) -- are classified with the
table above; unchanged keys are not touched even if the target differs. Pending keys are persisted, so
a key that ends in a hold / conflict / unknown outcome stays pending. Nothing pending: the target is not
read. ``dejima init-delta`` records as propagated only the keys observed equal in the target (§7.6).
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import timedelta
from decimal import Decimal

from .adapter import Blocked, Context, DejimaError, ReadFailure, now
from .compiler import load_adapter
from .dsl import PARAM_RE, Project, substitute
from .mapping import SQLError, coerce_output, run_select
from .store import Store, jdump, key_json
from .types import canon_decimal


def canon_str(v) -> str:
    return canon_decimal(v) if isinstance(v, Decimal) else str(v)


class PlanStopped(Exception):
    """Planning stopped (incomplete snapshot, duplicate key, blocked view...)."""


def _h(obj) -> str:
    return hashlib.sha256(jdump(obj).encode()).hexdigest()


def resolve_params(params: dict, ctx: Context) -> dict:
    out = {}
    for k, v in params.items():
        if isinstance(v, str) and PARAM_RE.search(v):
            try:
                v = substitute(v, ctx.params)
            except KeyError as e:
                raise Blocked(f"mapping param {k}: ${{{e.args[0]}}} not set") from None
        out[k] = v
    return out


def attach_views(ctx: Context, proj: Project, gen_dir) -> Context:
    """Let derived views (view driver) read the other views of the project in this context."""
    if ctx.views is None:
        ctx.views = lambda name: load_adapter(proj, name, gen_dir).read(ctx)
    return ctx


def read_view(proj: Project, name: str, store: Store, gen_dir, ctx: Context, run_id: str):
    attach_views(ctx, proj, gen_dir)
    adapter = load_adapter(proj, name, gen_dir)
    snap = adapter.read(ctx)
    store.save_snapshot(run_id, snap, adapter.PRIMARY_KEY, proj.view_hash(name))
    return adapter, snap


def make_plan(proj: Project, flow_name: str, store: Store, gen_dir, ctx: Context, *, adopt: bool = False) -> dict:
    flow = proj.flows[flow_name]
    m, pol = flow.mapping, flow.policy
    config_hash = proj.flow_hash(flow_name)
    run_id = store.new_run("plan", flow_name, config_hash=config_hash)
    try:
        plan = _make_plan(proj, flow, store, gen_dir, ctx, run_id, config_hash, adopt)
        store.finish_run(run_id, "ok", plan["status"])
        return plan
    except (PlanStopped, DejimaError, SQLError) as e:
        store.finish_run(run_id, "stopped", f"{type(e).__name__}: {e}")
        raise PlanStopped(f"{type(e).__name__}: {e}") from None


def _make_plan(proj, flow, store, gen_dir, ctx, run_id, config_hash, adopt) -> dict:
    m, pol = flow.mapping, flow.policy
    target = load_adapter(proj, flow.target, gen_dir)
    pk = list(target.PRIMARY_KEY)
    managed = list(m.managed_columns)

    def proj_m(row):
        return None if row is None else {c: row.get(c) for c in managed}

    def eq(a, b):
        if a is None or b is None:
            return a is b
        return all(target.compare_value(c, a.get(c)) == target.compare_value(c, b.get(c)) for c in managed)

    def out_of_domain(d):
        """Managed columns whose desired value the target does not accept (column `pattern`)."""
        bad = []
        for c in managed:
            rx, v = target.PATTERNS.get(c), d.get(c)
            if rx and v is not None and not re.fullmatch(rx, canon_str(v)):
                bad.append(c)
        return bad

    snaps, warnings, delta, ivm = {}, [], None, None
    if pol.propagation == "delta":
        # incremental view maintenance (design §7.5): D is maintained from the deltas of the sources;
        # only pending keys (D != propagated P) are classified; nothing pending -> the target is not read
        from .ivm import IncompleteView, Maintainer

        attach_views(ctx, proj, gen_dir)
        mt = Maintainer(proj, store, gen_dir, ctx)
        try:
            dref, holds_mat = mt.refresh_flow(flow, target)
        except IncompleteView as e:
            raise PlanStopped(str(e)) from None
        D = dref.rows
        scope = target.scope_id(ctx)
        prev = store.flow_inputs(flow.flow, scope)
        cand = (set(D) | set(prev)) if dref.mode == "full" else (dref.changed | store.pending(flow.flow, scope))
        pending = {kj for kj in cand if not eq(proj_m(D.get(kj)), prev.get(kj))}
        store.set_pending(flow.flow, scope, pending)
        holds_by_key = dict(holds_mat)
        delta = {"added": [json.loads(k) for k in sorted(pending) if k in D and k not in prev],
                 "changed": [json.loads(k) for k in sorted(pending) if k in D and k in prev],
                 "removed": [json.loads(k) for k in sorted(pending) if k not in D],
                 "unchanged": len([k for k in D if k not in pending])}
        ivm = {"flow": dref.mode, "flow_stats": dref.stats or {}, "views": {n: r.mode for n, r in mt.done.items()},
               "changed_rows": {n: len(r.changed) for n, r in mt.done.items()},
               "stats": {n: r.stats for n, r in mt.done.items() if r.stats}}
        for n, r in mt.done.items():
            warnings.extend(f"{n}: {d}" for d in r.diagnostics)
        tsnap = None
        if pending:
            target, tsnap = read_view(proj, flow.target, store, gen_dir, ctx, run_id)
            if not tsnap.complete:
                raise PlanStopped(f"target {flow.target} snapshot incomplete: {list(tsnap.diagnostics)}")
        keys = set(pending)
    else:
        # --- S
        tables = {}
        for s in flow.sources:
            a, snap = read_view(proj, s, store, gen_dir, ctx, run_id)
            if not snap.complete:
                raise PlanStopped(f"source {s} snapshot incomplete: {list(snap.diagnostics)}")
            tables[s] = (dict(a.COLUMNS), list(snap.rows))
            snaps[s] = snap
        # --- T
        target, tsnap = read_view(proj, flow.target, store, gen_dir, ctx, run_id)
        if not tsnap.complete:
            raise PlanStopped(f"target {flow.target} snapshot incomplete: {list(tsnap.diagnostics)}")
        scope = tsnap.scope_id
        # --- D
        params = resolve_params(m.params, ctx)
        D = _desired(m, tables, params, target, pk)
        holds_by_key: dict[str, list[str]] = {}
        if m.holds:
            hn, hrows = run_select(m.holds.sql, tables, params)
            for r in hrows:
                kr = {k: r[k] for k in pk}
                kr = coerce_output([kr], {k: target.COLUMNS[k] for k in pk})[0]
                holds_by_key.setdefault(key_json(kr, pk), []).append(str(r["reason"]))
        keys = None
    T = {key_json(r, pk): r for r in tsnap.rows} if tsnap else {}
    B = store.baselines(flow.flow, scope)
    asserted = [c for c in managed if c in (tsnap.asserted_columns if tsnap else
                                            tuple(target.IDENTITY["recorded_columns"]) if target.IDENTITY else ())]

    ops, noops, conflicts, holds, kept, unmanaged_target, source_removed = [], [], [], [], [], [], []
    adopted = []  # unmanaged items already claimed by an adoption in this plan
    plan_id = "P" + run_id
    if keys is None:
        keys = set(D) | set(T) | set(B)
    unfinished = store.unfinished_ops(flow.flow)  # PARTIAL / UNKNOWN writes: settle them first (design §9.6)
    unfinished_after = store.unfinished_after(flow.flow) if unfinished else {}
    observable = [c for c in managed if c not in asserted]
    for kj in sorted(keys):
        d, t = D.get(kj), T.get(kj)
        b_entry = B.get(kj)
        b, brev = (b_entry if b_entry else (None, 0))
        key = json.loads(kj)
        dm, tm, bm = proj_m(d), proj_m(t), proj_m(b)
        if (kj in unfinished and d is not None and t is not None and asserted and not eq(dm, tm)
                and all(target.compare_value(c, dm.get(c)) == target.compare_value(c, tm.get(c)) for c in observable)
                and eq(proj_m(unfinished_after.get(kj)), dm)):
            # the unsettled write was writing exactly D and every observable column shows it: it landed. The
            # columns the target cannot show take the value that write carried (provenance asserted)
            if target.IDENTITY:
                store.update_recorded(target.VIEW_ID, scope, key, {c: dm.get(c) for c in target.IDENTITY["recorded_columns"]
                                                                 if c in dm})
            t = {**t, **{c: dm.get(c) for c in asserted}}
            tm = proj_m(t)
            warnings.append(f"{json.dumps(key, ensure_ascii=False)}: unsettled write observed landed "
                            f"(columns {asserted} asserted, not observable)")
        if kj in unfinished and d is not None and not (t is not None and eq(dm, tm)):  # D = T: it landed (D24)
            c = {"key": key, "kind": "unfinished_operation", "desired": dm, "target": tm, "baseline": bm,
                 "status": unfinished[kj]}
            if t is None and target.IDENTITY and tsnap is not None:  # what the lost write may have created
                c["candidates"] = [u for u in tsnap.unmanaged if target._adopt_match(u, d)]
            conflicts.append(c)
            continue
        if d is not None and t is not None:
            if eq(dm, tm):
                state = "same" if eq(bm, dm) else ("establish" if b is None else "refresh")
                noops.append({"key": key, "baseline": state})
                if state != "same":
                    # D = T observed in a complete snapshot: (re)establish the baseline now
                    # (local state only). Otherwise a later source change would look like a
                    # concurrent conflict / initial adoption.
                    store.commit_baseline(flow.flow, scope, kj, dm)
                if delta is not None:  # already as desired: propagated without a write
                    store.commit_input(flow.flow, scope, kj, dm)
                if kj in unfinished:
                    store.settle_unfinished(flow.flow, kj, "settled at plan: target observed equal to the desired row")
                continue
            bad = out_of_domain(d)
            if bad:  # never written; the value itself stays out of the reason (may be personal data)
                holds.append({"key": key, "reason": f"value not accepted by target: {bad}", "desired": dm, "target": tm})
                continue
            ok, why = target.guard_ok("update", t)
            if not ok:  # e.g. a finalised row: never writable, report and move on
                holds.append({"key": key, "reason": f"target row not writable ({why})", "desired": dm, "target": tm})
                continue
            if b is None and all(v is None for v in tm.values()):
                kind, reason = "update", "fill_empty"  # no existing value -> nothing to adopt
            elif b is None:
                if pol.on_target_change == "overwrite":  # the source is the master: no history needed
                    kind, reason = "update", "source_is_master"
                elif adopt:
                    kind, reason = "update", "initial_adoption"
                else:
                    conflicts.append({"key": key, "kind": "initial_adoption", "desired": dm, "target": tm, "baseline": None})
                    continue
            elif eq(tm, bm):
                kind, reason = "update", "source_changed"
            elif eq(dm, bm):
                entry = {"key": key, "desired": dm, "target": tm, "baseline": bm}
                if pol.on_target_change == "stop":
                    conflicts.append({**entry, "kind": "target_changed"})
                    continue
                if pol.on_target_change == "keep":
                    kept.append(entry)
                    continue
                kind, reason = "update", "source_is_master"  # overwrite the manual target change
            else:
                conflicts.append({"key": key, "kind": "concurrent", "desired": dm, "target": tm, "baseline": bm})
                continue
            if pol.update != "approve":
                holds.append({"key": key, "reason": "update not permitted by policy", "desired": dm, "target": tm})
                continue
            after = {**t, **d}
            ops.append(_op(flow, scope, key, "update", t, after, reason, brev, plan_id))
        elif d is not None:
            if b is not None:
                conflicts.append({"key": key, "kind": "target_missing", "desired": dm, "target": None, "baseline": bm})
                continue
            bad = out_of_domain(d)
            if bad:
                holds.append({"key": key, "reason": f"value not accepted by target: {bad}", "desired": dm})
                continue
            if pol.insert != "approve":
                holds.append({"key": key, "reason": "no target row and insert not permitted", "desired": dm})
                continue
            if target.IDENTITY:
                clash = [u for u in tsnap.unmanaged if target._adopt_match(u, d)]
                taken = {id(u) for u in adopted}
                clash = [u for u in clash if id(u) not in taken]
                if clash and adopt and pol.unmanaged_duplicate == "adopt" and len(clash) == 1 \
                        and pol.update == "approve" and target.guard_ok("update", clash[0])[0]:
                    nk = target.IDENTITY["native_key"]
                    before = {c: clash[0].get(c) for c in target.COLUMNS}
                    before.update(key)
                    for c in target.IDENTITY["recorded_columns"]:
                        before[c] = None  # unknown: not observable, never recorded
                    op = _op(flow, scope, key, "update", before, {**before, **d}, "adopt_unmanaged", 0, plan_id)
                    op["adopt_native_id"] = clash[0][nk]
                    ops.append(op)
                    adopted.append(clash[0])
                    continue
                if clash:
                    conflicts.append({"key": key, "kind": "unmanaged_duplicate", "desired": dm, "target": None,
                                      "baseline": None, "candidates": clash})
                    continue
            ops.append(_op(flow, scope, key, "insert", None, dict(d), "new", 0, plan_id))
        elif t is not None:
            if kj in holds_by_key:
                holds.append({"key": key, "reason": "; ".join(holds_by_key[kj]), "target": tm})
            elif b is not None:
                source_removed.append({"key": key, "target": tm})
            else:
                unmanaged_target.append({"key": key})
        else:
            source_removed.append({"key": key, "target": None, "note": "stale baseline: gone from source and target"})

    if delta is not None:  # removals are never written (delete: never); reported once, then forgotten
        for k in delta["removed"]:
            store.commit_input(flow.flow, scope, key_json(k, pk), None)
    reported = {key_json(h["key"], pk) for h in holds}
    for kj, reasons in holds_by_key.items():  # held keys without a target row (delta: all held keys)
        if kj not in D and kj not in reported and (delta is not None or kj not in T):
            holds.append({"key": json.loads(kj), "reason": "; ".join(reasons)})

    if asserted:
        warnings.append(
            f"target columns {asserted} are not observable in {flow.target}; values are as recorded by dejima at the last "
            "verified write (provenance=asserted). Manual replacement in the target cannot be detected."
        )
    if tsnap and tsnap.unmanaged:
        warnings.append(f"{len(tsnap.unmanaged)} unmanaged item(s) exist in {flow.target} (not created by this flow); left untouched")
    for s, sn in snaps.items():
        warnings.extend(f"{s}: {d}" for d in sn.diagnostics)
    if tsnap:
        warnings.extend(f"{flow.target}: {d}" for d in tsnap.diagnostics)
    elif delta is not None:
        warnings.append(f"nothing pending: {flow.target} was not read")

    status = "blocked" if conflicts else ("ready" if ops else "noop")
    body = {
        "flow_id": flow.flow,
        "config_hash": config_hash,
        "target_view": flow.target,
        "target_scope": scope,
        "managed_columns": managed,
        "ops": [{k: v for k, v in o.items() if k != "op_id"} for o in ops],
        "conflicts": conflicts,
        "holds": holds,
        "kept": kept,
        "source_removed": source_removed,
        "propagation": pol.propagation,
        "delta": delta,
    }
    plan_hash = _h(body)
    created = now()
    plan = {
        "plan_id": plan_id,
        "run_id": run_id,
        "plan_hash": plan_hash,
        "created_at": created.isoformat(),
        "expires_at": (created + timedelta(minutes=pol.plan_ttl_minutes)).isoformat(),
        "status": status,
        **body,
        "ops": ops,
        "noops": noops,
        "holds": holds,
        "kept": kept,
        "unmanaged_target": unmanaged_target,
        "unmanaged_items": [dict(u) for u in tsnap.unmanaged] if tsnap else [],
        "ivm": ivm,
        "target_read": tsnap is not None,
        "source_removed": source_removed,
        "warnings": warnings,
        "target_managed": {kj: proj_m(t) for kj, t in T.items()},
        "desired_managed": {kj: proj_m(d) for kj, d in D.items()},
        "production_gate": bool(proj.views[flow.target].safety.production_gate),
        "production_enabled": pol.production_enabled,
    }
    store.save_plan(plan)
    return plan


def _desired(m, tables, params, target, pk) -> dict[str, dict]:
    names, out = run_select(m.sql, tables, params)
    out_cols = [c for c in names if c in target.COLUMNS]
    desired_rows = coerce_output(out, {c: target.COLUMNS[c] for c in out_cols})
    D: dict[str, dict] = {}
    for r in desired_rows:
        if any(r.get(k) is None for k in pk):
            raise PlanStopped("mapping produced a NULL key")
        kj = key_json(r, pk)
        if kj in D:
            raise PlanStopped("mapping produced a duplicate key")  # never the key: it may be personal data
        D[kj] = r
    return D


def init_delta(proj: Project, flow_name: str, store: Store, gen_dir, ctx: Context, *,
               accept_unobservable: bool = False) -> dict:
    """Verified initialization of a delta flow (design §7.6): read the sources (D) and the target (T) and
    record as already propagated (P, and the baseline B) only the keys whose target row is observed to
    equal D. Everything else stays pending and goes through the decision table at the next plan.

    Identity targets: an unbound item whose claim columns match D (exactly one candidate) is bound first
    (local state only). Columns the target cannot show (identity.recorded_columns) are compared with the
    value dejima recorded at its own verified write; if nothing was recorded the key is reported as
    ``unobservable`` and recorded only with ``accept_unobservable`` (provenance asserted, never "verified").
    Reads only; writes local state only."""
    flow = proj.flows[flow_name]
    if flow.policy.propagation != "delta":
        raise PlanStopped(f"flow {flow_name} does not use policy.propagation: delta")
    run_id = store.new_run("init-delta", flow_name, config_hash=proj.flow_hash(flow_name))
    try:
        from .ivm import IncompleteView, Maintainer

        attach_views(ctx, proj, gen_dir)
        target = load_adapter(proj, flow.target, gen_dir)
        try:
            D = Maintainer(proj, store, gen_dir, ctx).refresh_flow(flow, target)[0].rows
        except IncompleteView as e:
            raise PlanStopped(str(e)) from None
        target, tsnap = read_view(proj, flow.target, store, gen_dir, ctx, run_id)
        if not tsnap.complete:
            raise PlanStopped(f"target {flow.target} snapshot incomplete: {list(tsnap.diagnostics)}")
        pk = list(target.PRIMARY_KEY)
        scope = tsnap.scope_id
        managed = list(flow.mapping.managed_columns)
        unobs = [c for c in managed if c in tsnap.asserted_columns]
        T = {key_json(r, pk): r for r in tsnap.rows}
        report = {"flow_id": flow.flow, "scope": scope, "matched": [], "mismatched": [], "missing": [],
                  "ambiguous": [], "unobservable": [], "bound": [],
                  "observed": [],   # every managed column observed equal: verified
                  "asserted": []}   # observable columns equal, the rest accepted unobserved (provenance asserted)
        if target.IDENTITY:  # bind unbound items that are unambiguously this key's item (claim)
            taken: set = set()
            nk = target.IDENTITY["native_key"]
            for kj, d in sorted(D.items()):
                if kj in T:
                    continue
                cands = [u for u in tsnap.unmanaged if target._claim_match(u, d) and u[nk] not in taken]
                if len(cands) > 1:
                    report["ambiguous"].append(json.loads(kj))
                    continue
                if len(cands) == 1:
                    u = cands[0]
                    taken.add(u[nk])
                    store.put_binding(target.VIEW_ID, scope, json.loads(kj), u[nk],
                                      {c: None for c in target.IDENTITY["recorded_columns"]}, verified=False)
                    row = {c: u.get(c) for c in target.COLUMNS}
                    row.update(json.loads(kj))
                    for c in target.IDENTITY["recorded_columns"]:
                        row[c] = None
                    T[kj] = row
                    report["bound"].append(json.loads(kj))
        ambiguous = {key_json(k, pk) for k in report["ambiguous"]}
        verified: dict[str, dict] = {}
        for kj, d in sorted(D.items()):
            key = json.loads(kj)
            t = T.get(kj)
            if kj in ambiguous:
                continue
            if t is None:
                report["missing"].append(key)
                continue
            differ = [c for c in managed if c not in unobs and
                      target.compare_value(c, d.get(c)) != target.compare_value(c, t.get(c))]
            if differ:
                report["mismatched"].append({"key": key, "columns": differ})
                continue
            unknown = [c for c in unobs if t.get(c) is None]
            wrong = [c for c in unobs if t.get(c) is not None and
                     target.compare_value(c, d.get(c)) != target.compare_value(c, t.get(c))]
            if wrong:  # recorded at an earlier write and different now: the source changed since
                report["mismatched"].append({"key": key, "columns": wrong})
                continue
            if unknown:
                report["unobservable"].append({"key": key, "columns": unknown})
                if not accept_unobservable:
                    continue
                store.update_recorded(target.VIEW_ID, scope, key, {c: d.get(c) for c in unknown})
            verified[kj] = {c: d.get(c) for c in managed}
            report["matched"].append(key)
            # a column the target cannot show is never "verified", even when it equals the value we recorded
            report["asserted" if unobs else "observed"].append(key)
        old = store.flow_inputs(flow.flow, scope)
        for kj in old:
            if kj not in verified:
                store.commit_input(flow.flow, scope, kj, None)  # unverified: not propagated (pending)
        for kj, dm in verified.items():
            store.commit_input(flow.flow, scope, kj, dm)
            store.commit_baseline(flow.flow, scope, kj, dm)
        store.set_pending(flow.flow, scope, set(D) - set(verified))  # unverified keys stay pending
        report["keys"] = sorted(verified)
        report["replaced"] = len(old)
        report["pending"] = len(D) - len(verified)
        report["unobservable_accepted"] = bool(accept_unobservable and report["unobservable"])
        store.finish_run(run_id, "ok", f"{len(verified)} verified key(s), {report['pending']} pending")
        return report
    except (PlanStopped, DejimaError, SQLError) as e:
        store.finish_run(run_id, "stopped", f"{type(e).__name__}: {e}")
        raise PlanStopped(f"{type(e).__name__}: {e}") from None


def _op(flow, scope, key, kind, before, after, reason, baseline_rev, plan_id) -> dict:
    op_id = _h([flow.flow, scope, key, _h(after), baseline_rev, plan_id])[:20]
    return {"op_id": op_id, "kind": kind, "key": key, "before": before, "after": after, "reason": reason}
