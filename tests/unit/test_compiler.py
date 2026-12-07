"""Code generation: determinism, staleness, generated content."""
import re
from pathlib import Path

import pytest
from conftest import CONFIGS, MOCK_SELECTORS, REAL_CONFIGS, ROOT

from dejima.compiler import COMPILER_VERSION, StaleAdapter, compile_project, generate, load_adapter
from dejima.dsl import load_project


def test_generation_is_deterministic(tmp_path):
    p1 = load_project(CONFIGS, MOCK_SELECTORS)
    p2 = load_project(CONFIGS, MOCK_SELECTORS)
    for v in p1.views:
        assert generate(p1, v) == generate(p2, v)
    r1 = compile_project(p1, tmp_path)
    r2 = compile_project(p2, tmp_path)
    assert all(r["changed"] for r in r1)
    assert not any(r["changed"] for r in r2)


def test_generated_adapter_is_straight_line_code(tmp_path):
    proj = load_project(CONFIGS, MOCK_SELECTORS)
    code = generate(proj, "koan_grades")
    assert f"COMPILER_VERSION = '{COMPILER_VERSION}'" in code
    assert proj.view_hash("koan_grades") in code
    body = code.split("def write_update")[1]
    calls = re.findall(r"rt\.(\w+)\(", body)
    assert calls == ["navigate", "assert_scope", "assert_visible", "fill", "click", "wait_visible"]
    assert "b('new.grade')" in body and "b('key.student_id')" in body
    assert "koan.grades.finalize" not in code  # forbidden locator never embedded


def test_stale_adapter_refused(tmp_path):
    proj = load_project(CONFIGS, MOCK_SELECTORS)
    compile_project(proj, tmp_path)
    load_adapter(proj, "fs_materials", tmp_path)
    proj.views["fs_materials"].read.steps[0].recursive = True  # definition changed after compile
    with pytest.raises(StaleAdapter):
        load_adapter(proj, "fs_materials", tmp_path)


def test_blocked_views_marked_in_generated_code(tmp_path):
    proj = load_project(CONFIGS)
    code = generate(proj, "cle_materials")
    assert "# BLOCKED" in code
    assert "BLOCKED = ()" not in code


def test_checked_in_generated_code_is_current():
    """generated/ in the repository must match the current definitions."""
    proj = load_project(REAL_CONFIGS)
    for v in proj.views:
        path = ROOT / "generated" / f"{v}.py"
        assert path.exists(), f"run `dejima compile` ({v})"
        assert path.read_text(encoding="utf-8") == generate(proj, v), f"generated/{v}.py is stale"
