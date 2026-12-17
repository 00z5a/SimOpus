"""Offline Flash planning and placement with the installed SimOpus wheel."""

import json
import os
from pathlib import Path

import pytest
from conftest import prepare
from perfctl.build import inspect_bundle
from perfctl.common import read
from perfctl.site import Site

source = os.getenv("SIMOPUS_COLLECTION_SOURCE")
pytestmark = pytest.mark.skipif(
    not source, reason="set SIMOPUS_COLLECTION_SOURCE to an isolated clean checkout"
)


@pytest.fixture
def checkpoint(tmp_path):
    folder = tmp_path / "checkpoint"
    folder.mkdir()
    (folder / "config.json").write_text("{}")
    return str(folder)


@pytest.mark.parametrize("framework", ["0.5.22", "0.5.21"])
def test_family_engine_settings_by_tp(tmp_path, checkpoint, framework):
    draft = tmp_path / "draft"
    draft.mkdir()
    (draft / "config.json").write_text("{}")
    root = tmp_path / "bundle"
    prepare(
        Path(source),
        root,
        family=True,
        framework=framework,
        checkpoint=checkpoint,
        draft=str(draft),
    )
    meta = inspect_bundle(root)
    assert meta["model_paths"]["draft"] == str(draft)
    assert bool(meta["runtime_env"]) == (framework == "0.5.21")
    for spec in meta["parts"].values():
        launch = read(root / spec["input"])["launch"]
        engine = launch["engine_arguments"]
        tp = spec["gpus"]
        if not tp:
            assert not engine and launch["timeout"] is None
            continue
        assert engine["tp_size"] == tp
        assert engine["speculative_draft_model_path"] == str(draft)
        assert launch["timeout"] == 43200
        assert engine["chunked_prefill_size"] == 16384
        if framework == "0.5.21":
            # The InferenceX release keeps the same server settings at both sizes.
            assert engine["cuda_graph_max_bs_decode"] == 64
            assert engine["watchdog_timeout"] == 3600
            expected = (64, 0.8, 2048)
        else:
            assert engine["kv_cache_dtype"] == "fp8_e4m3"
            expected = {2: (64, 0.8, 2048), 4: (32, 0.7, 1024)}[tp]
        assert (
            engine["max_running_requests"],
            engine["mem_fraction_static"],
            engine["swa_prefix_tails"],
        ) == expected


@pytest.mark.parametrize(
    "collections,gpus",
    [(["server_prompt"], 0), (["server_prompt", "dspark_segments"], 2)],
)
def test_config_routes_by_measured_work(tmp_path, checkpoint, collections, gpus):
    config = tmp_path / "flash.json"
    entry = {
        "model": "deepseek-ai/DeepSeek-V4.1-Flash",
        "collections": collections,
        "grid": {"batch_size": [1], "prefill_extend_len": [128], "tp_size": [2]},
        "checkpoint": checkpoint,
    }
    config.write_text(json.dumps({"schema_version": 3, "collect": {"sample": entry}}))
    root = tmp_path / "bundle"
    image = "fixture@sha256:" + "a" * 64
    prepare(Path(source), root, config=config, image=image)
    meta = inspect_bundle(root)
    assert meta["parts"]["flash"]["gpus"] == gpus
    settings = dict(
        backend="slurm",
        images=[image],
        root=str(tmp_path / "site"),
        worker="/opt/perfctl/worker",
        gpu="mi355x",
        model_mounts={checkpoint: checkpoint},
        host_measurement=True,
        host_cpus="2-5",
        host_numa=0,
        host_partition="host",
        host_gpu_visible=False,
    )
    if not gpus:
        with pytest.raises(ValueError, match="GPU visibility"):
            Site(settings).check_placement(meta, "flash")
        settings["host_gpu_visible"] = True
    Site(settings).check_placement(meta, "flash")
