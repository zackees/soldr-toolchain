"""Contracts for the widl unit: midl.exe's job on Linux (#268)."""
from __future__ import annotations

import importlib
import os
import subprocess
from pathlib import Path

import pytest

from scripts import forge_to_catalogue as fc
from scripts.plan_forge_dispatch import build_matrix

ROOT = Path(__file__).resolve().parents[1]


def helper():
    return importlib.import_module("recipes._widl")


def test_widl_is_dispatched_to_the_linux_producer_and_ingested():
    row, = build_matrix("widl", "13.0.0", "linux-x64-gnu")["include"]
    assert row["linux_x64"] is True and row["recipe_selection"] == "exact"
    assert row["name"] == fc.TOOL_RECIPE_NAME["widl"]["linux-x64-gnu"] == "widl-linux-x64-gnu"
    assert (ROOT / row["recipe_path"] / "conanfile.py").is_file()
    assert fc.DEFAULT_ASSET_NAME["widl"] == "bundle.tar.zst"
    assert "          - widl\n" in (ROOT / ".github/workflows/forge-dispatch.yml").read_text(encoding="utf-8")


def test_sources_are_pinned_by_version_and_sha256():
    widl = helper()
    assert widl.VERSION == "13.0.0"
    assert widl.MINGW_W64.url.endswith("/mingw-w64-v13.0.0.tar.bz2/download")
    assert widl.MINGW_W64.sha256 == "5afe822af5c4edbf67daaf45eec61d538f49eef6b19524de64897c6b95828caf"
    # LGPL-2.1 text, which the mingw-w64 release does not carry, from the Wine release widl 10.9 comes from.
    assert "/ffcbbf8f0152cd6919eabe19f0a9d5e015fe1a80/" in widl.LGPL.url
    assert widl.LGPL.sha256 == "e237fa56668030e928551ddd60f05df5fe957f75eab874bbd017e085ed722e7c"


def test_ships_the_import_closure_of_unknwn_idl():
    assert {"unknwn.idl", "unknwnbase.idl", "oaidl.idl", "objidl.idl", "objidlbase.idl", "wtypes.idl",
            "wtypesbase.idl", "basetsd.h", "guiddef.h", "_mingw.h", "_mingw_mac.h"} <= set(helper().INCLUDE_FILES)


def test_fetch_rejects_other_bytes(tmp_path):
    linux = importlib.import_module("recipes._linux_tool")
    archive = tmp_path / "source.tar"
    archive.write_bytes(b"other bytes")
    with pytest.raises(RuntimeError, match="sha256 mismatch"):
        linux.fetch(linux.Source(archive.as_uri(), "0" * 64), tmp_path / "copy.tar")
    assert not (tmp_path / "copy.tar").exists()


@pytest.mark.parametrize("dynamic, versions, message", [
    ("(NEEDED) Shared library: [libssl.so.3]", "GLIBC_2.2.5", "libssl.so.3"),
    ("(NEEDED) Shared library: [libc.so.6]", "GLIBC_2.2.5 GLIBC_2.34", "2.34"),
])
def test_elf_check_rejects_foreign_libraries_and_newer_glibc(monkeypatch, dynamic, versions, message):
    linux = importlib.import_module("recipes._linux_tool")
    monkeypatch.setattr(linux, "readelf", lambda flag, path: dynamic if flag == "-d" else versions)
    with pytest.raises(RuntimeError, match=message):
        linux.check_elf(Path("tool"))


def test_source_archive_is_reproducible(tmp_path):
    linux = importlib.import_module("recipes._linux_tool")
    digests = set()
    for name, mtime in (("a", 1), ("b", 2)):
        root = tmp_path / name
        (root / "src").mkdir(parents=True)
        for file in ("two.c", "one.c"):
            (root / "src" / file).write_text(file)
            os.utime(root / "src" / file, (mtime, mtime))
        linux.write_source_archive(root, ["src"], tmp_path / f"{name}.tar.xz")
        digests.add((tmp_path / f"{name}.tar.xz").read_bytes())
    assert len(digests) == 1


@pytest.mark.parametrize("missing", ["bin/widl", "share/licenses/COPYING.LIB", "share/source/widl-13.0.0-source.tar.xz"])
def test_package_check_names_a_missing_file(tmp_path, missing):
    widl = helper()
    for name in widl.REQUIRED_FILES:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name)
    (tmp_path / missing).unlink()
    with pytest.raises(RuntimeError, match=missing):
        widl.check_files(tmp_path)


@pytest.mark.skipif("WIDL_UNIT" not in os.environ, reason="set WIDL_UNIT to an extracted widl unit (needs soldr's Windows SDK)")
def test_unit_output_compiles_for_windows_msvc(tmp_path):
    """The real use: IDL that imports unknwn.idl to a COFF object, without a Windows machine."""
    widl = helper()
    unit = Path(os.environ["WIDL_UNIT"])
    widl.check_probe(unit, tmp_path)
    user = tmp_path / "user.cpp"
    user.write_text(
        '#include "probe.h"\n'
        "static_assert(__is_abstract(IWidlProbe) && sizeof(IWidlProbe) == sizeof(void *));\n"
        "HRESULT use(IUnknown *u, IWidlProbe **p) { return u->QueryInterface(IID_IWidlProbe, (void **)p); }\n"
        "HRESULT call(IWidlProbe *p, BSTR s, INT64 *t) { return p->Convert(s, widlProbeSecond, t); }\n")
    cc = Path(subprocess.check_output(
        ["soldr", "cc", "--target", "x86_64-pc-windows-msvc", "--print-cc"], text=True).strip().splitlines()[-1])
    clang_cl = cc.with_name("x86_64-pc-windows-msvc-clang-cl")
    for source in (tmp_path / "probe_i.c", user):
        obj = tmp_path / (source.stem + ".obj")
        subprocess.run([clang_cl, "/c", "/W4", "/WX", "/std:c++20" if source.suffix == ".cpp" else "/std:c17",
                        f"/I{tmp_path}", f"/Fo{obj}", source], check=True)
        assert obj.read_bytes()[:2] == b"\x64\x86"
