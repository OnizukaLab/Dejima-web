import shutil
import sys
from pathlib import Path

import pytest
import yaml

sys.dont_write_bytecode = True  # keep __pycache__ out of the shared folder

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests" / "fixtures"))

from dejima.adapter import Context  # noqa: E402
from dejima.compiler import compile_project  # noqa: E402
from dejima.dsl import load_project  # noqa: E402
from dejima.executor import apply_plan  # noqa: E402
from dejima.planner import make_plan  # noqa: E402
from dejima.store import Store  # noqa: E402

REAL_CONFIGS = ROOT / "configs"  # the real definitions (CLE/KOAN as surveyed)
# concept definitions from the initial design (1 file = 1 CLE item, simple KOAN) + their mock manifests:
# kept as the write-path example
CONFIGS = ROOT / "tests" / "fixtures" / "concept"
MOCK_SELECTORS = CONFIGS / "mock_selectors"
FICTIONAL = ROOT / "tests" / "fixtures" / "fictional"


class Workspace:
    """A temporary copy of a config dir + private state dir + generated adapters."""

    def __init__(self, tmp: Path, config_src: Path, selectors: Path | None, params: dict):
        self.tmp = tmp
        self.cfg = tmp / "cfg"
        shutil.copytree(config_src, self.cfg)
        # selectors inside the copied config dir are used from the copy (so tests may edit them)
        if selectors is not None and Path(selectors).is_relative_to(config_src):
            selectors = self.cfg / Path(selectors).relative_to(config_src)
        self.selectors = selectors
        self.gen = tmp / "generated"
        self.home = tmp / "home"
        self.home.mkdir()
        self.store = Store(self.home)
        self.params = dict(params)
        self.fault_injection = {}
        self.ivm = "algebraic"  # maintenance method of derived views / flow mappings (design §7.3a)
        self.reload()

    def reload(self):
        self.proj = load_project(self.cfg, self.selectors)
        compile_project(self.proj, self.gen)
        return self.proj

    def ctx(self, **kw) -> Context:
        kw.setdefault("ivm", self.ivm)
        return Context(params=self.params, bindings=self.store, state_dir=self.home, timeout_ms=4000,
                       fault_injection=self.fault_injection, **kw)

    def plan(self, flow: str, adopt: bool = False) -> dict:
        with self.ctx() as c:
            return make_plan(self.proj, flow, self.store, self.gen, c, adopt=adopt)

    def apply(self, plan: dict, approve: str | None = "auto") -> dict:
        if approve == "auto":
            approve = plan["plan_hash"][:8]
        return apply_plan(self.proj, self.store, self.gen, self.ctx(), plan["plan_id"], approve)

    def edit_yaml(self, rel: str, fn):
        p = self.cfg / rel
        data = yaml.safe_load(p.read_text(encoding="utf-8"))
        fn(data)
        p.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
        self.reload()


@pytest.fixture
def make_ws(tmp_path, monkeypatch):
    monkeypatch.setenv("DEJIMA_HOME", str(tmp_path / "home_env"))
    created = []

    def _make(config_src=CONFIGS, selectors=MOCK_SELECTORS, params=None):
        ws = Workspace(tmp_path / f"ws{len(created)}", config_src, selectors, params or {})
        created.append(ws)
        return ws

    yield _make
    for ws in created:
        ws.store.close()


@pytest.fixture(autouse=True)
def _no_real_credentials(monkeypatch):
    """Tests never read the user's OS credential store (a mock sign-in form must not receive a real secret)."""
    import dejima.cli

    monkeypatch.setattr(dejima.cli, "_credential_store", lambda: None)
