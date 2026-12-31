"""Extra coverage for scripts/accept (the locked AT-1.3 covers the main cases)."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

ACCEPT = Path(__file__).resolve().parents[2] / "scripts" / "accept"
ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.test",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.test",
}


def git(repo, *args):
    subprocess.run(
        ["git", *args], cwd=repo, env={**os.environ, **ENV}, check=True, capture_output=True
    )


def accept_in(repo, source):
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    f = repo / "tests" / "acceptance" / "test_task_01.py"
    f.parent.mkdir(parents=True)
    f.write_text(source)
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "lock")
    git(repo, "tag", "accept-01")
    return subprocess.run(
        [sys.executable, str(ACCEPT), "1"],
        check=False,
        cwd=repo,
        env={**os.environ, "KB_ACCEPT_PYTHON": sys.executable},
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize(
    "marker",
    [
        "@pytest.mark.xfail",
        "@pytest.mark.xfail(strict=False)",
        "@pytest.mark.xfail(strict=True)",
    ],
)
def test_any_xfail_marker_fails_even_when_the_test_passes(tmp_path, marker):
    result = accept_in(
        tmp_path / "r", f"import pytest\n{marker}\ndef test_AT_1_1_x():\n    assert True\n"
    )
    assert result.returncode != 0, result.stdout
    assert "xfail" in result.stdout
