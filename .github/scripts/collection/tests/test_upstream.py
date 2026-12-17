"""Opt-in CPU integration with a clean offline SimOpus checkout."""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
from conftest import git, local
from perfctl import worker
from perfctl.build import environment, inspect_bundle, prepare
from perfctl.common import digest, read

source = os.getenv("SIMOPUS_COLLECTION_SOURCE")
pytestmark = pytest.mark.skipif(
    not source, reason="set SIMOPUS_COLLECTION_SOURCE to an isolated clean checkout"
)


def cpu_samples(monkeypatch, *timings):
    """Keep the production command and isolate hardware stubs to its subprocess."""
    original = worker.collect
    values = iter(timings)

    def fixture(cmd, env, work, dest, direct):
        # The command is validated before scratch exists. Install the fixture
        # only when the worker is ready to launch the actual Collector CLI.
        bundle = Path(env["PYTHONPATH"]).parent
        shutil.copyfile(
            Path(__file__).with_name("cpu_fixture.py"), work / "sitecustomize.py"
        )
        env["PYTHONPATH"] += os.pathsep + str(work)
        env["SIMOPUS_COLLECTION_TEST_SAMPLE_MS"] = str(next(values))
        env["SIMOPUS_COLLECTION_TEST_FRAMEWORK"] = read(bundle / "bundle.json")[
            "framework"
        ]
        return original(cmd, env, work, dest, direct)

    monkeypatch.setattr(worker, "collect", fixture)


@pytest.fixture(scope="module")
def gemm(tmp_path_factory):
    root = tmp_path_factory.mktemp("gemm") / "bundle"
    prepare(Path(source), root, config=Path(__file__).with_name("gemm.yaml"))
    return root


def test_seed_and_local_acceptance(gemm, tmp_path, monkeypatch):
    meta = inspect_bundle(gemm)
    seed = gemm / "perfdb.sqlite"
    before = digest(seed)
    assert meta["revision"] == git(Path(source), "rev-parse", "HEAD")
    assert not (gemm / "lib/tests").exists()
    assert {"planner.py", "bridge.py", "scripts/perfdb/merge_release.py"} <= meta[
        "files"
    ].keys()
    with worker.database(seed) as db:
        assert db.execute("select count(*) from op").fetchone()[0] > 0
        assert db.execute("select count(*) from run").fetchone() == (0,)
        assert db.execute("select count(*) from invocation").fetchone() == (0,)
    with pytest.raises(ValueError, match="already exists"):
        prepare(Path(source), gemm, config=Path(__file__).with_name("gemm.yaml"))

    cpu_samples(monkeypatch, 1, 2)
    output = tmp_path / "result"
    marker = local(gemm, "gemm", tmp_path / "scratch", output)
    assert marker["state"] == "SEALED" and marker["runs"] == [1]
    assert digest(seed) == before
    with worker.database(output / "perfdb.sqlite") as db:
        revision, command, plan = db.execute(
            "select source_revision, command, plan from invocation"
        ).fetchone()
        assert revision == meta["revision"]
        assert json.loads(command)[:4] == ["simopus", "collector", "--run", "--config"]
        assert db.execute("select count(*) from run_worker").fetchone() == (2,)
        assert db.execute("select count(*) from gemm").fetchone() == (8,)
        assert db.execute("select count(*) from run_gpu_check").fetchone() == (2,)

    # A plan exported by the real CLI must be accepted by the --plan path.
    path = tmp_path / "replay.json"
    path.write_text(plan)
    replay = tmp_path / "bundle"
    prepare(Path(source), replay, plan=path, gpus=1)
    assert (
        local(replay, "replay", tmp_path / "scratch", tmp_path / "other")["state"]
        == "SEALED"
    )
    assert digest(seed) == before


def test_completed_run_with_unsupported_points_is_rejected(gemm, tmp_path, monkeypatch):
    cpu_samples(monkeypatch, "partial")
    output = tmp_path / "partial"
    result = local(gemm, "gemm", tmp_path / "scratch", output)
    report = read(output / "collected.json")
    assert report["status"] == "collection_complete"
    assert report["runs"][0]["status"] == "completed"
    assert report["runs"][0]["rows"] == 4
    assert result["state"] == "FAILED" and not (output / "complete.json").exists()
    assert "gemm missing 4" in (output / "coverage.log").read_text()


@pytest.fixture(scope="module")
def family(tmp_path_factory):
    folder = tmp_path_factory.mktemp("flash")
    checkpoint = folder / "checkpoint"
    checkpoint.mkdir()
    (checkpoint / "config.json").write_text("{}")
    root = folder / "bundle"
    prepare(
        Path(source), root, family=True, framework="0.5.21", checkpoint=str(checkpoint)
    )
    return root


def test_plans(family, tmp_path):
    default = tmp_path / "default"
    prepare(
        Path(source),
        default,
        family=True,
        checkpoint=inspect_bundle(family)["checkpoint"],
    )
    assert not inspect_bundle(default)["runtime_env"]
    assert inspect_bundle(family)["runtime_env"]["SGLANG_USE_AITER"] == "1"
    parts = inspect_bundle(family)["parts"]
    assert parts.keys() == inspect_bundle(default)["parts"].keys()
    assert [sum(p["gpus"] == n for p in parts.values()) for n in (2, 4, 0)] == [7, 4, 1]
    assert [
        sum(p["points"] for p in parts.values() if p["gpus"] == n) for n in (2, 4, 0)
    ] == [687, 614, 128]
    for name, spec in parts.items():
        path = family / spec["input"]
        assert digest(path) == spec["digest"]
        plan = read(path)
        assert plan["platform"]["framework_build"] == "0.5.21"
        assert len(plan["runs"]) == 1
        assert plan["launch"]["engine_arguments"].get("tp_size", 0) == spec["gpus"]
        if name != "prompts":
            assert spec["gpus"] in (2, 4)


def test_prompt_collection(family, tmp_path, monkeypatch):
    cpu_samples(monkeypatch, 1)
    result = tmp_path / "prompts"
    marker = local(family, "prompts", tmp_path / "scratch", result)
    assert marker["state"] == "SEALED", marker
    with worker.database(result / "perfdb.sqlite") as db:
        assert db.execute("select count(*) from server_prompt").fetchone() == (128,)
        command, plan = db.execute("select command, plan from invocation").fetchone()
        assert json.loads(command)[:4] == ["simopus", "collector", "--run", "--plan"]
        assert json.loads(plan) == read(family / "plans/prompts.json")


def run_helper(bundle, work, script, *args, database=None):
    env = environment(bundle, work)
    env["SIMOPUS_PERFDB_DIR"] = str(database or work)
    return subprocess.run(
        [sys.executable, "-B", script, *args],
        env=env,
        cwd=work,
        text=True,
        capture_output=True,
        check=False,
    )


def test_wrong_gemm_shape_with_same_row_count(gemm, tmp_path, monkeypatch):
    cpu_samples(monkeypatch, 1)
    original = tmp_path / "original"
    assert local(gemm, "gemm", tmp_path / "scratch", original)["state"] == "SEALED"
    copy = tmp_path / "perfdb.sqlite"
    shutil.copyfile(original / copy.name, copy)
    with closing(sqlite3.connect(copy)) as db, db:
        assert db.execute("update gemm set m=129 where m=128").rowcount == 4
        (tmp_path / "plan.json").write_text(
            db.execute("select plan from invocation").fetchone()[0]
        )
    result = run_helper(
        gemm,
        tmp_path,
        gemm / "bridge.py",
        inspect_bundle(gemm)["revision"],
        tmp_path,
        tmp_path / "plan.json",
        gemm / "job.yaml",
    )
    assert result.returncode == 3
    assert "gemm missing 4" in result.stderr and "unexpected 4" in result.stderr


@pytest.fixture(scope="module")
def segments(family, tmp_path_factory):
    """Check all selected DSpark work before using the synthetic files in a merge."""
    base = tmp_path_factory.mktemp("segments")
    meta = inspect_bundle(family)
    sources = {}
    for part, spec in meta["parts"].items():
        if part == "prompts":
            continue
        folder = base / part
        folder.mkdir()
        plan = family / spec["input"]
        made = run_helper(
            family,
            folder,
            Path(__file__).with_name("segment_fixture.py"),
            family / "perfdb.sqlite",
            plan,
        )
        assert made.returncode == 0, made.stderr
        verified = run_helper(
            family, folder, family / "bridge.py", meta["revision"], folder, plan
        )
        assert verified.returncode == 0, verified.stderr
        sources[part] = folder / "perfdb.sqlite"
        with worker.database(sources[part]) as db:
            assert db.execute("select count(*) from dspark_work").fetchone() == (
                spec["points"],
            )
    return sources


def test_full_family_merge(family, segments, tmp_path, monkeypatch):
    cpu_samples(monkeypatch, 1)
    prompts = tmp_path / "prompts"
    assert local(family, "prompts", tmp_path / "scratch", prompts)["state"] == "SEALED"
    sources = [*segments.values(), prompts / "perfdb.sqlite"]
    before = [digest(path) for path in sources]
    target = tmp_path / "merged/perfdb.sqlite"
    merged = run_helper(
        family,
        tmp_path,
        family / "scripts/perfdb/merge_release.py",
        target,
        *sources,
        database=family,
    )
    assert merged.returncode == 0, merged.stderr
    assert [digest(path) for path in sources] == before
    with worker.database(target) as db:
        assert db.execute("pragma integrity_check").fetchall() == [("ok",)]
        assert db.execute("pragma foreign_key_check").fetchall() == []
        assert db.execute(
            "select count(*), count(distinct invocation_id), count(distinct stack_id) from run"
        ).fetchone() == (12, 12, 1)
        assert db.execute("select count(*) from dspark_work").fetchone() == (1301,)
        assert db.execute("select count(*) from dspark_work_segment").fetchone() == (
            5631,
        )
        assert db.execute("select count(*) from server_prompt").fetchone() == (128,)


@pytest.mark.parametrize("part", ["tp2-1015808", "tp4-0"])
def test_segment_coverage(family, segments, tmp_path, part):
    plan = family / "plans" / f"{part}.json"
    path = tmp_path / "perfdb.sqlite"
    revision = inspect_bundle(family)["revision"]

    def verify():
        return run_helper(
            family, tmp_path, family / "bridge.py", revision, tmp_path, plan
        )

    original = segments[part].read_bytes()
    # Mutate only the disposable fixture, preserving row counts in two cases.
    for change, expected in (
        (
            "delete from dspark_work_segment where segment_kind='decode_proposal'",
            "missing",
        ),
        (
            "update dspark_work_request set max_new_tokens=max_new_tokens+1 where position=1",
            "request vector",
        ),
        ("update dspark_work_segment set latency_ms=0", "latency"),
    ):
        path.write_bytes(original)
        with closing(sqlite3.connect(path)) as db, db:
            assert db.execute(change).rowcount > 0
        invalid = verify()
        assert invalid.returncode == 3 and expected in invalid.stderr, invalid.stderr


def test_separate_draft_is_bound_and_rechecked(family, tmp_path):
    target = inspect_bundle(family)["checkpoint"]
    draft = tmp_path / "draft"
    draft.mkdir()
    (draft / "config.json").write_text('{"draft":true}')
    root = tmp_path / "separate"
    prepare(
        Path(source),
        root,
        family=True,
        framework="0.5.21",
        checkpoint=target,
        draft=str(draft),
    )
    meta = inspect_bundle(root)
    assert meta["model_paths"]["draft"] == str(draft)
    assert {k: v for k, v in meta["models"].items() if k != "draft"} == inspect_bundle(
        family
    )["models"]
    plan = read(root / "plans/tp2-0.json")
    assert plan["launch"]["engine_arguments"]["speculative_draft_model_path"] == str(
        draft
    )
    (draft / "config.json").write_text('{"draft":false}')
    with pytest.raises(ValueError, match="model"):
        local(root, "tp2-0", tmp_path / "private", tmp_path / "changed")
    assert not (tmp_path / "changed/started").exists()
