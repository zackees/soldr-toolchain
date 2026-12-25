"""x86_64-apple-darwin closure: compiler-rt-darwin-x64 producer contracts (#254)."""
import hashlib
import importlib
import struct
from pathlib import Path
from types import SimpleNamespace

import pytest

from recipes import _darwin_cross as cross
from recipes import _provision_darwin as provision
from scripts import forge_to_catalogue as fc

ROOT = Path(__file__).resolve().parents[1]


def cmake_flags(*arch):
    command = cross.compiler_rt_command(Path("/src"), Path("/w/build"), Path("/llvm"), Path("/sdk"), "15.5", *arch)
    return dict(item[2:].split("=", 1) for item in command if item.startswith("-D"))


def test_x64_is_dispatched_to_the_linux_producer_and_ingested():
    plan = importlib.import_module("scripts.plan_forge_dispatch")
    row, = plan.build_matrix("compiler-rt", "21.1.5", "darwin-x64")["include"]
    assert row["linux_x64"] is True and row["macos_x64"] is False
    assert row["recipe_selection"] == "exact"
    assert row["name"] == "compiler-rt-darwin-x64"
    assert (ROOT / row["recipe_path"] / "conanfile.py").is_file()
    assert fc.TOOL_RECIPE_NAME["compiler-rt"]["darwin-x64"] == "compiler-rt-darwin-x64"


def test_x64_builds_only_x86_64_builtins():
    flags = cmake_flags("x86_64")
    for key in ("CMAKE_OSX_ARCHITECTURES", "DARWIN_osx_ARCHS", "DARWIN_osx_BUILTIN_ARCHS"):
        assert flags[key] == "x86_64"
    assert flags["CMAKE_C_COMPILER_TARGET"] == flags["CMAKE_CXX_COMPILER_TARGET"] == "x86_64-apple-darwin"
    assert flags["COMPILER_RT_BUILD_SANITIZERS"] == "OFF"


def test_arm64_configuration_keeps_its_sanitizers():
    flags = cmake_flags()
    assert flags == cmake_flags("arm64")
    assert flags["DARWIN_osx_ARCHS"] == flags["DARWIN_osx_BUILTIN_ARCHS"] == "arm64"
    assert "COMPILER_RT_BUILD_SANITIZERS" not in flags


def test_unknown_architecture_is_rejected():
    with pytest.raises(ValueError, match="i386"):
        cmake_flags("i386")


@pytest.mark.parametrize("arch, unit", [
    ("arm64", "apple-sdk/14.5/darwin-aarch64/sdk.tar.zst"),
    ("x86_64", "apple-sdk/14.5/darwin-x86_64/sdk.tar.zst"),
])
def test_provisioning_selects_the_sdk_of_the_target(tmp_path, monkeypatch, arch, unit):
    entries = [SimpleNamespace(asset=name, sha256="0" * 64, size_bytes=1) for name in (
        provision.LLVM_UNIT, "apple-sdk/14.5/darwin-aarch64/sdk.tar.zst", "apple-sdk/14.5/darwin-x86_64/sdk.tar.zst")]
    monkeypatch.setattr(provision, "json_url", lambda url: {"publication_state": {"url": url}})
    monkeypatch.setattr(provision, "read_verified_generation",
                        lambda *a: SimpleNamespace(generation="g", entries=entries))
    monkeypatch.setattr(provision, "download_entry", lambda entry, path: path)
    monkeypatch.setattr(provision, "extract_unit", lambda *a: None)
    result = provision.provision(tmp_path, sdk_arch=arch)
    assert [item["id"] for item in result["units"]] == [provision.LLVM_UNIT, unit]


def package(tmp_path, monkeypatch, *, arch, headers, names=("libclang_rt.osx.a",)):
    source, build = tmp_path / "source", tmp_path / "rt-build"
    (source / "compiler-rt/include/sanitizer").mkdir(parents=True)
    (source / "compiler-rt/LICENSE.TXT").write_text("license")
    (build / "lib/darwin").mkdir(parents=True)
    for name in names:
        (build / "lib/darwin" / name).write_text(name)
    monkeypatch.setattr(cross.subprocess, "check_output", lambda argv, **kw:
                        headers if "--file-headers" in argv else "0 T ___isPlatformVersionAtLeast\n")
    cross.package_compiler_rt(tmp_path, build, Path("/llvm"), source, "15.5", arch)
    return tmp_path / "package"


def test_x64_package_is_a_builtins_overlay(tmp_path, monkeypatch):
    root = package(tmp_path, monkeypatch, arch="x86_64", headers="Arch: x86_64\n")
    files = {str(path.relative_to(root)) for path in root.rglob("*") if path.is_file()}
    assert files == {"LICENSE.TXT", "lib/clang/21/lib/darwin/libclang_rt.osx.a"}
    assert '"target": "x86_64-apple-darwin"' in (tmp_path / "meta.json").read_text()


@pytest.mark.parametrize("arch, headers", [
    ("x86_64", "Arch: aarch64\n"),
    ("x86_64", "Arch: x86_64\nArch: aarch64\n"),
    ("x86_64", "Arch: x86_64h\n"),
])
def test_package_rejects_another_architecture(tmp_path, monkeypatch, arch, headers):
    with pytest.raises(RuntimeError, match="unexpected compiler-rt architecture"):
        package(tmp_path, monkeypatch, arch=arch, headers=headers)


def test_arm64_package_still_requires_its_sanitizers(tmp_path, monkeypatch):
    with pytest.raises(RuntimeError, match="asan_osx_dynamic"):
        package(tmp_path, monkeypatch, arch="arm64", headers="Arch: aarch64\n")


def test_signature_check_accepts_x86_64_only_when_asked(tmp_path):
    identifier = b"probe\0"
    hashes = 88 + len(identifier)
    length = hashes + 32
    code = struct.pack("<8I", 0xFEEDFACF, 0x1000007, 3, 6, 1, 16, 0, 0)
    code += struct.pack("<4I", 0x1D, 16, 64, 20 + length) + b"\0" * 16
    directory = struct.pack(">9I4BI", 0xFADE0C02, length, 0x20400, 2, hashes, 88, 0, 1, 64, 32, 2, 0, 12, 0)
    directory += b"\0" * (88 - len(directory)) + identifier + hashlib.sha256(code).digest()
    path = tmp_path / "probe.dylib"
    path.write_bytes(code + struct.pack(">5I", 0xFADE0CC0, 20 + length, 1, 0, 20) + directory)
    report = cross.verify_macho_signature(path, "x86_64")
    assert report["arch"] == "x86_64" and report["signature"] == "ad-hoc-sha256"
    with pytest.raises(RuntimeError, match="expected arm64"):
        cross.verify_macho_signature(path)
