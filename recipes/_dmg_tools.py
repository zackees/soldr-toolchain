"""mkfs.hfsplus, hfsplus and dmg for Linux x64: an HFS+ DMG without hdiutil (#253).

mkfs.hfsplus is Apple's newfs_hfs in the Linux port that distributions ship as
hfsplus-tools. hfsplus and dmg come from the revision of mozilla/libdmg-hfsplus
that Firefox pins for its own DMGs. The compression libraries are linked
statically. The tools work on plain files: no root, loop device or FUSE.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

if __package__:
    from . import _linux_tool as linux
else:  # exported beside the Conan recipe
    import _linux_tool as linux

LIBDMG_REVISION = "fa1f1561cad074f5bd75811d3914a4d6191679e1"
VERSION = f"20261207-{LIBDMG_REVISION[:8]}"  # upstream has no usable release: date and revision of libdmg-hfsplus
SOURCES = {
    "libdmg-hfsplus": linux.Source(
        f"https://github.com/mozilla/libdmg-hfsplus/archive/{LIBDMG_REVISION}.tar.gz",
        "edfd8feffd2a4115405116ab1d96e3f25e00e7be7a334ac1851aff02077844e1"),
    "diskdev_cmds": linux.Source(
        "https://src.fedoraproject.org/repo/pkgs/hfsplus-tools/diskdev_cmds-540.1.linux3.tar.gz/"
        "0435afc389b919027b69616ad1b05709/diskdev_cmds-540.1.linux3.tar.gz",
        "b01b203a97f9a3bf36a027c13ddfc59292730552e62722d690d33bd5c24f5497"),
    "zlib": linux.Source("https://github.com/madler/zlib/releases/download/v1.3.1/zlib-1.3.1.tar.gz",
                         "9a93b2b7dfdac77ceba5a558a580e74667dd6fede4585b91eefb60f03b72df23"),
    "bzip2": linux.Source("https://sourceware.org/pub/bzip2/bzip2-1.0.8.tar.gz",
                          "ab5a03176ee106d3f0fa90e381da478ddae405918153cca248e682cd0c4a2269"),
    "xz": linux.Source("https://github.com/tukaani-project/xz/releases/download/v5.8.5/xz-5.8.5.tar.gz",
                       "7393bd41ebac79c9817547f27b599a55db5574978f5902453f5a9e6665fec789"),
    "lzfse": linux.Source("https://github.com/lzfse/lzfse/archive/refs/tags/lzfse-1.0.tar.gz",
                          "cf85f373f09e9177c0b21dbfbb427efaedc02d035d2aade65eb58a3cbf9ad267"),
    # diskdev_cmds refers to the APSL 2.0 but has no copy of it; this one is in Apple's xnu repository.
    "APSL-2.0": linux.Source(
        "https://raw.githubusercontent.com/apple-oss-distributions/xnu/"
        "e13b1fa57645afc8a7b2e7d868fe9845c6b08c40/APPLE_LICENSE",
        "e5881019d8766c1e88a5fe1dbca4ba40c78011d41fcb18f6e9f50df60182685b"),
}
COMPRESSIONS = ("zlib", "bzip2", "lzma", "lzfse")
PROGRAMS = ("mkfs.hfsplus", "hfsplus", "dmg")
LICENSES = {  # shipped name: (source, file)
    "libdmg-hfsplus.GPL-3.0.txt": ("libdmg-hfsplus", "LICENSE"),
    "zlib.txt": ("zlib", "LICENSE"),
    "bzip2.txt": ("bzip2", "LICENSE"),
    "liblzma.0BSD.txt": ("xz", "COPYING.0BSD"),
    "lzfse.BSD-3-Clause.txt": ("lzfse", "LICENSE"),
}
APSL = "share/licenses/diskdev_cmds.APSL-2.0.txt"
SOURCE_ARCHIVE = f"share/source/dmg-tools-{VERSION}-source.tar.xz"
REQUIRED_FILES = (*(f"bin/{name}" for name in PROGRAMS), *(f"share/licenses/{name}" for name in LICENSES),
                  APSL, SOURCE_ARCHIVE, "share/source/README")

UUID_START = "void GenerateVolumeUUID(VolumeUUID *newVolumeID) {\n"
UUID_END = "\t} while ((newVolumeID->v.high == 0) || (newVolumeID->v.low == 0));\n}\n"
# The original hashes the clock and the load average with OpenSSL's SHA-1. On
# Linux that is a weak identifier, and the only use of a large library.
UUID_BODY = UUID_START + """\t/* Changed by zackees/soldr-toolchain, 2026-12-25: read the kernel's random
\t * source instead of a SHA-1 of clock and load average, so no OpenSSL is needed. */
\tFILE *source = fopen("/dev/urandom", "rb");
\tif (source == NULL)
\t\terr(1, "/dev/urandom");
\tdo {
\t\tif (fread(newVolumeID, sizeof(*newVolumeID), 1, source) != 1)
\t\t\terr(1, "/dev/urandom");
\t} while ((newVolumeID->v.high == 0) || (newVolumeID->v.low == 0));
\tfclose(source);
}
"""


def patch_volume_uuid(text: str) -> str:
    """Change makehfs.c's volume identifier; every other line stays Apple's."""
    include = "#include <openssl/sha.h>\n"
    if text.count(include) != 1 or text.count(UUID_START) != 1 or text.count(UUID_END) != 1:
        raise RuntimeError("makehfs.c is not the pinned file")
    start, end = text.index(UUID_START), text.index(UUID_END) + len(UUID_END)
    return (text[:start] + UUID_BODY + text[end:]).replace(include, "")


def check_files(package: Path) -> None:
    missing = [name for name in REQUIRED_FILES if not (package / name).is_file()]
    if missing:
        raise RuntimeError(f"DMG tools unit lacks {missing}")


def quiet(*args: object) -> None:
    """The tools print every file and block; show that only when one fails."""
    result = subprocess.run([str(arg) for arg in args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if result.returncode:
        raise RuntimeError(f"{args} failed: {result.stdout[-2000:].decode(errors='replace')}")


def make_dmg(bin_dir: Path, stage: Path, image: Path, *, volume: str, compression: str) -> None:
    """Reference use of the three tools: a staged directory to a compressed read-only DMG."""
    raw = image.with_suffix(".hfs")
    blocks = sum(-(-path.lstat().st_size // 4096) + 1 for path in stage.rglob("*"))
    with raw.open("wb") as stream:  # sparse; unused space compresses to almost nothing
        stream.truncate(16 * 1024 * 1024 + blocks * 4096 * 11 // 10)
    quiet(bin_dir / "mkfs.hfsplus", "-v", volume, raw)
    quiet(bin_dir / "hfsplus", "--symlinks", "clone_link", "--special-modes", "no", raw, "addall", stage)
    quiet(bin_dir / "dmg", "--compression", compression, "build", raw, image)
    raw.unlink()


def check_round_trip(package: Path) -> None:
    """Content, file modes and symlinks survive every compression, from a moved copy of the unit."""
    with tempfile.TemporaryDirectory() as temporary:
        work = Path(temporary)
        bin_dir, stage = work / "another prefix/bin", work / "stage"
        shutil.copytree(package, bin_dir.parent)
        (stage / "App.app/Contents/MacOS").mkdir(parents=True)
        program = stage / "App.app/Contents/MacOS/App"
        program.write_bytes(os.urandom(1_000_000) + bytes(1_000_000))
        program.chmod(0o755)
        (stage / "App.app/Contents/Info.plist").write_text("<plist/>\n")
        (stage / "Applications").symlink_to("/Applications")
        for compression in COMPRESSIONS:
            image, raw, out = (work / f"{compression}{suffix}" for suffix in (".dmg", ".raw", ""))
            make_dmg(bin_dir, stage, image, volume="Probe", compression=compression)
            quiet(bin_dir / "dmg", "extract", image, raw)
            out.mkdir()
            quiet(bin_dir / "hfsplus", raw, "extractall", "/", out)
            copy = out / program.relative_to(stage)
            if (copy.read_bytes() != program.read_bytes() or copy.stat().st_mode != program.stat().st_mode
                    or os.readlink(out / "Applications") != "/Applications"):
                raise RuntimeError(f"a {compression} image does not read back")


def build(work: Path) -> dict[str, object]:
    package, stage, trees = work / "package", work / "stage", work / "src"
    for path in (package, stage, trees):
        shutil.rmtree(path, ignore_errors=True)
    roots: dict[str, Path] = {}
    for name, source in SOURCES.items():
        archive = linux.fetch(source, work / f"{name}.download")
        if name != "APSL-2.0":
            linux.unpack(archive, trees / name)
            roots[name], = (trees / name).iterdir()
    makehfs = roots["diskdev_cmds"] / "newfs_hfs.tproj/makehfs.c"
    makehfs.write_text(patch_volume_uuid(makehfs.read_text("latin-1")), "latin-1")
    # hfs_format.h includes libuuid's header, but nothing in newfs_hfs uses it.
    uuid = roots["diskdev_cmds"] / "include/uuid/uuid.h"
    uuid.parent.mkdir()
    uuid.write_text("/* Empty file, added by zackees/soldr-toolchain on 2026-12-25 in place of libuuid's. */\n")

    (package / "share/licenses").mkdir(parents=True)
    linux.write_source_archive(trees, [name for name in roots], package / SOURCE_ARCHIVE)

    jobs, cflags = f"-j{min(8, os.cpu_count() or 1)}", f"-O2 -ffile-prefix-map={work}=."
    for path in ("lib", "include"):
        (stage / path).mkdir(parents=True)
    linux.run("./configure", "--static", f"--prefix={stage}", cwd=roots["zlib"], env={"CFLAGS": cflags})
    linux.run("make", jobs, "install", cwd=roots["zlib"])
    linux.run("make", jobs, "libbz2.a", f"CFLAGS={cflags} -D_FILE_OFFSET_BITS=64", cwd=roots["bzip2"])
    shutil.copy2(roots["bzip2"] / "libbz2.a", stage / "lib")
    shutil.copy2(roots["bzip2"] / "bzlib.h", stage / "include")
    linux.run("./configure", f"--prefix={stage}", f"--libdir={stage}/lib", "--disable-shared", "--disable-nls",
              "--disable-doc", "--disable-scripts", *(f"--disable-{name}" for name in ("xz", "xzdec", "lzmadec", "lzmainfo")),
              f"CFLAGS={cflags}", cwd=roots["xz"])
    linux.run("make", jobs, "install", cwd=roots["xz"])
    objects = work / "lzfse-objects"
    shutil.rmtree(objects, ignore_errors=True)
    objects.mkdir()
    lzfse = sorted(path for path in (roots["lzfse"] / "src").glob("*.c") if path.name != "lzfse_main.c")
    linux.run("gcc", *cflags.split(), "-std=c99", "-c", *lzfse, cwd=objects)
    linux.run("ar", "rcs", stage / "lib/liblzfse.a", *sorted(objects.glob("*.o")), cwd=objects)
    shutil.copy2(roots["lzfse"] / "src/lzfse.h", stage / "include")

    build_dir = work / "dmg-build"
    shutil.rmtree(build_dir, ignore_errors=True)
    # Without OpenSSL only FileVault images are missing, which are for Apple's encrypted firmware.
    linux.run("cmake", "-S", roots["libdmg-hfsplus"], "-B", build_dir, "-DCMAKE_BUILD_TYPE=Release",
              "-DCMAKE_DISABLE_FIND_PACKAGE_OpenSSL=ON", f"-DCMAKE_PREFIX_PATH={stage}", "-DBUILD_STATIC=ON",
              f"-DCMAKE_C_FLAGS=-ffile-prefix-map={work}=.", f"-DCMAKE_EXE_LINKER_FLAGS=-L{stage}/lib", cwd=work)
    linux.run("cmake", "--build", build_dir, jobs, "--target", "dmg-bin", "hfsplus", cwd=work)

    tools = roots["diskdev_cmds"]
    (package / "bin").mkdir()
    # These are the flags of its Makefile, less those for the clang blocks that only fsck_hfs uses.
    linux.run("gcc", *cflags.split(), f"-I{tools / 'include'}", "-DDEBUG_BUILD=0", "-D_FILE_OFFSET_BITS=64", "-DLINUX=1",
              "-DBSD=1", '-DVERSION="540.1.linux3"', "-o", package / "bin/mkfs.hfsplus",
              *(tools / "newfs_hfs.tproj" / name for name in ("hfs_endian.c", "makehfs.c", "newfs_hfs.c")), cwd=work)
    shutil.copy2(build_dir / "dmg/dmg", package / "bin/dmg")
    shutil.copy2(build_dir / "hfs/hfsplus", package / "bin/hfsplus")
    linux.run("strip", *(package / "bin" / name for name in PROGRAMS), cwd=work)

    for name, (source, file) in LICENSES.items():
        shutil.copy2(roots[source] / file, package / "share/licenses" / name)
    shutil.copy2(work / "APSL-2.0.download", package / APSL)
    (package / "share/source/README").write_text(
        f"{Path(SOURCE_ARCHIVE).name} is the complete source of the three programs, unpacked from:\n"
        + "".join(f"  {name}: {source.url}\n    sha256 {source.sha256}\n" for name, source in SOURCES.items() if name in roots)
        + "\nIn diskdev_cmds, GenerateVolumeUUID in newfs_hfs.tproj/makehfs.c was changed and\n"
        "include/uuid/uuid.h was added. Everything else is unmodified.\n"
        "How they are built: recipes/_dmg_tools.py in https://github.com/zackees/soldr-toolchain\n\n"
        "bin/dmg, bin/hfsplus: GPL-3.0, with zlib, bzip2, liblzma (0BSD) and lzfse (BSD-3-Clause) linked in.\n"
        "bin/mkfs.hfsplus: Apple Public Source License 2.0. Its Source Code is in the archive above,\n"
        "under the terms of that license.\n", encoding="utf-8")

    check_files(package)
    usage = subprocess.run([str(package / "bin/dmg")], stdout=subprocess.PIPE, text=True).stdout
    absent = [name for name in COMPRESSIONS if name not in usage]
    if absent:
        raise RuntimeError(f"dmg was built without {absent}")
    meta = {
        "tool": "libdmg-hfsplus", "version": VERSION, "shape": "linux-x64-gnu", "compressions": list(COMPRESSIONS),
        "sources": {name: source._asdict() for name, source in SOURCES.items()},
        "programs": {f"bin/{name}": linux.check_elf(package / "bin" / name) for name in PROGRAMS},
    }
    check_round_trip(package)
    (work / "meta.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    return meta
