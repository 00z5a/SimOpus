"""Content identity for materialized, immutable model trees and separate drafts."""

import fcntl
import hashlib
import os
import re
import shlex
import stat
import struct
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .common import encode, publish, read, require, stream_digest


def fingerprint(value):
    return hashlib.sha256(encode(value)).hexdigest()


def inputs(launch):
    paths = {
        "target/" + model: path for model, path in launch.get("checkpoint", {}).items()
    }
    engine = launch.get("engine_arguments", {})
    draft = engine.get("speculative_draft_model_path")
    args = shlex.split(launch.get("server_arguments") or "")
    for i, arg in enumerate(args):
        flag, _, value = arg.partition("=")
        if flag.replace("_", "-") == "--speculative-draft-model-path":
            require(not draft and (value or i + 1 < len(args)), "ambiguous draft model")
            draft = value or args[i + 1]
    if draft:
        require(paths, "draft without target model")
        paths["draft"] = draft
    return paths


def verity_measurement(fd):
    """Read an existing fs-verity digest. Unsupported files must be hashed."""
    if sys.platform != "linux":
        return None
    # linux/fsverity.h, _IOWR('f', 134, struct fsverity_digest). The kernel
    # returns the digest of a verity descriptor, not a raw SHA-256 of the file.
    buf = bytearray(4 + 64)
    struct.pack_into("=HH", buf, 0, 0, 64)
    try:
        fcntl.ioctl(fd, 0xC0046686, buf, True)
    except OSError:
        return None
    algorithm, length = struct.unpack_from("=HH", buf)
    if (algorithm, length) not in ((1, 32), (2, 64)):
        return None
    return algorithm, buf[4 : 4 + length].hex()


def content_digest(file, observed, cache):
    # Measure and read the same descriptor even if a path is replaced.
    fd = os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        require(
            stat.S_ISREG(info.st_mode) and os.path.samestat(info, observed),
            "model file changed before hashing",
        )
        measured = verity_measurement(fd) if cache is not None else None
        if measured is None:
            return stream_digest(stream)
        # Only kernel-enforced immutable contents can use the trusted local
        # cache. Never consult legacy entries keyed by path and timestamps.
        key = fingerprint([measured, info.st_size])
        entry = cache / "fs-verity-v1" / key
        if entry.is_file():
            record = read(entry)
            require(
                record["key"] == key and re.fullmatch("[0-9a-f]{64}", record["digest"]),
                "invalid model cache",
            )
            return record["digest"]
        value = stream_digest(stream)
        publish(entry, {"key": key, "digest": value})
        return value


def hash_workers():
    value = os.getenv("SIMOPUS_COLLECTION_MODEL_HASH_WORKERS", "1")
    require(
        re.fullmatch("[1-9]|[12][0-9]|3[0-2]", value),
        "invalid SIMOPUS_COLLECTION_MODEL_HASH_WORKERS",
    )
    if value == "1" or not hasattr(os, "sched_getaffinity"):
        return 1
    return min(int(value), len(os.sched_getaffinity(0)))


def model_files(root):
    for file in sorted(root.rglob("*")):
        require(not file.is_symlink(), "materialize model links before preparation")
        if file.is_dir():
            continue
        require(file.is_file(), "unexpected model file")
        yield file, file.stat()


def manifest(directory, *, hashes, cache=None):
    root = Path(directory)
    require(
        root.is_absolute()
        and ":" not in str(root)
        and root.is_dir()
        and root.parent != root
        and not root.is_symlink(),
        "invalid model directory",
    )

    def entry(item):
        file, info = item
        # Stamps can detect a change during traversal. Equal stamps cannot
        # authenticate bytes, even when both timestamps have nanosecond fields.
        value = (
            content_digest(file, info, cache)
            if hashes
            else (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        )
        return [file.relative_to(root).as_posix(), value]

    workers = hash_workers() if hashes else 1
    if workers > 1:
        # Executor.map preserves manifest order even when later files finish first.
        with ThreadPoolExecutor(max_workers=workers) as pool:
            entries = list(pool.map(entry, model_files(root)))
    else:
        entries = list(map(entry, model_files(root)))
    require(entries, "empty model directory")
    return fingerprint(entries)


def identities(paths, *, hashes=True, cache=None):
    seen = {}
    for path in set(paths.values()):
        if not hashes:
            seen[path] = manifest(path, hashes=False)
            continue
        stamp = manifest(path, hashes=False)
        seen[path] = manifest(path, hashes=True, cache=cache)
        require(stamp == manifest(path, hashes=False), "model changed while hashing")
    return {role: seen[path] for role, path in paths.items()}


def model_paths(meta, mounts=None):
    paths = meta.get("model_paths", {})
    require(
        not meta.get("checkpoint") or meta["checkpoint"] in paths.values(),
        "unbound model checkpoint",
    )
    require(paths.keys() == meta.get("models", {}).keys(), "unbound model identity")
    mounts = mounts or {}
    translated = {role: mounts.get(path, path) for role, path in paths.items()}
    require(
        meta.get("image") or translated == paths, "model remapping needs a container"
    )
    return translated


def verify_models(meta, mounts=None, *, cache=None, proof=None):
    paths = model_paths(meta, mounts)
    if not paths:
        return {}
    stamps = identities(paths, hashes=False)
    if proof is not None:
        require(stamps == proof, "model replica changed after admission")
    # This also applies to both worker checks, including an unchanged proof.
    expected = meta["models"]
    require(
        identities(paths, cache=cache) == expected
        and identities(paths, hashes=False) == stamps,
        "changed model or draft contents",
    )
    return stamps


def model_key(item):
    identities_ = item.get("models", {})
    require(not item.get("checkpoint") or identities_, "missing model provenance")
    require(
        all(
            isinstance(v, str) and re.fullmatch("[0-9a-f]{64}", v)
            for v in identities_.values()
        ),
        "invalid model digest",
    )
    require(
        item.get("facts", {}).get("models", {}) == identities_,
        "model evidence mismatch",
    )
    return fingerprint(identities_)
