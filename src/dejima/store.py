"""Local state: snapshots, bindings, baselines, plans and the operation journal.

Lives in ``%LOCALAPPDATA%\\dejima`` (or ``$DEJIMA_HOME``) — never inside the
shared/Dropbox folder: it contains real (possibly personal) data, file paths and plan contents.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sqlite3
import uuid
from pathlib import Path

from .adapter import Snapshot, now

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(
  run_id TEXT PRIMARY KEY, kind TEXT, flow_id TEXT, plan_id TEXT, config_hash TEXT,
  status TEXT, started_at TEXT, finished_at TEXT, message TEXT);
CREATE TABLE IF NOT EXISTS snapshots(
  snapshot_id TEXT PRIMARY KEY, run_id TEXT, view_id TEXT, scope_id TEXT, captured_at TEXT,
  complete INTEGER, schema_hash TEXT, diagnostics_json TEXT, unmanaged_json TEXT);
CREATE TABLE IF NOT EXISTS snapshot_rows(
  snapshot_id TEXT, key_json TEXT, row_json TEXT, row_hash TEXT,
  PRIMARY KEY(snapshot_id, key_json));
CREATE TABLE IF NOT EXISTS bindings(
  view_id TEXT, scope_id TEXT, native_id TEXT, external_key_json TEXT, recorded_json TEXT,
  created_at TEXT, verified_at TEXT,
  PRIMARY KEY(view_id, scope_id, native_id), UNIQUE(view_id, scope_id, external_key_json));
CREATE TABLE IF NOT EXISTS baselines(
  flow_id TEXT, scope_id TEXT, key_json TEXT, row_json TEXT, revision INTEGER, verified_at TEXT,
  PRIMARY KEY(flow_id, scope_id, key_json));
CREATE TABLE IF NOT EXISTS flow_inputs(
  flow_id TEXT, scope_id TEXT, key_json TEXT, row_json TEXT, committed_at TEXT,
  PRIMARY KEY(flow_id, scope_id, key_json));
CREATE TABLE IF NOT EXISTS plans(
  plan_id TEXT PRIMARY KEY, flow_id TEXT, plan_hash TEXT, config_hash TEXT, created_at TEXT,
  expires_at TEXT, status TEXT, plan_json TEXT);
CREATE TABLE IF NOT EXISTS view_state(
  view_id TEXT, scope_id TEXT, key_json TEXT, row_json TEXT, PRIMARY KEY(view_id, scope_id, key_json));
CREATE TABLE IF NOT EXISTS view_meta(
  view_id TEXT, scope_id TEXT, state_hash TEXT, cursor TEXT, refreshed_at TEXT, stats_json TEXT,
  version INTEGER NOT NULL DEFAULT 0, inputs_json TEXT, PRIMARY KEY(view_id, scope_id));
CREATE TABLE IF NOT EXISTS view_log(
  view_id TEXT, scope_id TEXT, version INTEGER, key_json TEXT, before_json TEXT,
  PRIMARY KEY(view_id, scope_id, version, key_json));
CREATE TABLE IF NOT EXISTS ivm_state(
  view_id TEXT, scope_id TEXT, part TEXT, op INTEGER, zset_json TEXT, PRIMARY KEY(view_id, scope_id, part, op));
CREATE TABLE IF NOT EXISTS file_cache(
  view_id TEXT, rel_path TEXT, size INTEGER, mtime_ns INTEGER, sha256 TEXT, PRIMARY KEY(view_id, rel_path));
CREATE TABLE IF NOT EXISTS flow_pending(
  flow_id TEXT, scope_id TEXT, key_json TEXT, PRIMARY KEY(flow_id, scope_id, key_json));
CREATE TABLE IF NOT EXISTS op_stages(
  op_id TEXT, idx INTEGER, name TEXT, status TEXT, captured_json TEXT, message TEXT, updated_at TEXT,
  PRIMARY KEY(op_id, name));
CREATE TABLE IF NOT EXISTS operations(
  op_id TEXT PRIMARY KEY, plan_id TEXT, run_id TEXT, seq INTEGER, kind TEXT, key_json TEXT,
  before_json TEXT, after_json TEXT, status TEXT, attempts INTEGER, error_class TEXT,
  message TEXT, native_id TEXT, updated_at TEXT);
"""


def state_home() -> Path:
    env = os.environ.get("DEJIMA_HOME")
    base = Path(env) if env else Path(os.environ.get("LOCALAPPDATA", Path.home() / ".local" / "share")) / "dejima"
    if "dropbox" in str(base).lower() and os.environ.get("DEJIMA_ALLOW_SHARED_STATE") != "1":
        raise RuntimeError(f"refusing to keep runtime state inside a synced folder: {base}")
    base.mkdir(parents=True, exist_ok=True)
    return base


def jdump(o) -> str:
    return json.dumps(o, sort_keys=True, ensure_ascii=False, default=str)


def row_hash(row: dict) -> str:
    return hashlib.sha256(jdump(row).encode()).hexdigest()


def key_json(row: dict, pk) -> str:
    return jdump({k: row[k] for k in pk})


class Store:
    def __init__(self, home: Path | None = None):
        self.home = home or state_home()
        self.db_path = self.home / "state.db"
        self.con = sqlite3.connect(self.db_path, isolation_level=None)
        self.con.row_factory = sqlite3.Row
        self.con.execute("PRAGMA journal_mode=WAL")
        self.con.executescript(SCHEMA)
        cols = {r["name"] for r in self.con.execute("PRAGMA table_info(view_meta)")}
        if "version" not in cols:  # state.db created by an earlier build
            self.con.execute("ALTER TABLE view_meta ADD COLUMN version INTEGER NOT NULL DEFAULT 0")
            self.con.execute("ALTER TABLE view_meta ADD COLUMN inputs_json TEXT")
        if "def_json" not in cols:  # v0.9: the definition the materialization was computed with (§7.3b)
            self.con.execute("ALTER TABLE view_meta ADD COLUMN def_json TEXT")

    def close(self):
        self.con.close()

    @contextlib.contextmanager
    def tx(self):
        self.con.execute("BEGIN IMMEDIATE")
        try:
            yield self.con
            self.con.execute("COMMIT")
        except BaseException:
            self.con.execute("ROLLBACK")
            raise

    # ------------------------------------------------------------- runs
    def new_run(self, kind: str, flow_id: str | None = None, plan_id: str | None = None, config_hash: str | None = None) -> str:
        run_id = now().strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:6]
        self.con.execute(
            "INSERT INTO runs VALUES(?,?,?,?,?,?,?,?,?)",
            (run_id, kind, flow_id, plan_id, config_hash, "running", now().isoformat(), None, None),
        )
        return run_id

    def finish_run(self, run_id: str, status: str, message: str = ""):
        self.con.execute(
            "UPDATE runs SET status=?, finished_at=?, message=? WHERE run_id=?",
            (status, now().isoformat(), message, run_id),
        )

    # ------------------------------------------------------------- snapshots
    def save_snapshot(self, run_id: str, snap: Snapshot, pk, schema_hash: str) -> str:
        sid = f"{run_id}:{snap.view_id}"
        with self.tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO snapshots VALUES(?,?,?,?,?,?,?,?,?)",
                (sid, run_id, snap.view_id, snap.scope_id, snap.captured_at.isoformat(), int(snap.complete),
                 schema_hash, jdump(list(snap.diagnostics)), jdump(list(snap.unmanaged))),
            )
            c.executemany(
                "INSERT OR REPLACE INTO snapshot_rows VALUES(?,?,?,?)",
                [(sid, key_json(r, pk), jdump(r), row_hash(r)) for r in snap.rows],
            )
        return sid

    def latest_snapshot(self, view_id: str):
        r = self.con.execute(
            "SELECT * FROM snapshots WHERE view_id=? ORDER BY captured_at DESC LIMIT 1", (view_id,)
        ).fetchone()
        if not r:
            return None, []
        rows = [json.loads(x["row_json"]) for x in self.con.execute(
            "SELECT row_json FROM snapshot_rows WHERE snapshot_id=? ORDER BY key_json", (r["snapshot_id"],))]
        return dict(r), rows

    # ------------------------------------------------------------- bindings (BindingStore protocol)
    def get_all(self, view_id: str, scope_id: str) -> dict:
        out = {}
        for r in self.con.execute(
            "SELECT native_id, external_key_json, recorded_json FROM bindings WHERE view_id=? AND scope_id=?",
            (view_id, scope_id),
        ):
            out[r["native_id"]] = (json.loads(r["external_key_json"]), json.loads(r["recorded_json"] or "{}"))
        return out

    def put_binding(self, view_id, scope_id, key: dict, native_id: str, recorded: dict, verified: bool):
        ts = now().isoformat()
        with self.tx() as c:
            existing = c.execute(
                "SELECT native_id FROM bindings WHERE view_id=? AND scope_id=? AND external_key_json=?",
                (view_id, scope_id, jdump(key)),
            ).fetchone()
            if existing and existing["native_id"] != native_id:
                raise RuntimeError(f"key {key} already bound to {existing['native_id']}")
            c.execute(
                "INSERT INTO bindings VALUES(?,?,?,?,?,?,?) ON CONFLICT(view_id, scope_id, native_id) DO UPDATE SET "
                "recorded_json=excluded.recorded_json, verified_at=excluded.verified_at",
                (view_id, scope_id, native_id, jdump(key), jdump(recorded), ts, ts if verified else None),
            )

    def update_recorded(self, view_id, scope_id, key: dict, recorded: dict):
        self.con.execute(
            "UPDATE bindings SET recorded_json=?, verified_at=? WHERE view_id=? AND scope_id=? AND external_key_json=?",
            (jdump(recorded), now().isoformat(), view_id, scope_id, jdump(key)),
        )

    def delete_binding(self, view_id, scope_id, key: dict) -> None:
        self.con.execute("DELETE FROM bindings WHERE view_id=? AND scope_id=? AND external_key_json=?",
                         (view_id, scope_id, jdump(key)))

    def binding_for_key(self, view_id, scope_id, key: dict):
        r = self.con.execute(
            "SELECT * FROM bindings WHERE view_id=? AND scope_id=? AND external_key_json=?",
            (view_id, scope_id, jdump(key)),
        ).fetchone()
        return dict(r) if r else None

    # ------------------------------------------------------------- baselines
    def baselines(self, flow_id: str, scope_id: str) -> dict[str, tuple[dict, int]]:
        return {
            r["key_json"]: (json.loads(r["row_json"]), r["revision"])
            for r in self.con.execute(
                "SELECT key_json, row_json, revision FROM baselines WHERE flow_id=? AND scope_id=?", (flow_id, scope_id)
            )
        }

    def commit_baseline(self, flow_id, scope_id, kjson: str, row: dict):
        self.con.execute(
            "INSERT INTO baselines VALUES(?,?,?,?,1,?) ON CONFLICT(flow_id, scope_id, key_json) DO UPDATE SET "
            "row_json=excluded.row_json, revision=baselines.revision+1, verified_at=excluded.verified_at",
            (flow_id, scope_id, kjson, jdump(row), now().isoformat()),
        )

    # ------------------------------------------------------------- propagated source state (delta flows)
    def flow_inputs(self, flow_id: str, scope_id: str) -> dict[str, dict]:
        """Desired rows (managed columns) of a delta flow as last propagated, by key."""
        return {
            r["key_json"]: json.loads(r["row_json"])
            for r in self.con.execute(
                "SELECT key_json, row_json FROM flow_inputs WHERE flow_id=? AND scope_id=?", (flow_id, scope_id))
        }

    # ------------------------------------------------------------- materialized views (design §7)
    def view_meta(self, view_id: str, scope_id: str) -> dict | None:
        r = self.con.execute("SELECT * FROM view_meta WHERE view_id=? AND scope_id=?", (view_id, scope_id)).fetchone()
        return dict(r) if r else None

    def view_rows(self, view_id: str, scope_id: str) -> dict[str, dict]:
        return {r["key_json"]: json.loads(r["row_json"]) for r in self.con.execute(
            "SELECT key_json, row_json FROM view_state WHERE view_id=? AND scope_id=?", (view_id, scope_id))}

    def ivm_states(self, view_id: str, scope_id: str) -> dict[str, dict[int, str]]:
        """part -> operator id -> Z-set JSON (algebraic IVM operator states, design §7.3a)."""
        out: dict[str, dict[int, str]] = {}
        for r in self.con.execute("SELECT part, op, zset_json FROM ivm_state WHERE view_id=? AND scope_id=?",
                                  (view_id, scope_id)):
            out.setdefault(r["part"], {})[r["op"]] = r["zset_json"]
        return out

    LOG_KEEP = 200  # versions of change log kept per view (a consumer further behind rebuilds from the rows)

    def save_view(self, view_id: str, scope_id: str, state_hash: str, changes: dict[str, dict | None],
                  cursor: str | None = None, stats: dict | None = None, inputs: dict | None = None,
                  ivm_states: dict[str, dict[int, str]] | None = None, definition: dict | None = None,
                  pending_flow: str | None = None) -> int:
        """Apply the changed rows (None = removed) and the new state hash in one transaction.
        The version is bumped when rows changed, and the previous rows of the changed keys are logged under the
        new version (view_log): a consumer that recorded an older input version (`inputs` = the versions of the
        inputs this state was computed from) obtains the delta it has not yet seen from the log (§7.7).
        `definition` = what the state was computed with (old definition for a query delta, §7.3b);
        `pending_flow`: the changed keys also become pending for that flow, atomically. Returns the version."""
        with self.tx() as c:
            # algebraic operator states are replaced together with the rows (absent = none: rebuilt next time)
            c.execute("DELETE FROM ivm_state WHERE view_id=? AND scope_id=?", (view_id, scope_id))
            for part, ops in (ivm_states or {}).items():
                c.executemany("INSERT INTO ivm_state VALUES(?,?,?,?,?)",
                              [(view_id, scope_id, part, i, z) for i, z in ops.items()])
            r = c.execute("SELECT version FROM view_meta WHERE view_id=? AND scope_id=?", (view_id, scope_id)).fetchone()
            version = (r["version"] if r else 0) + (1 if changes else 0)
            if changes:
                before = {x["key_json"]: x["row_json"] for x in c.execute(
                    "SELECT key_json, row_json FROM view_state WHERE view_id=? AND scope_id=?", (view_id, scope_id))
                    if x["key_json"] in changes}
                c.executemany("INSERT OR REPLACE INTO view_log VALUES(?,?,?,?,?)",
                              [(view_id, scope_id, version, kj, before.get(kj)) for kj in changes])
                c.execute("DELETE FROM view_log WHERE view_id=? AND scope_id=? AND version<=?",
                          (view_id, scope_id, version - self.LOG_KEEP))
            if pending_flow and changes:
                c.executemany("INSERT OR IGNORE INTO flow_pending VALUES(?,?,?)",
                              [(pending_flow, scope_id, kj) for kj in changes])
            for kj, row in changes.items():
                if row is None:
                    c.execute("DELETE FROM view_state WHERE view_id=? AND scope_id=? AND key_json=?", (view_id, scope_id, kj))
                else:
                    c.execute("INSERT INTO view_state VALUES(?,?,?,?) ON CONFLICT(view_id, scope_id, key_json) "
                              "DO UPDATE SET row_json=excluded.row_json", (view_id, scope_id, kj, jdump(row)))
            c.execute("INSERT INTO view_meta(view_id, scope_id, state_hash, cursor, refreshed_at, stats_json, version, "
                      "inputs_json, def_json) VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(view_id, scope_id) DO UPDATE SET "
                      "state_hash=excluded.state_hash, cursor=excluded.cursor, refreshed_at=excluded.refreshed_at, "
                      "stats_json=excluded.stats_json, version=excluded.version, inputs_json=excluded.inputs_json, "
                      "def_json=excluded.def_json",
                      (view_id, scope_id, state_hash, cursor, now().isoformat(), jdump(stats or {}), version,
                       jdump(inputs or {}), None if definition is None else jdump(definition)))
        return version

    def record_definition(self, view_id: str, scope_id: str, definition: dict) -> None:
        """Record the definition of an unchanged materialization (state saved before definitions were recorded)."""
        self.con.execute("UPDATE view_meta SET def_json=? WHERE view_id=? AND scope_id=?",
                         (jdump(definition), view_id, scope_id))

    def view_changes_since(self, view_id: str, scope_id: str, since: int, current: int) -> dict[str, dict | None] | None:
        """key -> row at version `since` (None: absent) for every key changed in versions since+1 .. current,
        from the change log; None when the log does not cover that range."""
        if since > current:
            return None
        if since == current:
            return {}
        out: dict[str, dict | None] = {}
        seen_versions = set()
        for r in self.con.execute("SELECT version, key_json, before_json FROM view_log WHERE view_id=? AND scope_id=? "
                                  "AND version>? AND version<=? ORDER BY version DESC", (view_id, scope_id, since, current)):
            seen_versions.add(r["version"])
            out[r["key_json"]] = None if r["before_json"] is None else json.loads(r["before_json"])  # earliest wins
        if seen_versions != set(range(since + 1, current + 1)):
            return None
        return out

    def drop_view(self, view_id: str, scope_id: str) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM view_state WHERE view_id=? AND scope_id=?", (view_id, scope_id))
            c.execute("DELETE FROM view_meta WHERE view_id=? AND scope_id=?", (view_id, scope_id))
            c.execute("DELETE FROM ivm_state WHERE view_id=? AND scope_id=?", (view_id, scope_id))
            c.execute("DELETE FROM view_log WHERE view_id=? AND scope_id=?", (view_id, scope_id))

    def file_cache(self, view_id: str) -> dict[str, tuple[int, int, str]]:
        return {r["rel_path"]: (r["size"], r["mtime_ns"], r["sha256"]) for r in self.con.execute(
            "SELECT * FROM file_cache WHERE view_id=?", (view_id,))}

    def save_file_cache(self, view_id: str, entries: dict[str, tuple[int, int, str]]) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM file_cache WHERE view_id=?", (view_id,))
            c.executemany("INSERT INTO file_cache VALUES(?,?,?,?,?)",
                          [(view_id, k, s, m, h) for k, (s, m, h) in entries.items()])

    def pending(self, flow_id: str, scope_id: str) -> set[str]:
        return {r["key_json"] for r in self.con.execute(
            "SELECT key_json FROM flow_pending WHERE flow_id=? AND scope_id=?", (flow_id, scope_id))}

    def set_pending(self, flow_id: str, scope_id: str, keys: set[str]) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM flow_pending WHERE flow_id=? AND scope_id=?", (flow_id, scope_id))
            c.executemany("INSERT INTO flow_pending VALUES(?,?,?)", [(flow_id, scope_id, k) for k in sorted(keys)])

    def commit_input(self, flow_id, scope_id, kjson: str, row: dict | None):
        self.con.execute("DELETE FROM flow_pending WHERE flow_id=? AND scope_id=? AND key_json=?", (flow_id, scope_id, kjson))
        if row is None:
            self.con.execute("DELETE FROM flow_inputs WHERE flow_id=? AND scope_id=? AND key_json=?",
                             (flow_id, scope_id, kjson))
            return
        self.con.execute(
            "INSERT INTO flow_inputs VALUES(?,?,?,?,?) ON CONFLICT(flow_id, scope_id, key_json) DO UPDATE SET "
            "row_json=excluded.row_json, committed_at=excluded.committed_at",
            (flow_id, scope_id, kjson, jdump(row), now().isoformat()),
        )

    # ------------------------------------------------------------- plans / operations
    def save_plan(self, plan: dict):
        self.con.execute(
            "INSERT OR REPLACE INTO plans VALUES(?,?,?,?,?,?,?,?)",
            (plan["plan_id"], plan["flow_id"], plan["plan_hash"], plan["config_hash"], plan["created_at"],
             plan["expires_at"], plan["status"], jdump(plan)),
        )

    def load_plan(self, plan_id: str) -> dict | None:
        rows = self.con.execute("SELECT plan_json FROM plans WHERE plan_id LIKE ?", (plan_id + "%",)).fetchall()
        if len(rows) != 1:
            return None
        return json.loads(rows[0]["plan_json"])

    def set_plan_status(self, plan_id: str, status: str):
        self.con.execute("UPDATE plans SET status=? WHERE plan_id=?", (status, plan_id))

    def op_status(self, op_id: str):
        r = self.con.execute("SELECT * FROM operations WHERE op_id=?", (op_id,)).fetchone()
        return dict(r) if r else None

    def journal_intent(self, op: dict, plan_id: str, run_id: str, seq: int):
        ts = now().isoformat()
        self.con.execute(
            "INSERT INTO operations VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(op_id) DO UPDATE SET "
            "run_id=excluded.run_id, status='INTENT', attempts=operations.attempts+1, updated_at=excluded.updated_at",
            (op["op_id"], plan_id, run_id, seq, op["kind"], jdump(op["key"]), jdump(op["before"]), jdump(op["after"]),
             "INTENT", 1, None, None, None, ts),
        )

    def journal_result(self, op_id: str, status: str, message: str = "", error_class: str | None = None, native_id: str | None = None):
        self.con.execute(
            "UPDATE operations SET status=?, message=?, error_class=?, native_id=COALESCE(?, native_id), updated_at=? WHERE op_id=?",
            (status, message, error_class, native_id, now().isoformat(), op_id),
        )

    def stages(self, op_id: str) -> dict[str, dict]:
        """Stage journal of one operation (design §9.2); the row named '_meta' holds op-level data."""
        return {r["name"]: {"idx": r["idx"], "status": r["status"], "captured": json.loads(r["captured_json"] or "{}"),
                            "message": r["message"]}
                for r in self.con.execute("SELECT * FROM op_stages WHERE op_id=? ORDER BY idx", (op_id,))}

    def set_stage(self, op_id: str, idx: int, name: str, status: str, captured: dict | None, message: str = ""):
        self.con.execute(
            "INSERT INTO op_stages VALUES(?,?,?,?,?,?,?) ON CONFLICT(op_id, name) DO UPDATE SET status=excluded.status, "
            "captured_json=excluded.captured_json, message=excluded.message, updated_at=excluded.updated_at",
            (op_id, idx, name, status, jdump(captured or {}), message, now().isoformat()))

    def unfinished_ops(self, flow_id: str) -> dict[str, str]:
        """key_json -> status of operations of this flow whose outcome is not settled (PARTIAL / UNKNOWN / INTENT)."""
        return {r["key_json"]: r["status"] for r in self.con.execute(
            "SELECT o.key_json, o.status FROM operations o JOIN plans p ON o.plan_id = p.plan_id "
            "WHERE p.flow_id=? AND o.status IN ('PARTIAL', 'UNKNOWN', 'INTENT')", (flow_id,))}

    def unfinished_plans(self, flow_id: str) -> list[str]:
        """Plans of this flow holding an operation whose outcome is not settled (resumable by applying them again)."""
        return sorted({r["plan_id"] for r in self.con.execute(
            "SELECT o.plan_id FROM operations o JOIN plans p ON o.plan_id = p.plan_id "
            "WHERE p.flow_id=? AND o.status IN ('PARTIAL', 'UNKNOWN', 'INTENT')", (flow_id,))})

    def unfinished_after(self, flow_id: str) -> dict[str, dict]:
        """key_json -> the row the latest unsettled operation of this key was writing."""
        out = {}
        for r in self.con.execute(
                "SELECT o.key_json, o.after_json FROM operations o JOIN plans p ON o.plan_id = p.plan_id "
                "WHERE p.flow_id=? AND o.status IN ('PARTIAL', 'UNKNOWN', 'INTENT') ORDER BY o.updated_at", (flow_id,)):
            if r["after_json"]:
                out[r["key_json"]] = json.loads(r["after_json"])
        return out

    def settle_unfinished(self, flow_id: str, kjson: str, message: str) -> None:
        """The target was observed equal to the desired row: earlier unsettled operations on this key are moot."""
        self.con.execute(
            "UPDATE operations SET status='SETTLED', message=?, updated_at=? WHERE key_json=? AND status IN "
            "('PARTIAL', 'UNKNOWN', 'INTENT') AND plan_id IN (SELECT plan_id FROM plans WHERE flow_id=?)",
            (message, now().isoformat(), kjson, flow_id))

    def operations(self, plan_id: str) -> list[dict]:
        return [dict(r) for r in self.con.execute("SELECT * FROM operations WHERE plan_id=? ORDER BY seq", (plan_id,))]


@contextlib.contextmanager
def apply_lock(home: Path):
    """Single-writer lock for this machine (design §8.1)."""
    path = home / "apply.lock"
    f = open(path, "a+")
    try:
        if os.name == "nt":
            import msvcrt

            try:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise RuntimeError("another dejima apply is running on this machine") from None
            try:
                yield
            finally:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise RuntimeError("another dejima apply is running on this machine") from None
            yield
    finally:
        f.close()
