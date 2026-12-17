"""Run the installed commands without the repository or an import path."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    "arguments",
    [[], ["site"], ["site", "work"], ["site", "builder"], ["site", "merger"]],
)
def test_standalone_entry_point(tmp_path, arguments):
    source = Path(__file__).resolve().parents[1]
    release = tmp_path / "installed"
    release.mkdir()
    for package in ("perfctl", "simopus_collection_daemon"):
        shutil.copytree(
            source / package,
            release / package,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
    command = "simopus-collection-daemon"
    shutil.copy2(source / command, release / command)
    (tmp_path / "perfctl.py").write_text("raise AssertionError('unsafe import')")
    (tmp_path / "simopus_collection_daemon.py").write_text(
        "raise AssertionError('unsafe import')"
    )
    result = subprocess.run(
        [command, *arguments, "--help"],
        check=True,
        cwd=tmp_path,
        env={
            "PATH": str(release) + os.pathsep + os.environ["PATH"],
            "PYTHONPATH": str(tmp_path),
        },
        capture_output=True,
        text=True,
    )
    assert (
        "work" if arguments == ["site"] else arguments[-1] if arguments else "submit"
    ) in result.stdout
    assert not list(release.rglob("*.pyc"))
