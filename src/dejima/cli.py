"""Command line interface.

    python -m dejima validate  --config configs
    python -m dejima compile   --config configs
    python -m dejima pull      --view VIEW
    python -m dejima plan      --flow FLOW                 # read + diff only (dry run)
    python -m dejima apply     --plan PLAN_ID --approve <plan-hash prefix>
    python -m dejima verify    --plan PLAN_ID
    python -m dejima sync      --flow FLOW [--approve <plan-hash prefix>] [--dry-run]   # make-like: plan -> approve -> apply -> verify
    python -m dejima status    [--flow FLOW]            # dependency graph and what changed since the last refresh
    python -m dejima resolve   --op OP_ID [--native-id X | --not-created]
    python -m dejima discover  --view VIEW              # headed browser, read-only, local output only

Only ``apply`` / an approved ``sync`` (and ``resolve``, which records a binding) changes anything
outside the local state directory.
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime
import os
import sys
from pathlib import Path

import yaml

from .adapter import Context, DejimaError
from . import __version__
from .compiler import compile_project, load_adapter
from .dsl import DSLError, load_project
from .executor import ApprovalError, apply_plan, compensate_op, resolve_unknown
from .planner import PlanStopped, attach_views, init_delta, make_plan
from .store import Store, state_home


def load_params(home: Path, config_dir: Path | None = None) -> dict:
    """Shared non-secret defaults (<config>/params.defaults.yaml) < local params.yaml < env DEJIMA_PARAM_*."""
    params = {}
    if config_dir is not None:
        d = Path(config_dir) / "params.defaults.yaml"
        if d.exists():
            with open(d, encoding="utf-8") as f:
                params.update(yaml.safe_load(f) or {})
    p = home / "params.yaml"
    if p.exists():
        with open(p, encoding="utf-8") as f:
            params.update(yaml.safe_load(f) or {})
    for k, v in os.environ.items():
        if k.startswith("DEJIMA_PARAM_"):
            params[k[len("DEJIMA_PARAM_"):]] = v
    return params


def _project(args):
    return load_project(args.config, args.selectors)


def _gen_dir(args) -> Path:
    return Path(args.generated) if args.generated else Path(args.config).resolve().parent / "generated"


def _credential_store():
    from .credentials import default_store

    return default_store()


def _credentials(proj, args, home: Path) -> int:
    """`dejima credentials set|status|delete`: secrets only via an interactive prompt (D35)."""
    import getpass

    from . import credentials as cr

    names = sorted({m.login.credential for m in proj.manifests.values() if m.login})
    name = args.name or (names[0] if len(names) == 1 else None)
    if name not in names:
        print(f"credential name must be one declared in a manifest login: {names}", file=sys.stderr)
        return 2
    store = _credential_store()
    if store is None:
        print("no supported OS credential store on this platform", file=sys.stderr)
        return 2
    if args.action == "status":
        print(f"{name}: {'stored' if store.exists(name) else 'not stored'}"
              + (" (automatic sign-in disabled after a rejected attempt)" if cr.is_rejected(home, name) else ""))
        return 0
    if args.action == "delete":
        print(f"{name}: {'deleted' if store.delete(name) else 'was not stored'}")
        return 0
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("refused: enter credentials only at an interactive prompt in your own terminal", file=sys.stderr)
        return 2
    user = input(f"{name} ID: ").strip()
    secret = getpass.getpass(f"{name} password (not shown): ")
    again = getpass.getpass("password again: ")
    if not user or not secret or secret != again:
        print("not stored: empty ID/password or the passwords differ", file=sys.stderr)
        return 2
    store.set(name, user, secret)
    secret = again = None
    cr.clear_rejected(home, name)
    print(f"{name}: stored in the OS credential store (Windows: Credential Manager, target dejima:{name})")
    return 0


def _ctx(args, home: Path, store: Store | None = None) -> Context:
    return Context(
        params=load_params(home, Path(args.config)),
        state_dir=home,
        headless=not (args.headed or args.login),
        login_wait_s=300 if args.login else 0,
        credentials=_credential_store(),
        bindings=store,
        browser_profile=home / "browser-profile",
        ivm=getattr(args, "ivm", "algebraic"),
    )


def print_plan(plan: dict, out=None, limit: int = 50):
    w = (out or sys.stdout).write
    w(f"plan {plan['plan_id']}  flow={plan['flow_id']}  status={plan['status'].upper()}\n")
    w(f"  target={plan['target_view']} scope={plan['target_scope']}\n")
    w(f"  plan_hash={plan['plan_hash']}  expires={plan['expires_at']}\n")
    w(f"  config_hash={plan['config_hash'][:16]}  managed={plan['managed_columns']}\n")
    if plan.get("production_gate"):
        w(f"  PRODUCTION GATE: production_enabled={plan.get('production_enabled')}\n")
    counts = {k: len(plan[k]) for k in ("ops", "noops", "conflicts", "holds", "kept", "source_removed", "unmanaged_target")}
    w("  summary: " + ", ".join(f"{k}={v}" for k, v in counts.items()) + f", unmanaged_items={len(plan['unmanaged_items'])}\n")
    if plan.get("delta") is not None:
        d = plan["delta"]
        w(f"  source delta since last propagation: +{len(d['added'])} added, ~{len(d['changed'])} changed, "
          f"-{len(d['removed'])} removed, {d['unchanged']} unchanged (not re-checked)\n")
    for o in plan["ops"][:limit]:
        bm = None if o["before"] is None else {c: o["before"].get(c) for c in plan["managed_columns"]}
        am = {c: o["after"].get(c) for c in plan["managed_columns"]}
        w(f"  {o['kind'].upper():7} {json.dumps(o['key'], ensure_ascii=False)}  {bm} -> {am}  ({o['reason']})\n")
    for c in plan["conflicts"][:limit]:
        w(f"  CONFLICT[{c['kind']}] {json.dumps(c['key'], ensure_ascii=False)} desired={c['desired']} target={c['target']} baseline={c['baseline']}\n")
    for h in plan["holds"][:limit]:
        w(f"  HOLD    {json.dumps(h['key'], ensure_ascii=False)}  {h['reason']}\n")
    for k in plan["kept"][:limit]:
        w(f"  KEPT    {json.dumps(k['key'], ensure_ascii=False)}  target manually changed: {k['target']} (desired {k['desired']})\n")
    for u in plan["unmanaged_target"][:limit]:
        w(f"  NO-SOURCE {json.dumps(u['key'], ensure_ascii=False)}  target row without desired value (left untouched)\n")
    for s in plan["source_removed"][:limit]:
        w(f"  REMOVED-FROM-SOURCE (not deleted) {json.dumps(s['key'], ensure_ascii=False)}\n")
    for x in plan["warnings"]:
        w(f"  warning: {x}\n")
    if plan["status"] == "ready":
        w(f"\n  To apply after review:  dejima apply --plan {plan['plan_id']} --approve {plan['plan_hash'][:12]}\n")


class Output:
    """Console output boundary.

    For operations touching a ``safety.sensitive`` view, only summaries (counts,
    statuses, error class) reach the console; values, keys and error details are
    written to a local log under the state directory. ``--reveal`` lifts this in
    the user's own terminal.
    """

    def __init__(self, home: Path, sensitive: bool, reveal: bool):
        self.hidden = sensitive and not reveal
        self.log_path = home / "logs" / f"dejima-{datetime.now():%Y%m%d}.log"
        self._logged = False

    def _log(self, text: str):
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.log_path, "a", encoding="utf-8") as f:
            f.write(f"{datetime.now().isoformat(timespec='seconds')} {text}\n")
        self._logged = True

    def summary(self, text: str):
        print(text)

    def detail(self, text: str):
        if self.hidden:
            self._log(text)
        else:
            print(text)

    def error(self, e: Exception):
        if self.hidden:
            self._log(f"{type(e).__name__}: {e}")
            print(f"{type(e).__name__} (details hidden: sensitive data; see {self.log_path})", file=sys.stderr)
        else:
            print(f"{type(e).__name__}: {e}", file=sys.stderr)

    def flush_note(self):
        if self.hidden and self._logged:
            print(f"(details written to {self.log_path})")


def _is_sensitive(proj, store, args) -> bool:
    def views_of_flow(fid):
        f = proj.flows.get(fid)
        return [*f.sources, f.target] if f else list(proj.views)

    names: list[str] = []
    if getattr(args, "view", None):
        names = [args.view]
    elif getattr(args, "flow", None):
        names = views_of_flow(args.flow)
    elif getattr(args, "plan", None):
        plan = store.load_plan(args.plan)
        names = views_of_flow(plan["flow_id"]) if plan else list(proj.views)
    elif args.cmd in ("resolve", "ivm-check", "refresh"):
        names = list(proj.views)  # conservative (ivm-check without --view maintains every view)
    names = [b for n in names if n in proj.views for b in proj.base_views(n)]  # derived views: what they read
    return any(proj.views[n].safety.sensitive for n in names)


def print_plan_summary(plan: dict, out: "Output"):
    """Plan display without keys or values (sensitive flows)."""
    def hist(items, field):
        h = {}
        for x in items:
            h[x.get(field)] = h.get(x.get(field), 0) + 1
        return ", ".join(f"{k}={v}" for k, v in sorted(h.items(), key=lambda kv: str(kv[0]))) or "-"

    print(f"plan {plan['plan_id']}  flow={plan['flow_id']}  status={plan['status'].upper()}  (values hidden: sensitive)")
    print(f"  target={plan['target_view']} scope={plan['target_scope']}")
    print(f"  plan_hash={plan['plan_hash']}  expires={plan['expires_at']}")
    if plan.get("production_gate"):
        print(f"  PRODUCTION GATE: production_enabled={plan.get('production_enabled')}")
    print(f"  ops: {len(plan['ops'])} ({hist(plan['ops'], 'kind')}; reasons: {hist(plan['ops'], 'reason')})")
    print(f"  conflicts: {len(plan['conflicts'])} ({hist(plan['conflicts'], 'kind')})")
    print(f"  holds: {len(plan['holds'])}, kept(manual target changes): {len(plan['kept'])}, "
          f"no-source target rows: {len(plan['unmanaged_target'])}, removed-from-source: {len(plan['source_removed'])}, "
          f"noops: {len(plan['noops'])}")
    print(f"  warnings: {len(plan['warnings'])}")
    if plan.get("delta") is not None:
        d = plan["delta"]
        print(f"  source delta: +{len(d['added'])} ~{len(d['changed'])} -{len(d['removed'])}, unchanged {d['unchanged']}")
    for x in plan["holds"]:
        out.detail(f"  HOLD {json.dumps(x['key'], ensure_ascii=False)} {x['reason']}")
    for x in plan["ops"]:
        out.detail(f"  {x['kind'].upper()} {json.dumps(x['key'], ensure_ascii=False)} "
                   f"{ {c: (x['before'] or {}).get(c) for c in plan['managed_columns']} } -> "
                   f"{ {c: x['after'].get(c) for c in plan['managed_columns']} }")
    for x in plan["warnings"]:
        out.detail("  warning: " + x)
    out.flush_note()
    print("  review details in your own terminal with --reveal, or in the local log above")
    if plan["status"] == "ready":
        print(f"\n  To apply after review:  dejima apply --plan {plan['plan_id']} --approve {plan['plan_hash'][:12]}")


def _sync(proj, store, args, home, out) -> int:
    from .sync import sync

    gen = _gen_dir(args)
    regenerated = [r["view"] for r in compile_project(proj, gen) if r["changed"]]  # deterministic, from the definitions
    if regenerated:
        out.summary(f"  adapters regenerated (definition changed): {', '.join(regenerated)}")

    def show(kind, obj):
        if kind == "plan":
            print_changes(proj, obj, out.summary)
            if obj["status"] == "noop":
                extra = f", {len(obj['holds'])} held" if obj["holds"] else ""
                out.summary(f"NOOP: {obj['flow_id']} is up to date ({'target read' if obj.get('target_read') else 'target not read'}{extra})")
                for h in obj["holds"]:
                    out.detail(f"  HOLD {json.dumps(h['key'], ensure_ascii=False)} {h['reason']}")
                return
            if out.hidden:
                print_plan_summary(obj, out)
            else:
                print_plan(obj)
        elif kind == "resume":
            out.summary(f"resume: plan {obj['plan_id']} stopped with unfinished operation(s); applying it again "
                        f"resumes them (finished operations and stages are skipped)")
        elif kind == "apply":
            counts = {}
            for r in obj["results"]:
                counts[r["status"]] = counts.get(r["status"], 0) + 1
                out.detail(f"  {r['status']:16} {r['kind']:7} {json.dumps(r['key'], ensure_ascii=False)} {r.get('message', '')}")
            out.summary(f"apply {obj['status']}: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
        else:
            out.summary("verify: " + ("NOOP - target up to date with the source" if obj["status"] == "noop" else
                                      f"still {obj['status'].upper()} ({len(obj['ops'])} op(s), "
                                      f"{len(obj['conflicts'])} conflict(s))"))

    def confirm(plan) -> bool:
        if not sys.stdin.isatty():
            return False
        what = "Resume" if plan["status"] == "stopped" else "Apply"
        ans = input(f"\n{what} {len(plan['ops'])} operation(s) to {plan['target_view']} "
                    f"(plan {plan['plan_hash'][:12]})? [y/N] ")
        return ans.strip().lower() in ("y", "yes")

    r = sync(proj, store, gen, lambda: _ctx(args, home, store), args.flow, approve=args.approve, confirm=confirm,
             dry_run=args.dry_run, show=show)
    out.flush_note()
    if r.status == "not_approved":
        out.summary(f"not applied. To apply this plan: dejima sync --flow {args.flow} --approve {r.plan['plan_hash'][:12]}")
        return 1
    for n in r.notes:
        out.summary("  " + n)
    return {"noop": 0, "planned": 0, "applied": 0, "blocked": 3, "failed": 4, "unverified": 4}[r.status]


def print_changes(proj, plan: dict, w=print):
    """Change detection along the dependency graph (design §7.8): per view its maintenance mode, the number of
    changed rows and why (data / definition / parameter names / upstream delta). Counts and names only."""
    from .dag import topo_order

    ivm = plan.get("ivm") or {}
    views, changed, stats = ivm.get("views", {}), ivm.get("changed_rows", {}), ivm.get("stats", {})
    w("  changes detected:")
    for node in topo_order(proj, [f"flow:{plan['flow_id']}"]):
        kind, name = node.split(":", 1)
        if kind == "view":
            if name not in views:
                continue
            mode, n, st = views[name], changed.get(name, 0), stats.get(name, {})
        else:
            mode, st = ivm.get("flow", "-"), ivm.get("flow_stats", {})
            n = st.get("delta_out", 0)
        why = []
        ch = st.get("change") or {}
        if ch.get("definition"):
            why.append("definition changed")
        if ch.get("parameters"):
            why.append("parameters changed: " + ", ".join(ch["parameters"]))
        if proj.views.get(name) is not None and kind == "view" and proj.views[name].read.driver != "view" and n:
            why.append("data changed")
        if st.get("delta_in"):
            why.append(f"upstream delta: {st['delta_in']} row change(s)")
        for k in ("definition_delta", "rebuilt", "algebraic_fallback"):
            if st.get(k):
                why.append(f"{k.replace('_', ' ')}: {st[k]}")
        if st.get("resumed_inputs"):
            why.append("resumed from the change log: " + ", ".join(st["resumed_inputs"]))
        w(f"    {node:28} {mode:10} changed={n}" + (f"  ({'; '.join(why)})" if why else ""))


def _status(proj, store, args, home, out) -> int:
    """What changed since the last refresh that can be seen without reading any system (definitions, parameters),
    plus the materialized versions and pending keys. Data changes are found by `plan` / `sync`."""
    from .dag import topo_order
    from .ivm import Maintainer, _h
    from .planner import resolve_params

    gen = _gen_dir(args)
    compile_project(proj, gen)
    roots = [f"flow:{args.flow}"] if args.flow else None
    ctx = _ctx(args, home, store)
    mt = Maintainer(proj, store, gen, ctx)
    for node in topo_order(proj, roots):
        kind, name = node.split(":", 1)
        if kind == "view":
            a = load_adapter(proj, name, gen)
            scope = a.scope_id(ctx)
            meta = store.view_meta(name, scope)
            sh = mt._state_hash(name, a)
        else:
            f = proj.flows[name]
            target = load_adapter(proj, f.target, gen)
            scope = target.scope_id(ctx)
            meta = store.view_meta(f"flow:{name}", scope)
            sh = _h([proj.flow_hash(name), resolve_params(f.mapping.params, ctx)])
        if meta is None:
            state = "not materialized"
        elif meta["state_hash"] == sh:
            state = "definition and parameters unchanged"
        else:
            state = "definition or parameters changed (maintained at the next sync)"
            d = json.loads(meta.get("def_json") or "null")
            if d and d.get("params"):
                ps = sorted(p for p, v in d["params"].items() if p in ctx.params and ctx.params.get(p) != v)
                if ps:
                    state += f"; parameters changed: {', '.join(ps)}"
        line = f"  {node:28} version={meta['version'] if meta else '-'}  {state}"
        if kind == "flow" and proj.flows[name].policy.propagation == "delta":
            line += f"; pending keys={len(store.pending(name, scope))}"
        out.summary(line)
    return 0


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    ap = argparse.ArgumentParser(prog="dejima")
    ap.add_argument("--version", action="version", version=f"dejima {__version__}")
    ap.add_argument("--config", default="configs")
    ap.add_argument("--ivm", choices=["algebraic", "partition", "full"], default="algebraic",
                    help="how derived views and flow mappings are maintained (design §7.3a); default algebraic")
    ap.add_argument("--selectors", default=None, help="locator manifest dir (default <config>/selectors)")
    ap.add_argument("--generated", default=None, help="generated adapter dir (default <config>/../generated)")
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--login", action="store_true",
                    help="open a visible browser and wait (up to 5 min) for a manual login when a page redirects to a login screen")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("validate")
    sub.add_parser("compile")
    p = sub.add_parser("pull"); p.add_argument("--view", required=True); p.add_argument("--show", type=int, default=0)
    p = sub.add_parser("refresh", help="maintain the materialization of a view incrementally (design §7) and show its delta")
    p.add_argument("--view", required=True); p.add_argument("--full", action="store_true", help="recompute / re-read everything")
    p = sub.add_parser("ivm-check", help="oracle: compare the materialized derived views with a full recomputation")
    p.add_argument("--view", default=None)
    p = sub.add_parser("plan"); p.add_argument("--flow", required=True); p.add_argument("--adopt", action="store_true"); p.add_argument("--json", action="store_true")
    p = sub.add_parser("init-delta", help="verified initialization of a delta flow: record as propagated only the "
                                          "keys whose target row is observed to equal the source")
    p.add_argument("--flow", required=True)
    p.add_argument("--accept-unobservable", action="store_true",
                   help="also record keys that match except in columns the target cannot show (provenance asserted)")
    p = sub.add_parser("apply"); p.add_argument("--plan", required=True); p.add_argument("--approve", default=None)
    p = sub.add_parser("verify"); p.add_argument("--plan", required=True)
    p = sub.add_parser("sync", help="make-like: plan; NOOP if nothing changed, else show the plan, ask for approval, "
                                    "apply and verify")
    p.add_argument("--flow", required=True)
    p.add_argument("--approve", default=None, help="plan-hash prefix (non-interactive approval of the plan shown)")
    p.add_argument("--dry-run", action="store_true", help="plan only")
    p = sub.add_parser("status", help="dependency graph: versions, definition / parameter changes, pending keys")
    p.add_argument("--flow", default=None)
    p = sub.add_parser("resolve"); p.add_argument("--op", required=True); g = p.add_mutually_exclusive_group()
    g.add_argument("--native-id"); g.add_argument("--not-created", action="store_true")
    p = sub.add_parser("compensate", help="undo the finished stages of a PARTIAL write (approval: operation id)")
    p.add_argument("--op", required=True); p.add_argument("--approve", default=None)
    p = sub.add_parser("discover"); p.add_argument("--view", required=True); p.add_argument("--page", default=None)
    p = sub.add_parser("schemas"); p.add_argument("--out", default="schemas")
    p = sub.add_parser("credentials", help="store / check / delete a sign-in credential in the OS credential store")
    p.add_argument("action", choices=["set", "status", "delete"]); p.add_argument("--name", default=None)
    ap.add_argument("--reveal", action="store_true",
                    help="show values of sensitive views on the console (use only in your own terminal)")
    args = ap.parse_args(argv)

    if args.cmd == "schemas":
        from .dsl import FlowDef, ManifestDef, ViewDef

        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        for name, model in (("view", ViewDef), ("flow", FlowDef), ("manifest", ManifestDef)):
            (out / f"{name}.schema.json").write_text(
                json.dumps(model.model_json_schema(by_alias=True), indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"wrote JSON schemas to {out}")
        return 0

    try:
        proj = _project(args)
    except DSLError as e:
        print("definition errors:", file=sys.stderr)
        for x in e.errors:
            print("  -", x, file=sys.stderr)
        return 2

    if args.cmd == "validate":
        print(f"OK: {len(proj.views)} views, {len(proj.flows)} flows, {len(proj.manifests)} manifests")
        for v in sorted(proj.views):
            b = proj.blocked.get(v)
            if not b:
                print(f"  view {v:16} executable")
            else:
                r = sorted({x for x in b if x.startswith("read:")})
                w = sorted({x for x in b if x.startswith("write:")})
                rc = sorted({x for x in b if x.startswith("recovery:")})
                kinds = sorted({x.split("[", 1)[1].split("]", 1)[0] for x in w if "[" in x})
                wl = f"write BLOCKED ({', '.join(kinds)})" if kinds else ("write BLOCKED" if w else "write ok")
                print(f"  view {v:16} read {'BLOCKED' if r else 'ok'}, {wl}" + (", recovery partly BLOCKED" if rc else ""))
                for x in r + w + rc:
                    print(f"      - {x}")
        for f in sorted(proj.flows):
            print(f"  flow {f}")
        return 0
    if args.cmd == "compile":
        rep = compile_project(proj, _gen_dir(args))
        for r in rep:
            rb = any(b.startswith("read:") for b in r["blocked"])
            state = "BLOCKED" if rb else ("write-blk" if r["blocked"] else "ok")
            print(f"  {r['view']:16} {state:8} {'written' if r['changed'] else 'unchanged':9} {r['lines']:4} lines  {r['path']}")
            for b in r["blocked"]:
                print(f"      - {b}")
        return 0

    home = state_home()
    if args.cmd == "credentials":
        return _credentials(proj, args, home)
    store = Store(home)
    out = Output(home, sensitive=_is_sensitive(proj, store, args), reveal=getattr(args, "reveal", False))
    try:
        if args.cmd == "pull":
            ctx = _ctx(args, home, store)
            with ctx:
                attach_views(ctx, proj, _gen_dir(args))
                a = load_adapter(proj, args.view, _gen_dir(args))
                snap = a.read(ctx)
            run_id = store.new_run("pull")
            store.save_snapshot(run_id, snap, a.PRIMARY_KEY, proj.view_hash(args.view))
            store.finish_run(run_id, "ok")
            out.summary(f"{args.view}: {len(snap.rows)} rows, complete={snap.complete}, unmanaged={len(snap.unmanaged)}, "
                        f"diagnostics={len(snap.diagnostics)} (saved to local state)")
            for d in snap.diagnostics:
                out.detail("  diag: " + d)
            for r in snap.rows[: args.show]:
                out.detail("   " + json.dumps(r, ensure_ascii=False))
            for r in snap.unmanaged[: args.show]:
                out.detail("   unmanaged " + json.dumps(r, ensure_ascii=False))
            return 0
        if args.cmd in ("refresh", "ivm-check"):
            from .ivm import IncompleteView, Maintainer

            ctx = _ctx(args, home, store)
            with ctx:
                attach_views(ctx, proj, _gen_dir(args))
                mt = Maintainer(proj, store, _gen_dir(args), ctx, full=getattr(args, "full", False))
                try:
                    if args.cmd == "refresh":
                        mt.refresh(args.view)
                    else:
                        names = [args.view] if args.view else sorted(n for n, v in proj.views.items()
                                                                       if v.read.driver == "view")
                        bad = {}
                        for n in names:
                            mt.refresh(n)
                            bad[n] = mt.check(n)
                except IncompleteView as e:
                    out.summary(f"stopped: {e}")
                    return 3
            for n, r in mt.done.items():  # counts only: keys of sensitive views go to detail
                out.summary(f"  {n:22} {r.mode:11} rows={len(r.rows)} changed={len(r.changed)}"
                            + (f" {json.dumps(r.stats, ensure_ascii=False)}" if r.stats else ""))
                for kj in sorted(r.changed)[:50]:
                    out.detail(f"      {'+' if r.old[kj] is None else ('-' if kj not in r.rows else '~')} {kj}")
            if args.cmd == "ivm-check":
                for n, keys in bad.items():
                    out.summary(f"  check {n:16} {'OK' if not keys else f'MISMATCH in {len(keys)} key(s)'}")
                return 0 if not any(bad.values()) else 1
            return 0
        if args.cmd == "plan":
            ctx = _ctx(args, home, store)
            with ctx:
                plan = make_plan(proj, args.flow, store, _gen_dir(args), ctx, adopt=args.adopt)
            if out.hidden:
                print_plan_summary(plan, out)
            elif args.json:
                print(json.dumps(plan, ensure_ascii=False, indent=1))
            else:
                print_plan(plan)
            return 0 if plan["status"] != "blocked" else 3
        if args.cmd == "status":
            return _status(proj, store, args, home, out)
        if args.cmd == "sync":
            return _sync(proj, store, args, home, out)
        if args.cmd == "init-delta":
            ctx = _ctx(args, home, store)
            with ctx:
                r = init_delta(proj, args.flow, store, _gen_dir(args), ctx, accept_unobservable=args.accept_unobservable)
            out.summary(f"{r['flow_id']}: {len(r['keys'])} key(s) recorded as propagated ({len(r['observed'])} verified, "
                        f"{len(r['asserted'])} asserted; replacing "
                        f"{r['replaced']}); {r['pending']} pending: mismatched={len(r['mismatched'])}, "
                        f"missing={len(r['missing'])}, ambiguous={len(r['ambiguous'])}, "
                        f"unobservable={len(r['unobservable'])}"
                        + (" (accepted, provenance asserted)" if r["unobservable_accepted"] else
                           " (not recorded; --accept-unobservable to record)" if r["unobservable"] else "")
                        + f"; newly bound={len(r['bound'])}")
            out.detail("  VERIFIED (all columns observed equal): " + ", ".join(json.dumps(k, ensure_ascii=False) for k in r["observed"]))
            out.detail("  ASSERTED (observable columns equal; unobservable accepted): "
                       + ", ".join(json.dumps(k, ensure_ascii=False) for k in r["asserted"]))
            for m in r["mismatched"]:
                out.detail(f"  MISMATCH {json.dumps(m['key'], ensure_ascii=False)} columns={m['columns']}")
            for k in r["missing"]:
                out.detail(f"  MISSING  {json.dumps(k, ensure_ascii=False)} (no target row: insert at the next plan)")
            for k in r["ambiguous"]:
                out.detail(f"  AMBIGUOUS {json.dumps(k, ensure_ascii=False)} (several unbound items match)")
            for m in r["unobservable"]:
                out.detail(f"  UNOBSERVABLE {json.dumps(m['key'], ensure_ascii=False)} columns={m['columns']}")
            return 0
        if args.cmd == "apply":
            ctx = _ctx(args, home, store)
            rep = apply_plan(proj, store, _gen_dir(args), ctx, args.plan, args.approve)
            counts = {}
            for r in rep["results"]:
                counts[r["status"]] = counts.get(r["status"], 0) + 1
                out.detail(f"  {r['status']:16} {r['kind']:7} {json.dumps(r['key'], ensure_ascii=False)} {r.get('message', '')}")
            out.summary(f"apply {rep['status']}: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
            if rep.get("message"):
                out.detail("  " + rep["message"])
            return 0 if rep["status"] == "applied" else 4
        if args.cmd == "verify":
            plan = store.load_plan(args.plan)
            if not plan:
                print("plan not found", file=sys.stderr)
                return 2
            out.summary(f"plan {plan['plan_id']} status={plan['status']}")
            for o in store.operations(plan["plan_id"]):
                out.summary(f"  {o['op_id']} {o['status']:16} {o['kind']:7}")
                out.detail(f"    key={o['key_json']} {o['message'] or ''}")
            return 0
        if args.cmd == "resolve":
            ctx = _ctx(args, home, store)
            r = resolve_unknown(proj, store, _gen_dir(args), ctx, args.op, native_id=args.native_id, not_created=args.not_created)
            out.summary(f"{r['op_id']}: {r['status']}")
            return 0
        if args.cmd == "compensate":
            ctx = _ctx(args, home, store)
            r = compensate_op(proj, store, _gen_dir(args), ctx, args.op, args.approve)
            out.summary(f"{r['op_id']}: {r['status']} (stages undone: {', '.join(r['stages']) or 'none'}); "
                        "re-plan to propose the change again")
            return 0
        if args.cmd == "discover":
            from .discover import discover

            return discover(proj, args.view, home, args.page, config_dir=Path(args.config))
    except (PlanStopped, ApprovalError, DejimaError) as e:
        out.error(e)
        return 3
    except Exception as e:  # noqa: BLE001 - never let a traceback print sensitive values
        if not out.hidden:
            raise
        out.error(e)
        return 5
    finally:
        store.close()
    return 1
