"""Shared checks for tools compiled from pinned source in Forge's manylinux2014 lane.

Used by the widl (#268) and DMG tools (#253) recipes. Stdlib only: the module is
exported beside each recipe and imported by Conan inside the container.
"""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
import tarfile
import urllib.request
from pathlib import Path
from typing import NamedTuple

GLIBC_FLOOR = (2, 17)
GLIBC_LIBRARIES = frozenset({"libc.so.6", "libm.so.6", "libdl.so.2", "libpthread.so.0", "librt.so.1"})


class Source(NamedTuple):
    url: str
    sha256: str


def fetch(source: Source, dest: Path) -> Path:
    """Download one pinned file. Bytes with another sha256 are never left on disk."""
    request = urllib.request.Request(source.url, headers={"User-Agent": "curl/8.5.0"})
    with urllib.request.urlopen(request, timeout=600) as response:
        data = response.read()
    actual = hashlib.sha256(data).hexdigest()
    if actual != source.sha256:
        raise RuntimeError(f"sha256 mismatch for {source.url}: expected {source.sha256}, got {actual}")
    dest.write_bytes(data)
    return dest


def unpack(archive: Path, dest: Path) -> None:
    dest.mkdir(parents=True)
    with tarfile.open(archive) as tar:
        tar.extractall(dest, filter="data")


def run(*args: object, cwd: Path, env: dict[str, str] | None = None) -> None:
    argv = [str(arg) for arg in args]
    print("+ " + " ".join(argv), flush=True)
    subprocess.run(argv, cwd=cwd, env={**os.environ, **(env or {})}, check=True)


def readelf(flag: str, path: Path) -> str:
    return subprocess.run(["readelf", "-W", flag, str(path)], check=True, capture_output=True, text=True).stdout


def check_elf(path: Path) -> dict[str, object]:
    """A shipped program may load glibc only, and no symbol newer than the 2.17 floor."""
    needed = re.findall(r"\(NEEDED\)\s+Shared library: \[([^\]]+)\]", readelf("-d", path))
    foreign = sorted(set(needed) - GLIBC_LIBRARIES)
    if foreign:
        raise RuntimeError(f"{path.name} needs libraries the unit does not ship: {foreign}")
    versions = re.findall(r"GLIBC_(\d+)\.(\d+)", readelf("--version-info", path))
    newest = max(((int(major), int(minor)) for major, minor in versions), default=GLIBC_FLOOR)
    if newest > GLIBC_FLOOR:
        raise RuntimeError(f"{path.name} requires glibc {newest[0]}.{newest[1]}, above the 2.17 floor")
    return {"needed": needed, "max_glibc": f"{newest[0]}.{newest[1]}"}


def write_source_archive(root: Path, members: list[str], dest: Path) -> None:
    """Pack source files so equal content gives equal bytes."""
    files = sorted(path for member in members for path in
                   ([root / member] if not (root / member).is_dir() else (root / member).rglob("*"))
                   if path.is_symlink() or path.is_file())
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(dest, "w:xz", format=tarfile.PAX_FORMAT) as tar:
        for path in files:
            info = tar.gettarinfo(str(path), str(path.relative_to(root)))
            info.mtime, info.uid, info.gid, info.uname, info.gname = 0, 0, 0, "", ""
            info.mode = 0o755 if info.mode & 0o100 else 0o644
            if info.isreg():
                with path.open("rb") as stream:
                    tar.addfile(info, stream)
            else:
                tar.addfile(info)
