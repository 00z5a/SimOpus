"""Model content is an input. Mount names alone have no compatibility meaning."""

import errno
import hashlib
import json
import os
import shutil
import struct
from pathlib import Path

import pytest
from conftest import staged
from perfctl import models, snapshot, worker
from perfctl.common import digest, encode, read
from perfctl.delivery import recipe_id
from perfctl.site import Site


def sha_of(value):
    return hashlib.sha256(encode(value)).hexdigest()


def with_models(lab, tmp_path, *, config_file=False):
    cfg, site, rev, *_ = lab
    root = Path(site["root"]) / "builds" / rev / "tiny"
    bundle = root / "bundle.json"
    meta = read(bundle)
    meta.update(models={}, model_paths={})
    for role in ("target/model", "draft"):
        model = tmp_path / role
        model.mkdir(parents=True)
        weights = model / "weights.bin"
        weights.write_bytes(b"fixture")
        entries = [["weights.bin", digest(weights)]]
        if config_file:
            config = model / "config.json"
            config.write_bytes(b"{}")
            entries.insert(0, ["config.json", digest(config)])
        meta["models"][role] = sha_of(entries)
        meta["model_paths"][role] = str(model)
    meta["checkpoint"] = meta["model_paths"]["target/model"]
    launch = dict(
        checkpoint={"model": meta["checkpoint"]},
        engine_arguments={"speculative_draft_model_path": meta["model_paths"]["draft"]},
    )
    cli = root / "lib/simopus.py"
    cli.write_text(
        cli.read_text().replace("plan=dict(", f"plan=dict(launch={launch!r},")
    )
    meta["files"]["lib/simopus.py"] = digest(cli)
    bundle.write_text(json.dumps(meta))
    return meta


def same_metadata(monkeypatch, weights):
    """Model two equal-size writes within one filesystem clock tick."""
    before = weights.stat()

    def frozen(stat):
        def get(*args, **kwargs):
            info = stat(*args, **kwargs)
            if (info.st_dev, info.st_ino) == (before.st_dev, before.st_ino):
                assert info.st_size == before.st_size
                return before
            return info

        return get

    for key in ("stat", "lstat", "fstat"):
        monkeypatch.setattr(os, key, frozen(getattr(os, key)))


@pytest.mark.parametrize("role", ["target/model", "draft"])
@pytest.mark.parametrize("check", ["proof", "cache", "recipe"])
def test_equal_size_rewrite_invalidates_model_identity(
    lab, tmp_path, role, check, monkeypatch
):
    meta = with_models(lab, tmp_path)
    paths = meta["model_paths"]
    weights = Path(paths[role]) / "weights.bin"
    same_metadata(monkeypatch, weights)
    cache = tmp_path / "verified-models"
    settings = dict(root=str(tmp_path), profiles={"tiny": {"extra_models": paths}})
    approved = recipe_id(settings, "tiny")
    proof = models.verify_models(meta, cache=cache)
    before = digest(weights)
    weights.write_bytes(b"changed")
    assert digest(weights) != before
    if check == "proof":
        with pytest.raises(ValueError, match="model"):
            models.verify_models(meta, proof=proof)
    elif check == "cache":
        actual = models.identities(paths, cache=cache)
        assert actual[role] == sha_of([["weights.bin", digest(weights)]])
        assert actual != meta["models"]
    else:
        assert recipe_id(settings, "tiny") != approved


@pytest.mark.parametrize("role", ["target/model", "draft"])
def test_model_replacement_before_queue_and_after_claim(
    lab, tmp_path, role, monkeypatch
):
    cfg, s, *_ = lab
    meta = with_models(lab, tmp_path)
    a = staged(lab)
    site = Site(s)
    weights = tmp_path / role / "weights.bin"
    same_metadata(monkeypatch, weights)
    s["model_mounts"] = {path: path for path in meta["model_paths"].values()}
    site.prime()
    weights.write_bytes(b"changed")
    with pytest.raises(ValueError, match="model"):
        site.submit(a)
    assert not (site.folder(a["attempt"]) / "claimed").exists()
    weights.write_bytes(b"fixture")
    site.submit(a)
    assert a["models"] == meta["models"]
    assert str(tmp_path) not in str(a)
    weights.write_bytes(b"changed")
    with pytest.raises(ValueError, match="model"):
        site.work(a["attempt"])
    assert not (site.folder(a["attempt"]) / "started").exists()


@pytest.mark.parametrize("role", ["target/model", "draft"])
@pytest.mark.parametrize("when", ["before", "after"])
def test_equal_size_rewrite_at_worker_boundary_cannot_seal(
    lab, tmp_path, role, when, monkeypatch
):
    cfg, s, *_ = lab
    meta = with_models(lab, tmp_path)
    weights = tmp_path / role / "weights.bin"
    same_metadata(monkeypatch, weights)
    s["model_mounts"] = {path: path for path in meta["model_paths"].values()}
    site = Site(s)
    site.prime()
    intent = staged(lab)
    aid = intent["attempt"]
    assert site.submit(intent)["state"] == "QUEUED"
    folder = site.folder(aid)
    if when == "before":
        weights.write_bytes(b"changed")
        with pytest.raises(ValueError, match="model"):
            site.work(aid)
        assert not (folder / "started").exists()
    else:
        collect = worker.collect

        def replace_after_collect(*args):
            code = collect(*args)
            assert code == 0
            weights.write_bytes(b"changed")
            return code

        monkeypatch.setattr(worker, "collect", replace_after_collect)
        assert site.work(aid)["state"] == "FAILED"
        assert (folder / "started").exists()
    failure = read(folder / "failed.json")
    assert "model replica" in failure["reason"] and not failure["retryable"]
    assert not (folder / "complete.json").exists()
    assert Site(lab[1]).observe(intent)["state"] == "FAILED"


def leaf(site, models, key):
    return dict(
        source="upstream",
        revision="b" * 40,
        gpu="mi355x",
        framework="0.5.22",
        image=None,
        request=key,
        part="x",
        attempt=key,
        models=models,
        site=site,
        facts={"models": models},
        size=10,
        digest=key * 64,
    )


def test_snapshot_rejects_mixed_target_or_draft_but_accepts_replicas(lab, tmp_path):
    meta = with_models(lab, tmp_path)
    models = meta["models"]
    a = leaf("test", models, "a")
    b = leaf("host", models, "b")
    snapshot.check([a, b])
    for key in models:
        different = {**models, key: "c" * 64}
        with pytest.raises(ValueError, match="model"):
            snapshot.check([a, dict(b, models=different, facts={"models": different})])
        with pytest.raises(ValueError, match="model"):
            snapshot.check([a, dict(b, facts={"models": different})])
    with pytest.raises(ValueError):
        snapshot.check([a, dict(b, revision="d" * 40)])


def test_checkpoint_digest_tracks_bytes_and_relative_names_only(lab, tmp_path):
    from perfctl.models import identities

    meta = with_models(lab, tmp_path)
    copy = tmp_path / "elsewhere"
    shutil.copytree(tmp_path / "target/model", copy)
    paths = dict(meta["model_paths"])
    paths["target/model"] = str(copy)
    assert identities(paths) == meta["models"]
    (copy / "weights.bin").rename(copy / "other.bin")
    assert identities(paths) != meta["models"]
    (copy / "link").symlink_to(copy / "other.bin")
    with pytest.raises(ValueError):
        identities(paths)


def test_preverified_models_do_not_reread_weights_on_submission(
    lab, tmp_path, monkeypatch
):
    cfg, site, *_ = lab
    meta = with_models(lab, tmp_path, config_file=True)
    site["model_mounts"] = {path: path for path in meta["model_paths"].values()}
    measurements = {
        (Path(p) / "weights.bin").stat().st_ino: bytes([n]) * (32 * n)
        for n, p in enumerate(site["model_mounts"], start=1)
    }

    def measure(fd, command, buf, mutate):
        assert command == 0xC0046686 and mutate
        assert struct.unpack_from("=HH", buf) == (0, 64)
        value = measurements.get(os.fstat(fd).st_ino)
        if value is None:
            raise OSError(errno.ENODATA, "ordinary file")
        struct.pack_into("=HH", buf, 0, len(value) // 32, len(value))
        buf[4 : 4 + len(value)] = value
        return 0

    monkeypatch.setattr(models.fcntl, "ioctl", measure)
    assert sorted(Site(site).prime()) == sorted(meta["models"].values())
    intent = staged(lab)
    stream_digest = models.stream_digest
    reads = []

    def check_read(stream):
        inode = os.fstat(stream.fileno()).st_ino
        assert inode not in measurements, "preverified immutable weights read again"
        reads.append(inode)
        return stream_digest(stream)

    with monkeypatch.context() as patch:
        patch.setattr(models, "stream_digest", check_read)
        assert Site(site).submit(intent)["state"] == "QUEUED"
        assert Site(site).work(intent["attempt"])["state"] == "SEALED"
    # Each ordinary config is read at submission, start and completion.
    for path in site["model_mounts"]:
        assert reads.count((Path(path) / "config.json").stat().st_ino) == 3
    replacement = tmp_path / "new.bin"
    replacement.write_bytes(b"changed")
    measurements[replacement.stat().st_ino] = b"z" * 32
    replacement.replace(tmp_path / "draft/weights.bin")
    with pytest.raises(ValueError, match="model"):
        Site(site).submit(staged(lab, attempt="a" * 32))


def test_invalid_bundle_input_never_reads_a_path_outside_the_bundle(lab):
    from perfctl.build import inspect_bundle

    cfg, s, rev, *_ = lab
    root = Path(s["root"]) / "builds" / rev / "tiny"
    meta = read(root / "bundle.json")
    meta["parts"]["gemm"]["input"] = "../escape"
    (root / "bundle.json").write_text(json.dumps(meta))
    with pytest.raises(ValueError, match="input"):
        inspect_bundle(root)


def test_model_hashing_uses_the_regular_file_reader(tmp_path):
    from perfctl.common import InvalidReceipt
    from perfctl.models import content_digest

    path = tmp_path / "weights"
    path.write_bytes(b"data")
    info = path.stat()
    path.unlink()
    path.mkdir()
    with pytest.raises(InvalidReceipt, match="weights"):
        content_digest(path, info, None)
