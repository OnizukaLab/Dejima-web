"""Compiler: validated view IR -> deterministic Python adapter source.

Each step of a read/write plan becomes one straight-line call on the driver
runtime (``rt.click(...)``, ``rt.extract_rows(...)`` ...). The generated
module embeds the definition hash and compiler version; loading a generated
adapter whose hash does not match the current definition is refused.
"""
from __future__ import annotations

import importlib.util
import json
import pprint
from pathlib import Path

import jinja2

from .adapter import Blocked
from .dsl import Project, Step, ViewDef, params_used

COMPILER_VERSION = "0.3.0"

_env = jinja2.Environment(
    loader=jinja2.PackageLoader("dejima", "templates"),
    keep_trailing_newline=True,
    autoescape=False,
    undefined=jinja2.StrictUndefined,
)
_env.filters["pyrepr"] = repr


def _lit(obj) -> str:
    return pprint.pformat(obj, indent=1, width=100, sort_dicts=True)


def _bexpr(ref: str) -> str:
    return f"b({ref!r})"


def _bdict(d: dict | None) -> str:
    if not d:
        return "{}"
    return "{" + ", ".join(f"{k!r}: {_bexpr(v)}" for k, v in sorted(d.items())) + "}"


def render_step(st: Step) -> str:
    op = st.op
    kw: list[str] = []
    if st.page_ref:
        kw.append(f"page=PAGES[{st.page_ref!r}]")
    if st.locator_ref:
        kw.append(f"locator=LOCATORS[{st.locator_ref!r}]")
    if st.ref:
        if op in ("extract_rows", "extract_each"):
            kw.append(f"table=TABLES[{st.ref!r}]")
        else:
            kw.append(f"locator=LOCATORS[{st.ref!r}]")
    if st.bind:
        kw.append(("path=" if op == "upload" else "value=") + _bexpr(st.bind))
    if st.expect_sha256:
        kw.append(f"expect_sha256={_bexpr(st.expect_sha256)}")
    if op == "extract_each":
        kw.append(f"rows=raw[{st.source!r}]")
        kw.append(f"url_column={st.url_column!r}")
        kw.append(f"carry={list(st.carry or [])!r}")
        kw.append(f"match={dict(sorted((st.match or {}).items()))!r}")
    if st.locator_ref or (op in ("click", "fill", "select", "upload")) or (op == "navigate" and st.args):
        kw.append(f"args={_bdict(st.args)}")
    for name in ("timeout_ms", "root", "recursive", "include", "exclude", "online_only", "hash", "app", "table", "path", "encoding",
                 "view"):
        v = getattr(st, name)
        if v is not None and not (name == "table" and op == "extract_rows"):
            kw.append(f"{name}={v!r}")
    if st.values is not None:
        kw.append(f"values={_bdict(st.values)}")
    if st.where is not None:
        kw.append(f"where={_bdict(st.where)}")
    call = f"rt.{op}({', '.join(kw)})"
    if st.into:
        return f"raw[{st.into!r}] = {call}"
    return call


_SCAN_FIELDS = {
    "relative_path": "string", "name": "string", "stem": "string", "suffix": "string",
    "absolute_path": "path", "size_bytes": "integer", "mtime": "datetime", "sha256": "string",
}


def _table_columns(t: dict) -> list[str]:
    return [*t["columns"], *((t.get("cells") or {}).get("columns") or {})]


def raw_types(proj: Project, name: str) -> dict | None:
    """Column types of each raw table (needed so that an empty read still has a schema)."""
    v = proj.views[name]
    out = dict(v.read.raw_types or {})
    man = proj.used_manifest(name)
    for st in v.read.steps:
        if not st.into or st.into in out:
            continue
        if st.op == "extract_rows":
            out[st.into] = {c: "string" for c in _table_columns(man["tables"][st.ref])}
        elif st.op == "extract_each":
            parent = out.get(st.source, {})
            out[st.into] = {**{c: parent.get(c, "string") for c in (st.carry or [])},
                            **{c: "string" for c in _table_columns(man["tables"][st.ref])}}
        elif st.op == "scan_files":
            out[st.into] = dict(_SCAN_FIELDS)
        elif st.op == "read_view":
            out[st.into] = {c: d.type for c, d in proj.views[st.view].schema_.columns.items()}
        elif v.read.transform:
            raise ValueError(f"view {name}: read.raw_types required for raw table '{st.into}' used by transform.sql")
    return out or None


def generate(proj: Project, name: str) -> str:
    v: ViewDef = proj.views[name]
    man = proj.used_manifest(name)
    cols = v.schema_.columns
    write_ops = []  # (method name, extra parameters, docstring, lines)
    stages = {}
    if v.write:
        for op in ("insert", "update", "delete"):
            w = getattr(v.write, op)
            if not w:
                continue
            if not w.stages:
                write_ops.append((f"write_{op}", "b", f"Reverse scraping ({op})", [render_step(s) for s in w.steps]))
                continue
            meta = []
            nk = v.identity.native_key if v.identity else None
            for k, stg in enumerate(w.stages):
                parts = {}
                for part, prefix in (("pre", "pre"), ("steps", "stage"), ("post", "post"), ("enter", "enter"),
                                     ("compensate", "comp")):
                    lines = [render_step(s) for s in getattr(stg, part)]
                    parts[part] = bool(lines)
                    if lines:
                        write_ops.append((f"{prefix}_{op}__{stg.name}", "b", f"{op} stage '{stg.name}': {part}", lines))
                later = [x.model_dump(mode="json") for s2 in w.stages[k + 1:] for x in (*s2.pre, *s2.steps, *s2.post)]
                later += [x.model_dump(mode="json") for x in stg.post]
                meta.append({"name": stg.name, "creates": stg.creates, "retry": stg.retry,
                             # a later stage needs the created item's id in its normal path: identify it right away
                             "identify_now": bool(stg.creates and nk and f"cap.{nk}" in json.dumps(later)),
                             "capture": {k: {"from": c.from_, "pattern": c.pattern, "optional": c.optional}
                                         for k, c in stg.capture.items()},
                             **{k: parts[k] for k in ("pre", "post", "enter", "compensate")}})
            stages[op] = meta
        if v.write.update_batch:
            lines = []
            for s in v.write.update_batch.steps:
                if s.op == "for_each_op":
                    lines.append("for b in batch:")
                    lines.extend("    " + render_step(x) for x in s.steps)
                    lines.append("b = b0")
                else:
                    lines.append(render_step(s))
            write_ops.append(("write_update_batch", "b0, batch", "Screen-level batch update",
                              ["b = b0", *lines]))
    guards = {}
    if v.write:
        for op in ("insert", "update", "delete"):
            w = getattr(v.write, op)
            if w and w.guard:
                guards[op] = {"column": w.guard.column, "in": list(w.guard.in_)}
    if v.read.delta and v.read.delta.method == "changes" and v.read.delta.source:
        call = render_step(v.read.delta.source)
        write_ops.append(("read_changes_raw", "cursor", "Changes since a cursor (read.delta)",
                          [f"return {call[:-1]}, cursor=cursor)"]))
    blocked = sorted(set(proj.blocked.get(name, [])))
    used = sorted(params_used(v.model_dump(mode="json", by_alias=True)) | params_used(man))
    ctx = dict(
        compiler_version=COMPILER_VERSION,
        view_id=v.view,
        definition_hash=proj.view_hash(name),
        blocked=blocked,
        blocked_read=_lit(tuple(b for b in blocked if b.startswith("read:"))),
        blocked_write=_lit(tuple(b for b in blocked if b.startswith("write:"))),
        blocked_recovery=_lit(tuple(b for b in blocked if b.startswith("recovery:"))),
        pages=_lit(man.get("pages", {})),
        locators=_lit(man.get("locators", {})),
        tables=_lit(man.get("tables", {})),
        allowed_origins=_lit(man.get("allowed_origins", [])),
        transit_origins=_lit(man.get("transit_origins", [])),
        login=_lit(man.get("login")),
        file_picker=_lit(man.get("file_picker", "default")),
        read_driver=v.read.driver,
        write_driver=(v.write.driver if v.write and v.write.driver else v.read.driver),
        columns=_lit({c: d.type for c, d in cols.items()}),
        nullable=_lit({c: d.nullable for c, d in cols.items()}),
        primary_key=_lit(tuple(v.schema_.primary_key)),
        capabilities=_lit(tuple(v.capabilities)),
        scope_id=v.scope.id,
        identity=_lit(
            None
            if not v.identity
            else {
                "external_key": list(v.identity.external_key),
                "native_key": v.identity.native_key,
                "recorded_columns": list(v.identity.recorded_columns),
                "claim": {"match": list(v.identity.claim.match),
                          "adopt_match": list(v.identity.claim.adopt_match or v.identity.claim.match)},
            }
        ),
        emit=_lit({c: e.from_ for c, e in v.read.emit.items()} if v.read.emit else None),
        transform_sql=_lit(v.read.transform.sql if v.read.transform else None),
        raw_types=_lit(raw_types(proj, name)),
        completeness=_lit(v.read.completeness.model_dump()),
        compare=_lit({c: d.compare.model_dump() for c, d in cols.items() if d.compare}),
        guards=_lit(guards),
        patterns=_lit({c: d.pattern for c, d in cols.items() if d.pattern}),
        params_used=_lit(tuple(used)),
        read_steps=[render_step(s) for s in v.read.steps],
        write_ops=write_ops,
        stages=_lit(stages),
        batch=_lit({"max_rows": v.write.update_batch.max_rows} if v.write and v.write.update_batch else None),
    )
    code = _env.get_template("adapter.py.j2").render(**ctx)
    compile(code, f"generated/{name}.py", "exec")  # syntax check
    return code


def compile_project(proj: Project, out_dir: str | Path) -> list[dict]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    report = []
    for name in sorted(proj.views):
        code = generate(proj, name)
        path = out / f"{name}.py"
        changed = not path.exists() or path.read_text(encoding="utf-8") != code
        if changed:
            path.write_text(code, encoding="utf-8", newline="\n")
        report.append(
            {
                "view": name,
                "path": str(path),
                "changed": changed,
                "blocked": sorted(set(proj.blocked.get(name, []))),
                "lines": code.count("\n"),
            }
        )
    return report


class StaleAdapter(Blocked):
    pass


def load_adapter(proj: Project, name: str, gen_dir: str | Path):
    """Import ``<gen_dir>/<name>.py`` and check it matches the current definition."""
    path = Path(gen_dir) / f"{name}.py"
    if not path.exists():
        raise StaleAdapter(f"adapter for {name} not generated; run `dejima compile`")
    expected = proj.view_hash(name)
    spec = importlib.util.spec_from_file_location(f"dejima_generated_{name}_{expected[:12]}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    a = mod.Adapter()
    if a.DEFINITION_HASH != expected or a.COMPILER_VERSION != COMPILER_VERSION:
        raise StaleAdapter(f"generated adapter for {name} is stale (definition changed); run `dejima compile`")
    return a
