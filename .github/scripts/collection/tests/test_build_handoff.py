"""A site publishes a bundle only after it verifies the entire transfer."""

import json
import os
from pathlib import Path

import pytest
from perfctl.common import digest


def test_bundle_install_is_atomic_over_ssh(lab, tmp_path, monkeypatch):
    import subprocess
    import sys

    from conftest import executable
    from perfctl.build import describe_bundle
    from perfctl.delivery import pack_bundle
    from perfctl.site import Client

    cfg, site, rev, *_ = lab
    folder = Path(site["root"]) / "builds" / rev / "tiny"
    archive = tmp_path / "bundle.tar"
    pack_bundle(folder, archive)
    descriptor = describe_bundle(folder)
    intent = dict(
        profile="tiny",
        revision=rev,
        bundle=descriptor["bundle"],
        models={},
        recipe=None,
        package={"digest": digest(archive), "size": archive.stat().st_size},
    )
    mirror = dict(site, root=str(tmp_path / "second"))
    settings = tmp_path / "site.json"
    settings.write_text(json.dumps(mirror))
    executable(tmp_path / "ssh", f"exec {sys.executable} -m perfctl serve {settings}")
    monkeypatch.setenv("PATH", str(tmp_path) + ":" + os.environ["PATH"])
    c = Client({"ssh": "second"})
    broken = tmp_path / "truncated"
    broken.write_bytes(archive.read_bytes()[:-1])
    with pytest.raises(subprocess.CalledProcessError):
        c.call("install", intent, broken)
    assert c.call("installed", intent)["bundle"] is None
    assert c.call("install", intent, archive)["bundle"] == descriptor["bundle"]
    assert c.call("install", intent, archive)["bundle"] == descriptor["bundle"]
    assert c.call("describe", intent) == descriptor
    with pytest.raises(subprocess.CalledProcessError):
        c.call("install", dict(intent, bundle="0" * 64), archive)
    assert c.call("installed", intent)["bundle"] == descriptor["bundle"]
