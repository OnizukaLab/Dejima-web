"""RVDL parsing and semantic validation."""
import copy

import pytest
import yaml
from conftest import CONFIGS, MOCK_SELECTORS

from dejima.dsl import DSLError, Project, load_project, parse_flow, parse_manifest, parse_view, validate_project


def _load(rel):
    return yaml.safe_load((CONFIGS / rel).read_text(encoding="utf-8"))


def _project_with(view_patch=None, flow_patch=None, view="koan_grades.yaml", flow="cle_to_koan.yaml"):
    """Load the real configs (mock selectors), patch one view/flow dict, re-validate."""
    proj = load_project(CONFIGS, MOCK_SELECTORS)
    if view_patch:
        d = _load(f"views/{view}")
        view_patch(d)
        v = parse_view(d)
        proj.views[v.view] = v
    if flow_patch:
        d = _load(f"flows/{flow}")
        flow_patch(d)
        f = parse_flow(d)
        proj.flows[f.flow] = f
    proj.blocked = {}
    validate_project(proj)
    return proj


def test_real_configs_validate_and_report_blocked():
    proj = load_project(CONFIGS)
    assert set(proj.views) == {"fs_materials", "cle_materials", "cle_grades", "koan_grades"}
    assert set(proj.flows) == {"fs_to_cle", "cle_to_koan"}
    assert "fs_materials" not in proj.blocked
    for v in ("cle_materials", "cle_grades", "koan_grades"):
        assert proj.blocked[v], f"{v} must be blocked until UI discovery"


def test_same_views_resolved_with_mock_manifest():
    proj = load_project(CONFIGS, MOCK_SELECTORS)
    assert proj.blocked == {}


def test_unknown_field_rejected():
    d = _load("views/fs_materials.yaml")
    d["colour"] = "red"
    with pytest.raises(DSLError, match="colour"):
        parse_view(d)


def test_unknown_instruction_rejected():
    with pytest.raises(DSLError, match="not supported by driver"):
        _project_with(lambda d: d["write"]["update"]["steps"].append({"op": "execute_js", "locator_ref": "x"}))


def test_unknown_column_in_bind_rejected():
    with pytest.raises(DSLError, match="not in schema"):
        _project_with(lambda d: d["write"]["update"]["steps"][3].update(bind="new.points"))


def test_old_bind_in_insert_rejected():
    def patch(d):
        d["write"]["insert"]["steps"][4]["bind"] = "old.title"

    with pytest.raises(DSLError, match="no old row"):
        _project_with(patch, view="cle_materials.yaml")


def test_nullable_primary_key_rejected():
    d = _load("views/fs_materials.yaml")
    d["schema"]["columns"]["relative_path"]["nullable"] = True
    with pytest.raises(DSLError, match="must not be nullable"):
        parse_view(d)


def test_unknown_type_rejected():
    d = _load("views/fs_materials.yaml")
    d["schema"]["columns"]["size"]["type"] = "float"
    with pytest.raises(DSLError, match="unknown column type"):
        parse_view(d)


def test_capability_without_write_plan_rejected():
    d = _load("views/koan_grades.yaml")
    d["capabilities"].append("insert")
    with pytest.raises(DSLError, match="capability 'insert'"):
        parse_view(d)


def test_forbidden_locator_cannot_be_used():
    def patch(d):
        d["write"]["update"]["steps"][4] = {"op": "click", "locator_ref": "koan.grades.finalize"}

    with pytest.raises(DSLError, match="forbidden"):
        _project_with(patch)


def test_locator_args_must_match_params():
    def patch(d):
        d["write"]["update"]["steps"][3]["args"] = {}

    with pytest.raises(DSLError, match="needs args"):
        _project_with(patch)


def test_upload_requires_path_column():
    def patch(d):
        d["write"]["insert"]["steps"][3]["bind"] = "new.title"

    with pytest.raises(DSLError, match="path column"):
        _project_with(patch, view="cle_materials.yaml")


def test_read_instruction_not_allowed_in_write():
    def patch(d):
        d["write"]["update"]["steps"].append({"op": "extract_rows", "ref": "koan.grades.rows", "into": "x"})

    with pytest.raises(DSLError, match="read instruction"):
        _project_with(patch)


def test_production_gate_requires_explicit_flag():
    with pytest.raises(DSLError, match="production gate"):
        _project_with(flow_patch=lambda d: d["policy"].pop("production_enabled"))


def test_flow_sql_must_produce_key_and_managed():
    def patch(d):
        d["mapping"]["sql"] = "SELECT student_id, :course_id AS course_id FROM cle_grades"
        d.pop("holds", None)

    with pytest.raises(DSLError, match="must output"):
        _project_with(flow_patch=patch)


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM cle_grades",
        "ATTACH DATABASE 'x.db' AS x",
        "PRAGMA table_info(cle_grades)",
        "SELECT student_id, :course_id AS course_id, '1' AS grade FROM cle_grades; DROP TABLE cle_grades",
        "SELECT student_id, :course_id AS course_id, randomblob(4) AS grade FROM cle_grades",
        "SELECT student_id, :course_id AS course_id, load_extension('x') AS grade FROM cle_grades",
    ],
)
def test_flow_sql_side_effects_rejected(sql):
    def patch(d):
        d["mapping"]["sql"] = sql

    with pytest.raises(DSLError):
        _project_with(flow_patch=patch)


def test_flow_key_must_equal_target_pk():
    with pytest.raises(DSLError, match="primary key"):
        _project_with(flow_patch=lambda d: d["mapping"].update(key=["student_id"]))


def test_insert_policy_requires_capability():
    with pytest.raises(DSLError, match="no 'insert' capability"):
        _project_with(flow_patch=lambda d: d["policy"].update(insert="approve"))


def test_locator_needs_exactly_one_selector():
    m = yaml.safe_load((MOCK_SELECTORS / "koan.yaml").read_text(encoding="utf-8"))
    m["locators"]["koan.grades.save_draft"]["css"] = "button"
    with pytest.raises(DSLError, match="exactly one"):
        parse_manifest(m)
