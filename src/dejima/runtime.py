"""Generic runtime shared by all generated adapters.

A generated adapter (``generated/<view>.py``) contains the view-specific
constants and the straight-line instruction sequences (``read_raw``,
``write_insert`` ...). This base class turns raw driver output into a typed
Snapshot (projection / SQL transform / identity binding / key checks) and
wraps writes with identity claiming. Nothing here is application specific.
"""
from __future__ import annotations

import json
from typing import Any

from . import drivers
from .adapter import (
    ApplyResult,
    ApplyStatus,
    Blocked,
    Context,
    DejimaError,
    Mutation,
    ReadFailure,
    Snapshot,
    UnsupportedOperation,
    ViewSchema,
    now,
)
from .dsl import PARAM_RE, substitute
from .mapping import SQLError, coerce_output, run_select
from .types import TypeErrorValue, coerce, normalize_for_compare


class Binder:
    """Resolves ``new.x`` / ``old.x`` / ``key.x`` / ``ctx.x`` / ``cap.x`` references."""

    def __init__(self, new: dict | None, old: dict | None, key: dict | None, ctx: Context, cap: dict | None = None):
        self.cap = dict(cap or {})
        self.scopes = {"new": new or {}, "old": old or {}, "key": key or {}, "ctx": ctx.params, "cap": self.cap}

    def __call__(self, ref: str):
        scope, name = ref.split(".", 1)
        d = self.scopes[scope]
        if name not in d:
            raise Blocked(f"bind {ref}: value not available")
        return d[name]

    def set(self, name: str, value) -> None:
        self.cap[name] = value


class StageJournal:
    """Progress of one logical write, stage by stage (design §9.2). This in-memory version is the default;
    the executor passes one backed by the local store so that progress survives a crash."""

    def __init__(self):
        self.rows: dict[str, dict] = {}
        self.meta_: dict = {}
        self.bound: str | None = None

    def get(self) -> dict[str, dict]:
        return {k: dict(v) for k, v in self.rows.items()}

    def set(self, idx: int, name: str, status: str, captured: dict | None = None, message: str = "") -> None:
        self.rows[name] = {"idx": idx, "status": status, "captured": dict(captured or {}), "message": message}

    def get_meta(self) -> dict:
        return dict(self.meta_)

    def set_meta(self, meta: dict) -> None:
        self.meta_ = dict(meta)

    def bind(self, native_id: str) -> None:
        self.bound = native_id


_NO_STAGES = [{"name": "main", "creates": False, "retry": "never", "capture": {}, "pre": False, "post": False,
               "enter": False, "compensate": False}]


class _Precondition(Exception):
    pass


def row_key(row: dict, pk) -> str:
    return json.dumps([row[k] for k in pk], ensure_ascii=False)


_WHY = ("intercepts pointer events", "not visible", "not stable", "not enabled", "detached", "resolved to")


def _short(line: str, n: int = 120) -> str:
    """Shorten a Playwright log line but keep the verdict (e.g. 'intercepts pointer events') at its end."""
    if len(line) <= n:
        return line
    tail = next((k for k in _WHY if line.endswith(k) or k in line[n:]), "")
    return line[:n] + " ..." + (f" {tail}" if tail else "")


def _reason(e: Exception) -> str:
    """First line of a driver error plus the browser's own explanation (why an action could not run),
    shortened. Sensitive views never show this on the console (cli.Output)."""
    lines = [x.strip() for x in str(e).splitlines() if x.strip()]
    if not lines:
        return ""
    why = [_short(x) for x in lines[1:] if any(k in x for k in _WHY)]
    return lines[0] + ("".join(f" | {w}" for w in dict.fromkeys(why[:3])) if why else "")


class GeneratedAdapterBase:
    VIEW_ID: str = ""
    DEFINITION_HASH: str = ""
    COMPILER_VERSION: str = ""
    READ_DRIVER: str = ""
    WRITE_DRIVER: str = ""
    COLUMNS: dict[str, str] = {}
    NULLABLE: dict[str, bool] = {}
    PRIMARY_KEY: tuple[str, ...] = ()
    CAPABILITIES: tuple[str, ...] = ()
    SCOPE_ID: str = ""
    IDENTITY: dict | None = None
    EMIT: dict[str, str] | None = None
    TRANSFORM_SQL: str | None = None
    RAW_TYPES: dict | None = None
    COMPLETENESS: dict = {"required": True}
    COMPARE: dict[str, dict] = {}
    GUARDS: dict[str, dict] = {}
    PATTERNS: dict[str, str] = {}
    MANIFEST: dict = {}
    BLOCKED_READ: tuple[str, ...] = ()
    BLOCKED_WRITE: tuple[str, ...] = ()
    BLOCKED_RECOVERY: tuple[str, ...] = ()
    PARAMS_USED: tuple[str, ...] = ()
    STAGES: dict[str, list[dict]] = {}
    BATCH: dict | None = None

    # ------------------------------------------------------------------ meta
    def describe(self) -> ViewSchema:
        return ViewSchema(
            view_id=self.VIEW_ID,
            columns=dict(self.COLUMNS),
            nullable=dict(self.NULLABLE),
            primary_key=tuple(self.PRIMARY_KEY),
            capabilities=tuple(self.CAPABILITIES),
            scope_id=self.SCOPE_ID,
        )

    def scope_id(self, ctx: Context) -> str:
        try:
            return substitute(self.SCOPE_ID, ctx.params)
        except KeyError as e:
            raise Blocked(f"{self.VIEW_ID}: parameter ${{{e.args[0]}}} not set (params.yaml / environment)") from None

    def blocked_write_for(self, kind: str) -> list[str]:
        """Unresolved parts of the write path of one kind (insert / update / delete / update_batch)."""
        return [b for b in self.BLOCKED_WRITE if f"[{kind}]" in b or "[" not in b]

    def blocked_recovery_for(self, kind: str, stage: str, part: str) -> list[str]:
        return [b for b in self.BLOCKED_RECOVERY if f"[{kind}.{stage}.{part}]" in b]

    def check_runnable(self, ctx: Context, phase: str = "read", kind: str | None = None) -> None:
        reasons = list(self.BLOCKED_READ)
        if phase == "write":
            reasons += self.blocked_write_for(kind) if kind else list(self.BLOCKED_WRITE)
        if reasons:
            raise Blocked(f"{self.VIEW_ID} is blocked for {phase}: " + "; ".join(reasons))
        missing = [p for p in self.PARAMS_USED if p not in ctx.params]
        if missing:
            raise Blocked(f"{self.VIEW_ID}: parameters not set: {missing} (set them in params.yaml or env DEJIMA_PARAM_<NAME>)")

    def _runtime(self, ctx: Context, driver: str):
        mod = drivers.load_driver(driver)
        return mod.open_runtime(ctx, self)

    def compare_value(self, col: str, value):
        return normalize_for_compare(value, self.COLUMNS[col], self.COMPARE.get(col))

    # ------------------------------------------------------------------ read
    def _raw_columns(self) -> dict[str, str]:
        cols = dict(self.COLUMNS)
        if self.IDENTITY:
            for c in [*self.IDENTITY["external_key"], *self.IDENTITY["recorded_columns"]]:
                cols.pop(c, None)
        return cols

    def read_observed(self, ctx: Context) -> tuple[list[dict], bool, list[str]]:
        """Rows as observed in the target (before identity binding)."""
        self.check_runnable(ctx)
        rt = self._runtime(ctx, self.READ_DRIVER)
        try:
            raw = self.read_raw(rt)
        except DejimaError:
            raise
        except Exception as e:  # noqa: BLE001 - e.g. browser timeout: a failed read, never "no rows"
            raise ReadFailure(f"{self.VIEW_ID}: read failed: {type(e).__name__}: {_reason(e)}") from None
        diagnostics = list(rt.diagnostics)
        complete = bool(rt.complete)
        cols = self._raw_columns()
        try:
            tables = {}
            if self.TRANSFORM_SQL or self.COMPLETENESS.get("checks"):
                for name, rows in raw.items():
                    types = (self.RAW_TYPES or {}).get(name)
                    if types is None:
                        names = sorted({k for r in rows for k in r}) if rows else []
                        types = {k: "string" for k in names}
                    tables[name] = (types, [{k: coerce(r.get(k), t, column=k) for k, t in types.items()} for r in rows])
            for chk in self.COMPLETENESS.get("checks") or []:
                _, bad = run_select(chk["sql"], tables, ctx.params)
                if bad:  # counts only: the violating rows may hold personal data
                    complete = False
                    diagnostics.append(f"completeness check failed ({len(bad)} violation(s)): {chk['message']}")
            if self.TRANSFORM_SQL:
                names, out = run_select(self.TRANSFORM_SQL, tables, ctx.params)
                missing = set(cols) - set(names)
                if missing:
                    raise ReadFailure(f"{self.VIEW_ID}: transform.sql does not produce {sorted(missing)}")
                rows = coerce_output(out, cols)
            else:
                if len(raw) != 1:
                    raise ReadFailure(f"{self.VIEW_ID}: expected exactly one raw table, got {sorted(raw)}")
                (src,) = raw.values()
                if self.EMIT:
                    src = [{c: r.get(f) for c, f in self.EMIT.items()} for r in src]
                rows = []
                for r in src:
                    unknown = set(r) - set(cols)
                    if unknown and not self.EMIT:
                        r = {k: v for k, v in r.items() if k in cols}
                    rows.append({c: coerce(r.get(c), t, column=c) for c, t in cols.items()})
        except (TypeErrorValue, SQLError) as e:
            raise ReadFailure(f"{self.VIEW_ID}: {e}") from None
        for r in rows:
            for c, t in cols.items():
                if r[c] is None and not self.NULLABLE.get(c, True):
                    raise ReadFailure(f"{self.VIEW_ID}: NULL in non-nullable column '{c}'")
        return rows, complete, diagnostics

    def read_changes(self, ctx: Context, cursor: str | None):
        """Changes since `cursor` (read.delta.method: changes): ([(op, typed row)], new cursor, complete)."""
        self.check_runnable(ctx)
        rt = self._runtime(ctx, self.READ_DRIVER)
        try:
            changes, head, complete = self.read_changes_raw(rt, cursor)
        except DejimaError:
            raise
        except Exception as e:  # noqa: BLE001
            raise ReadFailure(f"{self.VIEW_ID}: reading changes failed: {type(e).__name__}: {_reason(e)}") from None
        cols = self._raw_columns()
        out = []
        try:
            for op, r in changes:
                if self.EMIT:
                    r = {c: r.get(f) for c, f in self.EMIT.items()}
                out.append((op, {c: coerce(r.get(c), t, column=c) for c, t in cols.items()}))
        except TypeErrorValue as e:
            raise ReadFailure(f"{self.VIEW_ID}: {e}") from None
        return out, head, complete

    def read(self, ctx: Context) -> Snapshot:
        self.check_runnable(ctx)
        scope = self.scope_id(ctx)
        rows, complete, diagnostics = self.read_observed(ctx)
        unmanaged: list[dict] = []
        asserted: tuple[str, ...] = ()
        if self.IDENTITY:
            rows, unmanaged = self._join_identity(rows, ctx, scope)
            asserted = tuple(self.IDENTITY["recorded_columns"])
        seen = set()
        for r in rows:
            k = row_key(r, self.PRIMARY_KEY)
            if any(r[c] is None for c in self.PRIMARY_KEY):
                raise ReadFailure(f"{self.VIEW_ID}: NULL key in row {k}")
            if k in seen:
                if not complete:  # a failed completeness check explains it better (and stops planning anyway)
                    continue
                raise ReadFailure(f"{self.VIEW_ID}: duplicate key {k}")
            seen.add(k)
        min_rows = self.COMPLETENESS.get("min_rows")
        if min_rows is not None and len(rows) + len(unmanaged) < min_rows:
            complete = False
            diagnostics.append(f"fewer rows than completeness.min_rows={min_rows}")
        return Snapshot(
            view_id=self.VIEW_ID,
            scope_id=scope,
            rows=tuple(rows),
            complete=complete,
            captured_at=now(),
            diagnostics=tuple(diagnostics),
            asserted_columns=asserted,
            unmanaged=tuple(unmanaged),
        )

    def _join_identity(self, observed: list[dict], ctx: Context, scope: str):
        idn = self.IDENTITY
        nk = idn["native_key"]
        if ctx.bindings is None:
            raise Blocked(f"{self.VIEW_ID}: identity view needs a binding store")
        bindings = ctx.bindings.get_all(self.VIEW_ID, scope)  # native_id -> (key dict, recorded dict)
        by_native = {}
        for r in observed:
            nid = r.get(nk)
            if nid is None:
                raise ReadFailure(f"{self.VIEW_ID}: row without native key '{nk}'")
            if nid in by_native:
                raise ReadFailure(f"{self.VIEW_ID}: duplicate native key {nid!r}")
            by_native[nid] = r
        managed, unmanaged = [], []
        for nid, r in by_native.items():
            if nid in bindings:
                key, recorded = bindings[nid]
                row = dict(r)
                row.update(key)
                for c in idn["recorded_columns"]:
                    row[c] = recorded.get(c)
                managed.append({c: row.get(c) for c in self.COLUMNS})
            else:
                unmanaged.append(r)
        return managed, unmanaged

    def read_key(self, key: dict, ctx: Context) -> dict | None:
        """Absent -> None; failed/incomplete read -> ReadFailure (never None)."""
        snap = self.read(ctx)
        if not snap.complete:
            raise ReadFailure(f"{self.VIEW_ID}: incomplete snapshot: {snap.diagnostics}")
        k = row_key(key, self.PRIMARY_KEY)
        for r in snap.rows:
            if row_key(r, self.PRIMARY_KEY) == k:
                return r
        return None

    # ------------------------------------------------------------------ write
    def guard_ok(self, kind: str, current: dict | None) -> tuple[bool, str]:
        g = self.GUARDS.get(kind)
        if not g or current is None:
            return True, ""
        v = current.get(g["column"])
        if v in g["in"]:
            return True, ""
        return False, f"guard: {g['column']}={v!r} not in {g['in']}"

    def apply(self, mutation: Mutation, ctx: Context, journal: StageJournal | None = None) -> ApplyResult:
        """Run the write of one mutation stage by stage (design §9.2-9.3). A write without declared stages is
        one stage. Stages already DONE in ``journal`` are skipped (resume); an interrupted stage is decided by
        observing its postcondition, or re-run only if declared ``retry: safe``."""
        kind = mutation.kind
        if kind not in self.CAPABILITIES:
            raise UnsupportedOperation(f"{self.VIEW_ID} does not support {kind}")
        self.check_runnable(ctx, "write", kind)
        journal = journal if journal is not None else StageJournal()
        explicit = kind in self.STAGES
        stages = self.STAGES.get(kind) or _NO_STAGES
        state = journal.get()
        meta = journal.get_meta()
        resuming = any(v.get("status") for v in state.values())
        cap: dict = {}
        for v in sorted(state.values(), key=lambda x: x["idx"]):
            cap.update(v.get("captured") or {})
        nk = self.IDENTITY["native_key"] if self.IDENTITY else None
        if meta.get("native_id"):
            cap[nk] = meta["native_id"]
        b = Binder(mutation.after, mutation.before, mutation.key, ctx, cap)
        identity_insert = bool(self.IDENTITY) and kind == "insert"
        if identity_insert and not resuming:
            observed, complete, diag = self.read_observed(ctx)
            if not complete:
                return ApplyResult(ApplyStatus.FAILED, f"pre-insert read incomplete: {diag}")
            scope = self.scope_id(ctx)
            bound = ctx.bindings.get_all(self.VIEW_ID, scope)
            clash = [r for r in observed if r[nk] not in bound and self._claim_match(r, mutation.after)]
            if clash:
                return ApplyResult(
                    ApplyStatus.CONFLICT,
                    f"an unmanaged item with the same {self.IDENTITY['claim']['match']} already exists "
                    f"({[r[nk] for r in clash]}); not creating a duplicate",
                )
            meta = {"before_ids": sorted(r[nk] for r in observed)}
            journal.set_meta(meta)
        before_ids = set(meta.get("before_ids") or [])
        rt = self._runtime(ctx, self.WRITE_DRIVER)
        positioned = not resuming  # in a fresh run each stage starts where the previous one ended
        done_any = any(v.get("status") == "DONE" for v in state.values())
        created = any(sg["creates"] and state.get(sg["name"], {}).get("status") in ("DONE", "UNKNOWN") for sg in stages)

        def identify():
            """The item this insert created: captured, or the one new unbound item since the write began."""
            if not identity_insert:
                return None
            if b.cap.get(nk):
                return b.cap[nk]
            try:
                observed, complete, _ = self.read_observed(ctx)
            except DejimaError:
                return None
            if not complete:
                return None
            bound = ctx.bindings.get_all(self.VIEW_ID, self.scope_id(ctx)) if ctx.bindings else {}
            new = [r[nk] for r in observed if r[nk] not in before_ids and r[nk] not in bound]
            if len(new) != 1:
                return None
            b.set(nk, new[0])
            m = journal.get_meta()
            m["native_id"] = new[0]
            journal.set_meta(m)
            journal.bind(new[0])
            return new[0]

        for idx, sg in enumerate(stages):
            name = sg["name"]
            prior = state.get(name, {}).get("status")
            if prior == "DONE":
                continue
            blocked_enter = self.blocked_recovery_for(kind, name, "enter") if sg["enter"] else []
            if (prior in ("STARTED", "UNKNOWN") or not positioned) and blocked_enter:
                return ApplyResult(ApplyStatus.PARTIAL, f"resuming stage '{name}' is not possible yet: {blocked_enter}; "
                                   "finish or undo it by hand, then `dejima resolve`")
            if prior in ("STARTED", "UNKNOWN"):  # interrupted earlier: decide by observation, not by the journal
                seen = False
                if sg["post"]:
                    try:
                        if sg["enter"]:
                            self._stage_part("enter", kind, name, rt, b)
                        self._stage_part("post", kind, name, rt, b)
                        seen = True
                    except Exception:  # noqa: BLE001 - postcondition not observed
                        seen = False
                if seen:
                    if sg["creates"]:
                        identify()
                    journal.set(idx, name, "DONE", b.cap, "postcondition observed on resume")
                    done_any, positioned = True, True
                    continue
                if sg["retry"] != "safe":
                    return ApplyResult(ApplyStatus.PARTIAL, f"stage '{name}' was interrupted and its outcome is not "
                                       "observable (retry: never); inspect the target, then compensate or resolve")
            journal.set(idx, name, "STARTED", b.cap)
            rt.mutated = False
            try:
                if not positioned and sg["enter"]:
                    self._stage_part("enter", kind, name, rt, b)
                if sg["pre"]:
                    try:
                        self._stage_part("pre", kind, name, rt, b)
                    except Exception as e:  # noqa: BLE001
                        raise _Precondition(f"precondition of stage '{name}' not met: {type(e).__name__}: {_reason(e)}") from None
                self._inject(ctx, kind, name, "before", rt)
                if explicit:
                    self._stage_part("stage", kind, name, rt, b)
                else:
                    getattr(self, f"write_{kind}")(rt, b)
                self._inject(ctx, kind, name, "after", rt)
                for cname, c in sg["capture"].items():
                    try:
                        b.set(cname, rt.capture(source=c["from"], pattern=c["pattern"]))
                    except DejimaError:
                        if not c.get("optional"):
                            raise
                if sg["creates"] and nk and b.cap.get(nk):
                    m = journal.get_meta()
                    m["native_id"] = b.cap[nk]
                    journal.set_meta(m)
                    journal.bind(b.cap[nk])  # bound at once: a re-plan never creates a second item
                if sg["creates"]:
                    created = True
                    if sg.get("identify_now") and not b.cap.get(nk):
                        if identify() is None:
                            raise LookupError("the created item could not be identified (none or several new items)")
                        positioned = False  # identifying read the target
                if sg["post"]:
                    self._stage_part("post", kind, name, rt, b)
            except Exception as e:  # noqa: BLE001 - classify: side effect possible or not
                msg = str(e) if isinstance(e, _Precondition) else f"{type(e).__name__}: {e}"
                status = "UNKNOWN" if rt.mutated else "FAILED"
                if (sg["creates"] and rt.mutated) or created:
                    identify()
                journal.set(idx, name, status, b.cap, msg)
                if not explicit:
                    return ApplyResult(ApplyStatus.UNKNOWN if rt.mutated else ApplyStatus.FAILED, msg)
                if not done_any and not rt.mutated:
                    return ApplyResult(ApplyStatus.FAILED, f"stage '{name}': {msg}")
                return ApplyResult(ApplyStatus.PARTIAL, f"stage '{name}' {status}: {msg}", native_id=b.cap.get(nk) if nk else None)
            journal.set(idx, name, "DONE", b.cap)
            done_any = True
            positioned = positioned or not sg["creates"] or not sg.get("identify_now")
        if identity_insert:
            if b.cap.get(nk):
                return ApplyResult(ApplyStatus.APPLIED, native_id=b.cap[nk])
            return self._claim(mutation, ctx, before_ids)
        return ApplyResult(ApplyStatus.APPLIED)

    def _stage_part(self, part: str, kind: str, name: str, rt, b) -> None:
        getattr(self, f"{part}_{kind}__{name}")(rt, b)

    @staticmethod
    def _inject(ctx: Context, kind: str, name: str, when: str, rt) -> None:
        """Tests only: ctx.fault_injection['stage_fail'] = {'insert:content': 'before' | 'after'} (once)."""
        f = (ctx.fault_injection or {}).get("stage_fail") or {}
        if f.get(f"{kind}:{name}") == when:
            del f[f"{kind}:{name}"]
            if when == "after":
                rt.mutated = True
                raise TimeoutError(f"injected: connection lost after stage '{name}'")
            raise TimeoutError(f"injected: failure before stage '{name}'")

    def compensate(self, kind: str, mutation: Mutation, ctx: Context, journal: StageJournal) -> list[str]:
        """Undo the finished stages of an interrupted write in reverse order (design §9.4). Returns the names
        of the compensated stages. Raises Blocked when a needed compensation is not declared / not resolved."""
        stages = self.STAGES.get(kind) or []
        state = journal.get()
        meta = journal.get_meta()
        cap: dict = {}
        for v in sorted(state.values(), key=lambda x: x["idx"]):
            cap.update(v.get("captured") or {})
        if self.IDENTITY and meta.get("native_id"):
            cap[self.IDENTITY["native_key"]] = meta["native_id"]
        b = Binder(mutation.after, mutation.before, mutation.key, ctx, cap)
        todo = [sg for sg in stages if state.get(sg["name"], {}).get("status") in ("DONE", "UNKNOWN")]
        for sg in todo:
            if not sg["compensate"]:
                raise Blocked(f"stage '{sg['name']}' declares no compensation")
            r = self.blocked_recovery_for(kind, sg["name"], "compensate")
            if r:
                raise Blocked(f"compensation of stage '{sg['name']}' not runnable: {r}")
        rt = self._runtime(ctx, self.WRITE_DRIVER)
        done = []
        for sg in reversed(todo):
            self._stage_part("comp", kind, sg["name"], rt, b)
            journal.set(state[sg["name"]]["idx"], sg["name"], "COMPENSATED", b.cap, "compensated")
            done.append(sg["name"])
        return done

    def apply_batch(self, mutations: list[Mutation], ctx: Context) -> ApplyResult:
        """Screen-level update of several rows (design §9.5): the generated steps fill every row, then save
        once. Pre- and post-checks are the executor's job."""
        self.check_runnable(ctx, "write", "update_batch")
        rt = self._runtime(ctx, self.WRITE_DRIVER)
        b0 = Binder(None, None, None, ctx)
        batch = [Binder(m.after, m.before, m.key, ctx) for m in mutations]
        try:
            self.write_update_batch(rt, b0, batch)
        except Exception as e:  # noqa: BLE001
            return ApplyResult(ApplyStatus.UNKNOWN if rt.mutated else ApplyStatus.FAILED, f"{type(e).__name__}: {e}")
        return ApplyResult(ApplyStatus.APPLIED)

    def _claim_match(self, observed_row: dict, after: dict) -> bool:
        for c in self.IDENTITY["claim"]["match"]:
            if self.compare_value(c, observed_row.get(c)) != self.compare_value(c, after.get(c)):
                return False
        return True

    def _adopt_match(self, observed_row: dict, after: dict) -> bool:
        cols = self.IDENTITY["claim"].get("adopt_match") or self.IDENTITY["claim"]["match"]
        return all(self.compare_value(c, observed_row.get(c)) == self.compare_value(c, after.get(c)) for c in cols)

    def adopt_binding(self, native_id: str, after: dict, key: dict, ctx: Context) -> None:
        """Bind an existing unmanaged item (planned adoption) right before updating it. Refuses if it is
        gone, already bound, or no longer a candidate for this row."""
        observed, complete, diag = self.read_observed(ctx)
        if not complete:
            raise ReadFailure(f"{self.VIEW_ID}: incomplete read before adoption: {diag}")
        scope = self.scope_id(ctx)
        bound = ctx.bindings.get_all(self.VIEW_ID, scope)
        nk = self.IDENTITY["native_key"]
        hit = [r for r in observed if r[nk] == native_id]
        if not hit or native_id in bound or not self._adopt_match(hit[0], after):
            raise ReadFailure(f"{self.VIEW_ID}: item {native_id} is no longer an unbound candidate for adoption")
        ctx.bindings.put_binding(self.VIEW_ID, scope, key, native_id,
                                 {c: None for c in self.IDENTITY["recorded_columns"]}, verified=False)

    def find_claim_candidates(self, after: dict, ctx: Context, exclude: set | None = None) -> list[dict]:
        observed, complete, diag = self.read_observed(ctx)
        if not complete:
            raise ReadFailure(f"{self.VIEW_ID}: incomplete read during claim: {diag}")
        bound = ctx.bindings.get_all(self.VIEW_ID, self.scope_id(ctx))
        nk = self.IDENTITY["native_key"]
        return [
            r for r in observed
            if r[nk] not in bound and r[nk] not in (exclude or set()) and self._claim_match(r, after)
        ]

    def _claim(self, mutation: Mutation, ctx: Context, before_ids: set) -> ApplyResult:
        try:
            cands = self.find_claim_candidates(mutation.after, ctx, exclude=before_ids)
        except ReadFailure as e:
            return ApplyResult(ApplyStatus.UNKNOWN, f"created?, but readback failed: {e}")
        nk = self.IDENTITY["native_key"]
        if len(cands) == 1:
            return ApplyResult(ApplyStatus.APPLIED, native_id=cands[0][nk])
        if not cands:
            return ApplyResult(ApplyStatus.UNKNOWN, "write steps completed but no new matching item was observed")
        return ApplyResult(ApplyStatus.UNKNOWN, f"ambiguous: {len(cands)} new matching items {[c[nk] for c in cands]}")

    # generated subclasses implement:
    def read_raw(self, rt) -> dict[str, list[dict]]:  # pragma: no cover
        raise NotImplementedError

    def write_insert(self, rt, b):  # pragma: no cover
        raise UnsupportedOperation("insert")

    def write_update(self, rt, b):  # pragma: no cover
        raise UnsupportedOperation("update")

    def write_delete(self, rt, b):  # pragma: no cover
        raise UnsupportedOperation("delete")


class BaseRuntime:
    """Common bits of driver runtimes."""

    def __init__(self, ctx: Context, adapter: GeneratedAdapterBase):
        self.ctx = ctx
        self.adapter = adapter
        self.diagnostics: list[str] = []
        self.complete = True
        self.mutated = False

    def sub(self, s):
        if not isinstance(s, str) or not PARAM_RE.search(s):
            return s
        try:
            return substitute(s, self.ctx.params)
        except KeyError as e:
            raise Blocked(f"parameter ${{{e.args[0]}}} not set") from None
