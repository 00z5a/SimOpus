"""Container lifetime must be independent of signal forwarding by the CLI."""

import os
import subprocess
from pathlib import Path

import pytest
from perfctl import worker

IMAGE = "fixture@sha256:" + "e" * 64


@pytest.mark.parametrize("runtime", ["docker", "podman"])
def test_workers_use_distinct_container_names_for_every_launch(tmp_path, runtime):
    commands = [
        worker.command(
            tmp_path, tmp_path / "scratch", dict(image=IMAGE, runtime=runtime), args
        )[0]
        for args in (["-m", "simopus"], ["-m", "simopus"], ["bridge.py"])
    ]
    names = {next(x for x in cmd if x.startswith("--name=")) for cmd in commands}
    assert len(names) == 3 and all(n.startswith("--name=simopus-col-") for n in names)
    assert all("--label=io.simopus.collection=ci" in cmd for cmd in commands)


def test_cancel_forces_removal_even_when_the_container_ignores_term(
    tmp_path, monkeypatch
):
    # Simulate a runtime whose service outlives the client and ignores TERM.
    runtime = tmp_path / "docker"
    runtime.write_text("""#!/bin/sh
set -eu
case "$1" in
  run)
    trap '' TERM
    echo "$2" > "$RUNTIME/name"
    touch "$RUNTIME/alive" "$RUNTIME/cancel.json"
    while test -e "$RUNTIME/alive"; do sleep .05; done
    exit 137 ;;
  rm)
    test "$2" = --force
    test "--name=$3" = "$(cat "$RUNTIME/name")"
    rm -f "$RUNTIME/alive"
    touch "$RUNTIME/removed" ;;
  *) exit 1 ;;
esac
""")
    runtime.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("RUNTIME", str(tmp_path))
    cmd, env = worker.command(
        tmp_path, tmp_path, dict(image=IMAGE, runtime="docker"), ["-m", "simopus"]
    )
    assert any(x.startswith("--name=") for x in cmd)
    assert worker.collect(cmd, env, tmp_path, tmp_path, 30) != 0
    assert (tmp_path / "removed").exists() and not (tmp_path / "alive").exists()


@pytest.mark.parametrize("role", ["builder", "merger"])
def test_sandbox_disposes_of_its_root_and_expires_inside_the_container(
    tmp_path, monkeypatch, role
):
    from perfctl import containers

    commands = []

    def run(cmd, **kwargs):
        commands.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setenv("SIMOPUS_COLLECTION_TIMEOUT", "300")
    containers.sandbox({"image": IMAGE, "environment": str(tmp_path)}, role)
    (cmd, kwargs), (cleanup, _) = commands
    assert cmd[0:2] == ["docker", "run"] and "--network=none" in cmd
    assert "--read-only" in cmd and "--cap-drop=ALL" in cmd
    assert "--security-opt=no-new-privileges" in cmd
    assert all(cmd[i + 1].endswith(":ro") for i, x in enumerate(cmd) if x == "-v")
    assert any(x.startswith("--tmpfs=/tmp:") for x in cmd)
    assert 0 < int(cmd[cmd.index("KILL") + 1]) < kwargs["timeout"] < 300
    assert cleanup == ["docker", "rm", "--force", cmd[2].split("=", 1)[1]]
    assert role in cmd and Path(cmd[-1]).name == "builder.json"


@pytest.mark.parametrize("args", [["-m", "simopus"], ["bridge.py"]])
def test_direct_limits_are_applied_to_both_steps(tmp_path, args):
    limits = dict(cpus=3, pids=128, memory="6g", tmpfs="2g")
    meta = dict(
        image=IMAGE,
        backend="direct",
        runtime="docker",
        limits=limits,
        devices=["/dev/kfd", "/dev/dri/renderD128"],
    )
    cmd, _ = worker.command(tmp_path, tmp_path / "work", meta, args)
    assert {
        "--read-only",
        "--pids-limit=128",
        "--cpus=3",
        "--memory=6g",
        "--tmpfs=/tmp:rw,exec,nosuid,nodev,size=2g,mode=1777",
    } <= set(cmd)


@pytest.mark.parametrize(
    "bad",
    [
        {"minutes": 0},
        {"minutes": True},
        {"limits": {"cpus": False}},
        {"limits": {"memory": "0"}},
        {"limits": {"tmpfs": "1g,dev"}},
        {"limits": {"pids": -1}},
        {"limits": {"unused": 1}},
    ],
)
def test_direct_limit_policy_fails_closed(bad):
    with pytest.raises(ValueError):
        worker.container_options(dict(backend="direct", **bad), measuring=True)


def test_direct_wall_time_removes_an_unresponsive_container(tmp_path, monkeypatch):
    runtime = tmp_path / "docker"
    runtime.write_text("""#!/bin/sh
set -eu
if [ "$1" = rm ]; then
    test "$2" = --force
    echo "$3" > "$RUNTIME/removed"
    exit 0
fi
trap '' TERM
sleep 5
""")
    runtime.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("RUNTIME", str(tmp_path))
    cmd, env = worker.command(
        tmp_path, tmp_path, dict(image=IMAGE, runtime="docker"), ["-m", "simopus"]
    )
    assert worker.collect(cmd, env, tmp_path, tmp_path, seconds=0.1) == 124
    assert (tmp_path / "removed").read_text().strip() == cmd[2].split("=", 1)[1]
