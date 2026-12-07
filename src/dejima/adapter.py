"""Adapter protocol and common types (design §5.2)."""
from __future__ import annotations

import enum
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Protocol


class DejimaError(Exception):
    """Base class; every subclass is a *stop* condition for planning/applying."""


class Blocked(DejimaError):
    """Definition is not executable yet (unresolved locator, missing param...)."""


class ReadFailure(DejimaError):
    """A read did not complete; never treat as 'row absent'."""


class ScopeMismatch(DejimaError):
    pass


class LocatorError(DejimaError):
    """Locator matched 0 or >1 elements where exactly one was required (UI changed?)."""


class UnsupportedOperation(DejimaError):
    pass


class SafetyViolation(DejimaError):
    """Refused for safety reasons (path outside root, origin not allowed, ...)."""


@dataclass(frozen=True)
class ViewSchema:
    view_id: str
    columns: dict[str, str]  # name -> type
    nullable: dict[str, bool]
    primary_key: tuple[str, ...]
    capabilities: tuple[str, ...]
    scope_id: str


@dataclass(frozen=True)
class Snapshot:
    view_id: str
    scope_id: str
    rows: tuple[dict, ...]
    complete: bool
    captured_at: datetime
    diagnostics: tuple[str, ...] = ()
    # columns whose values were not observed but recorded by us (provenance=asserted)
    asserted_columns: tuple[str, ...] = ()
    # target rows we do not manage (identity views: raw rows without binding)
    unmanaged: tuple[dict, ...] = ()


@dataclass(frozen=True)
class Mutation:
    op_id: str
    view_id: str
    kind: Literal["insert", "update", "delete"]
    key: dict
    before: dict | None
    after: dict | None


class ApplyStatus(str, enum.Enum):
    APPLIED = "APPLIED"
    ALREADY_APPLIED = "ALREADY_APPLIED"
    CONFLICT = "CONFLICT"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"
    PARTIAL = "PARTIAL"  # some stages of a multi-stage write are done, a later one failed (resume / compensate)


@dataclass
class ApplyResult:
    status: ApplyStatus
    message: str = ""
    native_id: str | None = None  # identity views: claimed native key after insert


@dataclass
class Context:
    """Per-run execution context. Holds no secrets: `credentials` is a store (get(name)) that the
    browser driver asks only right before filling a declared sign-in form."""

    params: dict[str, Any] = field(default_factory=dict)
    state_dir: Path | None = None
    headless: bool = True
    browser_profile: Path | None = None  # persistent profile dir (real sites); None = ephemeral
    # roots from which 'upload' may read files (set by executor from source views)
    upload_roots: tuple[Path, ...] = ()
    bindings: Any = None  # BindingStore-like: get_all(view, scope) / put(...)
    timeout_ms: int = 15000
    # >0: if a navigation does not arrive at the requested page (e.g. a login page), wait this many
    # seconds for the user to log in by hand in the (headed) browser, then continue
    login_wait_s: int = 0
    credentials: Any = None  # credential store for automatic sign-in (None: off)
    login_attempted: set = field(default_factory=set)  # credential names tried in this run (once each)
    fault_injection: dict[str, Any] = field(default_factory=dict)  # tests only
    # resolver name -> Snapshot for derived views (set by planner / executor / CLI, see planner.attach_views)
    views: Any = None
    # filesystem stat cache (read.delta.method: stat): view -> {relative path: (size, mtime_ns, sha256)};
    # the driver reuses a hash when size and mtime are unchanged and reports what it saw in file_cache_out
    file_cache: dict = field(default_factory=dict)
    file_cache_out: dict = field(default_factory=dict)
    stats: dict = field(default_factory=dict)  # counters for evaluation (hashed / reused files, reads...)
    # how derived views and flow mappings are maintained (an execution choice, not part of any definition):
    # algebraic (delta rules derived from the SQL, §7.3a) | partition (declared incremental.partition_by,
    # §7.3) | full (recompute whenever an input changed)
    ivm: str = "algebraic"
    browser: Any = None  # shared browser session (driver-managed)
    closers: list = field(default_factory=list)

    def close(self) -> None:
        while self.closers:
            try:
                self.closers.pop()()
            except Exception:  # noqa: BLE001
                pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def now() -> datetime:
    return datetime.now(timezone.utc)


class Adapter(Protocol):
    def describe(self) -> ViewSchema: ...

    def read(self, ctx: Context) -> Snapshot: ...

    def read_key(self, key: dict, ctx: Context) -> dict | None: ...

    def apply(self, mutation: Mutation, ctx: Context) -> ApplyResult: ...
