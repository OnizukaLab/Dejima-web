"""Incremental view maintenance (design §7).

Every view (base or derived) and the mapping of every delta flow is *materialized* in the local store
(``view_state``), keyed by a state hash = (definition hash, values of the parameters it uses). A refresh
returns the current rows and the delta since the last materialization:

* base views obtain their delta as declared in ``read.delta``:
  ``snapshot`` (full read, diff with the materialization), ``stat`` (filesystem: unchanged size+mtime ->
  cached hash, nothing re-hashed or downloaded), ``changes`` (the driver's change log since a cursor);
* derived views (and flow mappings) are recomputed only when an input changed, and with
  ``incremental.partition_by`` only for the affected partitions A = π_p(Δ⁺ ∪ Δ⁻) of their inputs
  (selection, projection, co-partitioned equi-join, aggregation grouped by p). Without a declaration, or
  when a broadcast input ('*') changed, or when the definition / its parameters changed, they are
  recomputed in full and the delta is the difference with the materialization;
* only complete states are materialized. ``check()`` compares the materialization with a full
  recomputation (the correctness oracle of §7.3).

With the ``algebraic`` method a materialization also records the definition it was computed with (SQL of every
part, input / output schema, values of the parameters it uses). A changed definition whose operator tree differs
only in selection predicates is maintained by a *query delta* (§7.3b) together with the data delta of its inputs;
any other definition change rebuilds the operator states from the materialized inputs (never by reading the
external system again) and the delta is the difference with the materialization. Downstream views compare their
own definition only, so the cascade stops where nothing changed. Every new version logs the previous rows of its
changed keys: a consumer that missed versions (failure after an input was saved) resumes from the log (§7.7).

The maintenance method of derived views and flow mappings is an execution choice (``ctx.ivm``), not part of
any definition: ``algebraic`` (default; delta rules derived from the SQL, §7.3a, see :mod:`sqlalg` and
:mod:`zset`) falls back to ``partition`` (when declared) or ``full`` for SQL it does not support, and records
the reason in the refresh stats.

Nothing here is application specific.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field

from .adapter import Context, DejimaError, ReadFailure, Snapshot, now
from .compiler import load_adapter
from .dsl import Project, view_sources
from .mapping import SQLError, coerce_output, run_select, sql_affinity
from .sqlalg import Unsupported, compile_sql
from .store import Store, jdump, key_json
from .types import TypeErrorValue, coerce
from .zset import Engine, NeedFull, StateError, ZSet, definition_changes

ALG_VERSION = "1"  # bump when the algebra / delta rules change: stored operator states are then rebuilt


class IncompleteView(DejimaError):
    """A view could not be read / computed completely: nothing is materialized, planning stops."""


@dataclass
class Refresh:
    name: str
    rows: dict[str, dict]                   # key_json -> row (typed), current
    old: dict[str, dict | None]             # key_json -> previous row (None: added), for changed keys only
    mode: str                               # none | incremental | full | read | changes
    diagnostics: list[str] = field(default_factory=list)
    stats: dict = field(default_factory=dict)
    version_before: int = 0                 # materialization version before this refresh
    version: int = 0                        # ... and after it (bumped only when rows changed)

    @property
    def changed(self) -> set[str]:
        return set(self.old)


_SQL_PARAM = re.compile(r":([A-Za-z_][A-Za-z0-9_]*)")


def _h(obj) -> str:
    return hashlib.sha256(jdump(obj).encode()).hexdigest()


def _pv(v) -> str:
    return jdump(v)


def _diff(old: dict, new: dict) -> dict[str, dict | None]:
    """key -> previous row (None if added) for every added / removed / changed key."""
    out = {}
    for kj in set(old) | set(new):
        a, b = old.get(kj), new.get(kj)
        if a is None or b is None or jdump(a) != jdump(b):
            out[kj] = a
    return out


class Maintainer:
    def __init__(self, proj: Project, store: Store, gen_dir, ctx: Context, *, full: bool = False):
        self.proj, self.store, self.gen_dir, self.ctx, self.full = proj, store, gen_dir, ctx, full
        self.done: dict[str, Refresh] = {}
        self.method = getattr(ctx, "ivm", "algebraic") or "algebraic"
        self._pk_of: dict[str, tuple] = {}
        self._scope: dict[str, str] = {}
        if self.method not in ("algebraic", "partition", "full"):
            raise DejimaError(f"unknown IVM method {self.method!r} (algebraic | partition | full)")

    # ------------------------------------------------------------------ helpers
    def adapter(self, name: str):
        return load_adapter(self.proj, name, self.gen_dir)

    def _load(self, name: str, scope: str, cols: dict) -> dict[str, dict]:
        return {kj: {c: coerce(r.get(c), t, column=c) for c, t in cols.items()}
                for kj, r in self.store.view_rows(name, scope).items()}

    def _params_used(self, a) -> list[str]:
        sql = " ".join([a.TRANSFORM_SQL or "", *[c["sql"] for c in a.COMPLETENESS.get("checks") or []]])
        return sorted(set(a.PARAMS_USED) | {p for p in _SQL_PARAM.findall(sql) if p in self.ctx.params})

    def _state_hash(self, name: str, a) -> str:
        """Definition + the values of every parameter it uses (${P} in steps, :P in its SQL)."""
        return _h([self.proj.view_hash(name), {p: str(self.ctx.params.get(p)) for p in self._params_used(a)}])

    def _rows(self, snap: Snapshot, pk) -> dict[str, dict]:
        out = {}
        for r in snap.rows:
            kj = key_json(r, pk)
            if kj in out:
                raise ReadFailure(f"{snap.view_id}: duplicate key")  # never the key: it may be personal data
            out[kj] = dict(r)
        return out

    def _eval_derived(self, a, inputs: dict[str, list[dict]]) -> Snapshot:
        """Run a derived view's generated read over the given input rows (all, or the affected partitions)."""
        saved = self.ctx.views
        self.ctx.views = lambda s: Snapshot(view_id=s, scope_id="", rows=tuple(inputs[s]), complete=True,
                                            captured_at=now())
        try:
            return a.read(self.ctx)
        finally:
            self.ctx.views = saved

    # ------------------------------------------------------------------ views
    def refresh(self, name: str) -> Refresh:
        if name in self.done:
            return self.done[name]
        v = self.proj.views[name]
        r = self._refresh_derived(name) if v.read.driver == "view" else self._refresh_base(name)
        self.done[name] = r
        return r

    def _refresh_base(self, name: str) -> Refresh:
        a = self.adapter(name)
        v = self.proj.views[name]
        scope = a.scope_id(self.ctx)
        self._scope[name] = scope
        sh = self._state_hash(name, a)
        meta = self.store.view_meta(name, scope)
        valid = meta is not None and meta["state_hash"] == sh and not self.full
        definition = json.loads(jdump({"hash": self.proj.view_hash(name),
                                       "params": {p: self.ctx.params.get(p) for p in self._params_used(a)}}))
        old_def = json.loads(meta["def_json"]) if meta is not None and meta.get("def_json") else None
        change = _change_reasons(old_def, definition) if old_def is not None and old_def != definition else None
        old = self._load(name, scope, a.COLUMNS) if meta is not None else {}
        method = v.read.delta.method if v.read.delta else "snapshot"
        pk = list(a.PRIMARY_KEY)
        if method == "changes" and valid and meta["cursor"]:
            changes, head, complete = a.read_changes(self.ctx, meta["cursor"])
            if complete:  # apply the change log to the materialization
                new = dict(old)
                for op, row in changes:
                    kj = key_json(row, pk)
                    if op == "delete":
                        new.pop(kj, None)
                    else:
                        new[kj] = row
                d = _diff(old, new)
                stats = {"changes": len(changes)}
                ver = self.store.save_view(name, scope, sh, {k: new.get(k) for k in d}, cursor=head, stats=stats,
                                           definition=definition)
                return Refresh(name, new, d, "changes", stats=stats, version_before=meta["version"], version=ver)
            # the change log cannot bridge the gap: fall back to a snapshot (diff with the materialization)
        cursor = None
        if method == "changes":
            _, cursor, _ = a.read_changes(self.ctx, None)  # head before the full read: nothing is lost in between
        if method == "stat":
            self.ctx.file_cache[a.VIEW_ID] = self.store.file_cache(name) if valid else {}
            self.ctx.file_cache_out.pop(a.VIEW_ID, None)
        snap = a.read(self.ctx)
        if not snap.complete:
            raise IncompleteView(f"{name} snapshot incomplete: {list(snap.diagnostics)}")
        new = self._rows(snap, pk)
        d = _diff(old, new)
        stats = dict(self.ctx.stats.get(a.VIEW_ID, {}))
        if change:
            stats["change"] = change
        ver = self.store.save_view(name, scope, sh, {k: new.get(k) for k in d}, cursor=cursor, stats=stats,
                                   definition=definition)
        if method == "stat":
            self.store.save_file_cache(name, self.ctx.file_cache_out.get(a.VIEW_ID, {}))
            self.ctx.file_cache.pop(a.VIEW_ID, None)
        return Refresh(name, new, d, "read", list(snap.diagnostics), stats,
                       version_before=meta["version"] if meta else 0, version=ver)

    def _refresh_derived(self, name: str) -> Refresh:
        v = self.proj.views[name]
        a = self.adapter(name)
        srcs = view_sources(v)
        refs = {s: self.refresh(s) for s in srcs}
        scope = a.scope_id(self.ctx)
        self._scope[name] = scope
        sh = self._state_hash(name, a)
        meta = self.store.view_meta(name, scope)
        old = self._load(name, scope, a.COLUMNS) if meta is not None else {}
        pk = list(a.PRIMARY_KEY)
        fallback = None
        if self.method == "algebraic":
            try:
                return self._derived_algebraic(name, v, a, refs, scope, sh, meta, old, pk)
            except (Unsupported, NeedFull, StateError) as e:
                fallback = f"{type(e).__name__}: {e}"
        inc = v.incremental if self.method != "full" else None
        mode = self._mode(meta, sh, refs, inc)
        if mode == "none":
            return Refresh(name, old, {}, "none", version_before=meta["version"], version=meta["version"])
        if mode == "full":
            snap = self._eval_derived(a, {s: list(refs[s].rows.values()) for s in srcs})
            if not snap.complete:
                raise IncompleteView(f"{name} incomplete: {list(snap.diagnostics)}")
            new = self._rows(snap, pk)
        else:
            A = self._affected(refs, inc)
            inputs = {s: _restrict(refs[s].rows, inc.partition_by[s], A) for s in srcs}
            snap = self._eval_derived(a, inputs)
            if not snap.complete:
                raise IncompleteView(f"{name} incomplete: {list(snap.diagnostics)}")
            new = {kj: r for kj, r in old.items() if _pv(r.get(inc.output)) not in A}
            for kj, r in self._rows(snap, pk).items():
                if _pv(r.get(inc.output)) not in A:
                    raise IncompleteView(f"{name}: incremental.partition_by is wrong: an output row's "
                                         f"{inc.output} is not one of the recomputed partitions")
                if kj in new:
                    raise IncompleteView(f"{name}: duplicate key across partitions")
                new[kj] = r
        d = _diff(old, new)
        stats = {"recomputed": mode, "inputs": {s: len(refs[s].rows) for s in srcs}}
        if fallback:
            stats["algebraic_fallback"] = fallback
        ver = self.store.save_view(name, scope, sh, {k: new.get(k) for k in d}, stats=stats,
                                   inputs={s: refs[s].version for s in srcs})
        return Refresh(name, new, d, mode, list(snap.diagnostics), stats,
                       version_before=meta["version"] if meta else 0, version=ver)

    def _mode(self, meta, sh, refs: dict[str, Refresh], inc) -> str:
        if self.full or meta is None or meta["state_hash"] != sh:
            return "full"
        # an input changed outside this consumer's last computation (refreshed alone, by another consumer, or
        # this consumer failed after the input was saved): its delta since then is unknown here -> full
        seen = json.loads(meta["inputs_json"] or "{}")
        if any(seen.get(s) != r.version_before for s, r in refs.items()):
            return "full"
        if not any(r.changed for r in refs.values()):
            return "none"
        if inc is None or any(inc.partition_by.get(s) == "*" and refs[s].changed for s in refs):
            return "full"
        return "incremental"

    @staticmethod
    def _affected(refs: dict[str, Refresh], inc) -> set[str]:
        A = set()
        for s, r in refs.items():
            col = inc.partition_by[s]
            if col == "*":  # broadcast input: unchanged here (a change of it means full recomputation)
                continue
            for kj, before in r.old.items():
                for row in (before, r.rows.get(kj)):
                    if row is not None:
                        A.add(_pv(row.get(col)))
        return A

    # ------------------------------------------------------------------ algebraic (§7.3a, §7.3b)
    def _prepare(self, parts: list[tuple[str, str]], types: dict[str, dict[str, str]], params: dict,
                 out_schema: dict) -> tuple[dict, dict]:
        """An engine per part, and the definition record they represent (kept with the materialization: the
        old definition of a later query delta)."""
        aff = {t: {c: sql_affinity(ty) for c, ty in cols.items()} for t, cols in types.items()}
        engines, used = {}, set()
        try:
            for part, sql in parts:
                node, names, ps = compile_sql(sql, aff)
                engines[part] = (Engine(node, types, params), names)
                used |= set(ps)
        except BaseException:
            self._close(engines)
            raise
        definition = {"alg": ALG_VERSION, "parts": dict(parts), "types": types, "out": out_schema,
                      "params": {p: params.get(p) for p in sorted(used)}}
        return engines, json.loads(jdump(definition))

    def _plan_alg(self, name, scope, sh, meta, refs: dict[str, "Refresh"], table_of: dict[str, str], engines,
                  definition) -> tuple[str, dict, dict, dict, dict]:
        """(mode none | delta | build, per input: key -> row before the unseen delta, per part: redefined σ
        operators, old parameter values, info for the stats).

        * the input deltas are those since this state's own computation: this refresh's, or (an input refreshed
          without this consumer, or this consumer failed after the input was saved) the change log's (§7.7);
        * a changed definition is a query delta when only selection predicates changed (§7.3b); the cascade
          stops where a view's own definition is unchanged (upstream definition hashes are not compared);
        * anything else (no operator states, delta not in the log, other definition change): build."""
        info: dict = {}
        old_def = json.loads(meta["def_json"]) if meta is not None and meta.get("def_json") else None
        if old_def is None and meta is not None and meta["state_hash"] == sh:
            old_def = definition  # state computed before definitions were recorded: the same state hash
        if old_def is not None and old_def != definition:
            info["change"] = _change_reasons(old_def, definition)
        if self.full or meta is None:
            return "build", {}, {}, {}, info
        stored = self.store.ivm_states(name, scope)
        if set(stored) != {f"{ALG_VERSION}:{p}" for p in engines}:
            info["rebuilt"] = "no operator states"  # e.g. last maintained by another method
            return "build", {}, {}, {}, info
        seen = json.loads(meta["inputs_json"] or "{}")
        olds = {}
        for s in sorted(set(table_of.values())):
            r = refs[s]
            if seen.get(s) == r.version_before:
                olds[s] = r.old
                continue
            got = (None if seen.get(s) is None else
                   self.store.view_changes_since(s, self._scope[s], int(seen[s]), r.version))
            if got is None:
                info["rebuilt"] = f"the delta of input {s} since this state is not in the change log"
                return "build", {}, {}, {}, info
            olds[s] = got
            info.setdefault("resumed_inputs", []).append(s)
        redefined: dict[str, dict] = {}
        if old_def != definition:
            reason = None
            if old_def is None:
                reason = "no recorded definition"
            elif any(old_def.get(k) != definition[k] for k in ("alg", "types", "out")) or \
                    set(old_def["parts"]) != set(definition["parts"]):
                reason = "the input / output schema changed"
            else:
                oaff = {t: {c: sql_affinity(ty) for c, ty in cols.items()} for t, cols in old_def["types"].items()}
                try:
                    for part, (eng, _) in engines.items():
                        oroot = compile_sql(old_def["parts"][part], oaff)[0]
                        redefined[part] = definition_changes(oroot, eng.root, old_def["params"], definition["params"])
                except Unsupported as e:
                    reason = str(e)
            if reason:
                info["definition_delta"] = f"rebuilt: {reason}"
                return "build", {}, {}, {}, info
            n = sum(len(x) for x in redefined.values())
            if n:
                info["definition_delta"] = f"query delta: {n} changed selection(s)"
        elif meta["state_hash"] == sh and not any(olds.values()):
            return "none", olds, {}, {}, info
        return "delta", olds, redefined, (old_def or {}).get("params", {}), info

    def _run_engines(self, engines, mode, stored, full_inputs, deltas, redefined=None, old_params=None):
        """Build or propagate every part; returns {part: root delta (None when built)}."""
        out = {}
        for part, (eng, _) in engines.items():
            if mode == "delta":
                eng.load_states({int(i): z for i, z in stored[f"{ALG_VERSION}:{part}"].items()})
                out[part] = eng.delta(deltas, redefined=(redefined or {}).get(part), old_params=old_params)
            else:
                eng.full(full_inputs)
                out[part] = None
        return out

    def _maintain(self, name, scope, sh, meta, refs, table_of, engines, definition, full_inputs):
        """Plan and run the algebraic maintenance of one materialization. Returns (mode, roots, deltas, info)."""
        mode, olds, redefined, old_params, info = self._plan_alg(name, scope, sh, meta, refs, table_of, engines,
                                                                 definition)
        if mode == "none":
            if not meta.get("def_json"):  # same state hash: record the definition for a later query delta
                self.store.record_definition(name, scope, definition)
            return mode, {}, {}, info
        deltas = self._input_deltas(refs, table_of, olds) if mode == "delta" else {}
        stored = self.store.ivm_states(name, scope) if mode == "delta" else {}
        try:
            roots = self._run_engines(engines, mode, stored, full_inputs, deltas, redefined, old_params)
        except StateError:
            mode, deltas = "build", {}
            info["rebuilt"] = "inconsistent operator state"
            roots = self._run_engines(engines, mode, stored, full_inputs, deltas)
        return mode, roots, deltas, info

    @staticmethod
    def _dump(engines) -> dict:
        return {f"{ALG_VERSION}:{p}": eng.dump_states() for p, (eng, _) in engines.items()}

    @staticmethod
    def _close(engines):
        for eng, _ in engines.values():
            eng.close()

    @staticmethod
    def _input_deltas(refs: dict[str, "Refresh"], table_of: dict[str, str], olds: dict[str, dict]) -> dict[str, list]:
        out = {}
        for t, s in table_of.items():
            r = refs[s]
            pairs = []
            for kj, before in olds[s].items():
                if before is not None:
                    pairs.append((before, -1))
                after = r.rows.get(kj)
                if after is not None:
                    pairs.append((after, 1))
            out[t] = pairs
        return out

    def _typed(self, name: str, names: list[str], row: tuple, cols: dict, nullable: dict) -> dict:
        d = dict(zip(names, row))
        try:
            r = coerce_output([d], cols)[0]
        except (SQLError, TypeErrorValue) as e:
            raise ReadFailure(f"{name}: {e}") from None
        for c in cols:
            if r[c] is None and (not nullable.get(c, True) or c in self._pk_of.get(name, ())):
                raise ReadFailure(f"{name}: NULL in non-nullable column '{c}'")
        return r

    def _apply(self, name, old: dict, delta: ZSet, names, cols, nullable, pk, dup_error) -> dict:
        """Apply a root delta to a keyed materialization (removals first; values are never reported)."""
        new = dict(old)
        pos = []
        for row, m in delta.rows():
            r = self._typed(name, names, row, cols, nullable)
            kj = key_json(r, pk)
            if m < 0:
                for _ in range(-m):
                    if kj not in new or jdump(new[kj]) != jdump(r):
                        raise StateError(f"{name}: a removed row is not in the materialization")
                    del new[kj]
            else:
                pos += [(kj, r)] * m
        for kj, r in pos:
            if kj in new:
                raise dup_error(f"{name}: duplicate key")
            new[kj] = r
        return new

    def _derived_algebraic(self, name, v, a, refs, scope, sh, meta, old, pk) -> "Refresh":
        if any(st.op != "read_view" for st in v.read.steps) or not a.TRANSFORM_SQL:
            raise Unsupported("a derived view whose steps are not all read_view, or without transform.sql")
        table_of = {st.into: st.view for st in v.read.steps if st.op == "read_view"}
        types = {t: dict(a.RAW_TYPES[t]) for t in table_of}
        checks = a.COMPLETENESS.get("checks") or []
        parts = [("transform", a.TRANSFORM_SQL)] + [(f"check{i}", c["sql"]) for i, c in enumerate(checks)]
        self._pk_of[name] = tuple(pk)
        out_schema = {"columns": dict(a.COLUMNS), "nullable": dict(a.NULLABLE), "key": list(pk),
                      "min_rows": a.COMPLETENESS.get("min_rows")}
        engines, definition = self._prepare(parts, types, self.ctx.params, out_schema)  # Unsupported -> fallback
        try:
            names = engines["transform"][1]
            missing = set(a.COLUMNS) - set(names)
            if missing:
                raise ReadFailure(f"{name}: transform.sql does not produce {sorted(missing)}")
            full_inputs = {t: list(refs[s].rows.values()) for t, s in table_of.items()}
            mode, roots, deltas, info = self._maintain(name, scope, sh, meta, refs, table_of, engines, definition,
                                                       full_inputs)
            if mode == "none":
                return Refresh(name, old, {}, "none", version_before=meta["version"], version=meta["version"])
            diagnostics = []  # same completeness semantics as the generated read (runtime.read): counts only
            for i, c in enumerate(checks):  # a completeness check is a query that must be empty
                n_bad = engines[f"check{i}"][0].state[len(engines[f"check{i}"][0].ops) - 1].size()
                if n_bad:
                    diagnostics.append(f"completeness check failed ({n_bad} violation(s)): {c['message']}")
            eng = engines["transform"][0]
            n_rows = eng.state[len(eng.ops) - 1].size()
            min_rows = a.COMPLETENESS.get("min_rows")
            if min_rows is not None and n_rows < min_rows:
                diagnostics.append(f"fewer rows than completeness.min_rows={min_rows}")
            if diagnostics:
                raise IncompleteView(f"{name} incomplete: {diagnostics}")
            if mode == "delta":
                new = self._apply(name, old, roots["transform"], names, a.COLUMNS, a.NULLABLE, pk, ReadFailure)
            else:
                new = self._apply(name, {}, eng.state[len(eng.ops) - 1], names, a.COLUMNS, a.NULLABLE, pk, ReadFailure)
            d = _diff(old, new)
            mode_name = "algebraic" if mode == "delta" else "full"
            stats = {"recomputed": mode_name, "ivm": "algebraic", "inputs": {s: len(refs[s].rows) for s in table_of.values()},
                     "delta_in": sum(len(x) for x in deltas.values()), "delta_out": len(d), **info}
            ver = self.store.save_view(name, scope, sh, {k: new.get(k) for k in d}, stats=stats,
                                       inputs={s: refs[s].version for s in set(table_of.values())},
                                       ivm_states=self._dump(engines), definition=definition)
            return Refresh(name, new, d, mode_name, [], stats, version_before=meta["version"] if meta else 0, version=ver)
        finally:
            self._close(engines)

    # ------------------------------------------------------------------ flows
    def refresh_flow(self, flow, target) -> tuple[Refresh, dict[str, list[str]]]:
        """The mapping result D of a delta flow, maintained like a derived view (plus its holds)."""
        from .planner import PlanStopped, resolve_params

        m = flow.mapping
        refs = {s: self.refresh(s) for s in flow.sources}
        scope = target.scope_id(self.ctx)
        pk = list(target.PRIMARY_KEY)
        params = resolve_params(m.params, self.ctx)
        sh = _h([self.proj.flow_hash(flow.flow), params])
        name, hname = f"flow:{flow.flow}", f"flowholds:{flow.flow}"
        meta = self.store.view_meta(name, scope)
        cols = {c: t for c, t in target.COLUMNS.items()}
        # D as stored: the mapping's columns only (not padded with the other target columns), so that a plan made
        # from the stored D equals one made from a freshly computed D (the plan hash is compared by `sync --approve`)
        old = ({kj: {c: coerce(v, cols[c], column=c) for c, v in r.items() if c in cols}
                for kj, r in self.store.view_rows(name, scope).items()} if meta is not None else {})
        old_h = {kj: r for kj, r in self.store.view_rows(hname, scope).items()} if meta is not None else {}
        fallback = None
        if self.method == "algebraic":
            try:
                return self._flow_algebraic(flow, target, refs, scope, pk, params, sh, name, hname, meta, cols,
                                            old, old_h)
            except (Unsupported, NeedFull, StateError) as e:
                fallback = f"{type(e).__name__}: {e}"
        inc = m.incremental if self.method != "full" else None
        mode = self._mode(meta, sh, refs, inc)
        if mode == "none":
            return (Refresh(name, old, {}, "none", version_before=meta["version"], version=meta["version"]),
                    {kj: r["reasons"] for kj, r in old_h.items()})
        types = {s: dict(self.adapter(s).COLUMNS) for s in flow.sources}
        if mode == "full":
            tables = {s: (types[s], list(refs[s].rows.values())) for s in flow.sources}
            A = None
        else:
            A = self._affected(refs, inc)
            tables = {s: (types[s], _restrict(refs[s].rows, inc.partition_by[s], A)) for s in flow.sources}
        D = _desired_rows(m, tables, params, target, pk, PlanStopped)
        H: dict[str, dict] = {}
        if m.holds:
            _, hrows = run_select(m.holds.sql, tables, params)
            H = _holds(hrows, target, pk)
        if A is None:
            new, new_h = D, H
        else:
            for kj, r in list(D.items()) + list(H.items()):
                if _pv(r.get(inc.output)) not in A:
                    raise IncompleteView(f"flow {flow.flow}: mapping.incremental is wrong: a row's {inc.output} "
                                         "is not one of the recomputed partitions")
            new = {kj: r for kj, r in old.items() if _pv(r.get(inc.output)) not in A}
            new.update(D)
            new_h = {kj: r for kj, r in old_h.items() if _pv(r.get(inc.output)) not in A}
            new_h.update(H)
        d = _diff(old, new)
        stats = {"recomputed": mode, "rows": len(new)}
        if fallback:
            stats["algebraic_fallback"] = fallback
        dh = _diff(old_h, new_h)
        self.store.save_view(hname, scope, sh, {k: new_h.get(k) for k in dh})  # holds first: D's meta commits both
        ver = self.store.save_view(name, scope, sh, {k: new.get(k) for k in d}, stats=stats,
                                   inputs={s: refs[s].version for s in flow.sources}, pending_flow=flow.flow)
        return (Refresh(name, new, d, mode, stats=stats, version_before=meta["version"] if meta else 0, version=ver),
                {kj: r["reasons"] for kj, r in new_h.items()})

    def _flow_algebraic(self, flow, target, refs, scope, pk, params, sh, name, hname, meta, cols, old, old_h):
        from .planner import PlanStopped

        m = flow.mapping
        table_of = {s: s for s in flow.sources}
        types = {s: dict(self.adapter(s).COLUMNS) for s in flow.sources}
        parts = [("mapping", m.sql)] + ([("holds", m.holds.sql)] if m.holds else [])
        out_schema = {"columns": dict(target.COLUMNS), "key": list(pk)}
        engines, definition = self._prepare(parts, types, params, out_schema)
        try:
            full_inputs = {s: list(refs[s].rows.values()) for s in flow.sources}
            mode, roots, deltas, info = self._maintain(name, scope, sh, meta, refs, table_of, engines, definition,
                                                       full_inputs)
            if mode == "none":
                return (Refresh(name, old, {}, "none", version_before=meta["version"], version=meta["version"]),
                        {kj: r["reasons"] for kj, r in old_h.items()})
            eng, names = engines["mapping"]
            out_cols = {c: target.COLUMNS[c] for c in names if c in target.COLUMNS}
            if any(k not in out_cols for k in pk):
                raise PlanStopped("mapping does not produce the key")
            old = {kj: {c: r.get(c) for c in out_cols} for kj, r in old.items()}  # the mapping's columns
            nullable = {c: True for c in out_cols}
            for k in pk:
                nullable[k] = False
            names_key = [c for c in names]

            class _Dup(Exception):
                pass
            try:
                src = roots["mapping"] if mode == "delta" else eng.state[len(eng.ops) - 1]
                new = self._apply(name, old if mode == "delta" else {}, src, names_key, out_cols, nullable, pk, _Dup)
            except _Dup:
                raise PlanStopped("mapping produced a duplicate key") from None
            except ReadFailure as e:
                if "NULL in non-nullable" in str(e):
                    raise PlanStopped("mapping produced a NULL key") from None
                raise
            new_h = {}
            if m.holds:  # holds are reported per key with all their reasons: rebuilt from the maintained state
                he, hnames = engines["holds"]
                rows = []
                for row, mult in he.state[len(he.ops) - 1].rows():
                    rows += [dict(zip(hnames, row))] * mult
                new_h = _holds(rows, target, pk)
            d = _diff(old, new)
            dh = _diff(old_h, new_h)
            mode_name = "algebraic" if mode == "delta" else "full"
            stats = {"recomputed": mode_name, "ivm": "algebraic", "rows": len(new),
                     "delta_in": sum(len(x) for x in deltas.values()), "delta_out": len(d), **info}
            self.store.save_view(hname, scope, sh, {k: new_h.get(k) for k in dh})
            ver = self.store.save_view(name, scope, sh, {k: new.get(k) for k in d}, stats=stats,
                                       inputs={s: refs[s].version for s in flow.sources},
                                       ivm_states=self._dump(engines), definition=definition, pending_flow=flow.flow)
            return (Refresh(name, new, d, mode_name, stats=stats, version_before=meta["version"] if meta else 0,
                            version=ver), {kj: r["reasons"] for kj, r in new_h.items()})
        finally:
            self._close(engines)

    # ------------------------------------------------------------------ oracle
    def check(self, name: str) -> list[str]:
        """Compare the materialization of a derived view with its full recomputation from the materialized
        inputs (no external read). Returns the differing keys (empty = consistent)."""
        v = self.proj.views[name]
        a = self.adapter(name)
        scope = a.scope_id(self.ctx)
        mat = self._load(name, scope, a.COLUMNS)
        if v.read.driver != "view":
            return []
        inputs = {}
        for s in view_sources(v):
            sa = self.adapter(s)
            inputs[s] = list(self._load(s, sa.scope_id(self.ctx), sa.COLUMNS).values())
        snap = self._eval_derived(a, inputs)
        full = self._rows(snap, list(a.PRIMARY_KEY))
        return sorted(_diff(mat, full))


def _change_reasons(old: dict, new: dict) -> dict:
    """What changed between two definition records: parameter names (never their values) / the definition."""
    out: dict = {}
    po, pn = old.get("params") or {}, new.get("params") or {}
    ps = sorted(p for p in set(po) | set(pn) if po.get(p) != pn.get(p))
    if ps:
        out["parameters"] = ps
    if {k: v for k, v in old.items() if k != "params"} != {k: v for k, v in new.items() if k != "params"}:
        out["definition"] = True
    return out


def _restrict(rows: dict[str, dict], col: str, A: set[str]) -> list[dict]:
    """The input rows of the affected partitions; a broadcast input ('*') is given whole."""
    if col == "*":
        return list(rows.values())
    return [r for r in rows.values() if _pv(r.get(col)) in A]


def _holds(hrows: list[dict], target, pk) -> dict[str, dict]:
    """key -> {key columns, reasons (sorted: independent of the evaluation order)}."""
    H: dict[str, dict] = {}
    for r in hrows:
        kr = coerce_output([{k: r[k] for k in pk}], {k: target.COLUMNS[k] for k in pk})[0]
        H.setdefault(key_json(kr, pk), {**kr, "reasons": []})["reasons"].append(str(r["reason"]))
    for h in H.values():
        h["reasons"].sort()
    return H


def _desired_rows(m, tables, params, target, pk, stop) -> dict[str, dict]:
    names, out = run_select(m.sql, tables, params)
    out_cols = [c for c in names if c in target.COLUMNS]
    rows = coerce_output(out, {c: target.COLUMNS[c] for c in out_cols})
    D: dict[str, dict] = {}
    for r in rows:
        if any(r.get(k) is None for k in pk):
            raise stop("mapping produced a NULL key")
        kj = key_json(r, pk)
        if kj in D:
            raise stop("mapping produced a duplicate key")
        D[kj] = r
    return D
