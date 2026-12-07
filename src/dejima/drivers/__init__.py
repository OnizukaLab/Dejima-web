"""Driver registry.

A driver is a generic runtime for one *kind* of system (filesystem, browser,
in-memory mock, CSV file). It knows nothing about any concrete application:
applications are described by view definitions and locator manifests.

Each driver declares the step instructions it supports (``OPS``) so that the
compiler can reject unknown instructions and missing fields before anything
runs, and an optional ``short_form`` normaliser that rewrites a compact read
definition into explicit steps.
"""
from __future__ import annotations

import importlib
from dataclasses import dataclass, field


@dataclass(frozen=True)
class OpSpec:
    required: tuple[str, ...] = ()
    optional: tuple[str, ...] = ()
    phase: str = "any"  # read | write | any
    produces_rows: bool = False
    changes: bool = False  # returns changes since a cursor (read.delta.method: changes)


@dataclass(frozen=True)
class DriverSpec:
    name: str
    module: str
    ops: dict[str, OpSpec] = field(default_factory=dict)
    needs_manifest: bool = False
    short_form_keys: tuple[str, ...] = ()


_BROWSER_OPS = {
    "navigate": OpSpec(required=("page_ref",), optional=("args",)),
    "assert_scope": OpSpec(required=("ref",)),
    "assert_visible": OpSpec(required=("locator_ref",), optional=("args",)),
    "assert_unique": OpSpec(required=("locator_ref",), optional=("args",)),
    "click": OpSpec(required=("locator_ref",), optional=("args",), phase="write"),
    "fill": OpSpec(required=("locator_ref", "bind"), optional=("args",), phase="write"),
    "select": OpSpec(required=("locator_ref", "bind"), optional=("args",), phase="write"),
    "upload": OpSpec(required=("locator_ref", "bind"), optional=("args", "expect_sha256"), phase="write"),
    "wait_visible": OpSpec(required=("locator_ref",), optional=("args", "timeout_ms")),
    "wait_hidden": OpSpec(required=("locator_ref",), optional=("args", "timeout_ms")),
    "extract_rows": OpSpec(required=("ref", "into"), phase="read", produces_rows=True),
    # follow a navigation link/menu (kind: navigation) - allowed while reading, never commits anything
    "follow": OpSpec(required=("locator_ref",), optional=("args",)),
    # open the URL found in each row of an earlier raw table and extract a child table there
    "extract_each": OpSpec(required=("ref", "into", "source", "url_column"), optional=("carry", "match"), phase="read",
                           produces_rows=True),
}

_FS_OPS = {
    "scan_files": OpSpec(
        required=("root", "into"),
        optional=("recursive", "include", "exclude", "online_only", "hash"),
        phase="read",
        produces_rows=True,
    ),
}

_MOCK_OPS = {
    "mock_select": OpSpec(required=("app", "table", "into"), phase="read", produces_rows=True),
    "mock_insert": OpSpec(required=("app", "table", "values"), phase="write"),
    "mock_update": OpSpec(required=("app", "table", "where", "values"), phase="write"),
    "mock_delete": OpSpec(required=("app", "table", "where"), phase="write"),
    "mock_changes": OpSpec(required=("app", "table"), phase="read", changes=True),
    "mock_assert": OpSpec(required=("app", "table", "where"), optional=("values",)),
}

_CSV_OPS = {
    "read_csv": OpSpec(required=("path", "into"), optional=("encoding",), phase="read", produces_rows=True),
}

# derived views: rows of other views of the project, combined by read.transform.sql
_VIEW_OPS = {
    "read_view": OpSpec(required=("view", "into"), phase="read", produces_rows=True),
}

REGISTRY: dict[str, DriverSpec] = {
    "browser": DriverSpec("browser", "dejima.drivers.browser", _BROWSER_OPS, needs_manifest=True),
    "filesystem": DriverSpec(
        "filesystem",
        "dejima.drivers.filesystem",
        _FS_OPS,
        short_form_keys=("root", "recursive", "include", "exclude", "online_only"),
    ),
    "mock": DriverSpec("mock", "dejima.drivers.mock", _MOCK_OPS),
    "csv": DriverSpec("csv", "dejima.drivers.csvfile", _CSV_OPS, short_form_keys=("path", "encoding")),
    "view": DriverSpec("view", "dejima.drivers.view", _VIEW_OPS),
}


def get_spec(name: str) -> DriverSpec:
    if name not in REGISTRY:
        raise KeyError(f"unknown driver '{name}' (known: {sorted(REGISTRY)})")
    return REGISTRY[name]


def load_driver(name: str):
    """Import the driver module lazily (playwright is only imported when needed)."""
    return importlib.import_module(get_spec(name).module)


def normalize_short_form(read: dict) -> dict:
    """Rewrite a driver's compact read form into explicit steps.

    e.g. ``{driver: filesystem, root: X, include: [...], emit: {...}}`` becomes
    ``{driver: filesystem, steps: [{op: scan_files, root: X, include: [...], into: rows}], emit: {...}}``.
    """
    spec = get_spec(read.get("driver", ""))
    short = {k: read[k] for k in spec.short_form_keys if k in read}
    if not short:
        return read
    if read.get("steps"):
        raise ValueError(f"read: both short form keys {sorted(short)} and explicit steps given")
    out = {k: v for k, v in read.items() if k not in spec.short_form_keys}
    op = next(n for n, o in spec.ops.items() if o.produces_rows)
    out["steps"] = [{"op": op, **short, "into": "rows"}]
    return out
