"""Name each disposable container and clean it up independently of its CLI."""

import os
import re
import subprocess
import uuid
from contextlib import contextmanager
from pathlib import Path

from .build import IMAGE
from .common import require


def identity(role):
    return [
        f"--name=simopus-col-{role}-{uuid.uuid4().hex}",
        "--label=io.simopus.collection=ci",
    ]


@contextmanager
def managed(cmd, env=None):
    """Force removal before releasing a worker lock or inspecting its output."""
    cleanup = None
    # A command can have a NUMA prefix or a Podman cgroup manager option.
    for i, arg in enumerate(cmd):
        if arg not in ("docker", "podman"):
            continue
        start = i + 1
        if cmd[start] == "--cgroup-manager=cgroupfs":
            start += 1
        if cmd[start] != "run":
            continue
        container = cmd[start + 1].removeprefix("--name=")
        require(
            re.fullmatch("simopus-col-[a-z]+-[0-9a-f]{32}", container),
            "invalid container name",
        )
        cleanup = [*cmd[i:start], "rm", "--force"]
        if arg == "podman":
            cleanup.append("--ignore")
        cleanup.append(container)
        break

    try:
        yield
    finally:
        if cleanup:
            subprocess.run(
                cleanup,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                timeout=30,
                check=True,
            )


def resource_limits(settings, *, batch=False):
    """Slurm enforces CPUs and memory in the inherited allocation cgroup."""
    limits = settings.get("limits", {})
    require(
        isinstance(limits, dict)
        and limits.keys() <= {"tmpfs", "pids", "cpus", "memory"},
        "invalid container limits",
    )
    options = ["--read-only"]
    if settings.get("runtime") == "podman":
        options.append("--read-only-tmpfs=false")

    def size(key, default):
        value = limits.get(key, default)
        require(
            isinstance(value, str) and re.fullmatch("[1-9][0-9]*[kmgKMG]", value),
            f"invalid {key} limit",
        )
        return value

    options.append(
        f"--tmpfs=/tmp:rw,exec,nosuid,nodev,size={size('tmpfs', '12g')},mode=1777"
    )
    if batch:
        require(limits.keys() <= {"tmpfs"}, "use scheduler limits for batch jobs")
        return options
    cpus, pids = limits.get("cpus", 8), limits.get("pids", 1024)
    require(
        type(cpus) is int and cpus > 0 and type(pids) is int and pids > 0,
        "invalid CPU or process limit",
    )
    memory = size("memory", "32g")
    return [
        *options,
        f"--cpus={cpus}",
        f"--memory={memory}",
        f"--memory-swap={memory}",
        f"--pids-limit={pids}",
    ]


def sandbox(settings, role):
    """Example offline Docker command for isolation.builder and isolation.merger."""
    image = settings["image"]
    require(re.fullmatch(IMAGE, image), "pin image by digest")
    environment = Path(settings["environment"]).resolve(strict=True)
    release = Path(__file__).resolve().parents[1]
    timeout = int(os.environ["SIMOPUS_COLLECTION_TIMEOUT"])
    require(timeout > 60, "allow time for container cleanup")
    require(os.getuid() != 0, "run the sandbox as a non-root user")
    cmd = [
        "docker",
        "run",
        *identity(role),
        "--rm",
        "-i",
        "--pull=never",
        "--network=none",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        *resource_limits(settings),
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        "-v",
        f"{environment}:/builder:ro",
        "-v",
        f"{release}:/code:ro",
        "-e",
        "PATH=/builder/bin:/usr/bin:/bin",
        "-e",
        "HOME=/tmp",
        "-e",
        "UV_OFFLINE=1",
        "-e",
        "HF_HUB_OFFLINE=1",
        "-w",
        "/tmp",
        # PID 1 enforces the inner deadline even after the outer client dies.
        "--entrypoint",
        "/usr/bin/timeout",
        image,
        "--signal",
        "KILL",
        str(timeout - 60),
        "/builder/bin/python",
        "-IB",
        "/code/simopus-collection-daemon",
        "site",
        role,
        "/builder/builder.json",
    ]
    with managed(cmd):
        subprocess.run(cmd, check=True, timeout=timeout - 35)
