"""Runs the script in .github/workflows/auto-merge.yml with `gh` replaced.

It decides which strangers' pull requests merge unattended, so what it arms is
pinned here: the changed file names arrive through its own jq filters.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

WORKFLOW = Path(__file__).parent.parent / ".github" / "workflows" / "auto-merge.yml"
BASH = shutil.which("bash")

# System32's bash is WSL, which sees neither these paths nor this environment.
pytestmark = pytest.mark.skipif(
    not BASH or "system32" in BASH.lower() or not shutil.which("jq"),
    reason="needs bash and jq",
)

STUBS = """
gh() {
  echo "$*" >> calls
  case "$*" in
    "pr merge"* | "api graphql"*) return 0 ;;
    */files*) jq -rb "${@: -1}" <<< "$FILES" ;;
    *) jq -rb "${@: -1}" <<< "$PULL" ;;
  esac
}
python() { return 0; } # the author has starred
"""


def _arms(tmp_path: Path, *files: str, base: str = "main") -> bool:
    """Whether the workflow switches auto-merge on for these changed files."""
    script = WORKFLOW.read_text(encoding="utf-8").split("        run: |\n", 1)[1]
    (tmp_path / "run.sh").write_bytes((STUBS + textwrap.dedent(script)).encode())
    env = {
        "REPO": "o/r",
        "PR": "7",
        "HEAD_SHA": "abc",
        "LABELS": "",
        "AUTHOR": "someone",
        "ARMED_BY_QUERY": "query",
        "GITHUB_STEP_SUMMARY": "summary",
        "FILES": json.dumps([{"filename": name} for name in files]),
        "PULL": json.dumps({"head": {"sha": "abc"}, "base": {"ref": base}}),
    }
    subprocess.run(
        [BASH, "run.sh"], cwd=tmp_path, env=os.environ | env, check=True, timeout=60
    )
    return "--auto --squash" in (tmp_path / "calls").read_text(encoding="utf-8")


def test_a_change_to_the_list_alone_is_armed(tmp_path: Path):
    assert _arms(tmp_path, "README.md")


@pytest.mark.parametrize(
    "name",
    [
        ".github/workflows/lint.yml",
        "docs/README.md",
        "README.md\nREADME.md",
        "README.md\n",
        "\n",
        '"README.md"',
    ],
)
def test_any_other_file_name_is_not_armed(tmp_path: Path, name: str):
    """A newline in a name once read as two allowed names, or as none."""
    assert not _arms(tmp_path, "README.md", name)


def test_a_pull_request_moved_off_main_is_not_armed(tmp_path: Path):
    """The event said main, but its author can change the base right after."""
    assert not _arms(tmp_path, "README.md", base="submission/issue-1")
