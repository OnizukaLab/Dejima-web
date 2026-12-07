"""CLI smoke tests on the real configs (no network, no real systems)."""
import json

from conftest import CONFIGS, FICTIONAL, ROOT

from dejima.cli import main


def test_validate_and_compile_real_configs(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("DEJIMA_HOME", str(tmp_path / "home"))
    assert main(["--config", str(CONFIGS), "validate"]) == 0
    out = capsys.readouterr().out
    assert "fs_materials     executable" in out and out.count("read BLOCKED") == 3
    assert main(["--config", str(CONFIGS), "--generated", str(tmp_path / "g"), "compile"]) == 0


def test_blocked_view_pull_refuses(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("DEJIMA_HOME", str(tmp_path / "home"))
    main(["--config", str(CONFIGS), "--generated", str(tmp_path / "g"), "compile"])
    rc = main(["--config", str(CONFIGS), "--generated", str(tmp_path / "g"), "pull", "--view", "koan_grades"])
    err = capsys.readouterr().err
    assert rc == 3 and "koan_grades is blocked" in err and "unresolved" in err


def test_cli_plan_apply_cycle(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("DEJIMA_HOME", str(tmp_path / "home"))
    csv, lib = tmp_path / "c.csv", tmp_path / "l.json"
    csv.write_text("isbn,title,price\n1,A,100\n", encoding="utf-8")
    lib.write_text('{"books": []}', encoding="utf-8")
    monkeypatch.setenv("DEJIMA_PARAM_CATALOG_CSV", str(csv))
    monkeypatch.setenv("DEJIMA_PARAM_LIBRARY_STORE", str(lib))
    monkeypatch.setenv("DEJIMA_PARAM_LIBRARY_ID", "L")
    base = ["--config", str(FICTIONAL), "--generated", str(tmp_path / "g")]
    assert main(base + ["compile"]) == 0
    capsys.readouterr()
    assert main(base + ["plan", "--flow", "catalog_to_library", "--json"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert main(base + ["apply", "--plan", plan["plan_id"]]) == 3  # no approval
    assert json.loads(lib.read_text())["books"] == []
    assert main(base + ["apply", "--plan", plan["plan_id"], "--approve", plan["plan_hash"][:10]]) == 0
    assert len(json.loads(lib.read_text())["books"]) == 1
    assert main(base + ["verify", "--plan", plan["plan_id"]]) == 0
    assert "APPLIED" in capsys.readouterr().out


def test_schema_files_current():
    from dejima.dsl import FlowDef, ManifestDef, ViewDef

    for name, model in (("view", ViewDef), ("flow", FlowDef), ("manifest", ManifestDef)):
        p = ROOT / "schemas" / f"{name}.schema.json"
        assert json.loads(p.read_text(encoding="utf-8")) == model.model_json_schema(by_alias=True), f"regenerate {p.name}"


def _sensitive_fictional(tmp_path, monkeypatch, csv_text):
    import shutil

    import yaml

    cfg = tmp_path / "cfg"
    shutil.copytree(FICTIONAL, cfg)
    p = cfg / "views" / "library_books.yaml"
    d = yaml.safe_load(p.read_text(encoding="utf-8"))
    d["safety"] = {"sensitive": True}
    p.write_text(yaml.safe_dump(d, allow_unicode=True), encoding="utf-8")
    monkeypatch.setenv("DEJIMA_HOME", str(tmp_path / "home"))
    csv, lib = tmp_path / "c.csv", tmp_path / "l.json"
    csv.write_text(csv_text, encoding="utf-8")
    lib.write_text('{"books": []}', encoding="utf-8")
    monkeypatch.setenv("DEJIMA_PARAM_CATALOG_CSV", str(csv))
    monkeypatch.setenv("DEJIMA_PARAM_LIBRARY_STORE", str(lib))
    monkeypatch.setenv("DEJIMA_PARAM_LIBRARY_ID", "L")
    base = ["--config", str(cfg), "--generated", str(tmp_path / "g")]
    assert main(base + ["compile"]) == 0
    return base


def test_sensitive_plan_hides_values(tmp_path, capsys, monkeypatch):
    base = _sensitive_fictional(tmp_path, monkeypatch, "isbn,title,price\n90417,SecretTitle,100\n")
    capsys.readouterr()
    assert main(base + ["plan", "--flow", "catalog_to_library"]) == 0
    o = capsys.readouterr()
    assert "90417" not in o.out + o.err and "SecretTitle" not in o.out + o.err
    assert "ops: 1" in o.out and "--approve" in o.out
    log = next((tmp_path / "home" / "logs").glob("*.log")).read_text(encoding="utf-8")
    assert "90417" in log
    # --json must not bypass the boundary
    assert main(base + ["plan", "--flow", "catalog_to_library", "--json"]) == 0
    assert "90417" not in capsys.readouterr().out


def test_sensitive_errors_hide_values(tmp_path, capsys, monkeypatch):
    base = _sensitive_fictional(tmp_path, monkeypatch, "isbn,title,price\n90417,A,100\n90417,B,1\n")
    capsys.readouterr()
    assert main(base + ["plan", "--flow", "catalog_to_library"]) == 3  # duplicate key -> stop
    o = capsys.readouterr()
    assert "90417" not in o.out + o.err and "details hidden" in o.err


def test_reveal_shows_values(tmp_path, capsys, monkeypatch):
    base = _sensitive_fictional(tmp_path, monkeypatch, "isbn,title,price\n90417,SecretTitle,100\n")
    capsys.readouterr()
    assert main(["--reveal"] + base + ["plan", "--flow", "catalog_to_library"]) == 0
    assert "90417" in capsys.readouterr().out
