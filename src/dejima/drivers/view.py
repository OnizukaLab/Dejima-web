"""View driver: the rows of another view of the same project (derived views).

A derived view is defined like any other view: ``read.steps`` with ``read_view`` instructions
(each yields one raw table = the rows of a source view) and ``read.transform.sql`` that combines
them. It is computed deterministically from the source snapshots; it has no write path.
An incomplete source makes the derived snapshot incomplete.
"""
from __future__ import annotations

from ..adapter import Blocked
from ..runtime import BaseRuntime


def open_runtime(ctx, adapter):
    return ViewRuntime(ctx, adapter)


class ViewRuntime(BaseRuntime):
    def read_view(self, *, view):
        if self.ctx.views is None:
            raise Blocked(f"{self.adapter.VIEW_ID}: derived view needs the project's views (no view resolver in context)")
        snap = self.ctx.views(view)
        if not snap.complete:
            self.complete = False
        self.diagnostics.extend(f"{view}: {d}" for d in snap.diagnostics)
        return [dict(r) for r in snap.rows]
