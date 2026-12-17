"""Check the offline Windows kit instructions and the public reporting path."""

import re
from html import unescape
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
GUIDE = ROOT / "docs/release/windows/START-HERE.html"
REPO = "https://github.com/pnmcguire480/cairntir"


def test_guide_works_without_the_windows_launcher() -> None:
    html = GUIDE.read_text(encoding="utf-8")
    command = re.search(r'<pre id="cmd">(.*?)</pre>', html, re.DOTALL)
    assert command
    steps = unescape(command[1])
    assert "python -I -m venv .venv" in steps
    assert "py -" not in steps
    assert steps.index("sys.version_info") < steps.index("-m venv") < steps.index("-m pip")
    assert "3.11" in html and "3.12" in html and "3.13" in html
    assert r".\.venv\Scripts\python.exe -m pip" in steps
    assert steps.index("CAIRNTIR_HOME") < steps.index("cairntir.exe version")


def test_feedback_links_and_optional_details() -> None:
    for page in ("README.md", "CONTRIBUTING.md", "docs/how-to-use.md", "ALPHA.md", GUIDE):
        text = (ROOT / page).read_text(encoding="utf-8")
        assert f"{REPO}/issues/new/choose" in text, page
        assert f"{REPO}/security/policy" in text or "[SECURITY.md](SECURITY.md)" in text, page
    for name in ("bug_report", "feature_request"):
        path = ROOT / ".github/ISSUE_TEMPLATE" / f"{name}.yml"
        items = yaml.safe_load(path.read_text(encoding="utf-8"))["body"]
        assert f"{REPO}/security/policy" in items[0]["attributes"]["value"]
        required = [item for item in items if item.get("validations", {}).get("required")]
        assert len(required) == 1 and required[0]["type"] == "textarea"
