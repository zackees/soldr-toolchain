"""Contracts for the alsa (alsa-lib) glibc-2.17 syslib recipe."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from scripts import forge_to_catalogue as fc
from scripts.plan_forge_dispatch import build_matrix

ROOT = Path(__file__).resolve().parents[1]
RECIPES_DIR = ROOT / "recipes"
SHAPES = ("linux-arm64-gnu", "linux-x64-gnu")


def _load_helper():
    path = RECIPES_DIR / "_alsa.py"
    spec = importlib.util.spec_from_file_location("_alsa", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_pins_source_images_and_version():
    helper = _load_helper()
    assert helper.PINNED_VERSIONS == ("1.2.13",)
    assert helper.SOURCE_URL == "https://www.alsa-project.org/files/pub/lib/alsa-lib-1.2.13.tar.bz2"
    assert helper.SOURCE_SHA256 == "8c4ff37553cbe89618e187e4c779f71a9bb2a8b27b91f87ed40987cc9233d8f6"
    assert set(helper.MANYLINUX2014_IMAGES) == set(SHAPES)
    for shape, image in helper.MANYLINUX2014_IMAGES.items():
        arch = "aarch64" if "arm64" in shape else "x86_64"
        assert image.startswith(f"quay.io/pypa/manylinux2014_{arch}:")
        assert "@sha256:" in image


def test_docker_command_builds_shared_alsa_without_rpath():
    helper = _load_helper()
    argv = helper.docker_command("linux-x64-gnu", Path("/b"), uid_gid="1000:1000")
    assert argv[:3] == ["docker", "run", "--rm"]
    assert argv[argv.index("--user") + 1] == "1000:1000"
    assert "/b:/work" in argv
    assert helper.MANYLINUX2014_IMAGES["linux-x64-gnu"] in argv
    script = argv[-1]
    for flag in (
        "--enable-shared",
        "--disable-static",
        "--disable-python",
        "--with-configdir=/usr/share/alsa",
        "--with-plugindir=/usr/lib/alsa-lib",
        "DESTDIR=/work/stage",
        "patchelf --remove-rpath",
        "strip --strip-unneeded",
    ):
        assert flag in script
    with pytest.raises(ValueError):
        helper.docker_command("linux-x64-musl", Path("/b"), uid_gid="0:0")


def test_detects_in_container_execution():
    helper = _load_helper()
    assert helper.in_manylinux2014({"FORGE_IN_CONTAINER": "true"}) is True
    assert helper.in_manylinux2014({"AUDITWHEEL_PLAT": "manylinux2014_x86_64"}) is True
    assert helper.in_manylinux2014({}) is False
    assert "DESTDIR=/tmp/build/stage" in helper.build_script("/tmp/build")


def test_pkg_config_is_relocatable():
    helper = _load_helper()
    pc = helper.render_pkg_config("1.2.13")
    assert "prefix=${pcfiledir}/../..\n" in pc
    assert "Name: alsa\n" in pc
    assert "Version: 1.2.13\n" in pc
    assert "Libs: -L${libdir} -lasound\n" in pc
    assert "Cflags: -I${includedir}\n" in pc
    assert "/work/" not in pc


def test_parses_needed_soname_rpath_and_glibc():
    helper = _load_helper()
    dynamic = """
 0x0000000000000001 (NEEDED)             Shared library: [libm.so.6]
 0x0000000000000001 (NEEDED)             Shared library: [libc.so.6]
 0x000000000000000e (SONAME)             Library soname: [libasound.so.2]
 0x000000000000000f (RPATH)              Library rpath: [/work/stage/lib]
"""
    assert helper.parse_needed(dynamic) == ["libm.so.6", "libc.so.6"]
    assert helper.parse_soname(dynamic) == "libasound.so.2"
    assert helper.parse_rpath(dynamic) == ["/work/stage/lib"]
    assert helper.max_glibc("GLIBC_2.2.5 GLIBC_2.14 GLIBC_2.3") == (2, 14)


@pytest.mark.parametrize(
    ("needed", "ok"),
    [
        (["libc.so.6", "libm.so.6", "libdl.so.2", "libpthread.so.0", "librt.so.1"], True),
        (["libc.so.6", "ld-linux-aarch64.so.1"], True),
        (["libc.so.6", "libpython3.12.so"], False),
    ],
)
def test_needed_closure_allows_only_glibc_core(needed, ok):
    helper = _load_helper()
    assert helper.unexpected_needed(needed) == (
        [] if ok else [n for n in needed if n not in helper.ALLOWED_NEEDED]
    )


def test_recipe_dirs_dispatch_and_ingest_mapping():
    dispatch_yml = (ROOT / ".github/workflows/forge-dispatch.yml").read_text(encoding="utf-8")
    assert "          - alsa\n" in dispatch_yml
    for shape in SHAPES:
        recipe = RECIPES_DIR / f"alsa-{shape}"
        conanfile = (recipe / "conanfile.py").read_text(encoding="utf-8")
        assert f'name = "alsa-{shape}"' in conanfile
        assert f'SHAPE = "{shape}"' in conanfile
    assert fc.TOOL_RECIPE_NAME["alsa"] == {shape: f"alsa-{shape}" for shape in SHAPES}
    assert fc.DEFAULT_ASSET_NAME["alsa"] == "bundle.tar.zst"
    matrix = build_matrix("alsa", "1.2.13", "all")["include"]
    assert sorted(row["shape"] for row in matrix) == sorted(SHAPES)
    for row in matrix:
        expected_flag = "linux_x64" if row["shape"] == "linux-x64-gnu" else "linux_arm64"
        assert row[expected_flag] is True
        assert row["recipe_path"] == f"recipes/alsa-{row['shape']}"
