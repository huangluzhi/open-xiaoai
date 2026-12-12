"""Verify an unchanged, temporary SquashFS repack with the local WSL tools."""

import argparse
from collections import Counter
import hashlib
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile


DEFAULT_IMAGE = (
    Path(__file__).resolve().parent / "backups" / "factory" / "LX06_1.94.41_system1.squashfs"
)
IMAGE_LIMIT = 40 * 1024 * 1024
SUPERBLOCK = struct.Struct("<5I6H8Q")
COMPRESSOR_OPTIONS_FLAG = 0x400
NO_XATTRS_FLAG = 0x200


def read_superblock(image):
    with image.open("rb") as stream:
        values = SUPERBLOCK.unpack(stream.read(SUPERBLOCK.size))
        magic, inode_count, image_time, block_size = values[:4]
        compression, _, flags, _, major, minor = values[5:11]
        bytes_used = values[12]
        if (magic, major, minor, compression) != (0x73717368, 4, 0, 4):
            raise ValueError(f"{image.name}: expected XZ SquashFS 4.0")
        if not flags & NO_XATTRS_FLAG:
            raise ValueError(f"{image.name}: extended attributes are outside this verifier's scope")
        if not SUPERBLOCK.size <= bytes_used <= image.stat().st_size:
            raise ValueError(f"{image.name}: invalid SquashFS length")
        options_size = 0
        if flags & COMPRESSOR_OPTIONS_FLAG:
            size_field, = struct.unpack("<H", stream.read(2))
            options_size = size_field & 0x7FFF
    return inode_count, image_time, block_size, bytes_used, options_size


def export_pseudo(image, destination):
    subprocess.run(
        ["unsquashfs", "-strict-errors", "-no-progress", "-pf", str(destination), str(image)],
        check=True, stdout=subprocess.DEVNULL
    )


def read_entries(pseudo):
    entries = {}
    with pseudo.open("rb") as stream:
        for line in stream:
            if line == b"# START OF DATA - DO NOT MODIFY\n":
                if next(stream) != b"#\n":
                    raise ValueError("Invalid pseudo-file data boundary")
                return entries, stream.tell()
            if line == b"#\n":
                continue
            fields = line.removesuffix(b"\n").split(b" ", 6)
            if len(fields) < 6:
                raise ValueError("Invalid pseudo-file record")
            path, kind, timestamp, mode, uid, gid = fields[:6]
            if not path or b"\\" in path or path in entries:
                raise ValueError("Ambiguous or escaped path in pseudo file")
            if kind not in {b"D", b"R", b"S", b"C", b"B"}:
                raise ValueError(f"Unsupported pseudo-file type {kind!r}")
            payload = fields[6] if len(fields) == 7 else b""
            entries[path] = (kind, timestamp, mode, uid, gid, payload)
    raise ValueError("Missing pseudo-file data boundary")


def digest_file(stream, data_start, payload):
    length, offset = (int(value) for value in payload.split())
    if length < 0 or offset < 0:
        raise ValueError("Invalid pseudo-file data range")
    stream.seek(data_start + offset)
    digest = hashlib.sha256()
    remaining = length
    while remaining:
        data = stream.read(min(remaining, 1024 * 1024))
        if not data:
            raise ValueError("Truncated pseudo-file contents")
        digest.update(data)
        remaining -= len(data)
    return length, digest.hexdigest()


def normalized_entries(pseudo):
    entries, data_start = read_entries(pseudo)
    with pseudo.open("rb") as stream:
        return {
            path: entry[:5] + (
                digest_file(stream, data_start, entry[5]) if entry[0] == b"R" else entry[5],
            )
            for path, entry in entries.items()
        }


def verify(image):
    for tool in ("unsquashfs", "mksquashfs"):
        if shutil.which(tool) is None:
            raise RuntimeError(f"Missing WSL tool {tool}")
    inode_count, image_time, block_size, bytes_used, options_size = read_superblock(image)
    with tempfile.TemporaryDirectory(prefix="lx06-repack-") as work_dir:
        work = Path(work_dir)
        empty = work / "empty"
        empty.mkdir()
        source_pseudo = work / "source.pf"
        rebuilt_pseudo = work / "rebuilt.pf"
        rebuilt = work / "rebuilt.squashfs"

        export_pseudo(image, source_pseudo)
        before = normalized_entries(source_pseudo)
        if len(before) != inode_count:
            raise ValueError("The source inode count differs from the exported path count")
        kind, timestamp, mode, uid, gid, _ = before[b"/"]
        if kind != b"D":
            raise ValueError("SquashFS root record is not a directory")

        subprocess.run(
            [
                "mksquashfs", str(empty), str(rebuilt), "-noappend", "-no-progress",
                "-processors", "4", "-no-xattrs", "-comp", "xz", "-b", str(block_size),
                "-mkfs-time", str(image_time), "-root-time", timestamp.decode("ascii"),
                "-root-mode", mode.decode("ascii"), "-root-uid", uid.decode("ascii"),
                "-root-gid", gid.decode("ascii"), "-pf", str(source_pseudo),
            ],
            check=True, stdout=subprocess.DEVNULL,
        )
        rebuilt_size = rebuilt.stat().st_size
        _, _, _, rebuilt_used, rebuilt_options_size = read_superblock(rebuilt)
        if rebuilt_size > IMAGE_LIMIT:
            raise ValueError(f"Rebuilt file uses {rebuilt_size:,} bytes, over the 40 MiB reference")
        export_pseudo(rebuilt, rebuilt_pseudo)
        after = normalized_entries(rebuilt_pseudo)
        differences = sorted(
            path for path in before.keys() | after.keys() if before.get(path) != after.get(path)
        )
        if differences:
            raise ValueError(f"{len(differences)} entries differ, first entries: {differences[:10]!r}")
        counts = Counter(entry[0] for entry in before.values())
        print(f"Original {image.stat().st_size:,} bytes ({bytes_used:,} used)")
        print(f"Rebuilt {rebuilt_size:,} bytes ({rebuilt_used:,} used)")
        print(f"Margin against the 40 MiB reference: {IMAGE_LIMIT - rebuilt_size:,} bytes")
        print(f"Stored XZ options length: original {options_size}, rebuilt {rebuilt_options_size}")
        print(
            f"Verified {len(before):,} paths: {counts[b'R']:,} files, {counts[b'D']:,} directories, "
            f"{counts[b'S']:,} symlinks, {counts[b'C'] + counts[b'B']:,} device nodes."
        )
        print("Matched file contents, paths, modes, ownership, timestamps, link targets and device IDs.")
        print("Temporary repack is removed on exit. Compression settings and device boot remain unverified.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", type=Path, nargs="?", default=DEFAULT_IMAGE)
    args = parser.parse_args()
    verify(args.image.resolve(strict=True))


if __name__ == "__main__":
    main()
