"""RVDL — Relational View Definition Language (YAML surface, Pydantic IR).

Three document kinds live in a config directory::

    views/*.yaml      relational view over one external system (schema, scope, read/write plans)
    flows/*.yaml      SQL mapping from source views to a target view + propagation policy
    selectors/*.yaml  locator manifests (pages, locators, tables) referenced symbolically by views

Parsing: ``yaml.safe_load`` -> driver short-form normalisation -> Pydantic
(unknown fields rejected) -> semantic validation (``validate_project``).
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from . import drivers
from .types import TYPES

PARAM_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
BIND_RE = re.compile(r"^(new|old|key|ctx|cap)\.([A-Za-z_][A-Za-z0-9_]*)$")
IDENT = r"^[A-Za-z_][A-Za-z0-9_]*$"


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=False)


# --------------------------------------------------------------------------- views
class CompareRules(Strict):
    strip: bool = False
    collapse_ws: bool = False
    casefold: bool = False
    nfkc: bool = False
    newlines: bool = True


class ColumnDef(Strict):
    type: str
    nullable: bool
    compare: CompareRules | None = None
    description: str | None = None
    # values the system accepts in this column (full match on the canonical string form);
    # a flow whose desired value does not match is held, never written
    pattern: str | None = None

    @field_validator("pattern")
    @classmethod
    def _p(cls, v):
        if v is not None:
            re.compile(v)
        return v

    @field_validator("type")
    @classmethod
    def _t(cls, v):
        if v not in TYPES:
            raise ValueError(f"unknown column type '{v}' (allowed: {', '.join(TYPES)})")
        return v


class SchemaDef(Strict):
    columns: dict[str, ColumnDef]
    primary_key: list[str] = Field(min_length=1)

    @model_validator(mode="after")
    def _pk(self):
        for c in self.columns:
            if not re.match(IDENT, c):
                raise ValueError(f"invalid column name '{c}'")
        for k in self.primary_key:
            if k not in self.columns:
                raise ValueError(f"primary key column '{k}' is not defined")
            if self.columns[k].nullable:
                raise ValueError(f"primary key column '{k}' must not be nullable")
        if len(set(self.primary_key)) != len(self.primary_key):
            raise ValueError("duplicate primary key column")
        return self


class ScopeDef(Strict):
    kind: Literal["fixed"]
    id: str


class Step(Strict):
    op: str
    page_ref: str | None = None
    locator_ref: str | None = None
    ref: str | None = None
    bind: str | None = None
    args: dict[str, str] | None = None
    into: str | None = None
    timeout_ms: int | None = None
    # filesystem
    root: str | None = None
    recursive: bool | None = None
    include: list[str] | None = None
    exclude: list[str] | None = None
    online_only: Literal["fail", "hydrate", "skip"] | None = None
    hash: bool | None = None
    # mock / csv
    app: str | None = None
    table: str | None = None
    values: dict[str, str] | None = None
    where: dict[str, str] | None = None
    path: str | None = None
    encoding: str | None = None
    expect_sha256: str | None = None  # upload: bind ref; file content must still hash to this
    # browser extract_each: open the URL in column `url_column` of each row of raw table `source`
    source: str | None = None
    url_column: str | None = None
    carry: list[str] | None = None  # parent columns copied into each child row
    match: dict[str, str] | None = None  # only parent rows whose columns match these regexes
    # view driver (derived views): read another view of the project
    view: str | None = None
    # for_each_op (write.update_batch only): the nested steps run once per operation of the batch
    steps: list["Step"] | None = None

    def fields_set(self) -> set[str]:
        return {k for k, v in self.__dict__.items() if v is not None and k != "op"}


Step.model_rebuild()


class EmitDef(Strict):
    from_: str = Field(alias="from")


class TransformDef(Strict):
    sql: str


class CheckDef(Strict):
    # SELECT over the raw tables returning one row per violation; any row => snapshot incomplete
    sql: str
    message: str


class CompletenessDef(Strict):
    required: bool = True
    min_rows: int | None = None
    checks: list[CheckDef] = []


class DeltaDef(Strict):
    """How the change of a base view since its last materialization is obtained (design §7.2)."""
    method: Literal["snapshot", "stat", "changes", "notify"] = "snapshot"
    source: Step | None = None  # changes: driver instruction returning (upserts, deletes, cursor) since a cursor


class IncrementalDef(Strict):
    """Partition locality of a derived view / mapping (design §7.3): output rows whose `output` column is v
    depend only on the input rows whose partition column is v. '*' = a broadcast input (any change of it
    recomputes everything)."""
    partition_by: dict[str, str] = Field(min_length=1)  # source view -> its partition column | '*'
    output: str


class ReadDef(Strict):
    driver: str
    steps: list[Step] = Field(min_length=1)
    emit: dict[str, EmitDef] | None = None
    transform: TransformDef | None = None
    raw_types: dict[str, dict[str, str]] | None = None  # optional typing of raw tables for transform
    completeness: CompletenessDef = CompletenessDef()
    delta: DeltaDef | None = None


class GuardDef(Strict):
    column: str
    in_: list[Any] = Field(alias="in")


class CaptureDef(Strict):
    """A value observed right after a stage (e.g. the id of the item it created), kept in the stage
    journal and available to later stages / recovery as ``cap.<name>``."""
    from_: Literal["url"] = Field(alias="from")
    pattern: str  # regex with one group
    optional: bool = False  # not found: no error (the value is then identified another way, if needed)


class StageDef(Strict):
    """One step of a multi-step logical write (design §9.2). Partial failure is recorded per stage;
    an interrupted write is resumed from the first unfinished stage or compensated (with approval)."""
    name: str = Field(pattern=IDENT)
    creates: bool = False          # the target item comes into existence in this stage
    pre: list[Step] = []           # precondition: side-effect free assertions
    steps: list[Step] = Field(min_length=1)
    capture: dict[str, CaptureDef] = {}
    post: list[Step] = []          # postcondition: side-effect free assertions (decides resume by observation)
    enter: list[Step] = []         # on resume only: reach this stage's starting point (may use cap.*)
    compensate: list[Step] = []    # undo this stage's effect (run only by `dejima compensate`, approved)
    retry: Literal["safe", "never"] = "never"  # may an interrupted stage be run again (idempotent)?


class WriteOpDef(Strict):
    steps: list[Step] = []
    stages: list[StageDef] = []
    verify: Literal["readback"] = "readback"
    guard: GuardDef | None = None

    @model_validator(mode="after")
    def _one_form(self):
        if bool(self.steps) == bool(self.stages):
            raise ValueError("declare either steps or stages (not both, not neither)")
        names = [st.name for st in self.stages]
        if len(set(names)) != len(names):
            raise ValueError("stage names must be unique")
        if sum(st.creates for st in self.stages) > 1:
            raise ValueError("at most one stage may create the item")
        return self

    def all_stages(self) -> list[StageDef]:
        """Steps-only writes are one stage named 'main'."""
        return self.stages or [StageDef(name="main", steps=self.steps)]


class BatchDef(Strict):
    """Screen-level save (design §9.5): fill the rows of all approved updates, save once, read back once."""
    steps: list[Step] = Field(min_length=1)  # must contain one for_each_op
    max_rows: int = Field(default=500, gt=0)
    verify: Literal["readback"] = "readback"


class WriteDef(Strict):
    driver: str | None = None  # defaults to read.driver
    insert: WriteOpDef | None = None
    update: WriteOpDef | None = None
    delete: WriteOpDef | None = None
    update_batch: BatchDef | None = None  # optional: preferred over update for several rows


class ClaimDef(Strict):
    match: list[str] = Field(min_length=1)
    # looser match for existing unmanaged items that stand for a source row (e.g. an older file of the
    # same document under another name). Such items are reported as unmanaged_duplicate and,
    # if policy.unmanaged_duplicate is 'adopt' and the plan is made with --adopt, bound and updated.
    # Defaults to `match`.
    adopt_match: list[str] = []


class IdentityDef(Strict):
    """The target cannot store our external key: core keeps a binding table.

    Raw rows read from the target are keyed by ``native_key``; the binding table
    maps native key -> ``external_key``. ``recorded_columns`` are values the
    target cannot expose (e.g. a content hash); they are recorded at verified
    write time and reported with provenance ``asserted``.
    """

    external_key: list[str] = Field(min_length=1)
    native_key: str
    recorded_columns: list[str] = []
    claim: ClaimDef


class SafetyDef(Strict):
    production_gate: bool = False
    sensitive: bool = False  # personal data: CLI hides values / error details (see cli.Output)


class ViewDef(Strict):
    version: Literal[1]
    view: str = Field(pattern=IDENT)
    description: str | None = None
    schema_: SchemaDef = Field(alias="schema")
    capabilities: list[Literal["read", "insert", "update", "delete"]]
    scope: ScopeDef
    manifest: str | None = None
    identity: IdentityDef | None = None
    read: ReadDef
    incremental: IncrementalDef | None = None
    write: WriteDef | None = None
    safety: SafetyDef = SafetyDef()

    @model_validator(mode="after")
    def _caps(self):
        if "read" not in self.capabilities:
            raise ValueError("every view must have the 'read' capability")
        w = self.write
        for op in ("insert", "update", "delete"):
            has = w is not None and getattr(w, op) is not None
            if (op in self.capabilities) != has:
                raise ValueError(f"capability '{op}' and write.{op} must be declared together")
        return self


# --------------------------------------------------------------------------- flows
class HoldsDef(Strict):
    sql: str


class MappingDef(Strict):
    sql: str
    params: dict[str, Any] = {}
    key: list[str] = Field(min_length=1)
    managed_columns: list[str] = Field(min_length=1)
    payload_columns: list[str] = []
    holds: HoldsDef | None = None
    incremental: IncrementalDef | None = None


class PolicyDef(Strict):
    direction: Literal["forward"] = "forward"
    insert: Literal["approve", "never"] = "never"
    update: Literal["approve", "never"] = "never"
    delete: Literal["never"] = "never"
    conflict: Literal["stop"] = "stop"
    # keep: a manual change in the target wins; stop: conflict; overwrite: the source is the master
    on_target_change: Literal["keep", "stop", "overwrite"] = "keep"
    # existing unmanaged target items matching a source row (identity views): stop = conflict;
    # adopt = with `plan --adopt`, bind the single candidate and update it to the source values
    unmanaged_duplicate: Literal["stop", "adopt"] = "stop"
    # full: make the target agree with the whole mapping result; delta: propagate only the change of the
    # mapping result since the last propagation (incremental; see planner)
    propagation: Literal["full", "delta"] = "full"
    production_enabled: bool | None = None
    plan_ttl_minutes: int = Field(default=60, gt=0, le=24 * 60)


class FlowDef(Strict):
    version: Literal[1]
    flow: str = Field(pattern=IDENT)
    description: str | None = None
    sources: list[str] = Field(min_length=1)
    target: str
    mapping: MappingDef
    policy: PolicyDef = PolicyDef()


# --------------------------------------------------------------------------- manifests
def _check_one_kind(obj):
    kinds = [k for k in ("role", "testid", "label", "text", "css") if getattr(obj, k)]
    if len(kinds) != 1:
        raise ValueError(f"exactly one of role/testid/label/text/css required, got {kinds}")
    if obj.name is not None and not obj.role:
        raise ValueError("'name' is only valid with 'role'")
    return obj


class LocatorSpec(Strict):
    role: str | None = None
    name: str | None = None
    exact: bool = True
    testid: str | None = None
    label: str | None = None
    text: str | None = None
    css: str | None = None
    within: str | None = None  # another locator ref
    frame: str | None = None  # CSS of an iframe (same origin) the locator lives in

    @model_validator(mode="after")
    def _one(self):
        return _check_one_kind(self)


class DialogDef(Strict):
    accept: str            # regex the message must match
    reject: str | None = None  # regex that vetoes acceptance (checked first)


class LocatorDef(LocatorSpec):
    status: Literal["resolved", "unresolved"] = "resolved"
    forbidden: bool = False
    note: str | None = None
    params: list[str] = []
    # scope assertion locators: check URL and/or text of an element
    # element: act on it; scope: assert_scope only; navigation: may be clicked by `follow` while reading
    kind: Literal["element", "scope", "navigation"] = "element"
    # click: pointer (default; real mouse click) | dispatch (DOM click event: for controls that are only
    # shown on hover or are covered by another element)
    click: Literal["pointer", "dispatch"] = "pointer"
    # upload: the element is a button that opens the file chooser (no <input type=file> in the page);
    # the driver clicks it and answers the chooser with the file
    file_chooser: bool = False
    # a browser dialog (confirm / alert) the click may open: accepted only when its message matches
    # `accept` and not `reject`; any other dialog is dismissed (cancelled) and the click fails
    dialog: "DialogDef | None" = None
    url_regex: str | None = None
    text_regex: str | None = None
    attr: str | None = None  # scope: compare this attribute (e.g. a hidden input's value) instead of the text

    @model_validator(mode="after")
    def _one(self):  # override: scope locators may have only url_regex
        if self.kind == "scope" and not any(getattr(self, k) for k in ("role", "testid", "label", "text", "css")):
            if not self.url_regex:
                raise ValueError("scope locator needs url_regex or an element locator")
            return self
        return _check_one_kind(self)


class PageDef(Strict):
    url: str
    status: Literal["resolved", "unresolved"] = "resolved"
    note: str | None = None


class ColumnExtract(Strict):
    locator: LocatorSpec | None = None  # relative to the row; omitted = the row itself
    attr: str | None = None  # attribute name; default: inner text
    input_value: bool = False  # current value of a form field (not its HTML attribute)
    regex: str | None = None  # first group extracted
    optional: bool = False  # no element, or regex does not match -> NULL
    all: bool = False  # several matching elements allowed: values joined by newline (use with classify)
    # local classification: label -> regex (first match wins). The raw text is discarded,
    # so personal data inside e.g. aria-labels never leaves the browser process.
    classify: dict[str, str] | None = None
    default: str | None = None  # label when nothing matches (else: read failure)

    @model_validator(mode="after")
    def _chk(self):
        if self.attr and self.input_value:
            raise ValueError("use either attr or input_value")
        if self.default is not None and not self.classify:
            raise ValueError("'default' only with 'classify'")
        for rx in [self.regex, *(self.classify or {}).values()]:
            if rx:
                re.compile(rx)
        return self


class PaginationDef(Strict):
    # next: click `next` after each page; load_more: click `next` until it is gone, then extract once;
    # scroll: virtualised list - scroll `container` step by step, de-duplicate rows by `key`
    mode: Literal["next", "load_more", "scroll"] = "next"
    next: LocatorSpec | None = None
    container: LocatorSpec | None = None
    key: list[str] = []
    max_pages: int = Field(default=50, gt=0)
    settle_ms: int = Field(default=300, ge=0, le=10000)
    # pointer: a real mouse click (fails if another element covers `next`);
    # dispatch: deliver the click event to `next` itself, so an overlay that appears on hover
    # (e.g. an "add content" button) can never receive it
    click: Literal["pointer", "dispatch"] = "pointer"

    @model_validator(mode="after")
    def _chk(self):
        if self.mode in ("next", "load_more") and not self.next:
            raise ValueError(f"pagination mode {self.mode} needs 'next'")
        if self.mode == "scroll" and not self.key:
            raise ValueError("pagination mode scroll needs 'key' (container defaults to the rows' scrollable ancestor)")
        return self


class CellsDef(Strict):
    """Wide-to-long: every element matching `locator` inside a row becomes one record
    (row columns + cell columns)."""
    locator: LocatorSpec
    columns: dict[str, ColumnExtract] = Field(min_length=1)


class CountDef(Strict):
    locator: LocatorSpec
    regex: str = r"(\d+)"


class TableDef(Strict):
    status: Literal["resolved", "unresolved"] = "resolved"
    note: str | None = None
    frame: str | None = None  # CSS of the iframe holding the table
    ready: LocatorSpec | None = None
    # late-rendering pages: extract only after the row count has not changed for this long
    stable_ms: int | None = Field(default=None, ge=0, le=60000)
    row: LocatorSpec
    columns: dict[str, ColumnExtract]
    cells: CellsDef | None = None
    pagination: PaginationDef | None = None
    count: CountDef | None = None  # compared with the number of distinct rows

    @model_validator(mode="after")
    def _chk(self):
        if self.cells and set(self.cells.columns) & set(self.columns):
            raise ValueError("cell columns must not repeat row columns")
        if self.pagination and self.pagination.mode == "scroll":
            missing = set(self.pagination.key) - set(self.columns)
            if missing:
                raise ValueError(f"pagination.key must be row columns, unknown: {sorted(missing)}")
        return self

    def all_columns(self) -> list[str]:
        return [*self.columns, *(self.cells.columns if self.cells else {})]


def _origin_ok(o: str) -> bool:
    from urllib.parse import urlparse

    u = urlparse(o)
    if u.path not in ("", "/") or u.query or u.params or u.fragment or not u.hostname:
        return False
    return u.scheme == "https" or (u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1"))


class LoginDef(Strict):
    """Automatic sign-in (D35). Everything application-specific about the sign-in lives here.

    When a navigation lands on a sign-in page instead of the requested page, the driver
    (1) recognises it by `detect` on an allowed origin and clicks `start` (navigation only), or
    is redirected to `form_origin` directly; (2) fills `username` / `password` with the secret
    named `credential` from the OS credential store - only if the page's origin equals
    `form_origin` and each locator matches exactly one element; (3) clicks `submit` once.
    Anything other than arriving at the requested page (wrong password, an extra step such as
    MFA) stops the read; with --login the user may finish the sign-in by hand."""
    credential: str = Field(pattern=r"^[A-Za-z0-9_.\-]+$")
    form_origin: str
    detect: LocatorSpec | None = None  # on an allowed origin: marks the application's sign-in page
    start: LocatorSpec | None = None   # on that page: control that leads to form_origin
    username: LocatorSpec
    password: LocatorSpec
    submit: LocatorSpec
    timeout_s: int = Field(default=60, gt=0, le=600)

    @model_validator(mode="after")
    def _chk(self):
        if not _origin_ok(self.form_origin):
            raise ValueError("login.form_origin must be a bare https origin")
        if self.start and not self.detect:
            raise ValueError("login.start needs login.detect")
        for k in ("detect", "start", "username", "password", "submit"):
            spec = getattr(self, k)
            if spec is not None and (spec.within or spec.frame):
                raise ValueError(f"login.{k}: within/frame not supported (sign-in forms are matched on the page itself)")
        return self


class ManifestDef(Strict):
    version: Literal[1]
    manifest: str = Field(pattern=IDENT)
    description: str | None = None
    allowed_origins: list[str] = Field(min_length=1)
    # hosts a navigation may pass through by redirect (e.g. single sign-on). Without `login` the
    # driver never acts on them: it waits for the redirect back to an allowed origin, else the read stops.
    transit_origins: list[str] = []
    login: LoginDef | None = None
    # file pickers: 'input' hides the File System Access API (window.showOpenFilePicker) before pages
    # load, so applications fall back to <input type=file>, which the driver can serve (observed
    # 2026-12-07: a surveyed site uses showOpenFilePicker when available)
    file_picker: Literal["default", "input"] = "default"
    pages: dict[str, PageDef] = {}
    locators: dict[str, LocatorDef] = {}
    tables: dict[str, TableDef] = {}

    @model_validator(mode="after")
    def _chk_login(self):
        if self.login and self.login.form_origin.rstrip("/") not in [o.rstrip("/") for o in self.transit_origins]:
            raise ValueError("login.form_origin must be listed in transit_origins")
        return self


# --------------------------------------------------------------------------- loading
class DSLError(Exception):
    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("\n".join(errors))


class _UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader that rejects duplicate mapping keys (YAML would silently keep the last one)."""

    def construct_mapping(self, node, deep=False):
        seen = set()
        for k, _ in node.value:
            key = self.construct_object(k, deep=deep)
            if key in seen:
                raise yaml.constructor.ConstructorError(None, None, f"duplicate key {key!r}", k.start_mark)
            seen.add(key)
        return super().construct_mapping(node, deep)


def _load_yaml(path: Path) -> dict:
    with open(path, encoding="utf-8") as f:
        try:
            data = yaml.load(f, Loader=_UniqueKeyLoader)  # noqa: S506 - SafeLoader subclass
        except yaml.constructor.ConstructorError as e:
            raise DSLError([f"{path.name}: {e.problem} (line {e.problem_mark.line + 1})"]) from None
    if not isinstance(data, dict):
        raise DSLError([f"{path.name}: top level must be a mapping"])
    return data


def _fmt(e: ValidationError, where: str) -> list[str]:
    out = []
    for err in e.errors():
        loc = ".".join(str(x) for x in err["loc"])
        out.append(f"{where}: {loc}: {err['msg']}")
    return out


def parse_view(data: dict, where: str = "view") -> ViewDef:
    data = dict(data)
    if isinstance(data.get("read"), dict):
        try:
            data["read"] = drivers.normalize_short_form(data["read"])
        except (KeyError, ValueError) as e:
            raise DSLError([f"{where}: read: {e}"]) from None
    try:
        return ViewDef.model_validate(data)
    except ValidationError as e:
        raise DSLError(_fmt(e, where)) from None


def parse_flow(data: dict, where: str = "flow") -> FlowDef:
    try:
        return FlowDef.model_validate(data)
    except ValidationError as e:
        raise DSLError(_fmt(e, where)) from None


def parse_manifest(data: dict, where: str = "manifest") -> ManifestDef:
    try:
        return ManifestDef.model_validate(data)
    except ValidationError as e:
        raise DSLError(_fmt(e, where)) from None


class Project:
    """A validated set of views, flows and manifests."""

    def __init__(self, views, flows, manifests, sources: dict[str, Path]):
        self.views: dict[str, ViewDef] = views
        self.flows: dict[str, FlowDef] = flows
        self.manifests: dict[str, ManifestDef] = manifests
        self.sources = sources
        self.blocked: dict[str, list[str]] = {}  # view -> ["read: ..." | "write: ..."] (unresolved locators...)
        self.warnings: list[str] = []

    # canonical hashing ----------------------------------------------------
    def view_hash(self, name: str) -> str:
        v = self.views[name]
        payload = {"view": v.model_dump(mode="json", by_alias=True), "manifest": self.used_manifest(name)}
        deps = view_sources(v)
        if deps:  # a derived view changes when a view it reads changes
            payload["sources"] = {d: self.view_hash(d) for d in deps if d in self.views and d != name}
        return _hash(payload)

    def base_views(self, name: str) -> list[str]:
        """The view itself, or for a derived view every view it reads (transitively)."""
        out, todo = [], [name]
        while todo:
            n = todo.pop()
            if n in out or n not in self.views:
                continue
            out.append(n)
            todo.extend(view_sources(self.views[n]))
        return out

    def flow_hash(self, name: str) -> str:
        f = self.flows[name]
        payload = {
            "flow": f.model_dump(mode="json", by_alias=True),
            "views": {v: self.view_hash(v) for v in [*f.sources, f.target]},
        }
        return _hash(payload)

    def used_manifest(self, view_name: str) -> dict:
        """The subset of the manifest a view references (embedded into generated code)."""
        v = self.views[view_name]
        if not v.manifest or v.manifest not in self.manifests:
            return {}
        m = self.manifests[v.manifest]
        pages, locs, tables = {}, {}, {}

        def add_loc(ref):
            if ref in m.locators and ref not in locs:
                locs[ref] = m.locators[ref].model_dump(mode="json", exclude_none=True)
                if m.locators[ref].within:
                    add_loc(m.locators[ref].within)

        for st in _all_steps(v):
            if st.page_ref and st.page_ref in m.pages:
                pages[st.page_ref] = m.pages[st.page_ref].model_dump(mode="json", exclude_none=True)
            if st.locator_ref:
                add_loc(st.locator_ref)
            if st.op == "assert_scope" and st.ref:
                add_loc(st.ref)
            if st.op in ("extract_rows", "extract_each") and st.ref in m.tables:
                tables[st.ref] = m.tables[st.ref].model_dump(mode="json", exclude_none=True)
                for spec in _table_locators(m.tables[st.ref]):
                    if spec.within:
                        add_loc(spec.within)
        return {
            "manifest": m.manifest,
            "allowed_origins": list(m.allowed_origins),
            "transit_origins": list(m.transit_origins),
            "login": m.login.model_dump(mode="json", exclude_none=True) if m.login else None,
            "file_picker": m.file_picker,
            "pages": pages,
            "locators": locs,
            "tables": tables,
        }


def view_sources(v: "ViewDef") -> list[str]:
    """Views a derived view reads (``read_view`` steps)."""
    return [st.view for st in v.read.steps if st.op == "read_view" and st.view]


def _hash(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _all_steps(v: ViewDef) -> list[Step]:
    out = list(v.read.steps)
    if v.write:
        for op in ("insert", "update", "delete"):
            w = getattr(v.write, op)
            if w:
                for stg in w.all_stages():
                    out.extend([*stg.pre, *stg.steps, *stg.post, *stg.enter, *stg.compensate])
        if v.write.update_batch:
            out.extend(_flat(v.write.update_batch.steps))
    return out


def _flat(steps: list[Step]) -> list[Step]:
    out = []
    for st in steps:
        out.append(st)
        out.extend(_flat(st.steps or []))
    return out


def _table_locators(t: TableDef):
    out = [t.row]
    if t.ready:
        out.append(t.ready)
    if t.pagination:
        out.extend(x for x in (t.pagination.next, t.pagination.container) if x)
    if t.count:
        out.append(t.count.locator)
    out.extend(c.locator for c in t.columns.values() if c.locator)
    if t.cells:
        out.append(t.cells.locator)
        out.extend(c.locator for c in t.cells.columns.values() if c.locator)
    return out


def load_project(config_dir: str | Path, selectors_dir: str | Path | None = None) -> Project:
    config_dir = Path(config_dir)
    sel_dir = Path(selectors_dir) if selectors_dir else config_dir / "selectors"
    errors: list[str] = []
    views, flows, manifests, sources = {}, {}, {}, {}

    def each(dirpath: Path):
        return sorted(dirpath.glob("*.yaml")) if dirpath.is_dir() else []

    for p in each(sel_dir):
        try:
            m = parse_manifest(_load_yaml(p), p.name)
            if m.manifest in manifests:
                errors.append(f"{p.name}: duplicate manifest '{m.manifest}'")
            manifests[m.manifest] = m
            sources[f"manifest:{m.manifest}"] = p
        except DSLError as e:
            errors.extend(e.errors)
    for p in each(config_dir / "views"):
        try:
            v = parse_view(_load_yaml(p), p.name)
            if v.view in views:
                errors.append(f"{p.name}: duplicate view '{v.view}'")
            views[v.view] = v
            sources[f"view:{v.view}"] = p
        except DSLError as e:
            errors.extend(e.errors)
    for p in each(config_dir / "flows"):
        try:
            f = parse_flow(_load_yaml(p), p.name)
            if f.flow in flows:
                errors.append(f"{p.name}: duplicate flow '{f.flow}'")
            flows[f.flow] = f
            sources[f"flow:{f.flow}"] = p
        except DSLError as e:
            errors.extend(e.errors)
    if errors:
        raise DSLError(errors)
    proj = Project(views, flows, manifests, sources)
    validate_project(proj)
    return proj


# --------------------------------------------------------------------------- semantics
def validate_project(proj: Project) -> None:
    errors: list[str] = []
    for name, v in proj.views.items():
        errs, blocked = _validate_view(v, proj)
        errors.extend(f"view {name}: {e}" for e in errs)
        if blocked:
            proj.blocked[name] = blocked
    for name, v in proj.views.items():  # derived views: sources, cycles, sensitivity
        for s in view_sources(v):
            if s not in proj.views:
                errors.append(f"view {name}: read_view: unknown view '{s}'")
            elif proj.views[s].safety.sensitive and not v.safety.sensitive:
                errors.append(f"view {name}: reads sensitive view '{s}' and must be declared safety.sensitive: true")
        seen, todo = set(), list(view_sources(v))
        while todo:
            s = todo.pop()
            if s == name:
                errors.append(f"view {name}: derived views form a cycle")
                break
            if s in seen or s not in proj.views:
                continue
            seen.add(s)
            todo.extend(view_sources(proj.views[s]))
    for name, f in proj.flows.items():
        errors.extend(f"flow {name}: {e}" for e in _validate_flow(f, proj))
    if errors:
        raise DSLError(errors)
    for name, v in proj.views.items():  # a derived view is blocked when a view it reads is blocked for reading
        for s in proj.base_views(name)[1:]:
            if any(b.startswith("read:") for b in proj.blocked.get(s, [])):
                proj.blocked.setdefault(name, []).append(f"read: source view {s} is blocked")


def _validate_view(v: ViewDef, proj: Project) -> tuple[list[str], list[str]]:
    errs: list[str] = []
    blocked: list[str] = []
    cols = v.schema_.columns
    try:
        rspec = drivers.get_spec(v.read.driver)
    except KeyError as e:
        return [str(e)], []
    wdriver = (v.write.driver if v.write and v.write.driver else v.read.driver)
    try:
        wspec = drivers.get_spec(wdriver)
    except KeyError as e:
        return [str(e)], []
    manifest = None
    if rspec.needs_manifest or wspec.needs_manifest:
        if not v.manifest:
            errs.append(f"driver needs a locator manifest: set 'manifest'")
        elif v.manifest not in proj.manifests:
            errs.append(f"manifest '{v.manifest}' not found")
        else:
            manifest = proj.manifests[v.manifest]

    # identity
    id_cols: set[str] = set()
    if v.identity:
        idn = v.identity
        for c in [*idn.external_key, idn.native_key, *idn.recorded_columns]:
            if c not in cols:
                errs.append(f"identity: column '{c}' not in schema")
        if sorted(idn.external_key) != sorted(v.schema_.primary_key):
            errs.append("identity.external_key must equal the primary key")
        if idn.native_key in v.schema_.primary_key:
            errs.append("identity.native_key must not be part of the primary key")
        id_cols = set(idn.external_key) | set(idn.recorded_columns)
        if "insert" in v.capabilities and not idn.claim.match:
            errs.append("identity.claim.match required for insert")
        for c in idn.claim.match + idn.claim.adopt_match:
            if c not in cols:
                errs.append(f"identity.claim: column '{c}' not in schema")

    # read
    into_names = []
    for i, st in enumerate(v.read.steps):
        errs.extend(_check_step(st, rspec, manifest, v, f"read.steps[{i}]", blocked, phase="read"))
        if st.op == "extract_each" and manifest is not None:
            if st.source not in into_names:
                errs.append(f"read.steps[{i}]: extract_each source '{st.source}' is not an earlier raw table")
            else:
                src_step = next(x for x in v.read.steps if x.into == st.source)
                src_cols = (manifest.tables[src_step.ref].all_columns() if src_step.ref in manifest.tables else [])
                child = manifest.tables[st.ref].all_columns() if st.ref in manifest.tables else []
                for rx in (st.match or {}).values():
                    try:
                        re.compile(rx)
                    except re.error as e:
                        errs.append(f"read.steps[{i}]: bad match regex: {e}")
                for c in [st.url_column, *(st.carry or []), *(st.match or {})]:
                    if c not in src_cols:
                        errs.append(f"read.steps[{i}]: column '{c}' not in raw table '{st.source}'")
                clash = set(st.carry or []) & set(child)
                if clash:
                    errs.append(f"read.steps[{i}]: carried columns clash with child columns {sorted(clash)}")
        if st.into:
            into_names.append(st.into)
    if not into_names:
        errs.append("read: no step produces rows")
    if v.read.emit and v.read.transform:
        errs.append("read: use either emit or transform, not both")
    produced: set[str]
    if v.read.transform:
        produced = None  # checked at runtime against SQL output
    elif v.read.emit:
        if len(into_names) != 1:
            errs.append("read.emit requires exactly one row-producing step")
        for c in v.read.emit:
            if c not in cols:
                errs.append(f"read.emit: column '{c}' not in schema")
        produced = set(v.read.emit)
    else:
        produced = None
    if produced is not None:
        missing = set(cols) - produced - id_cols
        if missing:
            errs.append(f"read: columns never produced: {sorted(missing)}")

    # delta acquisition / incremental maintenance (design §7)
    dl = v.read.delta
    if dl:
        if dl.method == "notify":
            errs.append("read.delta.method notify (OS change notification) is not implemented yet: use stat")
        if dl.method == "stat" and v.read.driver != "filesystem":
            errs.append("read.delta.method stat is for the filesystem driver")
        if dl.method == "changes":
            if not dl.source or not getattr(rspec.ops.get(dl.source.op), "changes", False):
                errs.append("read.delta.method changes needs a source instruction that returns changes "
                            f"(driver {rspec.name}: {sorted(k for k, o in rspec.ops.items() if getattr(o, 'changes', False))})")
            if v.read.transform or len(v.read.steps) != 1:
                errs.append("read.delta.method changes: only for a view read by one instruction without transform.sql")
        elif dl.source:
            errs.append("read.delta.source is only used with method changes")
        if v.read.driver == "view":
            errs.append("read.delta: derived views are maintained from their sources (use incremental)")
    if v.incremental:
        if v.read.driver != "view":
            errs.append("incremental: only for derived views (read.driver: view)")
        errs.extend(_check_incremental(v.incremental, view_sources(v), proj,
                                       set(cols), "incremental"))
    # write
    if v.write:
        for op in ("insert", "update", "delete"):
            w = getattr(v.write, op)
            if not w:
                continue
            caps = {c for stg in w.stages for c in stg.capture}
            if v.identity:
                caps.add(v.identity.native_key)
            for k, stg in enumerate(w.all_stages()):
                if stg.creates and op != "insert":
                    errs.append(f"write.{op}.stages[{k}]: only an insert can create the item")
                for cname, cd in stg.capture.items():
                    try:
                        if re.compile(cd.pattern).groups != 1:
                            errs.append(f"write.{op}.stages[{k}].capture.{cname}: pattern needs exactly one group")
                    except re.error as e:
                        errs.append(f"write.{op}.stages[{k}].capture.{cname}: bad pattern: {e}")
                where0 = f"write.{op}" + (f".stages[{k}]" if w.stages else "")
                for part in ("pre", "steps", "post", "enter", "compensate"):
                    primary = part in ("pre", "steps", "post")
                    label = f"write: [{op}]" if primary else f"recovery: [{op}.{stg.name}.{part}]"
                    for i, st in enumerate(getattr(stg, part)):
                        errs.extend(_check_step(st, wspec, manifest, v, f"{where0}.{part}[{i}]", blocked, phase="write",
                                                wop=op, label=label, caps=caps))
                        if part in ("pre", "post") and st.op not in _ASSERTIONS:
                            errs.append(f"{where0}.{part}[{i}]: conditions may only use side-effect free "
                                        f"instructions {sorted(_ASSERTIONS)}")
            if w.guard and w.guard.column not in cols:
                errs.append(f"write.{op}.guard: column '{w.guard.column}' not in schema")
        bt = v.write.update_batch
        if bt:
            if "update" not in v.capabilities:
                errs.append("write.update_batch requires the update capability (and write.update)")
            loops = [st for st in bt.steps if st.op == "for_each_op"]
            if len(loops) != 1:
                errs.append("write.update_batch.steps: exactly one for_each_op required")
            for i, st in enumerate(bt.steps):
                if st.op == "for_each_op":
                    if not st.steps or st.fields_set() != {"steps"}:
                        errs.append(f"write.update_batch.steps[{i}]: for_each_op takes only nested 'steps'")
                    for j, sub in enumerate(st.steps or []):
                        errs.extend(_check_step(sub, wspec, manifest, v, f"write.update_batch.steps[{i}].steps[{j}]",
                                                blocked, phase="write", wop="update", label="write: [update_batch]"))
                    continue
                errs.extend(_check_step(st, wspec, manifest, v, f"write.update_batch.steps[{i}]", blocked,
                                        phase="write", wop="batch", label="write: [update_batch]"))
    return errs, blocked


# instructions allowed in stage pre/post conditions (no side effects)
_ASSERTIONS = {"assert_visible", "assert_unique", "assert_scope", "wait_visible", "wait_hidden", "navigate",
               "mock_assert"}


def _check_incremental(inc: IncrementalDef, sources: list[str], proj: "Project", out_cols: set, where: str) -> list[str]:
    errs = []
    for s, col in inc.partition_by.items():
        if s not in sources:
            errs.append(f"{where}.partition_by: '{s}' is not a source")
        elif col != "*" and s in proj.views and col not in proj.views[s].schema_.columns:
            errs.append(f"{where}.partition_by: column '{col}' not in view '{s}'")
    missing = [s for s in sources if s not in inc.partition_by]
    if missing:
        errs.append(f"{where}.partition_by: no partition declared for source(s) {missing} (use '*' for broadcast)")
    if inc.output not in out_cols:
        errs.append(f"{where}.output: column '{inc.output}' not produced")
    return errs


def _check_bind(ref: str, v: ViewDef, where: str, wop: str | None, caps: set | None = None) -> list[str]:
    m = BIND_RE.match(ref or "")
    if not m:
        return [f"{where}: invalid bind '{ref}' (expected new.<col> | old.<col> | key.<col> | ctx.<name> | cap.<name>)"]
    scope, col = m.groups()
    if scope == "ctx":
        return []
    if scope == "cap":
        return [] if col in (caps or set()) else [f"{where}: bind '{ref}': no stage captures '{col}'"]
    if wop == "batch":
        return [f"{where}: bind '{ref}': row values are only available inside for_each_op"]
    if scope in ("new", "old") and col not in v.schema_.columns:
        return [f"{where}: bind '{ref}': column '{col}' not in schema"]
    if scope == "key" and col not in v.schema_.primary_key:
        return [f"{where}: bind '{ref}': '{col}' is not a key column"]
    if scope == "old" and wop == "insert":
        return [f"{where}: bind '{ref}': no old row for insert"]
    if scope == "new" and wop == "delete":
        return [f"{where}: bind '{ref}': no new row for delete"]
    return []


def _check_step(st: Step, spec, manifest: ManifestDef | None, v: ViewDef, where: str, blocked: list, *, phase: str,
                wop: str | None = None, label: str | None = None, caps: set | None = None) -> list[str]:
    errs = []
    label = label or phase
    if st.steps is not None:
        return [f"{where}: nested steps are only allowed in for_each_op"]
    if st.op not in spec.ops:
        return [f"{where}: instruction '{st.op}' is not supported by driver '{spec.name}' (allowed: {sorted(spec.ops)})"]
    ospec = spec.ops[st.op]
    if ospec.phase not in ("any", phase):
        errs.append(f"{where}: '{st.op}' is a {ospec.phase} instruction, not allowed in {phase}")
    have = st.fields_set()
    for r in ospec.required:
        if r not in have:
            errs.append(f"{where}: '{st.op}' requires '{r}'")
    extra = have - set(ospec.required) - set(ospec.optional)
    if extra:
        errs.append(f"{where}: '{st.op}' does not accept {sorted(extra)}")
    if st.bind:
        errs.extend(_check_bind(st.bind, v, where, wop, caps))
        if st.op == "upload":
            col = st.bind.split(".", 1)[1]
            if v.schema_.columns.get(col) and v.schema_.columns[col].type != "path":
                errs.append(f"{where}: upload bind '{st.bind}' must be a path column")
    if st.expect_sha256:
        errs.extend(_check_bind(st.expect_sha256, v, where, wop, caps))
    for d in (st.args or {}, st.values or {}, st.where or {}):
        for k, ref in d.items():
            errs.extend(_check_bind(ref, v, f"{where}.{k}", wop, caps))
    if st.op in ("mock_update", "mock_delete") and not st.where:
        errs.append(f"{where}: where required")
    if manifest is not None:
        if st.page_ref:
            p = manifest.pages.get(st.page_ref)
            if not p:
                errs.append(f"{where}: unknown page_ref '{st.page_ref}'")
            else:
                if p.status != "resolved":
                    blocked.append(f"{label}: page {st.page_ref} unresolved")
                if not PARAM_RE.match(p.url) and not any(p.url.startswith(o) for o in manifest.allowed_origins):
                    errs.append(f"{where}: page '{st.page_ref}' url outside allowed_origins")
        lref = st.locator_ref or (st.ref if st.op == "assert_scope" else None)
        if lref:
            loc = manifest.locators.get(lref)
            if not loc:
                errs.append(f"{where}: unknown locator '{lref}'")
            else:
                if loc.forbidden:
                    errs.append(f"{where}: locator '{lref}' is marked forbidden (e.g. finalize/delete) and may not be used")
                if loc.status != "resolved":
                    blocked.append(f"{label}: locator {lref} unresolved")
                if st.op == "follow" and loc.kind != "navigation":
                    errs.append(f"{where}: follow needs a navigation locator, '{lref}' is {loc.kind}")
                if st.op == "assert_scope" and loc.kind != "scope":
                    errs.append(f"{where}: assert_scope needs a scope locator, '{lref}' is {loc.kind}")
                if st.op != "assert_scope" and loc.kind == "scope":
                    errs.append(f"{where}: scope locator '{lref}' only usable with assert_scope")
                need, got = set(loc.params), set((st.args or {}).keys())
                if need != got:
                    errs.append(f"{where}: locator '{lref}' needs args {sorted(need)}, got {sorted(got)}")
                if loc.within and loc.within not in manifest.locators:
                    errs.append(f"{where}: locator '{lref}' within unknown '{loc.within}'")
        if st.op in ("extract_rows", "extract_each"):
            t = manifest.tables.get(st.ref or "")
            if not t:
                errs.append(f"{where}: unknown table '{st.ref}'")
            elif t.status != "resolved":
                blocked.append(f"{label}: table {st.ref} unresolved")
    return errs


def _validate_flow(f: FlowDef, proj: Project) -> list[str]:
    from .mapping import SQLError, run_select

    errs = []
    for s in f.sources:
        if s not in proj.views:
            errs.append(f"unknown source view '{s}'")
    if f.target not in proj.views:
        errs.append(f"unknown target view '{f.target}'")
    if errs:
        return errs
    tv = proj.views[f.target]
    tcols = tv.schema_.columns
    m = f.mapping
    if sorted(m.key) != sorted(tv.schema_.primary_key):
        errs.append(f"mapping.key {m.key} must equal target primary key {tv.schema_.primary_key}")
    for c in [*m.managed_columns, *m.payload_columns]:
        if c not in tcols:
            errs.append(f"column '{c}' not in target view")
    if set(m.managed_columns) & set(m.key):
        errs.append("managed_columns must not include key columns")
    if set(m.managed_columns) & set(m.payload_columns):
        errs.append("a column cannot be both managed and payload")
    if tv.identity and tv.identity.native_key in m.managed_columns:
        errs.append("target native key is managed by the target, not by the flow")
    p = f.policy
    for op in ("insert", "update"):
        if getattr(p, op) == "approve" and op not in tv.capabilities:
            errs.append(f"policy.{op}=approve but target has no '{op}' capability")
    if m.incremental:
        errs.extend(_check_incremental(m.incremental, f.sources, proj, set(m.key), "mapping.incremental"))
        if p.propagation != "delta":
            errs.append("mapping.incremental is used by policy.propagation: delta only")
    if tv.safety.production_gate and p.production_enabled is None:
        errs.append("target requires a production gate: set policy.production_enabled explicitly")
    # dry-run the SQL against empty tables of the declared types
    tables = {s: ({c: d.type for c, d in proj.views[s].schema_.columns.items()}, []) for s in f.sources}
    params = {k: v for k, v in m.params.items()}
    try:
        names, _ = run_select(m.sql, tables, params)
        need = set(m.key) | set(m.managed_columns) | set(m.payload_columns)
        if not need <= set(names):
            errs.append(f"mapping.sql must output {sorted(need - set(names))}")
        for n in names:
            if n not in tcols:
                errs.append(f"mapping.sql output column '{n}' not in target view")
    except SQLError as e:
        errs.append(f"mapping.sql: {e}")
    if m.holds:
        try:
            names, _ = run_select(m.holds.sql, tables, params)
            if not (set(m.key) | {"reason"}) <= set(names):
                errs.append("mapping.holds.sql must output key columns and 'reason'")
        except SQLError as e:
            errs.append(f"mapping.holds.sql: {e}")
    return errs


def params_used(obj: Any) -> set[str]:
    s = json.dumps(obj, ensure_ascii=False) if not isinstance(obj, str) else obj
    return set(PARAM_RE.findall(s))


def substitute(s: str, params: dict[str, str]) -> str:
    def rep(m):
        k = m.group(1)
        if k not in params:
            raise KeyError(k)
        return str(params[k])

    return PARAM_RE.sub(rep, s)
