#!/usr/bin/env python3
"""Ingest a forge artifact into the soldr-toolchain catalogue.

Pipeline (per soldr-toolchain#14 Phase 3):

  1. Untar the forge gzip artifact emitted by `.github/workflows/forge-conan.yml`.
  2. Read `manifest.json` for provenance (recipe_ref, package_ref).
  3. Locate the inner package payload (the `package/` subtree the
     recipe wrote, plus `meta.json` for shape + version).
  4. Re-tar + zstd-compress with `-19 --long=27` (matches existing
     `apple-sdk/*.tar.zstd` assets in the catalogue).
  5. Place under `<tool>/<version>/<platform>/<asset>` per the asset
     catalog layout in `docs/ASSET_CATALOG.md`. For apple-sdk shapes:
       universal2  → apple-sdk/<ver>/darwin-universal2/sdk.tar.zst
       thin-x86_64 → apple-sdk/<ver>/darwin-x86_64/sdk.tar.zst
       thin-aarch64→ apple-sdk/<ver>/darwin-aarch64/sdk.tar.zst
  6. sha256 the new file.
  7. Append a catalogue.v1.json entry with full provenance.
  8. Re-validate the catalogue against the schema.

The script is idempotent: re-running with the same forge_run_id +
shape replaces the existing catalogue entry and overwrites the LFS
blob. The .vendor-state-style deadline tracking isn't relevant here
because the catalogue is the source of truth.

Usage:

    python scripts/forge_to_catalogue.py \\
        --forge-dir /path/to/extracted/gh-run-downloads \\
        --tool apple-sdk \\
        --version 14.5 \\
        --shape universal2 \\
        --forge-run-id 28299235391 \\
        --assets-root /path/to/soldr-toolchain-assets

Exit codes:
  0 — catalogue updated, asset placed, schema valid
  1 — caller error (missing args, bad files, schema violation)
  2 — environment error (missing zstandard, missing jsonschema, etc.)
"""

from __future__ import annotations

import argparse
import datetime as dt
import gzip
import hashlib
import io
import json
import re
import sys
import tarfile
from pathlib import Path
from typing import Any


# Map shape → catalogue platform string.
SHAPE_TO_PLATFORM = {
    # apple-sdk shapes (existing)
    "universal2": "darwin-universal2",
    "thin-x86_64": "darwin-x86_64",
    "thin-aarch64": "darwin-aarch64",
    # xwin-cache shapes (soldr#1012 PR 3)
    "xwin-windows-x64": "windows-x86_64-msvc",
    "xwin-windows-arm64": "windows-aarch64-msvc",
    # soldr#1064 syslib shapes. These intentionally match the
    # runtime slug tables in soldr's *_sysroot.rs modules.
    "windows-x64": "windows-x64",
    "windows-arm64": "windows-arm64",
    "darwin-x64": "darwin-x64",
    "darwin-arm64": "darwin-arm64",
    "linux-x64-gnu": "linux-x64-gnu",
    "linux-arm64-gnu": "linux-arm64-gnu",
    "linux-x64-musl": "linux-x64-musl",
    "linux-arm64-musl": "linux-arm64-musl",
    "windows-x64-gnu": "windows-x64-gnu",
}

# Map tool → recipe name prefix (forge artifact name embeds this).
TOOL_RECIPE_NAME = {
    "apple-sdk": {
        "universal2": "apple-sdk-universal2",
        "thin-x86_64": "apple-sdk-thin-x86_64",
        "thin-aarch64": "apple-sdk-thin-aarch64",
    },
    "xwin-cache": {
        "xwin-windows-x64": "xwin-cache-windows-x64",
        "xwin-windows-arm64": "xwin-cache-windows-arm64",
    },
}

_SYSLIB_SHAPES = (
    "windows-x64",
    "windows-x64-gnu",
    "windows-arm64",
    "darwin-x64",
    "darwin-arm64",
    "linux-x64-gnu",
    "linux-arm64-gnu",
    "linux-x64-musl",
    "linux-arm64-musl",
)

# openssl joined the all-shape syslibs in soldr#3246 (static, source-built
# 3.5.8). Its old FireDaemon DLL rows (3.5.0, Windows only) keep the same
# recipe names, so re-ingesting them still resolves.
for _tool in ("zstd", "sqlite", "mimalloc", "zlib-ng", "lzma", "bzip2", "openssl"):
    TOOL_RECIPE_NAME[_tool] = {shape: f"{_tool}-{shape}" for shape in _SYSLIB_SHAPES}

# soldr-toolchain#200: libuuid exists for the managed glibc 2.17 GNU
# sysroot only.
TOOL_RECIPE_NAME["libuuid"] = {
    shape: f"libuuid-{shape}" for shape in ("linux-x64-gnu", "linux-arm64-gnu")
}

# glibc 2.17 ALSA (libasound) and XCB (libxcb + xorgproto + libXau + libXdmcp)
# sysroot overlays for the managed GNU/Linux toolchain.
TOOL_RECIPE_NAME["alsa"] = {
    shape: f"alsa-{shape}" for shape in ("linux-x64-gnu", "linux-arm64-gnu")
}
TOOL_RECIPE_NAME["xcb"] = {
    shape: f"xcb-{shape}" for shape in ("linux-x64-gnu", "linux-arm64-gnu")
}

# zackees/soldr#3774: libxml2.so.2 + libz.so.1 for the managed LLVM lld.
TOOL_RECIPE_NAME["llvm-host-libs"] = {
    shape: f"llvm-host-libs-{shape}" for shape in ("linux-x64-gnu", "linux-arm64-gnu")
}

# jemalloc is not buildable for Windows in the current upstream.
TOOL_RECIPE_NAME["jemalloc"] = {
    shape: f"jemalloc-{shape}"
    for shape in _SYSLIB_SHAPES
    if shape not in {"windows-x64", "windows-x64-gnu", "windows-arm64"}
}

# soldr#1010 phase 2-3: python ships all eight shapes — PyO3 needs
# headers and a libpython per target triple to cross-compile.
TOOL_RECIPE_NAME["python"] = {
    shape: f"python-{shape}"
    for shape in (
        "windows-x64",
        "windows-arm64",
        "darwin-x64",
        "darwin-arm64",
        "linux-x64-gnu",
        "linux-arm64-gnu",
        "linux-x64-musl",
        "linux-arm64-musl",
    )
}

# nodelib + llvm-tools are Windows-MSVC- and Linux-host-centric. Don't
# widen them to shapes we don't actually build today: each recipe family
# ships only the shapes we have producers for.
TOOL_RECIPE_NAME["nodelib"] = {
    "windows-x64": "nodelib-windows-x64",
    "windows-arm64": "nodelib-windows-arm64",
}
TOOL_RECIPE_NAME["compiler-rt"] = {
    "darwin-arm64": "compiler-rt-darwin-arm64",
    "darwin-x64": "compiler-rt-darwin-x64",
    "windows-x64": "compiler-rt-windows-x64",
}
TOOL_RECIPE_NAME["swift"] = {"linux-x64-gnu": "swift-linux-x64-gnu"}
TOOL_RECIPE_NAME["llvm-tools"] = {
    "linux-x64-gnu": "llvm-tools-linux-x64",
}

# cmake + ninja are pure prebuilt-repackage recipes (official
# Kitware/CMake and ninja-build/ninja release binaries). Six shapes —
# no musl: the upstream Linux binaries require glibc.
for _tool in ("cmake", "ninja"):
    TOOL_RECIPE_NAME[_tool] = {
        shape: f"{_tool}-{shape}"
        for shape in (
            "windows-x64",
            "windows-arm64",
            "darwin-x64",
            "darwin-arm64",
            "linux-x64-gnu",
            "linux-arm64-gnu",
        )
    }

# uv is a pure prebuilt-repackage recipe (official astral-sh/uv
# release binaries). All eight shapes — unlike cmake/ninja, upstream
# ships musl Linux builds.
TOOL_RECIPE_NAME["uv"] = {
    shape: f"uv-{shape}"
    for shape in (
        "windows-x64",
        "windows-arm64",
        "darwin-x64",
        "darwin-arm64",
        "linux-x64-gnu",
        "linux-arm64-gnu",
        "linux-x64-musl",
        "linux-arm64-musl",
    )
}

TOOL_RECIPE_NAME["mingw-w64-gcc"] = {
    "windows-x64-gnu": "mingw-w64-gcc-windows-x64-gnu",
}
# soldr-toolchain#114 — host-neutral sysroot (no host executables) so
# Linux/macOS consumers can link win-gnu. Slug names the target.
TOOL_RECIPE_NAME["mingw-w64-sysroot"] = {
    "windows-x64-gnu": "mingw-w64-sysroot-windows-x64-gnu",
}
TOOL_RECIPE_NAME["gnu-linux-toolchain"] = {
    shape: f"gnu-linux-toolchain-{shape}"
    for shape in ("linux-x64-gnu", "linux-arm64-gnu")
}
TOOL_RECIPE_NAME["musl-linux-toolchain"] = {
    shape: f"musl-linux-toolchain-{shape}"
    for shape in ("linux-x64-musl", "linux-arm64-musl")
}
# soldr-toolchain#114 Phase 2 — Linux-hosted mingw cross gcc. Shape is the
# HOST platform (where the toolchain runs), like gnu-linux-toolchain.
TOOL_RECIPE_NAME["mingw-w64-cross"] = {
    "linux-x64-gnu": "mingw-w64-cross-linux-x64-gnu",
}

# soldr-toolchain#268 — midl.exe's job for Windows builds on Linux.
TOOL_RECIPE_NAME["widl"] = {"linux-x64-gnu": "widl-linux-x64-gnu"}

# soldr-toolchain#253 — hdiutil's job for macOS builds on Linux.
TOOL_RECIPE_NAME["libdmg-hfsplus"] = {"linux-x64-gnu": "libdmg-hfsplus-linux-x64-gnu"}

# Rust CLI support binaries. Keep all eight native leaves, including Intel
# macOS, even when an upstream universal archive backs both Darwin rows.
RUST_CLI_SHAPES = (
    "windows-x64",
    "windows-arm64",
    "darwin-arm64",
    "darwin-x64",
    "linux-x64-gnu",
    "linux-arm64-gnu",
    "linux-x64-musl",
    "linux-arm64-musl",
)
FORGE_RUST_PLATFORM_BY_SHAPE = {
    "windows-x64": "windows-x64-msvc",
    "windows-arm64": "windows-arm64-msvc",
    "darwin-x64": "macos-x64",
    "darwin-arm64": "macos-arm64",
    "linux-x64-gnu": "linux-x64-gnu",
    "linux-arm64-gnu": "linux-arm64-gnu",
    "linux-x64-musl": "linux-x64-musl",
    "linux-arm64-musl": "linux-arm64-musl",
}
RUST_TARGET_BY_SHAPE = {
    "windows-x64": "x86_64-pc-windows-msvc",
    "windows-arm64": "aarch64-pc-windows-msvc",
    "darwin-x64": "x86_64-apple-darwin",
    "darwin-arm64": "aarch64-apple-darwin",
    "linux-x64-gnu": "x86_64-unknown-linux-gnu",
    "linux-arm64-gnu": "aarch64-unknown-linux-gnu",
    "linux-x64-musl": "x86_64-unknown-linux-musl",
    "linux-arm64-musl": "aarch64-unknown-linux-musl",
}


# Tools produced by forge-ci/forge's forge-rust.yml (a native cargo build per
# host, with Linux -gnu inside manylinux2014). cargo-chef and crgx moved here
# from the rust-cli Conan recipe, whose -gnu lanes inherit the runner's glibc
# 2.39 and so cannot meet the 2.17 floor.
FORGE_RUST_TOOLS = (
    "cargo-binstall",
    "cargo-chef",
    "cargo-dylint",
    "cargo-nextest",
    "crgx",
    "dylint-driver",
    "dylint-link",
    "soldr-maturin",
)


def _forge_rust_asset_name(
    tool: str, version: str, shape: str, build_label: str | None = None
) -> str:
    """Filename for one Forge Rust bundle.

    ``build_label`` exists for a *rebuild of an already-published version*
    (for example the same tool + version recompiled with a newer rustc).
    Published bytes are immutable: consumers pin `(filename, sha256)`, and a
    previously published catalogue keeps resolving the old filename. So a
    rebuild is published beside the original under
    ``<tool>-<version>-<label>-<triple>.tar.gz`` and the per-tool manifest's
    release is repointed at it; the original file and its rows stay valid.
    """
    label = f"-{build_label}" if build_label else ""
    return f"{tool}-{version}{label}-{RUST_TARGET_BY_SHAPE[shape]}.tar.gz"


BUILD_LABEL_PATTERN = re.compile(r"^[a-z0-9][a-z0-9.]*$")


def _validate_build_label(build_label: str | None) -> str | None:
    if build_label is None or build_label == "":
        return None
    if not BUILD_LABEL_PATTERN.fullmatch(build_label):
        raise SystemExit(
            f"forge_to_catalogue.py: build label {build_label!r} must match "
            f"{BUILD_LABEL_PATTERN.pattern} (e.g. rust1.98.1)"
        )
    return build_label


def _published_sha256_for_filename(
    assets_root: Path, tool: str, filename: str, asset_rel: Path | None = None
) -> str | None:
    """Return the sha256 a published document already pins for ``filename``.

    Flat-catalogue rows are keyed by their URL when ``asset_rel`` is known:
    generic names such as ``bundle.tar.zst`` are shared by every syslib, so a
    bare filename match would treat an unrelated tool/version/shape (or a
    private release asset) as the bytes this ingest replaces.
    """
    catalog_path = assets_root / tool / "manifest.json"
    if catalog_path.is_file():
        try:
            catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            catalog = {}
        for release in catalog.get("releases", []) or []:
            for platform in release.get("platforms", []) or []:
                asset = platform.get("asset") or {}
                if asset.get("filename") == filename and asset.get("sha256"):
                    return str(asset["sha256"])
    catalogue_path = assets_root / "catalogue.v1.json"
    if catalogue_path.is_file():
        try:
            catalogue = json.loads(catalogue_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return None
        suffix = f"/{asset_rel.as_posix()}" if asset_rel is not None else None
        for entry in catalogue.get("entries", []) or []:
            if entry.get("asset") != filename or not entry.get("sha256"):
                continue
            url = entry.get("url")
            if suffix is not None and url and not str(url).endswith(suffix):
                continue
            return str(entry["sha256"])
    return None


def _assert_not_replacing_published(
    assets_root: Path,
    *,
    tool: str,
    filename: str,
    sha256: str,
    replace: bool,
    asset_rel: Path | None = None,
) -> None:
    """Refuse to change the bytes behind an already-published filename.

    Consumers pin `(filename, sha256)` from a catalogue they may have fetched
    at any earlier point, so replacing the bytes under a published name breaks
    every one of those pins until (and for older catalogues, after) a
    republish. Use a build label, or `--replace` for a deliberate,
    owner-approved correction.
    """
    published = _published_sha256_for_filename(assets_root, tool, filename, asset_rel)
    if published is None or published == sha256 or replace:
        return
    raise SystemExit(
        f"forge_to_catalogue.py: {filename} is already published with sha256 "
        f"{published}; this ingest would replace it with {sha256}. Publish the "
        "rebuild under a build label (--build-label rust1.98.1) instead, or "
        "pass --replace for a deliberate correction."
    )


MANAGED_RUST_TOOLS = (
    "cargo-chef", "crgx", "cargo-binstall", "cargo-nextest",
    "cargo-dylint", "dylint-link", "dylint-driver", "soldr-maturin",
)
for _tool in MANAGED_RUST_TOOLS:
    TOOL_RECIPE_NAME[_tool] = {shape: f"{_tool}-{shape}" for shape in RUST_CLI_SHAPES}


DEFAULT_ASSET_NAME = {
    "apple-sdk": "sdk.tar.zst",
    "xwin-cache": "xwin-cache.tar.zst",
    "zstd": "bundle.tar.zst",
    "sqlite": "bundle.tar.zst",
    "jemalloc": "bundle.tar.zst",
    "mimalloc": "bundle.tar.zst",
    "zlib-ng": "bundle.tar.zst",
    "lzma": "bundle.tar.zst",
    "bzip2": "bundle.tar.zst",
    "openssl": "bundle.tar.zst",
    "libuuid": "bundle.tar.zst",
    "alsa": "bundle.tar.zst",
    "xcb": "bundle.tar.zst",
    "llvm-host-libs": "bundle.tar.zst",
    # soldr#1010 phase 2 — new tools all ship a single bundle.tar.zst
    # per (tool, version, shape) tuple, same shape as the syslibs.
    "python": "bundle.tar.zst",
    "nodelib": "bundle.tar.zst",
    "llvm-tools": "bundle.tar.zst",
    "compiler-rt": "bundle.tar.zst",
    "swift": "bundle.tar.zst",
    # cmake + ninja + uv prebuilt-repackage bundles.
    "cmake": "bundle.tar.zst",
    "ninja": "bundle.tar.zst",
    "uv": "bundle.tar.zst",
    "mingw-w64-gcc": "bundle.tar.zst",
    "mingw-w64-sysroot": "bundle.tar.zst",
    "gnu-linux-toolchain": "bundle.tar.zst",
    "mingw-w64-cross": "bundle.tar.zst",
    "musl-linux-toolchain": "bundle.tar.zst",
    "widl": "bundle.tar.zst",
    "libdmg-hfsplus": "bundle.tar.zst",
    # Rust CLI support bundles.
    "cargo-chef": "bundle.tar.zst",
    "crgx": "bundle.tar.zst",
    "cargo-binstall": "bundle.tar.zst",
    "cargo-nextest": "bundle.tar.zst",
    "cargo-dylint": "bundle.tar.zst",
    "dylint-link": "bundle.tar.zst",
    "dylint-driver": "bundle.tar.zst",
}

V1_SCHEMA_URL = "https://zackees.github.io/manifest.json/v1/manifest.schema.json"
ONLINE_BASE = "https://zackees.github.io/soldr-toolchain"
TOOL_SUMMARY = {
    "cargo-chef": "LukeMathWalker/cargo-chef",
    "crgx": "yfedoseev/crgx",
    "cargo-binstall": "cargo-bins/cargo-binstall",
    "cargo-nextest": "nextest-rs/nextest",
    "cargo-dylint": "trailofbits/dylint",
    "dylint-link": "trailofbits/dylint",
}

SHAPE_TO_PLATFORM_TUPLE = {
    "windows-x64": {"os": "windows", "arch": "x86_64", "abi": "msvc"},
    "windows-arm64": {"os": "windows", "arch": "aarch64", "abi": "msvc"},
    "darwin-x64": {"os": "darwin", "arch": "x86_64"},
    "darwin-arm64": {"os": "darwin", "arch": "aarch64"},
    "linux-x64-gnu": {"os": "linux", "arch": "x86_64", "libc": "glibc"},
    "linux-arm64-gnu": {"os": "linux", "arch": "aarch64", "libc": "glibc"},
    "linux-x64-musl": {"os": "linux", "arch": "x86_64", "libc": "musl"},
    "linux-arm64-musl": {"os": "linux", "arch": "aarch64", "libc": "musl"},
    "windows-x64-gnu": {"os": "windows", "arch": "x86_64", "abi": "gnu"},
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--forge-dir",
        type=Path,
        required=True,
        help="Directory containing the `gh run download` output.",
    )
    parser.add_argument(
        "--tool", required=True, help="Logical tool name (e.g. 'apple-sdk')."
    )
    parser.add_argument(
        "--version", required=True, help="SDK / tool version string (e.g. '14.5')."
    )
    parser.add_argument(
        "--shape",
        required=True,
        choices=sorted(SHAPE_TO_PLATFORM.keys()),
        help="Shape of the artifact (universal2/thin-*).",
    )
    parser.add_argument(
        "--forge-run-id",
        required=True,
        help="forge-ci/forge workflow run id, for provenance.",
    )
    parser.add_argument(
        "--assets-root",
        type=Path,
        required=True,
        help="Root of the soldr-toolchain assets-branch checkout.",
    )
    parser.add_argument(
        "--schema",
        type=Path,
        help="Path to catalogue.v1.schema.json (default: <repo>/schemas/...).",
    )
    parser.add_argument(
        "--catalogue",
        type=Path,
        help="Path to catalogue.v1.json on the assets root "
        "(default: <assets-root>/catalogue.v1.json).",
    )
    parser.add_argument(
        "--catalogue-v2", type=Path,
        help="Optional verified post-cutover catalogue.v2.json to validate before staging an ingest.",
    )
    parser.add_argument(
        "--publication-state", type=Path,
        help="Immutable publish-state.v1.json required with --catalogue-v2.",
    )
    parser.add_argument(
        "--asset-name", help="Filename for the placed asset (default: per-tool)."
    )
    parser.add_argument(
        "--build-label",
        help="Distinguishing label for a rebuild of an already-published "
        "version (e.g. rust1.98.1). Placed beside the original file.",
    )
    parser.add_argument(
        "--replace",
        action="store_true",
        help="Allow replacing the bytes behind an already-published filename. "
        "Off by default: published (filename, sha256) pins are immutable.",
    )
    parser.add_argument(
        "--blob-public-origin",
        help="HTTPS immutable blob origin; requires --upload-helper.",
    )
    parser.add_argument(
        "--upload-helper",
        help="Executable receiving a JSON create-only upload request on stdin.",
    )
    args = parser.parse_args(argv)

    if bool(args.catalogue_v2) != bool(args.publication_state):
        parser.error("--catalogue-v2 and --publication-state must be supplied together")
    if args.catalogue_v2:
        # Forge still stages source bytes in the assets topology; it never
        # writes public delivery URLs after cutover.  Validate the currently
        # promoted generation before accepting a new source candidate so the
        # next atomic publisher run has a known-good control-plane baseline.
        _load_verified_generation(args.catalogue_v2, args.publication_state)

    try:
        import zstandard  # noqa: F401
    except ImportError:
        sys.stderr.write(
            "forge_to_catalogue.py: missing `zstandard` — install via "
            "`uv pip install zstandard` or `pip install zstandard`.\n"
        )
        return 2

    try:
        import jsonschema  # noqa: F401
    except ImportError:
        sys.stderr.write(
            "forge_to_catalogue.py: missing `jsonschema` — install via "
            "`uv pip install jsonschema` or `pip install jsonschema`.\n"
        )
        return 2

    rust_artifact = None
    if args.tool in FORGE_RUST_TOOLS:
        rust_artifact = _find_forge_rust_artifact(
            args.forge_dir, args.tool, args.version, args.shape
        )
    recipe_name = _resolve_recipe_name(args.tool, args.shape)
    forge_artifact = rust_artifact or _find_forge_artifact(
        args.forge_dir, recipe_name, args.version
    )
    if forge_artifact is None:
        sys.stderr.write(
            f"forge_to_catalogue.py: no forge artifact found in {args.forge_dir} "
            f"matching name={recipe_name} version={args.version}\n"
        )
        return 1

    print(f"forge artifact: {forge_artifact}")

    build_label = _validate_build_label(args.build_label)
    if build_label and rust_artifact is None:
        raise SystemExit(
            "forge_to_catalogue.py: --build-label applies to forge-rust "
            "artifacts only"
        )
    asset_name = args.asset_name or (
        _forge_rust_asset_name(args.tool, args.version, args.shape, build_label)
        if rust_artifact is not None
        else DEFAULT_ASSET_NAME.get(args.tool, "bundle.tar.zst")
    )
    asset_version = _catalog_version(args.tool, args.version)
    asset_rel = (
        Path(args.tool)
        / asset_version
        / _asset_platform_dir(args.tool, args.shape)
        / asset_name
    )
    asset_path = args.assets_root / asset_rel
    asset_path.parent.mkdir(parents=True, exist_ok=True)

    # Stream tar-to-tar — never materialize the SDK payload on the
    # host filesystem. Critical on Windows hosts where SDK content
    # like Tcl manpages (e.g. `ttk::progressbar.ntcl`) contains `:`,
    # an NTFS-reserved character that `tarfile.extractall` cannot
    # write to disk. The streaming form keeps the bad bytes inside
    # tar archives end-to-end.
    if rust_artifact is not None:
        provenance = _package_forge_rust_artifact(
            rust_artifact,
            asset_path,
            tool=args.tool,
            version=args.version,
            shape=args.shape,
        )
    else:
        provenance = _stream_repack_to_zstd(forge_artifact, asset_path)
    print(f"wrote asset: {asset_path} ({asset_path.stat().st_size} bytes)")
    print(f"provenance: {json.dumps(provenance, indent=2)}")

    sha256 = _sha256_of(asset_path)
    print(f"sha256: {sha256}")
    _assert_not_replacing_published(
        args.assets_root,
        tool=args.tool,
        filename=asset_name,
        sha256=sha256,
        replace=args.replace,
        asset_rel=asset_rel,
    )
    delivery_urls = _asset_urls(asset_rel)
    if bool(args.blob_public_origin) != bool(args.upload_helper):
        raise SystemExit(
            "--blob-public-origin and --upload-helper must be supplied together"
        )
    if args.blob_public_origin:
        from blob_store import upload

        delivery_urls = [
            upload(
                asset_path, origin=args.blob_public_origin, helper=args.upload_helper
            )["url"]
        ]
        record_path = args.assets_root / "forge-assets.json"
        records = (
            json.loads(record_path.read_text(encoding="utf-8"))
            if record_path.is_file()
            else {"schema_version": 1, "records": []}
        )
        records.setdefault("records", []).append(
            {
                "tool": args.tool,
                "version": asset_version,
                "shape": args.shape,
                "delivery_url": delivery_urls[0],
                "sha256": sha256,
                "size_bytes": asset_path.stat().st_size,
                "forge_run_id": args.forge_run_id,
                "source": provenance,
            }
        )
        record_path.write_text(
            json.dumps(records, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )

    catalogue_path = args.catalogue or (args.assets_root / "catalogue.v1.json")
    schema_path = args.schema or _default_schema_path()
    _update_catalogue(
        catalogue_path,
        schema_path,
        asset_rel=asset_rel,
        asset_name=asset_name,
        sha256=sha256,
        delivery_url=delivery_urls[0],
        forge_run_id=args.forge_run_id,
        provenance=provenance,
    )
    _update_manifest_catalog(
        args.assets_root,
        tool=args.tool,
        package_version=args.version,
        shape=args.shape,
        asset_rel=asset_rel,
        asset_name=asset_name,
        asset_size=asset_path.stat().st_size,
        sha256=sha256,
        delivery_urls=delivery_urls,
        provenance=provenance,
    )
    print(f"catalogue: updated {catalogue_path}")
    return 0


# ----- forge artifact handling --------------------------------------


def _resolve_recipe_name(tool: str, shape: str) -> str:
    try:
        return TOOL_RECIPE_NAME[tool][shape]
    except KeyError as exc:
        raise SystemExit(
            f"forge_to_catalogue.py: no recipe mapping for tool={tool} shape={shape}"
        ) from exc


def _find_forge_artifact(
    forge_dir: Path, recipe_name: str, version: str
) -> Path | None:
    """`gh run download` lays artifacts out as one subdir per artifact, each
    containing a single `forge-<name>-<version>-<platform>.tar.gz`. Walk the
    subtree and match by name + version."""
    if not forge_dir.is_dir():
        return None
    pattern = re.compile(
        rf"^forge-{re.escape(recipe_name)}-{re.escape(version)}-[a-z0-9-]+\.tar\.gz$"
    )
    for path in forge_dir.rglob("*.tar.gz"):
        if pattern.match(path.name):
            return path
    return None


def _find_forge_rust_artifact(
    forge_dir: Path, tool: str, version: str, shape: str
) -> Path | None:
    """Locate one unpacked ``actions/upload-artifact`` Rust payload."""
    platform = FORGE_RUST_PLATFORM_BY_SHAPE.get(shape, shape)
    expected = f"forge-rust-{tool}-{version}-{platform}"
    matches = sorted(
        manifest.parent
        for manifest in forge_dir.rglob("manifest.json")
        if manifest.parent.name == expected
    )
    if len(matches) > 1:
        raise SystemExit(
            f"forge_to_catalogue.py: multiple Rust artifacts match {expected!r}: "
            + ", ".join(str(path) for path in matches)
        )
    return matches[0] if matches else None


def _numeric_version(version: str) -> tuple[int, ...]:
    try:
        return tuple(int(component) for component in version.split("."))
    except ValueError as exc:
        raise SystemExit(
            f"forge_to_catalogue.py: invalid numeric version {version!r}"
        ) from exc


def _validate_dylint_manifest_evidence(
    manifest: dict[str, Any],
    managed: dict[str, Any],
    *,
    tool: str,
    shape: str,
) -> None:
    """Reject Dylint artifacts without the complete native release proof."""
    target = RUST_TARGET_BY_SHAPE[shape]
    smoke = manifest.get("smoke")
    expected_smoke = {
        "result": "passed",
        "fixture": "fixtures/dylint-release",
        "known_violation": "release_fixture_forbidden_io",
        "binaries": ["cargo-dylint", "dylint-link", "dylint-driver"],
        "execution_mode": "native",
        "warm_driver_builds": 0,
        "warm_network": "offline",
        "target": target,
    }
    if not isinstance(smoke, dict):
        raise SystemExit("forge_to_catalogue.py: Dylint smoke evidence is missing")
    for field, expected in expected_smoke.items():
        observed = smoke.get(field)
        if field == "warm_driver_builds" and type(observed) is not int:
            observed = None
        if observed != expected:
            raise SystemExit(
                f"forge_to_catalogue.py: Dylint smoke {field}={observed!r}, "
                f"expected {expected!r}"
            )

    if tool in {"cargo-dylint", "dylint-link"}:
        expected_pair_identity = {
            "dylint_version": managed["version"],
            "source_ref": managed["source_ref"],
            "target": target,
        }
        if manifest.get("pair_identity") != expected_pair_identity:
            raise SystemExit(
                "forge_to_catalogue.py: Dylint pair_identity does not match "
                f"the managed identity for {target}"
            )

    if not shape.startswith("linux-"):
        return

    evidence = manifest.get("binary_evidence")
    if not isinstance(evidence, dict):
        raise SystemExit("forge_to_catalogue.py: Linux binary_evidence is missing")
    expected_machine = (
        "Advanced Micro Devices X86-64"
        if target.startswith("x86_64-")
        else "AArch64"
    )
    if evidence.get("format") != "ELF" or evidence.get("machine") != expected_machine:
        raise SystemExit(
            "forge_to_catalogue.py: Linux ELF format or machine evidence is invalid"
        )

    glibc_max = evidence.get("glibc_max")
    glibc_ceiling = evidence.get("glibc_ceiling")
    interpreter = evidence.get("interpreter")
    if shape.endswith("-gnu"):
        if not isinstance(glibc_max, str) or glibc_ceiling != "2.17":
            raise SystemExit(
                "forge_to_catalogue.py: GNU GLIBC evidence or ceiling is missing"
            )
        if _numeric_version(glibc_max) > _numeric_version("2.17"):
            raise SystemExit(
                f"forge_to_catalogue.py: {tool} requires GLIBC {glibc_max}; "
                "ceiling is 2.17"
            )
        if not isinstance(interpreter, str) or "ld-linux" not in interpreter:
            raise SystemExit(
                "forge_to_catalogue.py: GNU interpreter evidence is invalid"
            )
    else:
        if glibc_max is not None or glibc_ceiling is not None:
            raise SystemExit(
                "forge_to_catalogue.py: musl artifact unexpectedly has GLIBC evidence"
            )
        if tool in {"cargo-dylint", "dylint-link"} and interpreter is not None:
            raise SystemExit(
                f"forge_to_catalogue.py: musl pair member {tool} must be static"
            )
        if interpreter is not None and (
            not isinstance(interpreter, str) or "ld-musl" not in interpreter
        ):
            raise SystemExit(
                "forge_to_catalogue.py: musl interpreter evidence is invalid"
            )


def _package_forge_rust_artifact(
    artifact_dir: Path,
    output_path: Path,
    *,
    tool: str,
    version: str,
    shape: str,
) -> dict[str, Any]:
    """Validate a Forge Rust directory and create a deterministic tar.gz."""
    manifest_path = artifact_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    config_path = Path(__file__).resolve().parents[1] / "managed-rust-tools.json"
    managed = json.loads(config_path.read_text(encoding="utf-8"))["tools"][tool]
    expected = {
        "tool": tool,
        "version": version,
        "platform": FORGE_RUST_PLATFORM_BY_SHAPE.get(shape, shape),
        "target": RUST_TARGET_BY_SHAPE[shape],
        "source_repo": managed["source"],
    }
    for field, value in expected.items():
        if manifest.get(field) != value:
            raise SystemExit(
                f"forge_to_catalogue.py: Rust manifest {field}="
                f"{manifest.get(field)!r}, expected {value!r}"
            )
    if managed.get("version") != version:
        raise SystemExit(
            f"forge_to_catalogue.py: {tool} version {version!r} is not the managed pin"
        )
    source_ref = str(manifest.get("source_ref", ""))
    if source_ref != managed.get("source_ref"):
        raise SystemExit(
            f"forge_to_catalogue.py: Rust source_ref {source_ref!r}, "
            f"expected managed commit {managed.get('source_ref')!r}"
        )
    if tool == "dylint-driver":
        expected_driver_identity = {
            **managed["driver_identity"],
            "host": RUST_TARGET_BY_SHAPE[shape],
        }
        if manifest.get("driver_identity") != expected_driver_identity:
            raise SystemExit(
                "forge_to_catalogue.py: Rust driver_identity does not match the "
                f"managed identity for {RUST_TARGET_BY_SHAPE[shape]}"
            )
    if tool in {"cargo-dylint", "dylint-link", "dylint-driver"}:
        _validate_dylint_manifest_evidence(
            manifest, managed, tool=tool, shape=shape
        )
    if (manifest.get("smoke") or {}).get("result") != "passed":
        raise SystemExit("forge_to_catalogue.py: Rust native smoke evidence is missing")
    binary_name = str(manifest.get("binary", ""))
    expected_binary = managed["binary"] + (
        ".exe" if shape.startswith("windows-") else ""
    )
    if binary_name != expected_binary:
        raise SystemExit(
            f"forge_to_catalogue.py: Rust binary {binary_name!r}, "
            f"expected {expected_binary!r}"
        )
    binary_path = artifact_dir / binary_name
    if not binary_path.is_file():
        raise SystemExit(
            f"forge_to_catalogue.py: Rust binary is missing: {binary_name}"
        )
    actual_sha256 = _sha256_of(binary_path)
    if actual_sha256 != manifest.get("payload_sha256"):
        raise SystemExit("forge_to_catalogue.py: Rust payload SHA-256 does not match")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_bytes = manifest_path.read_bytes()
    with output_path.open("wb") as raw:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as compressed:
            with tarfile.open(fileobj=compressed, mode="w") as archive:
                for name, payload, mode in (
                    ("manifest.json", manifest_bytes, 0o644),
                    (f"package/{binary_name}", binary_path.read_bytes(), 0o755),
                ):
                    info = tarfile.TarInfo(name)
                    info.size = len(payload)
                    info.mode = mode
                    info.mtime = 0
                    info.uid = 0
                    info.gid = 0
                    archive.addfile(info, io.BytesIO(payload))
    return {
        "producer": "forge-rust",
        "source_repo": manifest["source_repo"],
        "source_ref": source_ref,
        "target": manifest.get("target"),
        "platform": shape,
        "resolution_mode": manifest.get("resolution_mode"),
        "payload_sha256": actual_sha256,
        "smoke": manifest["smoke"],
        "binary_evidence": manifest.get("binary_evidence"),
        "driver_identity": manifest.get("driver_identity"),
    }


def _extract_forge_payload(forge_artifact: Path) -> tuple[Path, dict[str, Any]]:
    """Extract the forge .tar.gz into a sibling temp dir. Returns
    (package_root_path, provenance_dict)."""
    import tempfile

    workdir = Path(tempfile.mkdtemp(prefix="forge-ingest-"))
    with tarfile.open(forge_artifact, "r:gz") as tf:
        tf.extractall(workdir)

    manifest_path = workdir / "manifest.json"
    if not manifest_path.is_file():
        raise SystemExit(
            f"forge_to_catalogue.py: forge artifact missing manifest.json "
            f"(extracted from {forge_artifact})"
        )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    package_root = workdir / "package"
    if not package_root.is_dir():
        raise SystemExit(
            f"forge_to_catalogue.py: forge artifact missing package/ dir "
            f"(extracted from {forge_artifact})"
        )

    # Recipes write package/meta.json with shape + captured version.
    recipe_meta_path = package_root / "meta.json"
    recipe_meta: dict[str, Any] = {}
    if recipe_meta_path.is_file():
        recipe_meta = json.loads(recipe_meta_path.read_text(encoding="utf-8"))

    provenance = {
        "recipe_ref": manifest.get("recipe_ref"),
        "package_ref": manifest.get("package_ref"),
        "recipe_meta": recipe_meta,
    }
    return package_root, provenance


# ----- repack ------------------------------------------------------


def _stream_repack_to_zstd(forge_artifact: Path, output_path: Path) -> dict[str, Any]:
    """Read the forge .tar.gz one member at a time and emit each into
    the new zstd-wrapped tar without ever extracting to the host
    filesystem. Critical on Windows where SDK content contains paths
    NTFS reserves (`ttk::progressbar.ntcl` & co); the bad bytes ride
    the tar archive end-to-end and never touch the FS namespace.

    Returns the provenance dict harvested from the forge artifact's
    `manifest.json` + the recipe's `package/meta.json`.

    Peak RAM stays at ~one tar block + zstd's working state because
    both ends use streaming mode (`r|gz` for read, `w|` for write,
    `cctx.stream_writer` for zstd output).
    """
    import zstandard

    manifest: dict[str, Any] = {}
    recipe_meta: dict[str, Any] = {}

    cctx = zstandard.ZstdCompressor(level=19, write_checksum=True)
    with output_path.open("wb") as out:
        with cctx.stream_writer(out) as zwriter:
            with tarfile.open(fileobj=zwriter, mode="w|") as tar_out:
                with tarfile.open(forge_artifact, mode="r|gz") as tar_in:
                    for member in tar_in:
                        # Capture provenance fields without writing them
                        # to disk. Both files are small (< 1 KB each)
                        # so reading into RAM is harmless.
                        if member.name in ("manifest.json", "./manifest.json"):
                            buf = tar_in.extractfile(member)
                            if buf is not None:
                                manifest = json.loads(buf.read())
                                # And forward the tar entry too so the
                                # output catalogue blob still carries
                                # the manifest for downstream consumers
                                # (re-open file pointer at the start).
                                payload = json.dumps(manifest).encode()
                                info = tarfile.TarInfo(member.name)
                                info.size = len(payload)
                                tar_out.addfile(info, _io_bytes(payload))
                            continue
                        if member.name in ("package/meta.json", "./package/meta.json"):
                            buf = tar_in.extractfile(member)
                            if buf is not None:
                                data = buf.read()
                                recipe_meta = json.loads(data)
                                info = tarfile.TarInfo(member.name)
                                info.size = len(data)
                                tar_out.addfile(info, _io_bytes(data))
                            continue
                        if member.isfile():
                            buf = tar_in.extractfile(member)
                            if buf is None:
                                continue
                            tar_out.addfile(member, buf)
                        else:
                            # Directories, symlinks, hard links, device
                            # nodes: addfile with no data stream.
                            tar_out.addfile(member)

    return {
        "recipe_ref": manifest.get("recipe_ref"),
        "package_ref": manifest.get("package_ref"),
        "recipe_meta": recipe_meta,
    }


def _io_bytes(payload: bytes):
    """Tiny BytesIO wrapper isolating the `import io` from the hot path."""
    import io as _io

    return _io.BytesIO(payload)


def _sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _load_verified_generation(catalogue_path: Path, state_path: Path):
    """Read, bind, and transport-check a post-cutover generation lazily.

    The lazy import keeps the historical direct-file CLI usable in the
    pre-cutover assets workflow while the explicit v2 mode uses the shared
    verified reader.
    """
    from scripts.generation_reader import load_verified_generation

    return load_verified_generation(catalogue_path, state_path)


# ----- catalogue mutation ------------------------------------------


def _default_schema_path() -> Path:
    # When invoked from a `main` branch checkout the schema is one level up.
    here = Path(__file__).resolve().parent
    return here.parent / "schemas" / "catalogue.v1.schema.json"


def _update_catalogue(
    catalogue_path: Path,
    schema_path: Path,
    *,
    asset_rel: Path,
    asset_name: str,
    sha256: str,
    forge_run_id: str,
    provenance: dict[str, Any],
    delivery_url: str | None = None,
) -> None:
    if not catalogue_path.is_file():
        raise SystemExit(
            f"forge_to_catalogue.py: catalogue.v1.json not found at {catalogue_path}"
        )
    catalogue = json.loads(catalogue_path.read_text(encoding="utf-8"))

    url = delivery_url or (
        "https://media.githubusercontent.com/media/zackees/soldr-toolchain/assets/"
        + asset_rel.as_posix()
    )
    new_entry = {
        "owner": "zackees",
        "repo": "soldr-toolchain",
        "tag": "assets",
        "asset": asset_name,
        "url": url,
        "sha256": sha256,
    }

    # Replace any existing entry with the same URL (re-run idempotency).
    catalogue["entries"] = [
        e for e in catalogue.get("entries", []) if e.get("url") != url
    ]
    catalogue["entries"].append(new_entry)
    catalogue["generated_at"] = (
        dt.datetime.now(dt.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )

    # Validate against schema BEFORE writing — schema violations should fail
    # the ingest, not surface later in the catalogue-schema CI gate.
    from jsonschema import Draft202012Validator

    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    errors = sorted(
        Draft202012Validator(schema).iter_errors(catalogue),
        key=lambda e: list(e.absolute_path),
    )
    if errors:
        for err in errors:
            path = "/".join(str(p) for p in err.absolute_path) or "<root>"
            sys.stderr.write(
                f"forge_to_catalogue.py: schema error at {path}: {err.message}\n"
            )
        raise SystemExit(1)

    catalogue_path.write_text(json.dumps(catalogue, indent=2) + "\n", encoding="utf-8")

    # Provenance log (not in the catalogue itself; schema rejects unknown
    # top-level fields). Write a sibling JSONL of forge runs we've ingested.
    provenance_log = catalogue_path.parent / ".forge-ingest.log.jsonl"
    log_row = {
        "ts": catalogue["generated_at"],
        "asset_url": url,
        "sha256": sha256,
        "forge_run_id": forge_run_id,
        "recipe_ref": provenance.get("recipe_ref"),
        "package_ref": provenance.get("package_ref"),
        "recipe_meta": provenance.get("recipe_meta"),
    }
    with provenance_log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(log_row) + "\n")


def _catalog_version(tool: str, package_version: str) -> str:
    if tool in {
        "cargo-chef",
        "crgx",
        "cargo-dylint",
        "dylint-link",
        "dylint-driver",
    } and not package_version.startswith("v"):
        return f"v{package_version}"
    return package_version


def _flatten_platform(platform: dict[str, str]) -> str:
    parts = [platform["os"], platform["arch"]]
    if platform.get("libc"):
        parts.append(platform["libc"])
    if platform.get("abi"):
        parts.append(platform["abi"])
    return "-".join(parts)


def _asset_platform_dir(tool: str, shape: str) -> str:
    if tool in MANAGED_RUST_TOOLS:
        platform = SHAPE_TO_PLATFORM_TUPLE.get(shape)
        if platform is None:
            raise SystemExit(
                f"forge_to_catalogue.py: no v1 platform tuple for shape={shape}"
            )
        return _flatten_platform(platform)
    return SHAPE_TO_PLATFORM[shape]


def _asset_urls(asset_rel: Path) -> list[str]:
    rel = asset_rel.as_posix()
    return [
        f"https://media.githubusercontent.com/media/zackees/soldr-toolchain/assets/{rel}",
        f"https://raw.githubusercontent.com/zackees/soldr-toolchain/assets/{rel}",
    ]


def _update_manifest_catalog(
    assets_root: Path,
    *,
    tool: str,
    package_version: str,
    shape: str,
    asset_rel: Path,
    asset_name: str,
    asset_size: int,
    sha256: str,
    delivery_urls: list[str] | None = None,
    provenance: dict[str, Any] | None = None,
) -> None:
    """Merge a local blob into manifest.json v1 files.

    Release-archive support binaries are resolved through the public
    Pages ``manifest.json`` tree, so the per-tool Catalog must know
    about locally built bundles too.
    """
    if tool not in {
        "cargo-chef",
        "crgx",
        "cargo-binstall",
        "cargo-nextest",
        "cargo-dylint",
        "dylint-link",
    }:
        return
    platform = SHAPE_TO_PLATFORM_TUPLE.get(shape)
    if platform is None:
        raise SystemExit(
            f"forge_to_catalogue.py: no v1 platform tuple for shape={shape}"
        )

    catalog_version = _catalog_version(tool, package_version)
    catalog_path = assets_root / tool / "manifest.json"
    catalog_path.parent.mkdir(parents=True, exist_ok=True)
    if catalog_path.is_file():
        catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    else:
        catalog = {
            "$schema": V1_SCHEMA_URL,
            "kind": "Catalog",
            "schema_version": 1,
            "tool": tool,
            "online_url": f"{ONLINE_BASE}/{tool}/manifest.json",
            "channels": {},
            "releases": [],
        }

    releases = catalog.setdefault("releases", [])
    release = next((r for r in releases if r.get("version") == catalog_version), None)
    if release is None:
        release = {
            "schema_version": 1,
            "version": catalog_version,
            "published_at": "",
            # This is a hierarchical source record.  The atomic publisher
            # promotes it as a v2 multipart record, so never advertise it as
            # capability-1-compatible in the generated release metadata.
            "min_client_version": 2,
            "platforms": [],
        }
        releases.append(release)
    if provenance and provenance.get("source_repo") and provenance.get("source_ref"):
        release["source"] = {
            "vcs": "git",
            "repo_url": f"https://github.com/{provenance['source_repo']}",
            "ref": provenance["source_ref"],
        }

    platform_entry = {
        "platform": platform,
        "asset": {
            "filename": asset_name,
            "size_bytes": asset_size,
            "sha256": sha256,
            "urls": delivery_urls or _asset_urls(asset_rel),
        },
    }
    existing_platforms = release.setdefault("platforms", [])
    release["platforms"] = [
        p for p in existing_platforms if p.get("platform") != platform
    ]
    release["platforms"].append(platform_entry)
    release["platforms"].sort(
        key=lambda p: (
            p.get("platform", {}).get("os", ""),
            p.get("platform", {}).get("arch", ""),
            p.get("platform", {}).get("libc", ""),
            p.get("platform", {}).get("abi", ""),
        )
    )

    channels = catalog.setdefault("channels", {})
    if tool in {"cargo-binstall", "cargo-nextest"}:
        managed_path = Path(__file__).resolve().parents[1] / "managed-rust-tools.json"
        managed = json.loads(managed_path.read_text(encoding="utf-8"))["tools"][tool]
        qualified_version = f"{managed['release_tag_prefix']}{package_version}"
        channels["pinned"] = catalog_version
        for channel in ("latest-stable", "stable"):
            if channels.get(channel) in {None, "", qualified_version, catalog_version}:
                channels[channel] = catalog_version
    else:
        channels.setdefault("pinned", catalog_version)
        channels.setdefault("latest-stable", catalog_version)
        channels.setdefault("stable", channels["latest-stable"])
    catalog_path.write_text(json.dumps(catalog, indent=2) + "\n", encoding="utf-8")
    _refresh_index_entry(assets_root, tool, catalog_path)


def _refresh_index_entry(assets_root: Path, tool: str, catalog_path: Path) -> None:
    import hashlib

    index_path = assets_root / "manifest.json"
    if index_path.is_file():
        index = json.loads(index_path.read_text(encoding="utf-8"))
    else:
        index = {
            "$schema": V1_SCHEMA_URL,
            "kind": "Index",
            "schema_version": 1,
            "tools": {},
        }
    blob = catalog_path.read_bytes()
    index.setdefault("tools", {})[tool] = {
        "descriptor": {
            "url": f"{tool}/manifest.json",
            "size_bytes": len(blob),
            "media_type": "application/vnd.manifest.v1+json",
            "sha256": hashlib.sha256(blob).hexdigest(),
        },
        "summary": TOOL_SUMMARY.get(tool, tool),
        "kind_hint": "tool",
    }
    index["tools"] = dict(sorted(index["tools"].items()))
    index_path.write_text(json.dumps(index, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main())
