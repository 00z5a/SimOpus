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


def test_installed_site_refuses_the_offline_scheduler(tmp_path):
    import json

    command = Path(__file__).resolve().parents[1] / "simopus-collection-daemon"
    settings = tmp_path / "site.json"
    settings.write_text(json.dumps(dict(root=str(tmp_path), backend="manual")))
    result = subprocess.run(
        [command, "site", "prime-models", settings], text=True, capture_output=True
    )
    assert result.returncode != 0 and "unknown scheduler" in result.stderr


def test_installation_notes_explain_socket_and_ref_trust():
    notes = (Path(__file__).resolve().parents[1] / "README.md").read_text()
    for phrase in (
        "every request",
        "advisory",
        "branch or tag",
        "fork",
        "pull request",
        "approval",
    ):
        assert phrase in " ".join(notes.split())


def test_production_worker_cannot_construct_an_offline_command(tmp_path):
    from offline import container_command

    with pytest.raises(ValueError, match="container image required"):
        container_command(tmp_path, tmp_path, {"backend": "manual", "image": None}, [])
