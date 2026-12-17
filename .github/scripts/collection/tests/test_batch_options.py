"""Queue flags are constructed only from typed, reviewed site settings."""


import pytest
from perfctl import batch

INTENT = {"attempt": "b" * 32, "node": "", "spec": {"gpus": 2}}


@pytest.mark.parametrize("mem,minutes", [("0", 65), ("384G", 1440), (0, 5)])
def test_native_resource_arguments(monkeypatch, mem, minutes):
    settings = dict(
        backend="slurm",
        worker="/worker",
        mem=mem,
        minutes=minutes,
        gpu_gres_type="accelerator",
    )
    submissions = []

    def native(args):
        assert args[0] == "sbatch"
        submissions.append(args[1:-2])
        return "42"

    monkeypatch.setattr(batch, "native", native)
    assert batch.submit_batch(settings, INTENT) == "42"
    (options,) = submissions
    assert options.count("--no-requeue") == 1
    assert f"--mem={mem}" in options
    assert f"--time={minutes // 60:02d}:{minutes % 60:02d}:00" in options
    assert (
        "--gpus=accelerator:2"
    ) in options
    assert not any(f in options for f in ("--gres=gpu:2", "--gpus=2"))
    settings.update(host_cpus="1-3", host_partition="host")
    host = batch.batch_options(settings, dict(INTENT, spec={"gpus": 0}))
    assert "--cpus-per-task=3" in host and "--partition=host" in host
    assert not any(f.startswith(("--gpus", "--gres")) for f in host)


@pytest.mark.parametrize(
    "options",
    [
        *(
            {"mem": v}
            for v in (None, True, -1, "01", "1g", "1GB", "8G\n", "0K", "1 --exclusive")
        ),
        *(
            {"gpu_gres_type": v}
            for v in (None, 2, "", "gpu:8", "-type", "gpu\n", "generic/other")
        ),
        *({"minutes": v} for v in (False, 0, -2, "90", 1.5)),
    ],
)
def test_reject_invalid_batch_settings(options):
    with pytest.raises(ValueError):
        batch.batch_options(dict(backend="slurm", **options), INTENT)


def test_native_resource_defaults():
    options = batch.batch_options({"backend": "slurm"}, INTENT)
    assert "--gpus=2" in options
    assert not any(f.startswith(("--mem=", "--time=")) for f in options)
