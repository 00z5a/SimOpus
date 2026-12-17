"""Hand tested code to an isolated environment and read only its answer.

Building, planning and merging execute the SimOpus revision under test. None
of that runs in the Daemon process. The administrator supplies a local command
that runs without credentials or network access. The Daemon sends one header
and files on standard input and receives one header and at most one file on
standard output.
"""

import os
import subprocess
import tempfile
from contextlib import contextmanager

from perfctl.common import encode, require
from perfctl.delivery import header

TIMEOUT = 1800


class Unavailable(OSError):
    """The environment did not answer. The same request can be sent again."""


def command(isolation, entry):
    require(isinstance(isolation, dict), "no isolated environment is configured")
    argv = isolation.get(entry)
    require(argv, f"no isolated {entry} is configured")
    # No token, agent socket or user configuration crosses into a local command.
    return list(argv), dict(
        PATH=os.environ["PATH"],
        SIMOPUS_COLLECTION_TIMEOUT=str(isolation.get("timeout", TIMEOUT)),
        HOME="/nonexistent",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_ALLOW_PROTOCOL="file",
        UV_OFFLINE="1",
        HF_HUB_OFFLINE="1",
        PYTHONDONTWRITEBYTECODE="1",
    )


@contextmanager
def exchange(isolation, entry, message, files):
    """Yield the reply header and the stream positioned at the bytes after it."""
    cmd, env = command(isolation, entry)
    with (
        tempfile.TemporaryFile() as stdin,
        tempfile.TemporaryFile() as reply,
        tempfile.TemporaryFile() as errors,
    ):
        stdin.write(encode(message))
        for path in files:
            with path.open("rb") as source:
                while block := source.read(1 << 20):
                    stdin.write(block)
        stdin.seek(0)
        try:
            subprocess.run(
                cmd,
                stdin=stdin,
                stdout=reply,
                stderr=errors,
                env=env,
                timeout=isolation.get("timeout", TIMEOUT),
                check=True,
            )
        except (OSError, subprocess.SubprocessError) as error:
            errors.seek(0)
            tail = errors.read()[-800:].decode(errors="replace").strip()
            raise Unavailable(
                f"isolated {entry} unavailable ({type(error).__name__})"
                + (": " + tail.splitlines()[-1] if tail else "")
            ) from error
        reply.seek(0)
        try:
            answer = header(reply)
        except ValueError as error:
            raise Unavailable(f"isolated {entry} sent no answer") from error
        yield answer, reply
