"""XSS fuzz of the markdown renderer (static/md.js) via node. Includes a self-test: the same fuzz MUST fail against a renderer that skips escaping,
otherwise the fuzz proves nothing."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed (a skip is not a pass)")


def run(md_path: Path):
    return subprocess.run(["node", str(ROOT / "tests" / "md_xss_fuzz.js")], capture_output=True, text=True, timeout=120,
                          env={**os.environ, "MD_PATH": str(md_path)})


def test_renderer_survives_30000_hostile_inputs():
    r = run(ROOT / "static" / "md.js")
    assert r.returncode == 0, r.stdout[-800:]
    assert "0 violations" in r.stdout


def test_fuzz_detects_a_broken_renderer(tmp_path):
    broken = (ROOT / "static" / "md.js").read_text().replace(".replace(/</g, '&lt;')", "")
    assert broken != (ROOT / "static" / "md.js").read_text(), "patch did not apply"
    p = tmp_path / "md_broken.js"
    p.write_text(broken)
    r = run(p)
    assert r.returncode == 1 and "FAIL" in r.stdout
