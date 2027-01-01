"""Contract tests for the native Dylint pair + driver release matrix."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from scripts import produce_dylint_release as release
from scripts import forge_to_catalogue


EXPECTED = {
    "windows-x64": ("windows-2022", "x86_64-pc-windows-msvc"),
    "windows-arm64": ("windows-11-arm", "aarch64-pc-windows-msvc"),
    "darwin-x64": ("macos-15-intel", "x86_64-apple-darwin"),
    "darwin-arm64": ("macos-15", "aarch64-apple-darwin"),
    "linux-x64-gnu": ("ubuntu-22.04", "x86_64-unknown-linux-gnu"),
    "linux-arm64-gnu": ("ubuntu-24.04-arm", "aarch64-unknown-linux-gnu"),
    "linux-x64-musl": ("ubuntu-22.04", "x86_64-unknown-linux-musl"),
    "linux-arm64-musl": ("ubuntu-24.04-arm", "aarch64-unknown-linux-musl"),
}


def test_plan_is_complete_native_and_exactly_identified() -> None:
    plan = release.release_plan()

    assert {lane.shape: (lane.runner, lane.target) for lane in plan} == EXPECTED
    assert all(lane.evidence_level == "fixture-validated-native" for lane in plan)
    assert release.DRIVER_IDENTITY == {
        "dylint_version": "6.8.0",
        "toolchain": "nightly-2026-11-13",
        "rustc_release": "1.102.0-nightly",
        "rustc_commit": "8eb778d04094d3af4b26580cab327e0413eb1e02",
    }
    assert release.DRIVER_ASSET_VERSION == "6.8.0-nightly-2026-11-13"
    matrix = release.catalogue_artifact_matrix()
    assert len(matrix) == 24
    assert {(tool, version) for tool, version, _ in matrix} == {
        ("cargo-dylint", "6.8.0"),
        ("dylint-link", "6.8.0"),
        ("dylint-driver", "6.8.0-nightly-2026-11-13"),
    }
    assert {shape for _, _, shape in matrix} == set(EXPECTED)


def test_driver_artifact_binds_payload_to_full_identity(tmp_path: Path) -> None:
    lane = release.release_plan()[0]
    binary = tmp_path / "target" / "release" / "soldr-dylint-driver.exe"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"prebuilt-driver")

    artifact = release.stage_driver_artifact(
        built_binary=binary,
        output_dir=tmp_path / "out",
        lane=lane,
        rustc_verbose=(
            "rustc 1.102.0-nightly (8eb778d04 2026-11-12)\n"
            "commit-hash: 8eb778d04094d3af4b26580cab327e0413eb1e02\n"
            "host: x86_64-pc-windows-msvc\n"
            "release: 1.102.0-nightly\n"
        ),
        smoke={
            "result": "passed",
            "known_violation": "try_io_result",
            "warm_driver_builds": 0,
        },
        binary_evidence={
            "format": "PE",
            "machine": "AMD64",
        },
    )

    manifest = json.loads((artifact / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["tool"] == "dylint-driver"
    assert manifest["version"] == release.DRIVER_ASSET_VERSION
    assert manifest["driver_identity"] == {
        **release.DRIVER_IDENTITY,
        "host": lane.target,
    }
    assert manifest["binary"] == "dylint-driver.exe"
    assert manifest["binary_evidence"] == {
        "format": "PE",
        "machine": "AMD64",
    }
    assert manifest["smoke"]["warm_driver_builds"] == 0


@pytest.mark.parametrize(
    ("rustc_verbose", "message"),
    [
        (
            "commit-hash: deadbeef\nhost: x86_64-pc-windows-msvc\n"
            "release: 1.102.0-nightly\n",
            "rustc commit",
        ),
        (
            "commit-hash: 8eb778d04094d3af4b26580cab327e0413eb1e02\n"
            "host: aarch64-pc-windows-msvc\nrelease: 1.102.0-nightly\n",
            "rustc host",
        ),
    ],
)
def test_driver_staging_rejects_wrong_rustc_identity(
    tmp_path: Path, rustc_verbose: str, message: str
) -> None:
    lane = release.release_plan()[0]
    binary = tmp_path / "soldr-dylint-driver.exe"
    binary.write_bytes(b"wrong-driver")

    with pytest.raises(RuntimeError, match=message):
        release.stage_driver_artifact(
            built_binary=binary,
            output_dir=tmp_path / "out",
            lane=lane,
            rustc_verbose=rustc_verbose,
            smoke={"result": "passed", "warm_driver_builds": 0},
        )


def test_smoke_evidence_must_prove_real_lint_and_warm_no_build() -> None:
    lane = release.release_plan()[0]

    with pytest.raises(RuntimeError, match="known violation"):
        release.validate_smoke(
            lane,
            {"result": "passed", "warm_driver_builds": 0},
        )
    with pytest.raises(RuntimeError, match="warm rerun"):
        release.validate_smoke(
            lane,
            {
                "result": "passed",
                "known_violation": "try_io_result",
                "warm_driver_builds": 1,
            },
        )


def test_fixture_path_preserves_rustup_proxy_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    toolchain_root = tmp_path / "toolchain"
    monkeypatch.setattr(release, "_toolchain_root", lambda _repo_root: toolchain_root)
    monkeypatch.setenv("PATH", os.pathsep.join(["rustup-proxies", "system-bin"]))

    environment = release._fixture_environment(
        tmp_path, tmp_path / "relocated", release.lane_for_shape("windows-x64")
    )

    assert environment["PATH"].split(os.pathsep) == [
        str(tmp_path / "relocated" / "pair"),
        "rustup-proxies",
        "system-bin",
    ]
    assert str(toolchain_root / "bin") not in environment["PATH"].split(os.pathsep)
    if os.name != "nt":
        assert str(toolchain_root / "lib") in environment["LD_LIBRARY_PATH"]


def test_fixture_environment_exports_rustup_home_for_prebuilt_driver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rustup_home = tmp_path / "rustup"
    toolchain_root = rustup_home / "toolchains" / "nightly-qualified-host"
    monkeypatch.setattr(release, "_toolchain_root", lambda _repo_root: toolchain_root)
    monkeypatch.delenv("RUSTUP_HOME", raising=False)

    environment = release._fixture_environment(
        tmp_path, tmp_path / "relocated", release.lane_for_shape("windows-x64")
    )

    assert environment["RUSTUP_HOME"] == str(rustup_home)


def test_fixture_environment_disables_static_crt_for_musl_lint_cdylib(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(release, "_toolchain_root", lambda _repo_root: tmp_path)
    monkeypatch.setenv("CARGO_ENCODED_RUSTFLAGS", "wrong-inherited-flags")

    environment = release._fixture_environment(
        tmp_path, tmp_path / "relocated", release.lane_for_shape("linux-x64-musl")
    )

    assert environment["CARGO_ENCODED_RUSTFLAGS"] == (
        "-C\x1ftarget-feature=-crt-static"
    )


def test_driver_build_is_native_so_rustc_private_crates_come_from_host_sysroot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = tmp_path / "dylint-driver" / "Cargo.toml"
    monkeypatch.setenv("CARGO_BUILD_TARGET", "wrong-inherited-target")
    monkeypatch.setenv("CARGO_TARGET_DIR", str(tmp_path / "wrong-inherited-output"))
    monkeypatch.setenv("RUSTFLAGS", "wrong-inherited-flags")
    monkeypatch.setenv("CARGO_ENCODED_RUSTFLAGS", "wrong-inherited-encoded-flags")

    command = release.driver_build_command(manifest)
    musl = release.lane_for_shape("linux-x64-musl")
    environment, target_dir = release.driver_build_environment(tmp_path / "work", musl)

    assert command == [
        "cargo",
        "+nightly-2026-11-13",
        "build",
        "--locked",
        "--release",
        "--manifest-path",
        str(manifest),
    ]
    assert "CARGO_BUILD_TARGET" not in environment
    assert environment["CARGO_TARGET_DIR"] == str(target_dir)
    assert "RUSTFLAGS" not in environment
    assert environment["CARGO_ENCODED_RUSTFLAGS"] == (
        "-C\x1ftarget-feature=-crt-static\x1f-C\x1fprefer-dynamic"
    )
    assert target_dir == tmp_path / "work" / "dylint-driver-target"
    assert release.driver_binary_path(target_dir, ".exe") == (
        target_dir / "release" / "soldr-dylint-driver.exe"
    )

    pair_command = release.pair_build_command(musl)
    # The CLI pair builds on soldr's pinned stable; the driver keeps the
    # lint libraries' exact nightly.
    assert release.PAIR_TOOLCHAIN == "1.100.1"
    assert pair_command[1] == "+1.100.1"
    assert release.DRIVER_TOOLCHAIN == "nightly-2026-11-13"
    target_index = pair_command.index("--target")
    assert pair_command[target_index + 1] == "x86_64-unknown-linux-musl"

    for lane in release.release_plan():
        lane_environment, _ = release.driver_build_environment(
            tmp_path / f"{lane.shape}-work", lane
        )
        assert "RUSTFLAGS" not in lane_environment
        if lane.environment == "alpine":
            assert lane_environment["CARGO_ENCODED_RUSTFLAGS"] == (
                "-C\x1ftarget-feature=-crt-static\x1f-C\x1fprefer-dynamic"
            )
        else:
            assert "CARGO_ENCODED_RUSTFLAGS" not in lane_environment


def test_gnu_elf_evidence_enforces_architecture_and_glibc_ceiling() -> None:
    lane = release.lane_for_shape("linux-x64-gnu")
    evidence = release.validate_linux_elf_evidence(
        lane,
        "cargo-dylint",
        header="Machine: Advanced Micro Devices X86-64",
        program_headers="[Requesting program interpreter: /lib64/ld-linux-x86-64.so.2]",
        version_info="File: libc.so.6\nName: GLIBC_2.2.5\nName: GLIBC_2.16",
    )

    assert evidence == {
        "format": "ELF",
        "machine": "Advanced Micro Devices X86-64",
        "interpreter": "/lib64/ld-linux-x86-64.so.2",
        "glibc_max": "2.16",
        "glibc_ceiling": "2.17",
    }

    with pytest.raises(RuntimeError, match="GLIBC 2.34"):
        release.validate_linux_elf_evidence(
            lane,
            "cargo-dylint",
            header="Machine: Advanced Micro Devices X86-64",
            program_headers="[Requesting program interpreter: /lib64/ld-linux-x86-64.so.2]",
            version_info="File: libc.so.6\nName: GLIBC_2.34",
        )
    with pytest.raises(RuntimeError, match="GLIBC 2.29"):
        release.validate_linux_elf_evidence(
            lane,
            "cargo-dylint",
            header="Machine: Advanced Micro Devices X86-64",
            program_headers="[Requesting program interpreter: /lib64/ld-linux-x86-64.so.2]",
            version_info=(
                "File: libc.so.6\nName: GLIBC_2.17\n"
                "File: libm.so.6\nName: GLIBC_2.29"
            ),
        )
    with pytest.raises(RuntimeError, match="ELF machine"):
        release.validate_linux_elf_evidence(
            lane,
            "cargo-dylint",
            header="Machine: AArch64",
            program_headers="",
            version_info="File: libc.so.6\nName: GLIBC_2.16",
        )


def test_musl_elf_evidence_rejects_glibc_and_dynamic_pair() -> None:
    lane = release.lane_for_shape("linux-arm64-musl")

    with pytest.raises(RuntimeError, match="must be static"):
        release.validate_linux_elf_evidence(
            lane,
            "dylint-link",
            header="Machine: AArch64",
            program_headers="[Requesting program interpreter: /lib/ld-musl-aarch64.so.1]",
            version_info="No version information found",
        )
    with pytest.raises(RuntimeError, match="GLIBC"):
        release.validate_linux_elf_evidence(
            lane,
            "cargo-dylint",
            header="Machine: AArch64",
            program_headers="",
            version_info="File: libc.so.6\nName: GLIBC_2.17",
        )

    driver = release.validate_linux_elf_evidence(
        lane,
        "dylint-driver",
        header="Machine: AArch64",
        program_headers="[Requesting program interpreter: /lib/ld-musl-aarch64.so.1]",
        version_info="File: libgcc_s.so.1\nName: GLIBC_2.0",
    )
    assert driver["interpreter"] == "/lib/ld-musl-aarch64.so.1"
    assert driver["glibc_max"] is None


def test_packager_rejects_driver_with_wrong_nightly_identity(tmp_path: Path) -> None:
    lane = release.release_plan()[0]
    binary = tmp_path / "soldr-dylint-driver.exe"
    binary.write_bytes(b"driver")
    artifact = release.stage_driver_artifact(
        built_binary=binary,
        output_dir=tmp_path / "out",
        lane=lane,
        rustc_verbose=(
            "commit-hash: 8eb778d04094d3af4b26580cab327e0413eb1e02\n"
            "host: x86_64-pc-windows-msvc\nrelease: 1.102.0-nightly\n"
        ),
        smoke={
            "result": "passed",
            "known_violation": "release_fixture_forbidden_io",
            "warm_driver_builds": 0,
        },
    )
    manifest_path = artifact / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["driver_identity"]["toolchain"] = "nightly"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(SystemExit, match="driver_identity"):
        forge_to_catalogue._package_forge_rust_artifact(
            artifact,
            tmp_path / "driver.tar.gz",
            tool="dylint-driver",
            version=release.DRIVER_ASSET_VERSION,
            shape=lane.shape,
        )


def test_ingest_failure_leaves_real_assets_checkout_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    artifacts = tmp_path / "artifacts"
    assets = tmp_path / "assets"
    artifacts.mkdir()
    assets.mkdir()
    original = assets / "manifest.json"
    original.write_text("original\n", encoding="utf-8")

    def fake_run(command, *, cwd, env=None, check=True):
        stdout = "assets\n" if command[1:3] == ["branch", "--show-current"] else ""
        return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")

    calls = 0

    def failing_ingest(argv):
        nonlocal calls
        calls += 1
        staged = Path(argv[argv.index("--assets-root") + 1])
        (staged / "partial-output").write_text(str(calls), encoding="utf-8")
        return 1 if calls == 2 else 0

    monkeypatch.setattr(release, "_run", fake_run)
    monkeypatch.setattr(release.forge_to_catalogue, "main", failing_ingest)

    with pytest.raises(RuntimeError, match="failed to ingest"):
        release.ingest_release(
            artifacts_dir=artifacts,
            assets_root=assets,
            schema=tmp_path / "schema.json",
            forge_run_id="123",
        )

    assert original.read_text(encoding="utf-8") == "original\n"
    assert not (assets / "partial-output").exists()


def test_index_failure_leaves_real_assets_checkout_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    artifacts = tmp_path / "artifacts"
    assets = tmp_path / "assets"
    artifacts.mkdir()
    assets.mkdir()

    def fake_run(command, *, cwd, env=None, check=True):
        stdout = "assets\n" if command[1:3] == ["branch", "--show-current"] else ""
        return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")

    def successful_ingest(argv):
        staged = Path(argv[argv.index("--assets-root") + 1])
        (staged / "complete-matrix").write_text("ready", encoding="utf-8")
        return 0

    def failing_index(*_args, **_kwargs):
        raise RuntimeError("index failed")

    monkeypatch.setattr(release, "_run", fake_run)
    monkeypatch.setattr(release.forge_to_catalogue, "main", successful_ingest)
    monkeypatch.setattr(release, "build_asset_index", failing_index)

    with pytest.raises(RuntimeError, match="index failed"):
        release.ingest_release(
            artifacts_dir=artifacts,
            assets_root=assets,
            schema=tmp_path / "schema.json",
            forge_run_id="123",
        )

    assert not (assets / "complete-matrix").exists()


def test_ingest_keeps_local_payloads_in_multipart_inventory(tmp_path, monkeypatch):
    assets = tmp_path / "assets"
    assets.mkdir()
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    catalogue = assets / "catalogue.v1.json"
    catalogue.write_text('{"entries": []}')
    monkeypatch.setattr(release, "_run", lambda cmd, **kw: subprocess.CompletedProcess(
        cmd, 0, stdout="assets" if cmd[1] == "branch" else ""))
    monkeypatch.setattr(release, "catalogue_artifact_matrix",
                        lambda: [("dylint-driver", release.DRIVER_ASSET_VERSION, "linux-x64-gnu")])

    def stage(argv):
        root = Path(argv[argv.index("--assets-root") + 1])
        (root / catalogue.name).write_text("staged v1 with legacy URL")
        blob = root / "dylint-driver/v1/linux-x64/fixture.tar.gz"
        blob.parent.mkdir(parents=True)
        blob.write_bytes(b"payload")
        return 0

    monkeypatch.setattr(release.forge_to_catalogue, "main", stage)
    release.ingest_release(artifacts_dir=artifacts, assets_root=assets,
                           schema=tmp_path / "schema", forge_run_id="123")
    assert json.loads((assets / "asset-index.json").read_text())["entries"] == []
    entries = json.loads((assets / "source-inventory.v1.json").read_text())["entries"]
    assert [entry["asset"] for entry in entries] == ["fixture.tar.gz"]
    assert catalogue.read_text() == '{"entries": []}'


def test_clippy_source_is_the_compilers_own_commit(tmp_path, monkeypatch) -> None:
    commands: list[list[str]] = []
    monkeypatch.setattr(
        release, "_run", lambda command, **_: commands.append(list(command))
    )
    source = release.fetch_clippy_source(tmp_path)
    commit = release.DRIVER_IDENTITY["rustc_commit"]
    assert source == tmp_path / "dylint-driver/clippy/src/tools/clippy"
    assert any("fetch" in command and command[-1] == commit for command in commands)
    assert commands[-1][-1] == commit


def test_driver_version_is_the_dylint_release() -> None:
    # cargo-dylint rebuilds a driver whose `-V` differs from its own version.
    manifest = (Path(__file__).parents[1] / "dylint-driver/Cargo.toml").read_text(
        encoding="utf-8"
    )
    assert f'version = "{release.DYLINT_VERSION}"' in manifest.split("[dependencies]")[0]


def test_driver_tests_use_the_release_flags() -> None:
    manifest = Path("driver/Cargo.toml")
    build = release.driver_build_command(manifest)
    assert release.driver_test_command(manifest) == [
        "test" if part == "build" else part for part in build
    ]
