"""glibc-2.17 XCB (libxcb + xorgproto + libXau + libXdmcp) syslib bundle.

The conda-built glibc 2.17 sysroot in ``gnu-linux-toolchain`` ships no
XCB / X11 protocol headers or libraries, so Linux GUI crates (``xcb``,
``x11rb``, ``winit``, ``eframe``/``egui``, ``glutin``, ``arboard``) fail
``pkg-config`` probes and linking under the pinned GNU toolchain.

This bundle builds ``xorgproto``, ``libXau``, ``libXdmcp``, ``xcb-proto``
(build-time codegen), and ``libxcb`` from pinned X.Org sources inside
digest-pinned ``manylinux2014_{x86_64,aarch64}`` containers so every
shipped shared library retains the GLIBC 2.17 floor and carries zero
embedded ``RPATH``/``RUNPATH``.

Bundle layout::

    include/xcb/...
    include/X11/...
    lib/libxcb*.so*
    lib/libXau.so*
    lib/libXdmcp.so*
    lib/pkgconfig/*.pc   (relocatable, prefix=${pcfiledir}/../..)
    LICENSE.*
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

PINNED_VERSIONS = ("1.17.0",)
LIBXCB_VERSION = "1.17.0"
XORGPROTO_VERSION = "2024.1"
LIBXAU_VERSION = "1.0.12"
LIBXDMCP_VERSION = "1.1.5"
XCB_PROTO_VERSION = "1.17.0"

SOURCES: dict[str, tuple[str, str]] = {
    "xorgproto": (
        f"https://xorg.freedesktop.org/archive/individual/proto/xorgproto-{XORGPROTO_VERSION}.tar.xz",
        "372225fd40815b8423547f5d890c5debc72e88b91088fbfb13158c20495ccb59",
    ),
    "libXau": (
        f"https://xorg.freedesktop.org/archive/individual/lib/libXau-{LIBXAU_VERSION}.tar.xz",
        "74d0e4dfa3d39ad8939e99bda37f5967aba528211076828464d2777d477fc0fb",
    ),
    "libXdmcp": (
        f"https://xorg.freedesktop.org/archive/individual/lib/libXdmcp-{LIBXDMCP_VERSION}.tar.xz",
        "d8a5222828c3adab70adf69a5583f1d32eb5ece04304f7f8392b6a353aa2228c",
    ),
    "xcb-proto": (
        f"https://xorg.freedesktop.org/archive/individual/proto/xcb-proto-{XCB_PROTO_VERSION}.tar.xz",
        "2c1bacd2110f4799f74de6ebb714b94cf6f80fb112316b1219480fd22562148c",
    ),
    "libxcb": (
        f"https://xorg.freedesktop.org/archive/individual/lib/libxcb-{LIBXCB_VERSION}.tar.xz",
        "599ebf9996710fea71622e6e184f3a8ad5b43d0e5fa8c4e407123c88a59a6d55",
    ),
}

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

REQUIRED_HEADERS = (
    "include/xcb/xcb.h",
    "include/xcb/xproto.h",
    "include/xcb/shape.h",
    "include/xcb/xfixes.h",
    "include/xcb/render.h",
    "include/xcb/randr.h",
    "include/xcb/xkb.h",
    "include/xcb/shm.h",
    "include/X11/Xauth.h",
    "include/X11/Xdmcp.h",
)

REQUIRED_PC_FILES = (
    "xcb.pc",
    "xcb-shape.pc",
    "xcb-xfixes.pc",
    "xcb-render.pc",
    "xcb-randr.pc",
    "xcb-xkb.pc",
    "xcb-shm.pc",
    "xcb-glx.pc",
    "xcb-dri3.pc",
    "xcb-present.pc",
    "xcb-xinput.pc",
    "xau.pc",
    "xdmcp.pc",
    "xproto.pc",
)

REQUIRED_LIBS = (
    "libxcb.so",
    "libxcb.so.1",
    "libXau.so",
    "libXau.so.6",
    "libXdmcp.so",
    "libXdmcp.so.6",
)

# Core glibc libraries allowed in DT_NEEDED alongside libraries shipped in this bundle.
GLIBC_CORE_NEEDED = frozenset(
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
    stage = f"{work_dir}/stage"
    return " && ".join(
        [
            f"export PKG_CONFIG_PATH={stage}/lib/pkgconfig:{stage}/share/pkgconfig",
            f"export CPPFLAGS='-I{stage}/include'",
            f"export LDFLAGS='-L{stage}/lib -Wl,-rpath-link,{stage}/lib'",
            "export CFLAGS='-O2 -fPIC'",
            "export PYTHON=/opt/python/cp312-cp312/bin/python3",
            f"cd {work_dir}/src/xorgproto-{XORGPROTO_VERSION}",
            f"./configure --prefix={stage} --datadir={stage}/lib",
            'make -j"$(nproc)" && make install',
            f"cd {work_dir}/src/libXau-{LIBXAU_VERSION}",
            f"./configure --prefix={stage} --libdir={stage}/lib"
            " --enable-shared --disable-static",
            'make -j"$(nproc)" && make install',
            f"cd {work_dir}/src/libXdmcp-{LIBXDMCP_VERSION}",
            f"./configure --prefix={stage} --libdir={stage}/lib"
            " --enable-shared --disable-static --disable-docs",
            'make -j"$(nproc)" && make install',
            f"cd {work_dir}/src/xcb-proto-{XCB_PROTO_VERSION}",
            f"./configure --prefix={stage} --datadir={stage}/lib",
            'make -j"$(nproc)" && make install',
            f"cd {work_dir}/src/libxcb-{LIBXCB_VERSION}",
            f"./configure --prefix={stage} --libdir={stage}/lib"
            " --enable-shared --disable-static --disable-devel-docs --without-doxygen",
            'make -j"$(nproc)" && make install',
            f"for f in {stage}/lib/*.so.*; do"
            ' [ -f "$f" ] && [ ! -L "$f" ] && patchelf --remove-rpath "$f" && strip --strip-unneeded "$f";'
            " done",
        ]
    )


def docker_command(shape: str, build_root: Path, *, uid_gid: str) -> list[str]:
    image = MANYLINUX2014_IMAGES.get(shape)
    if image is None:
        raise ValueError(f"xcb does not support {shape}")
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


def relocate_pkg_config_text(text: str, abs_prefix: str = "/work/stage") -> str:
    """Rewrite an installed .pc file so prefix/libdir/includedir are relocatable."""
    replacements = {
        "prefix": "${pcfiledir}/../..",
        "exec_prefix": "${prefix}",
        "libdir": "${prefix}/lib",
        "includedir": "${prefix}/include",
    }
    out: list[str] = []
    for line in text.splitlines():
        key, sep, _ = line.partition("=")
        if sep and key.strip() in replacements and ":" not in key:
            out.append(f"{key.strip()}={replacements[key.strip()]}")
            continue
        out.append(line.replace(abs_prefix, "${prefix}"))
    return "\n".join(out) + "\n"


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


def unexpected_needed(needed: list[str], shipped_sonames: frozenset[str]) -> list[str]:
    allowed = GLIBC_CORE_NEEDED | shipped_sonames
    return [name for name in needed if name not in allowed]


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
    """Verify headers, shared libs (soname/NEEDED/rpath/glibc<=2.17), .pc files, and licenses."""
    for rel in REQUIRED_HEADERS:
        if not (package / rel).is_file():
            raise RuntimeError(f"xcb: package missing {rel}")

    lib_dir = package / "lib"
    if not lib_dir.is_dir():
        raise RuntimeError("xcb: package missing lib/")
    la_files = sorted(p.name for p in lib_dir.glob("*.la"))
    if la_files:
        raise RuntimeError(f"xcb: unexpected libtool archives: {la_files}")
    if (package / "share").exists():
        raise RuntimeError("xcb: package must omit share/ (manpages/docs)")

    for req_lib in REQUIRED_LIBS:
        if not (lib_dir / req_lib).exists():
            raise RuntimeError(f"xcb: package missing lib/{req_lib}")

    regular_sos = sorted(
        p for p in lib_dir.glob("*.so.*") if p.is_file() and not p.is_symlink()
    )
    if not regular_sos:
        raise RuntimeError("xcb: package contains no shared libraries")

    dynamics: dict[Path, str] = {}
    shipped_sonames: set[str] = set()
    for path in regular_sos:
        dyn = _readelf(["-d"], path)
        dynamics[path] = dyn
        soname = parse_soname(dyn)
        if not soname:
            raise RuntimeError(f"xcb: lib/{path.name} has no SONAME")
        shipped_sonames.add(soname)

    allowed_sonames = frozenset(shipped_sonames)
    report: dict[str, object] = {}
    for path in regular_sos:
        dyn = dynamics[path]
        rpaths = parse_rpath(dyn)
        if rpaths:
            raise RuntimeError(f"xcb: lib/{path.name} must not embed RPATH/RUNPATH: {rpaths}")
        needed = parse_needed(dyn)
        extra = unexpected_needed(needed, allowed_sonames)
        if extra:
            raise RuntimeError(f"xcb: lib/{path.name} has unexpected NEEDED entries: {extra}")
        measured = max_glibc(_readelf(["--version-info"], path))
        if measured and measured > GLIBC_FLOOR:
            raise RuntimeError(
                f"xcb: lib/{path.name} requires GLIBC_{measured[0]}.{measured[1]} > 2.17"
            )
        report[path.name] = {
            "soname": parse_soname(dyn),
            "needed": needed,
            "max_glibc": measured and f"{measured[0]}.{measured[1]}",
        }

    pc_dir = lib_dir / "pkgconfig"
    if not pc_dir.is_dir():
        raise RuntimeError("xcb: package missing lib/pkgconfig/")
    for pc_name in REQUIRED_PC_FILES:
        if not (pc_dir / pc_name).is_file():
            raise RuntimeError(f"xcb: package missing lib/pkgconfig/{pc_name}")
    for pc_file in sorted(pc_dir.glob("*.pc")):
        text = pc_file.read_text(encoding="utf-8")
        if "prefix=${pcfiledir}/../..\n" not in text or "/work/" in text:
            raise RuntimeError(f"xcb: lib/pkgconfig/{pc_file.name} is not relocatable")

    if not (package / "LICENSE.libxcb").is_file():
        raise RuntimeError("xcb: package missing LICENSE.libxcb")

    return report


def _copy_shared_libs(stage_lib: Path, dest_lib: Path) -> None:
    dest_lib.mkdir(parents=True, exist_ok=True)
    for entry in sorted(stage_lib.iterdir()):
        if not (entry.name.endswith(".so") or ".so." in entry.name):
            continue
        target = dest_lib / entry.name
        if entry.is_symlink():
            os.symlink(os.readlink(entry), target)
        elif entry.is_file():
            shutil.copy2(entry, target)


def _copy_pkg_config(stage: Path, dest_lib: Path, *, stage_prefix: str) -> None:
    pc_dst = dest_lib / "pkgconfig"
    pc_dst.mkdir(parents=True, exist_ok=True)
    for src_dir in (stage / "lib" / "pkgconfig", stage / "share" / "pkgconfig"):
        if not src_dir.is_dir():
            continue
        for pc_file in sorted(src_dir.glob("*.pc")):
            if pc_file.name == "xcb-proto.pc":
                # xcb-proto is build-time XML/Python codegen only, not a linkable library.
                continue
            text = pc_file.read_text(encoding="utf-8")
            (pc_dst / pc_file.name).write_text(
                relocate_pkg_config_text(text, abs_prefix=stage_prefix), encoding="utf-8"
            )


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

    for url, sha256 in SOURCES.values():
        archive = _fetch(url, sha256, work)
        with tarfile.open(archive) as tf:
            tf.extractall(src)

    if in_manylinux2014():
        output.info(f"building libxcb {LIBXCB_VERSION} stack for {shape} directly inside manylinux2014")
        subprocess.run(["bash", "-ec", build_script(str(work))], check=True)
        stage_prefix = str(stage)
    else:
        if not shutil.which("docker"):
            raise RuntimeError("Docker is required to build against glibc 2.17 outside manylinux2014")
        output.info(f"building libxcb {LIBXCB_VERSION} stack for {shape} inside manylinux2014")
        subprocess.run(
            docker_command(shape, work, uid_gid=f"{os.getuid()}:{os.getgid()}"),
            check=True,
        )
        stage_prefix = "/work/stage"

    shutil.copytree(stage / "include", package / "include")
    _copy_shared_libs(stage / "lib", package / "lib")
    _copy_pkg_config(stage, package / "lib", stage_prefix=stage_prefix)

    for src_dir_name, license_name in (
        (f"libxcb-{LIBXCB_VERSION}", "LICENSE.libxcb"),
        (f"libXau-{LIBXAU_VERSION}", "LICENSE.libXau"),
        (f"libXdmcp-{LIBXDMCP_VERSION}", "LICENSE.libXdmcp"),
        (f"xorgproto-{XORGPROTO_VERSION}", "LICENSE.xorgproto"),
        (f"xcb-proto-{XCB_PROTO_VERSION}", "LICENSE.xcb-proto"),
    ):
        for candidate in ("COPYING", "COPYING-x11proto"):
            src_license = src / src_dir_name / candidate
            if src_license.is_file():
                shutil.copy2(src_license, package / license_name)
                break

    report = validate_package(package)
    meta = {
        "tool": "xcb",
        "version": version,
        "shape": shape,
        "sources": {name: {"url": url, "sha256": sha} for name, (url, sha) in SOURCES.items()},
        "image": MANYLINUX2014_IMAGES[shape],
        "libraries": report,
    }
    (work / "meta.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    return meta
