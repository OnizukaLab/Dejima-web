"""Make-like synchronization of one flow (design §7.8): bring the flow's target up to date with its sources.

    sync = plan (dry-run; change detection over the dependency graph, delta propagation)
           -> NOOP when nothing is pending
           -> otherwise show the plan -> explicit approval -> apply -> verify (a new plan must be NOOP)

Approval is never implicit: either the plan-hash prefix given by the caller (as for ``apply``), or a yes from the
caller's ``confirm`` callback for the plan just shown (an interactive terminal). Without either, nothing is
written. A failed or interrupted apply leaves its keys pending and its journal: the next sync finds the
plan blocked by its unfinished operations and offers to resume exactly that plan (finished operations and
stages are skipped), then continues as usual. Nothing here is application specific.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from .dsl import Project
from .executor import apply_plan
from .planner import make_plan
from .store import Store


@dataclass
class SyncResult:
    status: str                      # noop | blocked | planned | not_approved | applied | failed | unverified
    plan: dict
    report: dict | None = None       # the (last) apply report
    verify: dict | None = None       # the plan made after applying
    resumed: str | None = None       # id of a stopped plan that was resumed first
    notes: list[str] = field(default_factory=list)


def _resumable(store: Store, plan: dict) -> dict | None:
    """The stopped plan to resume when the plan is blocked only by unfinished operations of that plan."""
    if not plan["conflicts"] or any(c["kind"] != "unfinished_operation" for c in plan["conflicts"]):
        return None
    ids = store.unfinished_plans(plan["flow_id"])
    if len(ids) != 1:
        return None
    old = store.load_plan(ids[0])
    return old if old and old["status"] in ("ready", "stopped") else None  # what apply accepts to resume


def sync(proj: Project, store: Store, gen_dir, ctx_factory: Callable, flow: str, *, approve: str | None = None,
         confirm: Callable[[dict], bool] | None = None, dry_run: bool = False,
         show: Callable[[str, dict], None] | None = None) -> SyncResult:
    show = show or (lambda kind, obj: None)

    def make():
        with ctx_factory() as c:
            return make_plan(proj, flow, store, gen_dir, c)

    def run(p, prefix):
        with ctx_factory() as c:
            return apply_plan(proj, store, gen_dir, c, p["plan_id"], prefix)

    def approval(p) -> str | None:
        if approve is not None:
            return approve  # checked against the plan hash by apply
        return p["plan_hash"][:12] if confirm is not None and confirm(p) else None

    plan = make()
    show("plan", plan)
    resumed = None
    if plan["status"] == "blocked" and not dry_run:
        old = _resumable(store, plan)
        if old is None:
            return SyncResult("blocked", plan)
        show("resume", old)
        prefix = approval(old)
        if prefix is None:
            return SyncResult("not_approved", old)
        rep = run(old, prefix)
        show("apply", rep)
        if rep["status"] != "applied":
            return SyncResult("failed", old, rep, resumed=old["plan_id"],
                              notes=["run sync again to resume (finished operations are skipped)"])
        resumed = old["plan_id"]
        plan = make()
        show("plan", plan)
        if plan["status"] == "noop":
            return SyncResult("applied", old, rep, plan, resumed)
        approve = None  # an approval given for the resumed plan does not extend to a new one
    if plan["status"] == "noop":
        return SyncResult("noop", plan)
    if plan["status"] == "blocked":
        return SyncResult("blocked", plan, resumed=resumed)
    if dry_run:
        return SyncResult("planned", plan)
    prefix = approval(plan)
    if prefix is None:
        return SyncResult("not_approved", plan, resumed=resumed)
    rep = run(plan, prefix)
    show("apply", rep)
    if rep["status"] != "applied":
        return SyncResult("failed", plan, rep, resumed=resumed,
                          notes=["run sync again to resume (finished operations are skipped)"])
    v = make()
    show("verify", v)
    return SyncResult("applied" if v["status"] == "noop" else "unverified", plan, rep, v, resumed)
