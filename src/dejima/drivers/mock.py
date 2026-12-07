"""In-memory / JSON-file mock application driver.

An "app" is a JSON file ``{table: [row, ...]}``. Used for unit tests and for
fictional applications that demonstrate adding a new system without touching
the core. Fault injection (tests only) via ``ctx.fault_injection``:

* ``mock_fail_after_write``: raise after performing the next write (lost response)
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from ..adapter import ReadFailure
from ..runtime import BaseRuntime


def open_runtime(ctx, adapter):
    return MockRuntime(ctx, adapter)


class MockRuntime(BaseRuntime):
    def _path(self, app: str) -> Path:
        return Path(self.sub(app))

    def _load(self, app: str) -> dict:
        p = self._path(app)
        if not p.exists():
            raise ReadFailure(f"mock app store not found: {p}")
        with open(p, encoding="utf-8") as f:
            return json.load(f)

    def _save(self, app: str, data: dict) -> None:
        p = self._path(app)
        tmp = p.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, p)

    def _after_write(self):
        self.mutated = True
        fi = self.ctx.fault_injection
        if fi.get("mock_fail_after_write"):
            fi["mock_fail_after_write"] -= 1
            raise TimeoutError("injected: response lost after write")

    def mock_select(self, *, app, table):
        data = self._load(app)
        if table not in data:
            raise ReadFailure(f"mock table {table} missing")
        return [dict(r) for r in data[table]]

    def _match(self, row, where):
        return all(row.get(k) == v for k, v in where.items())

    def mock_insert(self, *, app, table, values):
        data = self._load(app)
        rows = data.setdefault(table, [])
        if "_auto_id" in data.get("_meta", {}).get(table, {}):
            meta = data["_meta"][table]
            meta["_auto_id"] += 1
            values = {meta["id_column"]: f"{meta.get('prefix', '')}{meta['_auto_id']}", **values}
        rows.append(dict(values))
        self._save(app, data)
        self._after_write()

    def mock_update(self, *, app, table, where, values):
        data = self._load(app)
        hits = [r for r in data.get(table, []) if self._match(r, where)]
        if len(hits) != 1:
            raise ReadFailure(f"mock_update: expected 1 row for {where}, found {len(hits)}")
        hits[0].update(values)
        self._save(app, data)
        self._after_write()

    def mock_changes(self, *, app, table, cursor=None):
        """Change log of a table (an API's "changes since" feature): ``_changes: {table: [{seq, op, row}]}``.
        cursor None -> only the current head. Returns ([(op, row)] in order, new cursor, complete)."""
        log = self._load(app).get("_changes", {}).get(table, [])
        head = str(max((c["seq"] for c in log), default=0))
        if cursor is None:
            return [], head, True
        if log and int(cursor) < min(c["seq"] for c in log) - 1:  # log truncated: changes may be missing
            return [], head, False
        new = sorted((c for c in log if c["seq"] > int(cursor)), key=lambda c: c["seq"])
        st = self.ctx.stats.setdefault(self.adapter.VIEW_ID, {})
        st["changes_read"] = st.get("changes_read", 0) + len(new)
        return [(c["op"], dict(c["row"])) for c in new], head, True

    def mock_assert(self, *, app, table, where, values=None):
        """Condition (no side effect): exactly one row matches `where` and has `values`."""
        hits = [r for r in self._load(app).get(table, []) if self._match(r, where)]
        if len(hits) != 1:
            raise ReadFailure(f"mock_assert: expected 1 row for {where}, found {len(hits)}")
        bad = {k: hits[0].get(k) for k, v in (values or {}).items() if hits[0].get(k) != v}
        if bad:
            raise ReadFailure(f"mock_assert: {sorted(bad)} differ")

    def mock_delete(self, *, app, table, where):
        data = self._load(app)
        before = data.get(table, [])
        after = [r for r in before if not self._match(r, where)]
        if len(before) - len(after) != 1:
            raise ReadFailure(f"mock_delete: expected 1 row for {where}")
        data[table] = after
        self._save(app, data)
        self._after_write()
