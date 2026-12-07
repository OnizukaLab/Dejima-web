"""Read-only CSV driver (e.g. a local, non-shared ID correspondence table)."""
from __future__ import annotations

import csv
from pathlib import Path

from ..adapter import ReadFailure
from ..runtime import BaseRuntime


def open_runtime(ctx, adapter):
    return CsvRuntime(ctx, adapter)


class CsvRuntime(BaseRuntime):
    def read_csv(self, *, path, encoding=None):
        p = Path(self.sub(path))
        try:
            with open(p, encoding=encoding or "utf-8-sig", newline="") as f:
                rows = list(csv.DictReader(f))
        except OSError as e:
            raise ReadFailure(f"cannot read {p}: {e}") from None
        return [{k: (v if v != "" else None) for k, v in r.items()} for r in rows]
