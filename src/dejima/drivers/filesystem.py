"""Filesystem driver (read-only): ``scan_files``.

Safety rules (design §6.1):
* only regular files under ``root``; symlinks / reparse points are rejected,
  and every resolved path must stay inside the resolved root;
* cloud placeholders (Dropbox/OneDrive "online-only": RECALL_ON_DATA_ACCESS,
  RECALL_ON_OPEN, OFFLINE) are not opened unless ``online_only: hydrate``;
  default ``fail`` raises, ``skip`` marks the snapshot incomplete;
* stat before/after hashing detects files changing during the scan;
* keys that collide after Unicode NFC + case folding stop the scan;
* stat cache (``read.delta.method: stat``, design §7.2): a file whose size and mtime equal the cached
  ones keeps its cached hash -- it is neither re-hashed nor downloaded (online-only placeholders stay
  in the cloud). Soundness limit: a change that keeps both size and mtime is not seen (``refresh --full``).
"""
from __future__ import annotations

import fnmatch
import hashlib
import os
import stat as statmod
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

from ..adapter import ReadFailure, SafetyViolation
from ..runtime import BaseRuntime

FILE_ATTRIBUTE_OFFLINE = 0x1000
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
FILE_ATTRIBUTE_RECALL_ON_OPEN = 0x40000
FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x400000
_PLACEHOLDER = FILE_ATTRIBUTE_OFFLINE | FILE_ATTRIBUTE_RECALL_ON_OPEN | FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS


def open_runtime(ctx, adapter):
    return FsRuntime(ctx, adapter)


def is_placeholder(st: os.stat_result) -> bool:
    return bool(getattr(st, "st_file_attributes", 0) & _PLACEHOLDER)


def _match(name: str, patterns) -> bool:
    n = name.casefold()
    return any(fnmatch.fnmatchcase(n, p.casefold()) for p in patterns or [])


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


class FsRuntime(BaseRuntime):
    @staticmethod
    def _row(relp, name, p: Path, st, digest):
        return {
            "relative_path": relp,
            "name": name,
            "stem": p.stem,
            "suffix": p.suffix.lower(),
            "absolute_path": str(p),
            "size_bytes": st.st_size,
            "mtime": datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat(),
            "sha256": digest,
        }

    def scan_files(self, *, root, recursive=False, include=None, exclude=None, online_only="fail", hash=True):
        root_s = self.sub(root)
        root_p = Path(root_s)
        if not root_p.is_dir():
            raise ReadFailure(f"root is not a readable directory: {root_s}")
        root_r = root_p.resolve(strict=True)
        include = include or ["*"]
        exclude = exclude or []
        rows: list[dict] = []
        seen: dict[str, str] = {}
        placeholders: list[str] = []
        vid = self.adapter.VIEW_ID
        cache = self.ctx.file_cache.get(vid)  # None: no stat cache for this read
        out = self.ctx.file_cache_out.setdefault(vid, {}) if cache is not None else None
        stats = self.ctx.stats.setdefault(vid, {"hashed": 0, "reused": 0})

        def walk(d: Path, rel: tuple[str, ...]):
            try:
                entries = sorted(os.scandir(d), key=lambda e: e.name)
            except OSError as e:
                raise ReadFailure(f"cannot list {d}: {e}") from None
            for e in entries:
                st = e.stat(follow_symlinks=False)
                attrs = getattr(st, "st_file_attributes", 0)
                if e.is_symlink() or attrs & FILE_ATTRIBUTE_REPARSE_POINT and not is_placeholder(st):
                    self.diagnostics.append(f"skipped link/reparse point: {'/'.join((*rel, e.name))}")
                    continue
                if statmod.S_ISDIR(st.st_mode):
                    if recursive and not _match(e.name, exclude):
                        walk(Path(e.path), (*rel, e.name))
                    continue
                if not statmod.S_ISREG(st.st_mode):
                    continue
                if not _match(e.name, include) or _match(e.name, exclude):
                    continue
                relp = "/".join((*rel, e.name))
                p = Path(e.path)
                if not within(p.resolve(), root_r):
                    raise SafetyViolation(f"{relp} resolves outside root")
                norm = unicodedata.normalize("NFC", relp).casefold()
                if norm in seen:
                    raise ReadFailure(f"key collision after normalisation: {seen[norm]!r} vs {relp!r}")
                seen[norm] = relp
                hit = cache.get(relp) if cache is not None else None
                if hit and hash and (hit[0], hit[1]) == (st.st_size, st.st_mtime_ns):
                    stats["reused"] += 1
                    out[relp] = hit
                    rows.append(self._row(relp, e.name, p, st, hit[2]))
                    continue
                if is_placeholder(st):
                    if online_only == "fail":
                        placeholders.append(relp)
                        continue
                    if online_only == "skip":
                        self.complete = False
                        self.diagnostics.append(f"online-only file skipped: {relp}")
                        continue
                digest = None
                if hash:
                    try:
                        digest = sha256_file(p)
                        st2 = os.stat(p)
                    except OSError as ex:
                        raise ReadFailure(f"cannot read {relp}: {ex}") from None
                    if (st2.st_size, st2.st_mtime_ns) != (st.st_size, st.st_mtime_ns):
                        raise ReadFailure(f"{relp} changed while being read")
                    stats["hashed"] += 1
                    if out is not None:
                        out[relp] = (st.st_size, st.st_mtime_ns, digest)
                rows.append(self._row(relp, e.name, p, st, digest))

        walk(root_p, ())
        if placeholders:
            raise ReadFailure(
                f"{len(placeholders)} online-only (cloud placeholder) file(s) would have to be downloaded to hash, "
                f"e.g. {placeholders[:3]}. Make the folder available offline, or set online_only: hydrate explicitly."
            )
        return rows
