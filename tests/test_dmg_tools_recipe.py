"""Contracts for the Linux DMG tools unit: mkfs.hfsplus, hfsplus and dmg (#253)."""
from __future__ import annotations

import importlib
import os
import plistlib
import random
import shutil
import struct
import subprocess
from pathlib import Path

import pytest

from scripts import forge_to_catalogue as fc
from scripts.plan_forge_dispatch import build_matrix

ROOT = Path(__file__).resolve().parents[1]
TOOL, SHAPE = "libdmg-hfsplus", "linux-x64-gnu"
unit_only = pytest.mark.skipif(
    "DMG_UNIT" not in os.environ or not shutil.which("7zz"),
    reason="set DMG_UNIT to an extracted unit, with 7-Zip 26 (7zz) on PATH as the second reader")


def helper():
    return importlib.import_module("recipes._dmg_tools")


def test_dmg_tools_are_dispatched_to_the_linux_producer_and_ingested():
    row, = build_matrix(TOOL, helper().VERSION, SHAPE)["include"]
    assert row["linux_x64"] is True and row["recipe_selection"] == "exact"
    assert row["name"] == fc.TOOL_RECIPE_NAME[TOOL][SHAPE] == "libdmg-hfsplus-linux-x64-gnu"
    assert (ROOT / row["recipe_path"] / "conanfile.py").is_file()
    assert fc.DEFAULT_ASSET_NAME[TOOL] == "bundle.tar.zst"
    assert f"          - {TOOL}\n" in (ROOT / ".github/workflows/forge-dispatch.yml").read_text(encoding="utf-8")


def test_every_source_is_pinned_by_version_and_sha256():
    sources = helper().SOURCES
    assert "/fa1f1561cad074f5bd75811d3914a4d6191679e1.tar.gz" in sources["libdmg-hfsplus"].url
    assert "diskdev_cmds-540.1.linux3.tar.gz" in sources["diskdev_cmds"].url
    assert sources["diskdev_cmds"].sha256 == "b01b203a97f9a3bf36a027c13ddfc59292730552e62722d690d33bd5c24f5497"
    assert set(sources) == {"libdmg-hfsplus", "diskdev_cmds", "zlib", "bzip2", "xz", "lzfse", "APSL-2.0"}
    assert all(len(source.sha256) == 64 for source in sources.values())


def test_uuid_change_names_itself_and_drops_the_openssl_dependency():
    dmg = helper()
    before = ("#include <openssl/sha.h>\n" "code\n" + dmg.UUID_START + "SHA1_Init(&context);\n" + dmg.UUID_END + "\nrest\n")
    after = dmg.patch_volume_uuid(before)
    assert "openssl" not in after and "SHA1" not in after and "/dev/urandom" in after
    assert "Changed" in after and "2026-12-25" in after and "code\n" in after and after.endswith("rest\n")
    with pytest.raises(RuntimeError, match="makehfs.c"):
        dmg.patch_volume_uuid(after)


@pytest.mark.parametrize("missing", ["bin/mkfs.hfsplus", "bin/hfsplus", "bin/dmg", "share/licenses/libdmg-hfsplus.GPL-3.0.txt",
                                     "share/licenses/diskdev_cmds.APSL-2.0.txt", "share/source/README"])
def test_package_check_names_a_missing_file(tmp_path, missing):
    dmg = helper()
    for name in dmg.REQUIRED_FILES:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name)
    (tmp_path / missing).unlink()
    with pytest.raises(RuntimeError, match=missing):
        dmg.check_files(tmp_path)


def make_stage(root: Path) -> None:
    """The layout of an application DMG: bundle, framework symlinks, /Applications, hidden files."""
    macos = root / "OBS.app/Contents/MacOS"
    framework = root / "OBS.app/Contents/Frameworks/Core.framework"
    macos.mkdir(parents=True)
    (framework / "Versions/A").mkdir(parents=True)
    (macos / "OBS").write_bytes(random.Random(253).randbytes(3_000_000) + bytes(2_000_000))
    (macos / "OBS").chmod(0o755)
    (framework / "Versions/A/Core").write_bytes(b"core" * 50_000)
    (framework / "Versions/A/Core").chmod(0o755)
    (framework / "Versions/Current").symlink_to("A")
    (framework / "Core").symlink_to("Versions/Current/Core")
    (root / "OBS.app/Contents/Info.plist").write_text("<plist/>\n")
    (root / "OBS.app/Contents/empty").write_bytes(b"")
    (root / "Applications").symlink_to("/Applications")
    (root / ".background").mkdir()
    (root / ".background/background.tiff").write_bytes(b"II*\0" + bytes(9_000))
    (root / "read-only.txt").write_text("read only\n")
    (root / "read-only.txt").chmod(0o444)
    for index in range(400):  # enough records for a catalog tree with index nodes
        path = root / f"OBS.app/Contents/Resources/locale/{index:03}/locale-with-a-long-name-{index}.ini"
        path.parent.mkdir(parents=True)
        path.write_text(f"locale {index}\n")


def tree(root: Path) -> dict[str, tuple]:
    result = {}
    for path in root.rglob("*"):
        name = str(path.relative_to(root))
        if path.is_symlink():
            result[name] = ("link", os.readlink(path))
        elif path.is_dir():
            result[name] = ("dir",)
        else:
            result[name] = ("file", path.stat().st_mode & 0o777, path.read_bytes())
    return result


@unit_only
@pytest.mark.parametrize("compression", ["zlib", "bzip2", "lzma", "lzfse"])
def test_image_reads_back_with_the_unit_and_with_7zip(tmp_path, compression):
    dmg, bin_dir = helper(), Path(os.environ["DMG_UNIT"]) / "bin"
    stage, image, raw = tmp_path / "stage", tmp_path / "out.dmg", tmp_path / "raw.hfs"
    make_stage(stage)
    dmg.make_dmg(bin_dir, stage, image, volume="OBS Studio", compression=compression)

    data = image.read_bytes()
    assert data[-512:-508] == b"koly"
    offset, length = struct.unpack(">QQ", data[-512 + 0xD8:-512 + 0xE8])
    assert "blkx" in plistlib.loads(data[offset:offset + length])["resource-fork"]

    subprocess.run([bin_dir / "dmg", "extract", image, raw], check=True, stdout=subprocess.DEVNULL)
    (tmp_path / "unit").mkdir()
    subprocess.run([bin_dir / "hfsplus", raw, "extractall", "/", tmp_path / "unit"], check=True, stdout=subprocess.DEVNULL)
    assert tree(tmp_path / "unit") == tree(stage)

    # 7-Zip shares no code with the unit. Older versions than 26 lose modes and symlinks or cannot read LZFSE.
    # It checks the CRC-32 of every partition, and turns absolute link targets into targets below its output.
    out = tmp_path / "7z"
    subprocess.run(["7zz", "x", "-snl", f"-o{out}", image], check=True, stdout=subprocess.DEVNULL)
    second = tree(out / "OBS Studio")
    assert second.pop("Applications") == ("link", str(out / "Applications"))
    assert second == {name: entry for name, entry in tree(stage).items() if name != "Applications"}
