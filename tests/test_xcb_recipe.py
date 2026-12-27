"""Contracts for the xcb (libxcb + xorgproto + libXau + libXdmcp) glibc-2.17 syslib recipe."""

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
    path = RECIPES_DIR / "_xcb.py"
    spec = importlib.util.spec_from_file_location("_xcb", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_pins_sources_images_and_version():
    helper = _load_helper()
    assert helper.PINNED_VERSIONS == ("1.17.0",)
    assert set(helper.SOURCES) == {"xorgproto", "libXau", "libXdmcp", "xcb-proto", "libxcb"}
    for name, (url, sha) in helper.SOURCES.items():
        assert url.startswith("https://xorg.freedesktop.org/archive/individual/"), name
        assert len(sha) == 64 and all(c in "0123456789abcdef" for c in sha), name
    assert set(helper.MANYLINUX2014_IMAGES) == set(SHAPES)
    for shape, image in helper.MANYLINUX2014_IMAGES.items():
        arch = "aarch64" if "arm64" in shape else "x86_64"
        assert image.startswith(f"quay.io/pypa/manylinux2014_{arch}:")
        assert "@sha256:" in image


def test_docker_command_builds_stack_in_dependency_order():
    helper = _load_helper()
    argv = helper.docker_command("linux-x64-gnu", Path("/b"), uid_gid="1000:1000")
    assert argv[:3] == ["docker", "run", "--rm"]
    assert argv[argv.index("--user") + 1] == "1000:1000"
    assert "/b:/work" in argv
    assert helper.MANYLINUX2014_IMAGES["linux-x64-gnu"] in argv
    script = argv[-1]
    order = ["xorgproto-", "libXau-", "libXdmcp-", "xcb-proto-", "libxcb-"]
    indices = [script.index(token) for token in order]
    assert indices == sorted(indices)
    assert "patchelf --remove-rpath" in script
    assert "strip --strip-unneeded" in script
    with pytest.raises(ValueError):
        helper.docker_command("linux-x64-musl", Path("/b"), uid_gid="0:0")


def test_detects_in_container_execution():
    helper = _load_helper()
    assert helper.in_manylinux2014({"FORGE_IN_CONTAINER": "true"}) is True
    assert helper.in_manylinux2014({"AUDITWHEEL_PLAT": "manylinux2014_aarch64"}) is True
    assert helper.in_manylinux2014({}) is False
    assert "--prefix=/tmp/build/stage" in helper.build_script("/tmp/build")


def test_relocate_pkg_config_rewrites_prefix_and_removes_stage_paths():
    helper = _load_helper()
    raw = (
        "prefix=/work/stage\n"
        "exec_prefix=${prefix}\n"
        "libdir=/work/stage/lib\n"
        "includedir=${prefix}/include\n"
        "xcbproto_version=1.17.0\n\n"
        "Name: XCB\n"
        "Version: 1.17.0\n"
        "Requires.private: xau >= 0.99.2 xdmcp\n"
        "Libs: -L${libdir} -lxcb\n"
        "Cflags: -I${includedir}\n"
    )
    relocated = helper.relocate_pkg_config_text(raw)
    assert "prefix=${pcfiledir}/../..\n" in relocated
    assert "libdir=${prefix}/lib\n" in relocated
    assert "includedir=${prefix}/include\n" in relocated
    assert "/work/stage" not in relocated
    assert "Requires.private: xau >= 0.99.2 xdmcp\n" in relocated


def test_needed_closure_allows_glibc_and_bundled_sonames_only():
    helper = _load_helper()
    shipped = frozenset({"libxcb.so.1", "libXau.so.6", "libXdmcp.so.6"})
    assert helper.unexpected_needed(["libXau.so.6", "libXdmcp.so.6", "libc.so.6"], shipped) == []
    assert helper.unexpected_needed(["libX11.so.6", "libc.so.6"], shipped) == ["libX11.so.6"]


def test_recipe_dirs_dispatch_and_ingest_mapping():
    dispatch_yml = (ROOT / ".github/workflows/forge-dispatch.yml").read_text(encoding="utf-8")
    assert "          - xcb\n" in dispatch_yml
    for shape in SHAPES:
        recipe = RECIPES_DIR / f"xcb-{shape}"
        conanfile = (recipe / "conanfile.py").read_text(encoding="utf-8")
        assert f'name = "xcb-{shape}"' in conanfile
        assert f'SHAPE = "{shape}"' in conanfile
    assert fc.TOOL_RECIPE_NAME["xcb"] == {shape: f"xcb-{shape}" for shape in SHAPES}
    assert fc.DEFAULT_ASSET_NAME["xcb"] == "bundle.tar.zst"
    matrix = build_matrix("xcb", "1.17.0", "all")["include"]
    assert sorted(row["shape"] for row in matrix) == sorted(SHAPES)
    for row in matrix:
        expected_flag = "linux_x64" if row["shape"] == "linux-x64-gnu" else "linux_arm64"
        assert row[expected_flag] is True
        assert row["recipe_path"] == f"recipes/xcb-{row['shape']}"
