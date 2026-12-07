"""Restore the checksum-pinned PR 152 artifact ZIP from local parts."""

import argparse
from contextlib import ExitStack
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import zipfile
import zlib


SCHEMA = "wcpp-pr152-artifact-parts-v1"
SOURCE_ID = 16067209206
SOURCE_BYTES = 1991199598
SOURCE_SHA256 = "be0e68a5c3247f10ba05bdf8035a01e34936c22ff0ee55990a82f001a30f1dc7"
PART_SIZE = 128 * 1024 * 1024
CHUNK_SIZE = 1024 * 1024


def read_manifest(path):
    manifest = json.loads(path.read_text(encoding="utf-8"))
    try:
        if manifest["schema"] != SCHEMA:
            raise ValueError("Unexpected manifest schema.")
        source = manifest["source"]
        if (source["id"], source["bytes"], source["sha256"]) != (
            SOURCE_ID, SOURCE_BYTES, SOURCE_SHA256
        ):
            raise ValueError("The manifest source differs from the pinned artifact.")
        parts = sorted(manifest["parts"], key=lambda part: part["number"])
        part_count = (SOURCE_BYTES + PART_SIZE - 1) // PART_SIZE
        if manifest["part_size"] != PART_SIZE or len(parts) != part_count:
            raise ValueError("Unexpected manifest part size or count.")
        for number, part in enumerate(parts, start=1):
            name = f"pr152-offline.zip.part{number:02d}"
            size = min(PART_SIZE, SOURCE_BYTES - (number - 1) * PART_SIZE)
            if (part["number"], part["filename"], part["bytes"]) != (number, name, size):
                raise ValueError(f"Unexpected manifest entry for part {number}.")
            if re.fullmatch(r"[0-9a-f]{64}", part["sha256"]) is None:
                raise ValueError(f"Invalid SHA-256 for {name}.")
    except (KeyError, TypeError) as error:
        raise ValueError(f"Invalid manifest fields in {path}.") from error
    return parts


def part_member(archive, names):
    members = archive.infolist()
    for member in members:
        name = member.orig_filename
        basename = name.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
        if basename in names:
            mode = stat.S_IFMT(member.external_attr >> 16)
            if len(members) != 1 or name != basename or mode not in (0, stat.S_IFREG):
                raise ValueError(f"{archive.filename} must contain only the file {basename}.")
            return member
    return None


def find_parts(directory, names):
    if not directory.is_dir():
        raise ValueError(f"Parts directory does not exist at {directory}.")
    found = {}
    for path in sorted(directory.rglob("*")):
        if not path.is_file():
            continue
        try:
            with zipfile.ZipFile(path) as archive:
                member = part_member(archive, names)
        except zipfile.BadZipFile:
            member = None
        name = member.filename if member is not None else path.name
        if name in names:
            if name in found:
                raise ValueError(f"Duplicate inputs for {name} at {found[name][0]} and {path}.")
            found[name] = (path, member is not None)
    missing = sorted(names - found.keys())
    if missing:
        raise ValueError("Missing parts " + ", ".join(missing) + ".")
    return found


def append_part(destination, archive_hash, part, path, wrapped):
    name = part["filename"]
    part_hash = hashlib.sha256()
    size = 0
    with ExitStack() as stack:
        if wrapped:
            archive = stack.enter_context(zipfile.ZipFile(path))
            member = part_member(archive, {name})
            if member is None or member.file_size != part["bytes"]:
                raise ValueError(f"Unexpected ZIP member or byte count for {name} in {path}.")
            source = stack.enter_context(archive.open(member))
        else:
            source = stack.enter_context(path.open("rb"))
        for chunk in iter(lambda: source.read(CHUNK_SIZE), b""):
            size += len(chunk)
            if size > part["bytes"]:
                raise ValueError(f"Unexpected byte count for {name} in {path}.")
            part_hash.update(chunk)
            archive_hash.update(chunk)
            destination.write(chunk)
    if size != part["bytes"]:
        raise ValueError(f"Unexpected byte count for {name} in {path}.")
    if part_hash.hexdigest() != part["sha256"]:
        raise ValueError(f"SHA-256 mismatch for {name} in {path}.")
    return size


def publish(pending, output):
    if os.name == "nt":
        pending.rename(output)
        return
    try:
        os.link(pending, output)
        return
    except OSError as error:
        if error.errno not in (errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS, errno.EXDEV):
            raise
    # Some filesystems only support exclusive creation of the output name.
    with pending.open("rb") as source:
        destination = output.open("xb")
        try:
            with destination:
                shutil.copyfileobj(source, destination, CHUNK_SIZE)
        except BaseException:
            output.unlink()
            raise


def restore(parts_dir, output, manifest_path):
    if output.exists() or output.is_symlink():
        raise FileExistsError(f"Output already exists at {output}.")
    parts = read_manifest(manifest_path)
    inputs = find_parts(parts_dir, {part["filename"] for part in parts})
    archive_hash = hashlib.sha256()
    total = 0
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".pr152-restore-") as scratch:
        pending = Path(scratch) / "archive.zip"
        with pending.open("wb") as destination:
            for part in parts:
                path, wrapped = inputs[part["filename"]]
                total += append_part(destination, archive_hash, part, path, wrapped)
        if total != SOURCE_BYTES or archive_hash.hexdigest() != SOURCE_SHA256:
            raise ValueError("Restored ZIP failed the pinned byte count or SHA-256 check.")
        publish(pending, output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--parts", type=Path, required=True, help="Directory of downloaded parts")
    parser.add_argument("--output", type=Path, required=True, help="Path for the restored ZIP")
    parser.add_argument("--manifest", type=Path, default=Path(__file__).with_name("manifest.json"))
    args = parser.parse_args()
    try:
        restore(args.parts, args.output, args.manifest)
    except (OSError, ValueError, RuntimeError, EOFError, zipfile.BadZipFile, zlib.error) as error:
        parser.exit(1, f"Restore failed. {error}\n")
    except KeyboardInterrupt:
        parser.exit(130, "Restore interrupted.\n")
    print(f"Verified {args.output} ({SOURCE_BYTES} bytes, SHA-256 {SOURCE_SHA256})")


if __name__ == "__main__":
    main()
