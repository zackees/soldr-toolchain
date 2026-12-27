"""glibc-2.17 ALSA (alsa-lib) syslib bundle for the managed GNU/Linux sysroot.

The conda-built glibc 2.17 sysroot in ``gnu-linux-toolchain`` ships no
ALSA headers or ``libasound.so.2``, so Rust audio crates (``alsa-sys`` via
``cpal`` / ``rodio`` / ``kira`` / ``bevy``) fail ``pkg-config`` probes and
linking under the pinned GNU toolchain.

This bundle builds ``alsa-lib`` from pinned upstream source inside
digest-pinned ``manylinux2014_{x86_64,aarch64}`` containers so every symbol
retains the GLIBC 2.17 floor. It ships shared ``libasound.so.2`` (with
``libasound.so`` linker symlink) rather than a static archive so linked
binaries record ``DT_NEEDED: libasound.so.2`` and load the target host's
ALSA/PipeWire/PulseAudio runtime plugins seamlessly.

Bundle layout::

    include/alsa/...
    lib/libasound.so.2.0.0
    lib/libasound.so.2 -> libasound.so.2.0.0
    lib/libasound.so -> libasound.so.2.0.0
    lib/pkgconfig/alsa.pc
    COPYING
    meta.json
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import urllib.request
from pathlib import Path

PINNED_VERSIONS = ("1.2.13",)
ALSA_LIB_VERSION = "1.2.13"
SOURCE_URL = "https://www.alsa-project.org/files/pub/lib/alsa-lib-1.2.13.tar.bz2"
SOURCE_SHA256 = "8c4ff37553cbe89618e187e4c779f71a9bb2a8b27b91f87ed40987cc9233d8f6"

MANYLINUX2014_IMAGES = {
    "linux-x64-gnu": (
        "quay.io/pypa/manylinux2014_x86_64:2025.10.10-1@"
        "sha256:9bc3d6107261c6d6bdd28512778d7b5c2d57f79f5baa5ad4a3533026e4a4237d"
    ),
    "linux-arm64-gnu": (
        "quay.io/pypa/manylinux2014_aarch64:2025.10.10-1@"
        "sha256:7b2ac44ef495149cd8e91323201e8707faa2d9c430a64e8483488c493fed1b95"
    ),
}

SONAME = "libasound.so.2"
LIB_FILE = "libasound.so.2.0.0"
REQUIRED_HEADERS = (
    "include/alsa/asoundlib.h",
    "include/alsa/pcm.h",
    "include/alsa/mixer.h",
    "include/alsa/seq.h",
    "include/alsa/control.h",
    "include/alsa/version.h",
)
ALLOWED_NEEDED = frozenset(
    {
        "libc.so.6",
        "libm.so.6",
        "libdl.so.2",
        "libpthread.so.0",
        "librt.so.1",
        "ld-linux-x86-64.so.2",
        "ld-linux-aarch64.so.1",
    }
)
GLIBC_FLOOR = (2, 17)

_NEEDED_RE = re.compile(r"\(NEEDED\)\s+Shared library: \[([^\]]+)\]")
_SONAME_RE = re.compile(r"\(SONAME\)\s+Library soname: \[([^\]]+)\]")
_RPATH_RE = re.compile(r"\((?:RPATH|RUNPATH)\)\s+Library (?:rpath|runpath): \[([^\]]+)\]")
_GLIBC_RE = re.compile(r"GLIBC_(\d+)\.(\d+)")


def in_manylinux2014(env: dict[str, str] | None = None) -> bool:
    """True when already executing inside Forge's manylinux2014 glibc-2.17 container."""
    environ = os.environ if env is None else env
    return environ.get("FORGE_IN_CONTAINER", "").lower() == "true" or environ.get(
        "AUDITWHEEL_PLAT", ""
    ).startswith("manylinux2014")


def build_script(work_dir: str) -> str:
    return " && ".join(
        [
            f"cd {work_dir}/src/alsa-lib-{ALSA_LIB_VERSION}",
            "./configure --prefix=/usr --libdir=/usr/lib"
            " --enable-shared --disable-static --disable-python"
            " --with-configdir=/usr/share/alsa --with-plugindir=/usr/lib/alsa-lib"
            " CFLAGS='-O2 -fPIC'",
            'make -j"$(nproc)"',
            f"make -C include install DESTDIR={work_dir}/stage",
            f"make -C src install-libLTLIBRARIES DESTDIR={work_dir}/stage",
            f"patchelf --remove-rpath {work_dir}/stage/usr/lib/{LIB_FILE}",
            f"strip --strip-unneeded {work_dir}/stage/usr/lib/{LIB_FILE}",
        ]
    )


def docker_command(shape: str, build_root: Path, *, uid_gid: str) -> list[str]:
    image = MANYLINUX2014_IMAGES.get(shape)
    if image is None:
        raise ValueError(f"alsa does not support {shape}")
    return [
        "docker",
        "run",
        "--rm",
        "--user",
        uid_gid,
        "-v",
        f"{build_root}:/work",
        image,
        "bash",
        "-ec",
        build_script("/work"),
    ]


def render_pkg_config(version: str = ALSA_LIB_VERSION) -> str:
    return (
        "prefix=${pcfiledir}/../..\n"
        "exec_prefix=${prefix}\n"
        "libdir=${prefix}/lib\n"
        "includedir=${prefix}/include\n"
        "\n"
        "Name: alsa\n"
        "Description: Advanced Linux Sound Architecture (ALSA) - Library (glibc 2.17)\n"
        f"Version: {version}\n"
        "Libs: -L${libdir} -lasound\n"
        "Libs.private: -lm -ldl -lpthread -lrt\n"
        "Cflags: -I${includedir}\n"
    )


def parse_needed(dynamic: str) -> list[str]:
    return _NEEDED_RE.findall(dynamic)


def parse_soname(dynamic: str) -> str | None:
    match = _SONAME_RE.search(dynamic)
    return match.group(1) if match else None


def parse_rpath(dynamic: str) -> list[str]:
    return _RPATH_RE.findall(dynamic)


def max_glibc(text: str) -> tuple[int, int] | None:
    versions = {(int(a), int(b)) for a, b in _GLIBC_RE.findall(text)}
    return max(versions) if versions else None


def unexpected_needed(needed: list[str]) -> list[str]:
    return [name for name in needed if name not in ALLOWED_NEEDED]


def _fetch(url: str, sha256: str, dest_dir: Path) -> Path:
    archive = dest_dir / Path(url).name
    if not archive.is_file():
        req = urllib.request.Request(url, headers={"User-Agent": "curl/8.5.0"})
        partial = archive.with_name(archive.name + ".part")
        with urllib.request.urlopen(req, timeout=600) as resp:
            partial.write_bytes(resp.read())
        partial.replace(archive)
    actual = hashlib.sha256(archive.read_bytes()).hexdigest()
    if actual != sha256:
        archive.unlink()
        raise RuntimeError(f"sha256 mismatch for {url}: expected {sha256}, got {actual}")
    return archive


def _readelf(args: list[str], path: Path) -> str:
    readelf = shutil.which("readelf")
    if not readelf:
        raise RuntimeError("host readelf is required")
    return subprocess.run(
        [readelf, *args, str(path)], check=True, capture_output=True, text=True
    ).stdout


def validate_package(package: Path) -> dict[str, object]:
    """Verify headers, shared lib soname/NEEDED/rpath/glibc<=2.17, .pc, and license."""
    for rel in REQUIRED_HEADERS:
        if not (package / rel).is_file():
            raise RuntimeError(f"alsa: package missing {rel}")
    if not (package / "COPYING").is_file():
        raise RuntimeError("alsa: package missing COPYING")

    lib_dir = package / "lib"
    la_files = sorted(p.name for p in lib_dir.glob("*.la"))
    if la_files:
        raise RuntimeError(f"alsa: unexpected libtool archives: {la_files}")

    lib_file = lib_dir / LIB_FILE
    if not lib_file.is_file() or lib_file.is_symlink():
        raise RuntimeError(f"alsa: package missing regular file lib/{LIB_FILE}")
    for link_name in (SONAME, "libasound.so"):
        link = lib_dir / link_name
        if not link.is_symlink() or os.readlink(link) != LIB_FILE:
            raise RuntimeError(f"alsa: lib/{link_name} must symlink to {LIB_FILE}")

    dynamic = _readelf(["-d"], lib_file)
    if parse_soname(dynamic) != SONAME:
        raise RuntimeError(f"alsa: lib/{LIB_FILE} has soname {parse_soname(dynamic)!r}")
    rpaths = parse_rpath(dynamic)
    if rpaths:
        raise RuntimeError(f"alsa: lib/{LIB_FILE} must not embed RPATH/RUNPATH: {rpaths}")
    needed = parse_needed(dynamic)
    extra = unexpected_needed(needed)
    if extra:
        raise RuntimeError(f"alsa: lib/{LIB_FILE} has unexpected NEEDED entries: {extra}")
    measured = max_glibc(_readelf(["--version-info"], lib_file))
    if measured and measured > GLIBC_FLOOR:
        raise RuntimeError(
            f"alsa: lib/{LIB_FILE} requires GLIBC_{measured[0]}.{measured[1]} > 2.17"
        )

    pc_file = lib_dir / "pkgconfig" / "alsa.pc"
    if not pc_file.is_file():
        raise RuntimeError("alsa: package missing lib/pkgconfig/alsa.pc")
    pc_text = pc_file.read_text(encoding="utf-8")
    if "prefix=${pcfiledir}/../..\n" not in pc_text or "/work/" in pc_text:
        raise RuntimeError("alsa: lib/pkgconfig/alsa.pc is not relocatable")

    return {
        LIB_FILE: {
            "soname": SONAME,
            "needed": needed,
            "max_glibc": measured and f"{measured[0]}.{measured[1]}",
        }
    }


def build_bundle(*, version: str, shape: str, build_folder: Path, output) -> dict[str, object]:
    if version not in PINNED_VERSIONS:
        raise ValueError(f"unsupported version {version}; supported: {PINNED_VERSIONS}")
    if shape not in MANYLINUX2014_IMAGES:
        raise ValueError(f"unsupported shape {shape}")

    work = Path(build_folder).resolve()
    src = work / "src"
    stage = work / "stage"
    package = work / "package"
    for path in (src, stage, package):
        if path.exists():
            shutil.rmtree(path)
    src.mkdir(parents=True)
    stage.mkdir(parents=True)
    package.mkdir(parents=True)

    archive = _fetch(SOURCE_URL, SOURCE_SHA256, work)
    with tarfile.open(archive, "r:bz2") as tf:
        tf.extractall(src)

    if in_manylinux2014():
        output.info(f"building alsa-lib {ALSA_LIB_VERSION} for {shape} directly inside manylinux2014")
        subprocess.run(["bash", "-ec", build_script(str(work))], check=True)
    else:
        if not shutil.which("docker"):
            raise RuntimeError("Docker is required to build against glibc 2.17 outside manylinux2014")
        output.info(f"building alsa-lib {ALSA_LIB_VERSION} for {shape} inside manylinux2014")
        subprocess.run(
            docker_command(shape, work, uid_gid=f"{os.getuid()}:{os.getgid()}"),
            check=True,
        )

    shutil.copytree(stage / "usr" / "include", package / "include")
    lib_dst = package / "lib"
    lib_dst.mkdir(parents=True)
    shutil.copy2((stage / "usr" / "lib" / LIB_FILE).resolve(), lib_dst / LIB_FILE)
    os.symlink(LIB_FILE, lib_dst / SONAME)
    os.symlink(LIB_FILE, lib_dst / "libasound.so")

    pc_dir = lib_dst / "pkgconfig"
    pc_dir.mkdir(parents=True)
    (pc_dir / "alsa.pc").write_text(render_pkg_config(version), encoding="utf-8")

    shutil.copy2(src / f"alsa-lib-{ALSA_LIB_VERSION}" / "COPYING", package / "COPYING")

    report = validate_package(package)
    meta = {
        "tool": "alsa",
        "version": version,
        "shape": shape,
        "source_url": SOURCE_URL,
        "source_sha256": SOURCE_SHA256,
        "image": MANYLINUX2014_IMAGES[shape],
        "libraries": report,
    }
    (work / "meta.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    return meta
