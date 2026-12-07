#!/usr/bin/env python3
"""Pack the fixed PR #152 Git trees and restore self-contained checkouts."""

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory


SCHEMA = "wcpp-pr152-git-assets-v1"
OBJECT_FORMAT = "sha1"

# The names also identify the local audit-* branches created on restore.
PINS = {
    "source": {
        "base": (
            "52de4105bca9da0eb77e8b868a26224c0f6bbb10",
            "932fdf31f9b1d16aa3598dde95137ef217d3365b",
        ),
        "intermediate": (
            "65d24645dbcaef1a3011faeadc592eee18f767d5",
            "975bb721aa3803ecd47807403e39ac7086d2dd14",
        ),
        "head": (
            "fae4ed37c2a6d1eb07059c8f983100b840827a8c",
            "08549fd712438b4b95ab2a3af299a3466a29f864",
        ),
        "b0": (
            "ef523b02a18846596cae9eed1bb54da8e638fe4b",
            "f1785e5385ccfb175c671c12e728b5ef070da0b9",
        ),
    },
    "data": {
        "fixed": (
            "d03d64d30c98002d3fe5ebe1655d52848a561485",
            "13956aea29bcf05da686e9b549a91bc5b9072a5c",
        ),
        "historical": (
            "d8dbad50b1e45a250716fa84050af3a18412f55c",
            "6e5a5eee65e2321b558604a45ef6b3231e958460",
        ),
    },
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def git(repo, *args, input_data=None, stdin=None, stdout=subprocess.PIPE):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(
        LC_ALL="C",
        GIT_ALLOW_PROTOCOL="",
        GIT_ATTR_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_NO_LAZY_FETCH="1",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_TERMINAL_PROMPT="0",
    )
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        env=env,
        input=input_data,
        stdin=stdin,
        stdout=stdout,
        stderr=subprocess.PIPE,
        check=True,
    ).stdout


def git_text(repo, *args):
    return git(repo, *args).decode("ascii").strip()


def json_text(document):
    return json.dumps(document, indent=2, sort_keys=True) + "\n"


@contextmanager
def new_directory(out):
    def check_destination():
        require(not out.exists() and not out.is_symlink(), f"output already exists: {out}")

    check_destination()
    out.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=f".{out.name}-", dir=out.parent) as temp:
        stage = Path(temp)
        yield stage
        check_destination()
        stage.rename(out)


def read_tree(repo, revision, tree):
    objects = {tree}
    tracked_files = checkout_bytes = executable_files = 0
    entries = git(repo, "ls-tree", "--full-tree", "-r", "-t", "-l", "-z", revision)
    for entry in entries.split(b"\0"):
        if not entry:
            continue
        header, path = entry.split(b"\t", 1)
        mode, kind, oid, size = header.split()
        require(kind in (b"tree", b"blob"), f"unsupported Git tree entry at {path!r}")
        objects.add(oid.decode("ascii"))
        if kind == b"blob":
            tracked_files += 1
            checkout_bytes += int(size)
            executable_files += mode == b"100755"
    return objects, {
        "commit": revision,
        "tree": tree,
        "files": tracked_files,
        "checkout_bytes": checkout_bytes,
        "executable_files": executable_files,
    }


def inventory(repo, pins):
    require(git_text(repo, "rev-parse", "--show-object-format") == OBJECT_FORMAT,
            f"unexpected Git object format in {repo}")
    commits = {commit for commit, _ in pins.values()}
    objects = commits.copy()
    revisions = {}
    parents = {}
    shallow = []
    for name, (commit, tree) in pins.items():
        require(git_text(repo, "cat-file", "-t", commit) == "commit", f"wrong object type: {commit}")
        require(git_text(repo, "rev-parse", f"{commit}^{{tree}}") == tree, f"wrong root tree: {commit}")
        headers = git(repo, "cat-file", "commit", commit).partition(b"\n\n")[0].splitlines()
        parent_ids = [line[7:].decode("ascii") for line in headers if line.startswith(b"parent ")]
        if set(parent_ids) - commits:
            require(not (commits & set(parent_ids)), f"shallow boundary cuts a retained Git parent: {commit}")
            shallow.append(commit)
            parent_ids = []
        parents[commit] = parent_ids
        tree_objects, revisions[name] = read_tree(repo, commit, tree)
        objects.update(tree_objects)
    return {"revisions": revisions, "shallow": sorted(shallow)}, objects, parents


def pack_metadata(path, object_count):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
        size = stream.tell()
        require(size >= 32, f"truncated Git pack: {path.name}")
        stream.seek(-20, os.SEEK_END)
        pack_oid = stream.read().hex()
    return {"file": path.name, "bytes": size, "sha256": digest.hexdigest(),
            "git_oid": pack_oid, "objects": object_count}


def build(source, data, out):
    manifest = {"schema": SCHEMA, "object_format": OBJECT_FORMAT, "repositories": {}}
    with new_directory(out) as stage:
        for kind, repo in (("source", source), ("data", data)):
            repository, objects, _ = inventory(repo, PINS[kind])
            pack = stage / f"{kind}.pack"
            with pack.open("wb") as stream:
                git(
                    repo, "pack-objects", "--stdout", "--delta-base-offset",
                    "--no-reuse-delta", "--no-reuse-object", "--compression=6",
                    "--threads=2", "--window=10", "--window-memory=128m", "--depth=50",
                    input_data=("\n".join(sorted(objects)) + "\n").encode("ascii"),
                    stdout=stream,
                )
            repository["pack"] = pack_metadata(pack, len(objects))
            manifest["repositories"][kind] = repository
        rendered = json_text(manifest)
        (stage / "manifest.json").write_text(rendered, encoding="utf-8")
    print(rendered, end="")


def verified_pack(objects_dir, kind, declared):
    path = objects_dir / f"{kind}.pack"
    require(path.is_file() and not path.is_symlink(), f"missing regular Git pack: {path}")
    count = declared["objects"]
    require(type(count) is int and count > 0, f"invalid pack object count: {path.name}")
    require(pack_metadata(path, count) == declared, f"Git pack SHA-256 or metadata mismatch: {path.name}")
    return path


def restore_worktree(repo, kind, selection, pack, declared):
    git(repo.parent, "init", "--quiet", "--template=", f"--object-format={OBJECT_FORMAT}",
        "--initial-branch=main", str(repo))
    with pack.open("rb") as stream:
        receipt = git(repo, "index-pack", "--stdin", stdin=stream).decode("ascii").split()
    require(receipt == ["pack", declared["pack"]["git_oid"]], f"wrong Git pack ID: {pack.name}")

    repository, objects, parents = inventory(repo, PINS[kind])
    repository["pack"] = declared["pack"]
    require(repository == declared, f"wrong fixed revisions or shallow boundaries: {repo.name}")
    stored = git_text(repo, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)").splitlines()
    require(set(stored) == objects and len(stored) == declared["pack"]["objects"],
            f"unexpected Git object inventory: {repo.name}")

    shallow_path = repo / ".git" / "shallow"
    shallow_path.write_text("\n".join(repository["shallow"]) + "\n", encoding="ascii")
    for name, revision in repository["revisions"].items():
        git(repo, "update-ref", f"refs/heads/audit-{name}", revision["commit"])
    revision = repository["revisions"][selection]
    git(repo, "checkout", "--quiet", "--detach", revision["commit"])

    history = [line.split() for line in git_text(repo, "rev-list", "--all", "--parents").splitlines()]
    require(git_text(repo, "rev-parse", "--is-shallow-repository") == "true"
            and {commit: edges for commit, *edges in history} == parents,
            f"incorrect Git ancestry or shallow boundaries: {repo.name}")
    require(not git_text(repo, "remote") and not (repo / ".git/objects/info/alternates").exists(),
            f"restored worktree has an external Git dependency: {repo.name}")
    git(repo, "fsck", "--full", "--strict", "--no-reflogs", "--no-dangling")
    require(git_text(repo, "rev-parse", "HEAD", "HEAD^{tree}").splitlines() ==
            [revision["commit"], revision["tree"]] and git_text(repo, "write-tree") == revision["tree"],
            f"checkout or index differs from the pinned Git tree: {repo.name}")
    require(not git(repo, "-c", "core.fileMode=true", "status", "--porcelain=v1", "--untracked-files=all"),
            f"restored worktree is dirty: {repo.name}")
    return {**repository, "checked_out": revision, "fsck_exit_code": 0, "clean": True}


def restore(objects_dir, out):
    manifest = json.loads((objects_dir / "manifest.json").read_text(encoding="utf-8"))
    require(manifest["schema"] == SCHEMA and manifest["object_format"] == OBJECT_FORMAT
            and set(manifest["repositories"]) == set(PINS), "unsupported Git asset manifest")
    repositories = manifest["repositories"]
    packs = {kind: verified_pack(objects_dir, kind, repositories[kind]["pack"]) for kind in PINS}
    report = {"schema": SCHEMA, "object_format": OBJECT_FORMAT, "worktrees": {}}
    with new_directory(out) as stage:
        for name, kind, selected in (("head", "source", "head"), ("base", "source", "base"),
                                     ("data", "data", "fixed")):
            report["worktrees"][name] = restore_worktree(
                stage / name, kind, selected, packs[kind], repositories[kind],
            )
        rendered = json_text(report)
        (stage / "git-verification.json").write_text(rendered, encoding="utf-8")
    print(rendered, end="")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build_parser = commands.add_parser("build", help="pack the fixed trees from local Git repositories")
    build_parser.add_argument("--source", type=Path, required=True)
    build_parser.add_argument("--data", type=Path, required=True)
    build_parser.add_argument("--out", type=Path, required=True)
    restore_parser = commands.add_parser("restore", help="verify the packs and create the three worktrees")
    restore_parser.add_argument("--objects", type=Path, required=True)
    restore_parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "build":
            build(args.source, args.data, args.out.absolute())
        else:
            restore(args.objects, args.out.absolute())
    except subprocess.CalledProcessError as error:
        details = b"\n".join(stream for stream in (error.stderr, error.stdout) if stream).decode(errors="replace")
        parser.exit(1, f"{error}\n{details}")
    except (KeyError, OSError, TypeError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
