"""The daemon-mode workflow: what GitHub runs, re-runs and saves.

The workflow cannot run here. These tests read it as text, and run its shell
steps against a stand-in for the client.
"""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

WORKFLOW = Path(".github/workflows/collect.yml")
# Each workflow input and the client option it becomes, if any.
INPUTS = {
    "config": "--config",
    "plan": "--plan",
    "profile": "--profile",
    "simopus_revision": "--simopus-revision",
    "simopus_ref": "--simopus-ref",
    "gpu": "--gpu",
    "framework": "--framework",
    "image": "--image",
    "site": "--site",
    "routes": "--routes",
    "cpus": "--cpus",
    "mem": "--mem",
    "minutes": "--minutes",
    "retries": "--retries",
    "request": None,
    "name": None,
}
OPTIONS = {key: flag for key, flag in INPUTS.items() if flag}
SEGMENTS = ("wait", "wait-2", "wait-3")
PATTERN = "^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}$"
ARTIFACT = (
    "perfdb-${{ needs.submit.outputs.request }}"
    "-${{ github.run_id }}-${{ github.run_attempt }}"
)
# What a runner sets by itself, as far as the scripts read it.
RUNNER = {
    "GITHUB_WORKSPACE",
    "GITHUB_OUTPUT",
    "GITHUB_STEP_SUMMARY",
    "GITHUB_RUN_ID",
    "RUNNER_TEMP",
}
CLIENT = """#!/bin/sh
# Record the call, then answer as the test asks.
{ printf '%s\\0' "$@"; echo; } >> "$CALLS"
if [ "$1" = wait ] && [ -n "$ANSWER" ]; then
    echo "status=$ANSWER" >> "$GITHUB_OUTPUT"
fi
if [ "$1" = fetch ]; then
    mkdir "$3" && echo data > "$3/perfdb.sqlite" && echo '{}' > "$3/manifest.json"
fi
exit "${EXIT:-0}"
"""
runs_shell = pytest.mark.skipif(
    sys.platform != "linux" or not shutil.which("bash"),
    reason="the shell steps are written for the Linux runners",
)


def mapping(block, indent):
    """Split block-style YAML into the keys written at one indentation."""
    out, key = {}, None
    for line in block.splitlines():
        if line.startswith(" " * indent + "#"):
            continue  # A comment between two keys belongs to neither.
        match = re.fullmatch(rf" {{{indent}}}([\w-]+):(?: (.*))?", line)
        if match:
            key = match[1]
            out[key] = [match[2] or ""]
        elif key:
            out[key].append(line)
    return {key: "\n".join(lines) for key, lines in out.items()}


def steps(job, runs=False):
    """The steps of a job, each as a mapping of its keys."""
    chunks = re.split(r"\n      - ", JOBS[job]["steps"])[1:]
    found = [mapping(" " * 8 + chunk, 8) for chunk in chunks]
    return [step for step in found if "run" in step] if runs else found


def script(step):
    """The commands of a step as the runner would write them to a file."""
    style, _, body = step["run"].partition("\n")
    lines = []
    for line in body.splitlines():
        if line.strip() and not line.startswith(" " * 10):
            break  # A comment between two steps is not part of the script.
        lines.append(line[10:])
    if style == "|":
        return "\n".join(lines).rstrip() + "\n"
    return " ".join(lines) if style == ">-" else style


def declared(job, step):
    """What the workflow puts in a step's environment. Expressions are left empty."""
    found = {}
    for block in (TOP["env"], JOBS[job].get("env", ""), step.get("env", "")):
        for key, value in re.findall(r"^ +([A-Z][A-Z0-9_]*): (.*)$", block, re.M):
            found[key] = "" if "${{" in value else value.strip("'")
    return found


def condition(job):
    return " ".join(JOBS[job].get("if", "").split()).removeprefix(">- ")


TEXT = WORKFLOW.read_text()
HEADER, _, BODY = TEXT.partition("\njobs:\n")
TOP = mapping(HEADER, 0)
JOBS = {name: mapping(job, 4) for name, job in mapping(BODY, 2).items()}
SCRIPTS = {name: [script(step) for step in steps(name, runs=True)] for name in JOBS}


@pytest.fixture
def run(tmp_path):
    """Run one shell step as a runner does, with the stand-in client on the path."""
    for folder in ("bin", "work", "temp"):
        (tmp_path / folder).mkdir()
    client = tmp_path / "bin/simopus-collection-daemon"
    client.write_text(CLIENT)
    client.chmod(0o700)

    def run(job, number, **given):
        step = steps(job, runs=True)[number]
        for name in ("output", "summary", "calls"):
            (tmp_path / name).write_text("")
        (tmp_path / "step.sh").write_text(script(step))
        done = subprocess.run(
            ["bash", "--noprofile", "--norc", "-eo", "pipefail", tmp_path / "step.sh"],
            cwd=tmp_path / "work",
            env={
                "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}",
                "LANG": "en_US.UTF-8",
                "GITHUB_WORKSPACE": str(tmp_path / "work"),
                "GITHUB_OUTPUT": str(tmp_path / "output"),
                "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
                "RUNNER_TEMP": str(tmp_path / "temp"),
                "GITHUB_RUN_ID": "123",
                "GITHUB_RUN_ATTEMPT": "1",
                "CALLS": str(tmp_path / "calls"),
                "ANSWER": "",
                **declared(job, step),
                **given,
            },
            capture_output=True,
            text=True,
        )
        calls = (tmp_path / "calls").read_text().split("\0\n")[:-1]
        done.calls = [call.split("\0") for call in calls]
        done.output = (tmp_path / "output").read_text()
        done.summary = (tmp_path / "summary").read_text()
        return done

    run.root = tmp_path
    return run


def test_collect_workflow_takes_the_same_inputs_from_callers_and_the_form():
    triggers = mapping(TOP["on"], 2)
    assert set(triggers) == {"workflow_call", "workflow_dispatch"}
    call, form = (
        mapping(mapping(triggers[key], 4)["inputs"], 6)
        for key in ("workflow_call", "workflow_dispatch")
    )
    assert call == form and set(call) == set(INPUTS)
    # A dispatch form takes at most 25 inputs.
    assert len(INPUTS) <= 25
    for value in call.values():
        # What is required depends on `request`, so the first job decides it.
        assert set(mapping(value, 8)) == {"description", "type"}
        assert "\n        type: string" in value
    for key in INPUTS:
        assert (
            f"SIMOPUS_COLLECTION_IN_{key.upper()}: ${{{{ inputs.{key} }}}}"
            in JOBS["submit"]["steps"]
        )


def test_private_placement_stays_out_of_workflow_inputs_and_step_environments():
    for key in ("node", "partition", "reservation"):
        assert f"      {key}:" not in HEADER
        assert f"SIMOPUS_COLLECTION_IN_{key.upper()}" not in BODY


def test_collect_workflow_keeps_values_out_of_scripts_and_pins_actions():
    assert TOP["permissions"] == "\n  contents: read"
    assert TOP["defaults"] == "\n  run:\n    shell: bash"
    for word in ("permissions:", "shell:"):
        assert TEXT.count(word) == 1
    for word in ("secrets", "concurrency", "continue-on-error"):
        assert word not in TEXT
    assert sum(map(len, SCRIPTS.values())) == TEXT.count(" run: ")
    for name in JOBS:
        for step in steps(name, runs=True):
            commands = script(step)
            # An input is data. It reaches a script only through the environment.
            assert "${{" not in commands
            read = set(re.findall(r"\$\{?([A-Z][A-Z0-9_]*)", commands))
            assert read <= declared(name, step).keys() | RUNNER
            if commands.count("\n") > 1:
                assert commands.startswith("set -euo pipefail\n")
    uses = re.findall(r"\n +(?:- )?uses: (.*)", TEXT)
    assert len(uses) == TEXT.count("uses:") == 2
    for action in uses:
        assert re.fullmatch(r"actions/[\w-]+@[0-9a-f]{40} # v\d+\.\d+\.\d+", action)
    assert {action.split("@")[0] for action in uses} == {
        "actions/checkout",
        "actions/upload-artifact",
    }
    checkout = steps("submit")[1]
    assert checkout["with"] == (
        "\n          ref: ${{ github.sha }}"
        "\n          persist-credentials: false"
        "\n          lfs: false"
    )
    # Only a submission of a file needs the calling repository.
    assert checkout["if"] == (
        "inputs.request == '' && (inputs.config != '' || inputs.plan != '')"
    )


def test_collect_workflow_runs_short_and_waiting_jobs_on_separate_runners():
    assert list(JOBS) == ["submit", *SEGMENTS, "save"]
    limits = {}
    for name, job in JOBS.items():
        label = "collect-wait" if name in SEGMENTS else "collect-short"
        assert job["runs-on"] == f"[{label}]"
        limits[name] = int(job["timeout-minutes"])
    assert limits["submit"] <= 15 and limits["save"] <= 60
    for name in SEGMENTS:
        # Five days is the most a job may run. The client must give up first.
        assert 4 * 1440 < limits[name] <= 5 * 1440
        patience = int(
            declared(name, steps(name)[0])["SIMOPUS_COLLECTION_WAIT_SECONDS"]
        )
        assert 600 <= limits[name] * 60 - patience <= 3600
        assert '--timeout "$SIMOPUS_COLLECTION_WAIT_SECONDS"' in SCRIPTS[name][0]
    # A step limit would stop a wait after six hours.
    assert TEXT.count("timeout-minutes:") == len(JOBS)


def test_cancel_runs_only_on_the_short_runner_and_requires_explicit_dispatch():
    text = WORKFLOW.with_name("collect-cancel.yml").read_text()
    top = mapping(text, 0)
    assert set(mapping(top["on"], 2)) == {"workflow_dispatch"}
    assert top["permissions"] == "{}"
    jobs = mapping(top["jobs"], 2)
    assert set(jobs) == {"cancel"}
    job = mapping(jobs["cancel"], 4)
    assert job["runs-on"] == "[collect-short]"
    commands = script(
        mapping(job["steps"].replace("      - name:", "        name:"), 8)
    )
    assert "${{" not in commands
    assert 'simopus-collection-daemon cancel "${args[@]}"' in commands
    assert (
        'simopus-collection-daemon status -- "$SIMOPUS_COLLECTION_REQUEST"' in commands
    )


def test_collect_workflow_only_submits_waits_and_saves():
    used = re.findall(
        r"simopus-collection-daemon (\S+)", "".join(sum(SCRIPTS.values(), []))
    )
    assert used == ["submit", "status", "wait", "wait", "wait", "fetch", "confirm"]
    # Cancelling a run stops the waiting and nothing else.
    assert "always()" not in BODY and "failure()" not in BODY
    assert BODY.count("cancelled()") == 1 and "!cancelled() &&" in condition("save")
    submit, find = steps("submit")[2:]
    assert submit["if"] == "inputs.request == ''"
    assert find["if"] == "inputs.request != ''"
    for key, flag in OPTIONS.items():
        assert f'\nadd {flag} "$SIMOPUS_COLLECTION_IN_{key.upper()}"\n' in script(
            submit
        )
    assert script(submit).count("\nadd --") == len(OPTIONS)


def test_collect_workflow_names_a_request_that_survives_a_rerun():
    naming = SCRIPTS["submit"][0]
    assert "request=r$GITHUB_RUN_ID\n" in naming
    assert f"pattern='{PATTERN}'" in naming
    assert naming.index("=~ $pattern") < naming.index('>> "$GITHUB_OUTPUT"')
    assert naming.count("GITHUB_OUTPUT") == 1
    assert JOBS["submit"]["outputs"] == (
        "\n      request: ${{ steps.request.outputs.request }}"
    )
    assert steps("submit")[0]["id"] == "request"
    # The attempt changes on a re-run. It may name an artifact, never a request.
    for name in ("submit", *SEGMENTS):
        assert not re.search("attempt|run_number", "\n".join(JOBS[name].values()), re.I)
    for name in (*SEGMENTS, "save"):
        assert "submit" in JOBS[name]["needs"]
        assert (
            "SIMOPUS_COLLECTION_REQUEST: ${{ needs.submit.outputs.request }}"
            in "\n".join(JOBS[name].values())
        )


def test_collect_workflow_chains_three_waits_and_saves_a_ready_request():
    assert [JOBS[name]["needs"] for name in SEGMENTS] == [
        "submit",
        "[submit, wait]",
        "[submit, wait-2]",
    ]
    # A later segment starts only while the one before it saw the request running.
    assert [condition(name) for name in SEGMENTS] == [
        "",
        "needs.wait.outputs.status == 'RUNNING'",
        "needs.wait-2.outputs.status == 'RUNNING'",
    ]
    for name in SEGMENTS[:-1]:
        assert (
            JOBS[name]["outputs"] == "\n      status: ${{ steps.wait.outputs.status }}"
        )
        (only,) = steps(name)
        assert only["id"] == "wait"
    # Nothing follows the last segment, so nothing reads its status.
    assert "outputs" not in JOBS[SEGMENTS[-1]] and len(steps(SEGMENTS[-1])) == 1
    assert SCRIPTS["wait"] == SCRIPTS["wait-2"] != SCRIPTS["wait-3"]
    save = JOBS["save"]
    assert save["needs"] == "[submit, wait, wait-2, wait-3]"
    # Saving follows from how the jobs ended, never from a status that a runner
    # may withhold. `fetch` refuses what is not ready, so green means saved.
    assert condition("save") == (
        "!cancelled() && !contains(needs.*.result, 'failure')"
        " && !contains(needs.*.result, 'cancelled')"
    )
    # Nothing is confirmed that was not fetched and uploaded just before.
    assert not any("if" in step for name in (*SEGMENTS, "save") for step in steps(name))
    fetch, upload, confirm, summary = steps("save")
    assert fetch["id"] == "fetch" and upload["id"] == "upload"
    assert 'mktemp -d "$RUNNER_TEMP/' in script(fetch)
    # Each attempt saves under its own name: a name is taken once per run.
    assert f"\n      SIMOPUS_COLLECTION_ARTIFACT: {ARTIFACT}" in save["env"]
    assert upload["with"] == (
        "\n          name: ${{ env.SIMOPUS_COLLECTION_ARTIFACT }}"
        "\n          path: ${{ steps.fetch.outputs.dir }}"
        "\n          if-no-files-found: error"
    )
    assert confirm["env"] == (
        "\n          SIMOPUS_COLLECTION_ARTIFACT_ID: ${{ steps.upload.outputs.artifact-id }}"
        "\n          SIMOPUS_COLLECTION_ARTIFACT_URL: ${{ steps.upload.outputs.artifact-url }}"
    )
    assert script(confirm) == (
        'simopus-collection-daemon confirm --artifact "$SIMOPUS_COLLECTION_ARTIFACT"'
        ' --artifact-id "$SIMOPUS_COLLECTION_ARTIFACT_ID" --artifact-url "$SIMOPUS_COLLECTION_ARTIFACT_URL" -- "$SIMOPUS_COLLECTION_REQUEST"'
    )
    assert '>> "$GITHUB_STEP_SUMMARY"' in script(summary)


@runs_shell
@pytest.mark.parametrize(
    "given,request_id",
    [
        (dict(SIMOPUS_COLLECTION_IN_PROFILE="flash"), "r123"),
        (dict(SIMOPUS_COLLECTION_IN_PROFILE="flash", GITHUB_RUN_ATTEMPT="7"), "r123"),
        (
            dict(
                SIMOPUS_COLLECTION_IN_PROFILE="flash", SIMOPUS_COLLECTION_IN_NAME="gemm"
            ),
            "r123-gemm",
        ),
        (dict(SIMOPUS_COLLECTION_IN_CONFIG="jobs/gemm.yaml"), "r123"),
        (dict(SIMOPUS_COLLECTION_IN_PLAN="..plans/a..b.json"), "r123"),
        (
            dict(
                SIMOPUS_COLLECTION_IN_REQUEST="r99-flash",
                SIMOPUS_COLLECTION_IN_SIMOPUS_REVISION="",
            ),
            "r99-flash",
        ),
        (
            dict(
                SIMOPUS_COLLECTION_IN_REQUEST="x" * 80,
                SIMOPUS_COLLECTION_IN_NAME="unused",
                SIMOPUS_COLLECTION_IN_CONFIG="/unused",
            ),
            "x" * 80,
        ),
        (dict(), None),
        (
            dict(
                SIMOPUS_COLLECTION_IN_PROFILE="flash",
                SIMOPUS_COLLECTION_IN_SIMOPUS_REVISION="",
            ),
            None,
        ),
        (
            dict(
                SIMOPUS_COLLECTION_IN_PROFILE="flash",
                SIMOPUS_COLLECTION_IN_CONFIG="jobs/gemm.yaml",
            ),
            None,
        ),
        (
            dict(
                SIMOPUS_COLLECTION_IN_PLAN="a.json",
                SIMOPUS_COLLECTION_IN_CONFIG="jobs/gemm.yaml",
            ),
            None,
        ),
        (dict(SIMOPUS_COLLECTION_IN_CONFIG="/etc/passwd"), None),
        (dict(SIMOPUS_COLLECTION_IN_CONFIG="../gemm.yaml"), None),
        (dict(SIMOPUS_COLLECTION_IN_PLAN="plans/../../a.json"), None),
        (dict(SIMOPUS_COLLECTION_IN_PLAN="plans/.."), None),
        (
            dict(
                SIMOPUS_COLLECTION_IN_PROFILE="flash", SIMOPUS_COLLECTION_IN_NAME="a/b"
            ),
            None,
        ),
        (
            dict(
                SIMOPUS_COLLECTION_IN_PROFILE="flash", SIMOPUS_COLLECTION_IN_NAME="a b"
            ),
            None,
        ),
        (
            dict(SIMOPUS_COLLECTION_IN_PROFILE="flash", SIMOPUS_COLLECTION_IN_NAME="é"),
            None,
        ),
        (
            dict(
                SIMOPUS_COLLECTION_IN_PROFILE="flash",
                SIMOPUS_COLLECTION_IN_NAME="x" * 80,
            ),
            None,
        ),
        (dict(SIMOPUS_COLLECTION_IN_REQUEST="-r1"), None),
        (dict(SIMOPUS_COLLECTION_IN_REQUEST="r1\nstatus=READY"), None),
        (dict(SIMOPUS_COLLECTION_IN_REQUEST="r1\n"), None),
        (dict(SIMOPUS_COLLECTION_IN_REQUEST="x" * 81), None),
    ],
)
def test_collect_workflow_request_names(run, given, request_id):
    done = run(
        "submit", 0, **dict(SIMOPUS_COLLECTION_IN_SIMOPUS_REVISION="main") | given
    )
    assert done.calls == []
    if request_id:
        assert (done.returncode, done.output) == (0, f"request={request_id}\n")
    else:
        assert (done.returncode, done.output) == (1, "")
        assert done.stdout.count("::error::") == 1


@runs_shell
def test_collect_workflow_submits_only_what_was_given(run):
    done = run(
        "submit",
        1,
        SIMOPUS_COLLECTION_REQUEST="r123",
        SIMOPUS_COLLECTION_IN_PROFILE="flash",
        SIMOPUS_COLLECTION_IN_SIMOPUS_REVISION="main",
    )
    assert done.returncode == 0 and done.calls == [
        ["submit", "--request", "r123", "--profile", "flash"]
        + ["--simopus-revision", "main"]
    ]
    # Whatever an input holds, it stays one argument.
    hostile = "$(touch x) `touch x`; touch x\n* ' \" \\ --retries 9"
    given = {
        f"SIMOPUS_COLLECTION_IN_{key.upper()}": f"{key} {hostile}" for key in OPTIONS
    }
    del given["SIMOPUS_COLLECTION_IN_CONFIG"], given["SIMOPUS_COLLECTION_IN_PLAN"]
    done = run("submit", 1, SIMOPUS_COLLECTION_REQUEST="r123", **given)
    expected = ["submit", "--request", "r123"]
    for key, flag in OPTIONS.items():
        if key not in ("config", "plan"):
            expected += [flag, f"{key} {hostile}"]
    assert done.returncode == 0 and done.calls == [expected]
    assert list((run.root / "work").iterdir()) == []
    done = run(
        "submit",
        1,
        SIMOPUS_COLLECTION_REQUEST="r123",
        SIMOPUS_COLLECTION_IN_PROFILE="flash",
        EXIT="1",
    )
    assert done.returncode == 1 and len(done.calls) == 1


@runs_shell
def test_collect_workflow_reads_inputs_only_inside_the_checkout(run):
    work = run.root / "work"
    (run.root / "secret.yaml").write_text("outside")
    (work / "jobs").mkdir()
    (work / "jobs/gemm.yaml").write_text("job")
    (work / "jobs/same.yaml").symlink_to("gemm.yaml")
    (work / "jobs/out.yaml").symlink_to(run.root / "secret.yaml")
    (work / "up").symlink_to(run.root)
    (work / "jobs/folder.yaml").mkdir()
    for key, path, ok in [
        ("config", "jobs/gemm.yaml", True),
        ("plan", "./jobs/gemm.yaml", True),
        ("config", "jobs/same.yaml", True),
        ("config", "jobs/missing.yaml", False),
        ("config", "jobs/out.yaml", False),
        ("plan", "up/secret.yaml", False),
        ("config", "jobs/folder.yaml", False),
        ("config", ".", False),
    ]:
        given = {
            "SIMOPUS_COLLECTION_IN_SIMOPUS_REVISION": "main",
            f"SIMOPUS_COLLECTION_IN_{key.upper()}": path,
        }
        done = run("submit", 1, SIMOPUS_COLLECTION_REQUEST="r123", **given)
        if ok:
            assert done.returncode == 0 and done.calls == [
                ["submit", "--request", "r123", f"--{key}", path]
                + ["--simopus-revision", "main"]
            ]
        else:
            assert done.returncode == 1 and done.calls == []
            assert done.stdout.count("::error::") == 1


@runs_shell
def test_collect_workflow_follows_only_a_request_the_daemon_knows(run):
    done = run("submit", 2, SIMOPUS_COLLECTION_REQUEST="r99")
    assert done.returncode == 0 and done.calls == [["status", "--", "r99"]]
    done = run("submit", 2, SIMOPUS_COLLECTION_REQUEST="r99", EXIT="1")
    assert done.returncode == 1 and "::error::" in done.stdout


@runs_shell
@pytest.mark.parametrize("name", SEGMENTS)
@pytest.mark.parametrize(
    "code,answer,result",
    [
        (0, "READY", 0),
        (0, "DELIVERED", 0),
        (1, "NEEDS_ATTENTION", 1),
        (2, "CANCELLED", 2),
        (75, "RUNNING", "next"),
        (130, "", 130),
        # The exit status alone decides the job, whatever was reported.
        (0, "", 0),
        (75, "", "next"),
    ],
)
def test_collect_workflow_wait_ends_as_the_client_reports(
    run, name, code, answer, result
):
    if result == "next":
        # Only the last segment has nobody to hand over to.
        result = 75 if name == SEGMENTS[-1] else 0
    done = run(
        name, 0, SIMOPUS_COLLECTION_REQUEST="r123", EXIT=str(code), ANSWER=answer
    )
    assert done.returncode == result
    patience = declared(name, steps(name)[0])["SIMOPUS_COLLECTION_WAIT_SECONDS"]
    assert done.calls == [["wait", "--timeout", patience, "--", "r123"]]
    assert done.output == (f"status={answer}\n" if answer else "")
    assert ("::error::" in done.stdout) == (result == 75)


@runs_shell
def test_collect_workflow_saves_from_a_new_directory_and_summarizes(run):
    for _ in range(2):
        done = run("save", 0, SIMOPUS_COLLECTION_REQUEST="r123")
        assert done.returncode == 0 and done.output.count("\n") == 1
        result = Path(done.output.strip().removeprefix("dir="))
        assert done.calls == [["fetch", "--output", str(result), "--", "r123"]]
        assert result.parent.parent == run.root / "temp"
    assert len(list((run.root / "temp").iterdir())) == 2
    done = run("save", 0, SIMOPUS_COLLECTION_REQUEST="r123", EXIT="1")
    assert done.returncode == 1 and done.output == ""
    names = dict(
        SIMOPUS_COLLECTION_REQUEST="r123",
        SIMOPUS_COLLECTION_ARTIFACT="perfdb-r123-123-2",
        SIMOPUS_COLLECTION_ARTIFACT_URL="https://x/9",
    )
    done = run("save", 1, SIMOPUS_COLLECTION_ARTIFACT_ID="9", **names)
    assert done.returncode == 0 and done.calls == [
        ["confirm", "--artifact", "perfdb-r123-123-2"]
        + ["--artifact-id", "9", "--artifact-url", "https://x/9", "--", "r123"]
    ]
    (result / "part-2.sqlite").write_text("more data")
    done = run("save", 2, SIMOPUS_COLLECTION_RESULT=str(result), **names)
    assert done.returncode == 0 and done.calls == []
    assert "`r123`" in done.summary
    assert "[`perfdb-r123-123-2`](https://x/9)" in done.summary
    assert [line for line in done.summary.splitlines() if line.startswith("| `")] == [
        "| `part-2.sqlite` | 9 |",
        "| `perfdb.sqlite` | 5 |",
    ]


@runs_shell
@pytest.mark.parametrize("value", ["test.lock", "a..b", "end."])
def test_workflow_rejects_reserved_request_names(run, value):
    assert run("submit", 0, SIMOPUS_COLLECTION_IN_REQUEST=value).returncode == 1
    assert (
        run(
            "submit",
            0,
            SIMOPUS_COLLECTION_IN_NAME=value,
            SIMOPUS_COLLECTION_IN_PROFILE="tiny",
            SIMOPUS_COLLECTION_IN_SIMOPUS_REVISION="main",
        ).returncode
        == 1
    )


@runs_shell
@pytest.mark.parametrize(
    "ident,task,attempt,valid",
    [
        ("--help", "", "", False),
        ("r.lock", "", "", False),
        ("r..1", "", "", False),
        ("r1", "gemm", "", False),
        ("r1", "", "a" * 32, False),
        ("r1", "--help", "a" * 32, False),
        ("r1", "", "", True),
        ("r1", "gemm", "a" * 32, True),
    ],
)
def test_cancel_workflow_passes_real_client_parser(
    tmp_path, ident, task, attempt, valid
):
    from simopus_collection_daemon.__main__ import parser

    text = WORKFLOW.with_name("collect-cancel.yml").read_text()
    commands = text.split("        run: |\n", 1)[1]
    calls = tmp_path / "calls"
    client = tmp_path / "simopus-collection-daemon"
    client.write_text(CLIENT)
    client.chmod(0o700)
    job = subprocess.run(
        ["bash", "-c", commands],
        env=dict(
            PATH=f"{tmp_path}:" + os.environ["PATH"],
            CALLS=str(calls),
            SIMOPUS_COLLECTION_REQUEST=ident,
            SIMOPUS_COLLECTION_TASK=task,
            SIMOPUS_COLLECTION_ATTEMPT=attempt,
        ),
    )
    if not valid:
        assert job.returncode != 0 and not calls.exists()
        return
    assert job.returncode == 0
    argv = [x.split("\0") for x in calls.read_text().split("\0\n")[:-1]]
    assert all(x[-2:] == ["--", ident] for x in argv)
    cancel, status = [parser().parse_args(args) for args in argv]
    assert cancel.command == "cancel" and status.command == "status"
    assert cancel.request == status.request == ident
    assert (cancel.task, cancel.attempt) == (task or None, attempt or None)


def test_collection_ci_runs_offline_suite_on_hosted_pull_requests():
    import yaml

    workflow = Path(".github/workflows/collection-tests.yml")
    config = yaml.load(workflow.read_text(), Loader=yaml.BaseLoader)
    assert {
        ".github/scripts/collection/**",
        str(WORKFLOW),
        ".github/workflows/collect-cancel.yml",
        str(workflow),
    } <= set(config["on"]["pull_request"]["paths"])
    assert config["permissions"] == {"contents": "read"}
    (job,) = config["jobs"].values()
    assert job["runs-on"] == "ubuntu-latest"
    actions = [step for step in job["steps"] if "uses" in step]
    assert all(
        re.fullmatch(r"actions/[a-z-]+@[0-9a-f]{40}", step["uses"]) for step in actions
    )
    (checkout,) = [
        step for step in actions if step["uses"].startswith("actions/checkout@")
    ]
    assert checkout["with"] == {"fetch-depth": "0", "persist-credentials": "false"}
    commands = "\n".join(step.get("run", "") for step in job["steps"])
    assert (
        "SIMOPUS_COLLECTION_SOURCE" in commands
        and "pytest -q .github/scripts/collection/tests" in commands
    )
