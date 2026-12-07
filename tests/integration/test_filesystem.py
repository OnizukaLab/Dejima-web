"""Filesystem driver through the real fs_materials view definition."""
import os
import unicodedata

import pytest

from dejima.adapter import ReadFailure
from dejima.compiler import load_adapter
from dejima.drivers import filesystem


@pytest.fixture
def fs(make_ws, tmp_path):
    root = tmp_path / "講義資料"
    root.mkdir()
    ws = make_ws(params={"MATERIALS_ROOT": str(root)})
    ws.root = root
    ws.adapter = load_adapter(ws.proj, "fs_materials", ws.gen)
    return ws


def rows(ws):
    with ws.ctx() as c:
        snap = ws.adapter.read(c)
    assert snap.complete
    return {r["relative_path"]: r for r in snap.rows}


def test_japanese_names_same_stem_and_filters(fs):
    (fs.root / "第1回：1-2章.pdf").write_bytes(b"pdf")
    (fs.root / "第1回：1-2章.pptx").write_bytes(b"pptx")
    (fs.root / "~$第1回.pptx").write_bytes(b"lock")
    (fs.root / "video.mp4").write_bytes(b"mp4")
    (fs.root / "sub").mkdir()
    (fs.root / "sub" / "x.pdf").write_bytes(b"x")
    r = rows(fs)
    assert set(r) == {"第1回：1-2章.pdf", "第1回：1-2章.pptx"}
    a = r["第1回：1-2章.pdf"]
    assert a["title"] == "第1回：1-2章" and a["filename"] == "第1回：1-2章.pdf" and a["size"] == 3
    assert len(a["sha256"]) == 64


def test_content_change_changes_hash(fs):
    f = fs.root / "a.pdf"
    f.write_bytes(b"v1")
    h1 = rows(fs)["a.pdf"]["sha256"]
    f.write_bytes(b"v2")
    assert rows(fs)["a.pdf"]["sha256"] != h1


def test_missing_root_is_read_failure_not_empty(fs, tmp_path):
    fs.params["MATERIALS_ROOT"] = str(tmp_path / "nope")
    with pytest.raises(ReadFailure):
        with fs.ctx() as c:
            fs.adapter.read(c)


def test_unicode_normalisation_collision_stops(fs):
    nfc = unicodedata.normalize("NFC", "が.pdf")
    nfd = unicodedata.normalize("NFD", "が.pdf")
    assert nfc != nfd
    (fs.root / nfc).write_bytes(b"1")
    (fs.root / nfd).write_bytes(b"2")
    if len(os.listdir(fs.root)) < 2:
        pytest.skip("filesystem normalises names itself")
    with pytest.raises(ReadFailure, match="collision"):
        rows(fs)


def test_online_only_placeholder_is_never_hashed(fs, monkeypatch):
    (fs.root / "cloud.pdf").write_bytes(b"x")
    hashed = []
    monkeypatch.setattr(filesystem, "is_placeholder", lambda st: True)
    monkeypatch.setattr(filesystem, "sha256_file", lambda p: hashed.append(p) or "0" * 64)
    with pytest.raises(ReadFailure):
        rows(fs)
    assert hashed == []


def test_symlink_is_not_followed(fs, tmp_path):
    outside = tmp_path / "secret.pdf"
    outside.write_bytes(b"secret")
    try:
        os.symlink(outside, fs.root / "link.pdf")
    except OSError:
        pytest.skip("symlink creation not permitted")
    assert "link.pdf" not in rows(fs)


def test_change_during_read_detected(fs, monkeypatch):
    f = fs.root / "a.pdf"
    f.write_bytes(b"v1")
    real = filesystem.sha256_file

    def mutate(p):
        h = real(p)
        p.write_bytes(b"version-2-longer")
        return h

    monkeypatch.setattr(filesystem, "sha256_file", mutate)
    with pytest.raises(ReadFailure, match="changed while being read"):
        rows(fs)
