"""Resolve an authorized source ref at admission only."""

import re
import subprocess
import tempfile

from .common import digest, require, sha


def resolve(source, revision, ref="", *, capture=None):
    commit = bool(re.fullmatch("[0-9a-f]{40}", revision))
    require(commit or not ref, "simopus_ref qualifies a full SHA only")
    wanted = (ref or "main") if commit else revision
    require(
        re.fullmatch(r"(?:refs/(?:heads|tags)/)?[A-Za-z0-9][A-Za-z0-9._/-]*", wanted)
        and ".." not in wanted
        and "//" not in wanted,
        "invalid ref",
    )
    candidates = (
        [wanted]
        if wanted.startswith("refs/")
        else ["refs/heads/" + wanted, "refs/tags/" + wanted]
    )
    require(
        all(c.startswith(("refs/heads/", "refs/tags/")) for c in candidates),
        "invalid namespace",
    )
    with tempfile.TemporaryDirectory() as tmp:

        def git(*args):
            return subprocess.check_output(
                ["git", "-C", tmp, *args], text=True, timeout=120
            ).strip()

        git("init", "-q")
        for c in candidates:
            git("check-ref-format", c)
        matches = [
            line.split("\t")
            for line in git("ls-remote", "--refs", source, *candidates).splitlines()
            if line.split("\t")[-1] in candidates
        ]
        require(len(matches) == 1, "missing or ambiguous SimOpus ref")
        oid, qualified = matches[0]
        git(
            "fetch",
            "-q",
            "--no-tags",
            "--update-shallow",
            *(["--depth=1"] if not commit or revision == oid else []),
            source,
            qualified,
        )
        require(git("rev-parse", "FETCH_HEAD") == oid, "ref moved during resolution")
        tip = sha(git("rev-parse", "FETCH_HEAD^{commit}"))
        if commit:
            require(git("cat-file", "-t", revision) == "commit", "expected commit")
            git("merge-base", "--is-ancestor", revision, tip)
        result = {"ref": qualified, "tip": tip, "revision": revision if commit else tip}
        if capture:
            # Retain the selected tree and blobs only. No history, author records,
            # remote URLs, working tree, hooks or credentials enter the archive.
            tree = sha(git("rev-parse", result["revision"] + "^{tree}"))
            with capture.open("wb") as output:
                subprocess.run(
                    ["git", "-C", tmp, "pack-objects", "-q", "--stdout", "--revs"],
                    input=(tree + "\n").encode(),
                    stdout=output,
                    check=True,
                    timeout=120,
                )
            result["source_pack"] = dict(
                tree=tree, digest=digest(capture), size=capture.stat().st_size
            )
        return result
