"""The core must not know any concrete application."""
import re

from conftest import ROOT

FORBIDDEN = re.compile(r"\bcle\b|cle_|\bkoan|238207|osaka|gradebook|lecture|\bgrades?\b|student|gakuno|hyoka|"
                       r"[぀-ヿ一-鿿]", re.I)  # no application name nor Japanese literal in the core


def test_core_has_no_application_specific_names():
    hits = []
    for p in (ROOT / "src" / "dejima").rglob("*"):
        if p.is_file() and p.suffix in (".py", ".j2"):
            for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
                if FORBIDDEN.search(line):
                    hits.append(f"{p.relative_to(ROOT)}:{i}: {line.strip()}")
    assert hits == []
