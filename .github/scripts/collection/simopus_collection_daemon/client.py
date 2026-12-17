"""Collection Client: turn a workflow job's or an operator's command into requests.

The Client keeps no state. Interrupted, the same command is simply run again.
"""

import hashlib
import json
import os
import shutil
import socket
import sys
import tempfile
import time
from pathlib import Path

from perfctl.common import digest, encode, require

# Exit statuses of `wait`, which a workflow turns into job results.
READY, ATTENTION, CANCELLED, WAITING = 0, 1, 2, 75
FINAL = {
    "READY": READY,
    "DELIVERED": READY,
    "NEEDS_ATTENTION": ATTENTION,
    "CANCELLED": CANCELLED,
}
SUMMARY = (
    ("Accepted", ("ACCEPTED",)),
    ("Running", ("RUNNING", "STAGED", "SEALED")),
    ("Queued", ("QUEUED", "WAITING_FOR_SLOT")),
    ("Pending", ("PENDING", "INTENT")),
    ("Unknown", ("UNKNOWN",)),
    ("Failed", ("NEEDS_ATTENTION",)),
    ("Cancelled", ("CANCELLED",)),
)


class Refused(Exception):
    """The Daemon answered and said no."""


class Unreachable(Exception):
    """No Daemon answered on the socket. It may be restarting."""


def in_actions(environ=os.environ):
    return environ.get("GITHUB_ACTIONS") == "true"


def call(path, message, sink=None):
    """One connection: a JSON request, a JSON answer, then optionally one file."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            # Admission pins the source over the network, which can take minutes.
            # Everything else answers at once. A Daemon that hangs is unreachable.
            sock.settimeout(900 if message.get("op") == "submit" else 120)
            sock.connect(str(path))
            sock.sendall(encode(dict(message, operator=not in_actions())))
            sock.shutdown(socket.SHUT_WR)
            with sock.makefile("rb") as stream:
                line = stream.readline()
                if not line.endswith(b"\n"):
                    raise Unreachable("the Daemon closed the connection")
                answer = json.loads(line)
                if not answer.pop("ok", False):
                    raise Refused(answer.get("error", "refused"))
                if sink is not None:
                    shutil.copyfileobj(stream, sink)
                return answer
    except (ConnectionError, FileNotFoundError, PermissionError, TimeoutError) as error:
        if in_actions():
            raise Unreachable("cannot reach the Daemon") from error
        raise Unreachable(f"cannot reach the Daemon at {path}: {error}") from error


def origin(environ=os.environ):
    """Where a submission came from, when a workflow job runs the Client."""
    if not in_actions(environ):
        return None
    found = {
        key: environ.get("GITHUB_" + key.upper())
        for key in (
            "repository",
            "repository_id",
            "run_id",
            "run_attempt",
            "ref",
            "sha",
            "actor",
            "workflow",
        )
    }
    return {key: value for key, value in found.items() if value}


def plain(value):
    """Text from a site or from tested code, made safe to print in a workflow job.

    A runner executes an output line that starts with `::` as a workflow
    command. Such text is data. It stays on the line it is printed on, and it
    cannot close the code block of a job summary.
    """
    return " ".join(str(value).replace("`", "'").split())


def summary(status):
    """The progress block a waiting job prints."""
    counts = status["counts"]
    lines = [
        f"Request        {status['request']}",
        f"Status         {status['status']}",
    ]
    if status.get("detail") and not in_actions():
        lines.append(f"Detail         {plain(status['detail'])}")
    lines += ["", f"Tasks          {len(status['tasks']):>4}"]
    for label, states in SUMMARY:
        count = sum(counts.get(state, 0) for state in states)
        if count or label in ("Accepted", "Running", "Queued", "Failed"):
            lines.append(f"{label:<15}{count:>4}")
    if status.get("alerts"):
        lines.append(f"{'Alerts':<15}{status['alerts']:>4}")
    return "\n".join(lines)


def operator_hint(request):
    return f"On the daemon host, run simopus-collection-daemon failures {request}."


def describe(failures):
    """Every field an operator needs to find the failed job."""
    lines = []
    for item in failures:
        item = {key: plain(value) for key, value in item.items() if value is not None}
        if in_actions():
            if "task" in item:
                lines.append(
                    f"Task {item['task']} of {item['request']} is {item['status']} "
                    f"at site {item.get('site')} (attempt {item.get('attempt')})."
                )
            lines.append(operator_hint(item["request"]))
            continue
        if "task" not in item:
            lines.append(f"Request {item['request']}: {item.get('reason')}")
            continue
        lines.append(
            f"Task {item['task']} of {item['request']} is {item['status']}\n"
            f"  attempt   {item.get('attempt')} (number {item['attempts']}, "
            f"{item['remaining']} automatic retries left)\n"
            f"  site      {item.get('site')}\n"
            f"  node      {item.get('node') or 'chosen by the scheduler'}\n"
            f"  job       {item.get('job')}\n"
            f"  reason    {item.get('reason')}\n"
            f"  logs      {item.get('logs')}\n"
            f"  next      {item['action']}"
        )
    return "\n".join(lines)


def github(name, text):
    """Append to a file GitHub Actions reads, when a job runs the Client."""
    target = os.environ.get(name)
    if target:
        with open(target, "a", encoding="utf-8") as stream:
            stream.write(text + "\n")


def wait(
    path,
    request,
    *,
    timeout=None,
    interval=30,
    heartbeat=600,
    grace=600,
    out=sys.stdout,
):
    """Poll until the request is ready, needs a person, or was cancelled."""
    started = time.monotonic()
    deadline = None if timeout is None else started + timeout
    shown, last, code = None, 0.0, WAITING
    status = None
    while True:
        try:
            status = call(path, dict(op="status", request=request))
        except Unreachable as error:
            # A restarting Daemon must not fail a job that only waits. A Daemon
            # that never answered at all is a wrong socket or a missing
            # service, and waiting days for it would only hide that.
            if status is None and time.monotonic() - started >= grace:
                raise
            if shown != "unreachable":
                print(f"{error}. Still waiting.", file=out, flush=True)
                shown = "unreachable"
        else:
            text = summary(status)
            now = time.monotonic()
            if text != shown or now - last >= heartbeat:
                print(text + "\n", file=out, flush=True)
                shown, last = text, now
            if status["status"] in FINAL:
                code = FINAL[status["status"]]
                break
        if deadline is not None and time.monotonic() >= deadline:
            break
        time.sleep(interval)
    state = status["status"] if code != WAITING and status else "RUNNING"
    github("GITHUB_OUTPUT", f"status={state}")
    report = f"### Collection `{request}`: {state}\n"
    if code == ATTENTION:
        found = call(path, dict(op="failures", request=request))["failures"]
        text = describe(found)
        print(text, file=out, flush=True)
        report += "\n```text\n" + text + "\n```\n"
    elif code == WAITING:
        print("The collection is still running. Wait again to continue.", file=out)
    github("GITHUB_STEP_SUMMARY", report)
    return code


def fetch(path, request, output):
    """Copy the deliverables into a new directory, checking size and SHA-256.

    The files appear under `output` only when all of them arrived intact, so an
    interrupted fetch is simply run again.
    """
    output = Path(output).resolve()
    manifest = call(path, dict(op="manifest", request=request))

    def intact(folder):
        return all(
            (file := folder.joinpath(*entry["name"].split("/"))).is_file()
            and file.stat().st_size == entry["size"]
            and digest(file) == entry["digest"]
            for entry in manifest["files"]
        )

    if output.exists() and any(output.iterdir()):
        # The same command run again after it had finished changes nothing.
        require(intact(output), "choose a new or empty output directory")
        return manifest
    output.parent.mkdir(parents=True, exist_ok=True)
    # A directory of this call's own. Nothing else is ever removed.
    partial = Path(
        tempfile.mkdtemp(prefix=output.name + ".", suffix=".partial", dir=output.parent)
    )
    try:
        for entry in manifest["files"]:
            parts = entry["name"].split("/")
            require(
                all(part and part not in (".", "..") for part in parts),
                "invalid result name",
            )
            dest = partial.joinpath(*parts)
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("xb") as sink:
                call(path, dict(op="fetch", request=request, file=entry["name"]), sink)
                sink.flush()
                os.fsync(sink.fileno())
        if not intact(partial):
            # The Daemon's own copy is damaged. It can build the result again.
            call(path, dict(op="rebuild", request=request))
            raise ValueError(
                "a result file arrived incomplete or changed. The Daemon is "
                "rebuilding the result. Wait for the request and fetch again."
            )
        if output.exists():
            output.rmdir()
        partial.rename(output)
    finally:
        shutil.rmtree(partial, ignore_errors=True)
    return manifest


def derived_request(params, output):
    """Name a `collect` request by what was asked, so the same command resumes it."""
    key = encode([params, str(Path(output).resolve())])
    return "c" + hashlib.sha256(key).hexdigest()[:24]
