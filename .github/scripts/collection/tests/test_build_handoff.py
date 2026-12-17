"""Source resolution and atomic bundle transfer to a site."""

import json
import os
import subprocess
from pathlib import Path

import pytest
from conftest import git
from perfctl.common import digest
from perfctl.revision import resolve


def test_source_resolves_only_an_unambiguous_reachable_revision(lab):
    cfg, site, rev, head, other = lab
    src = Path(cfg["source"])
    assert resolve(src, "v1")["revision"] == rev
    assert resolve(src, rev)["ref"] == "refs/heads/main"
    assert resolve(src, head, "dev")["tip"] != head
    assert resolve(src, "dev")["revision"] == git(src, "rev-parse", "dev")
    git(src, "tag", "dev")
    for revision, ref in [
        (other, "refs/heads/dev"),
        ("dev", ""),
        ("bad^", ""),
        (head, "../dev"),
        ("v1", "main"),
    ]:
        with pytest.raises((ValueError, subprocess.CalledProcessError)):
            resolve(src, revision, ref)


def test_bundle_install_is_atomic_over_ssh(lab, tmp_path, monkeypatch):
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
