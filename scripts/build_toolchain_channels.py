#!/usr/bin/env python3
"""Build, validate, resolve, and publish ``toolchain-channels.v1.json``.

Reads the curated ``toolchain-channels.source.json`` on ``main``, verifies all
referenced Rust release manifests (optionally live against
``static.rust-lang.org``), verifies that every referenced ``cargo-dylint``,
``dylint-link``, ``dylint-driver``, ``cargo-nextest``, and ``cargo-chef``
archive across all 8 canonical hosts exists in the assets inventory with a
valid SHA-256 digest, enforces ``dylint.rustc_release >= rust.msrv_train``,
writes both ``toolchain-channels.v1.json`` and its immutable content-addressed
copy under ``sha256/<digest>/toolchain-channels.v1.json``, and updates
``catalogue.v1.json`` only with a liveness-verified URL.

Runtime dependencies: Python standard library only. When ``jsonschema`` is
installed (e.g. in pytest and ``catalogue-schema.yml``), validation also runs
Draft 2020-12 schema checks against ``schemas/toolchain-channels.v1.schema.json``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
ASSET_NAME = "toolchain-channels.v1.json"
PAGES_ORIGIN = "https://zackees.github.io/soldr-toolchain"
DEFAULT_ORIGIN = f"{PAGES_ORIGIN}/{ASSET_NAME}"
RUST_DIST_BASE = "https://static.rust-lang.org/dist"
USER_AGENT = "soldr-toolchain-channels-publisher"
DEFAULT_SCHEMA_PATH = (
    Path(__file__).resolve().parent.parent
    / "schemas"
    / "toolchain-channels.v1.schema.json"
)

_SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
_SHA256_SEARCH_RE = re.compile(r"\b([0-9a-fA-F]{64})\b")
_COMMIT_RE = re.compile(r"^[a-f0-9]{40}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
_TRAIN_RE = re.compile(r"^(\d+)\.(\d+)$")
_NIGHTLY_RE = re.compile(r"^nightly-\d{4}-\d{2}-\d{2}$")
_NIGHTLY_RELEASE_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)-nightly$")
_BUNDLE_ID_RE = re.compile(r"^(\d+\.\d+\.\d+)-(nightly-\d{4}-\d{2}-\d{2})$")
_CHANNEL_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_HTTPS_URL_RE = re.compile(r"^https://[^\s]+$")

CHANNEL_STATUSES = frozenset({"active", "canary", "compatibility", "deprecated"})
BUNDLE_STATUSES = frozenset({"active", "supported", "legacy", "deprecated"})


@dataclass(frozen=True)
class HostSpec:
    """One canonical host platform supported by soldr-toolchain."""

    platform_key: str
    target: str
    assets_dir_name: str


CANONICAL_HOSTS: tuple[HostSpec, ...] = (
    HostSpec("linux-x64-gnu", "x86_64-unknown-linux-gnu", "linux-x86_64-glibc"),
    HostSpec("linux-arm64-gnu", "aarch64-unknown-linux-gnu", "linux-aarch64-glibc"),
    HostSpec("linux-x64-musl", "x86_64-unknown-linux-musl", "linux-x86_64-musl"),
    HostSpec("linux-arm64-musl", "aarch64-unknown-linux-musl", "linux-aarch64-musl"),
    HostSpec("darwin-x64", "x86_64-apple-darwin", "darwin-x86_64"),
    HostSpec("darwin-arm64", "aarch64-apple-darwin", "darwin-aarch64"),
    HostSpec("windows-x64-msvc", "x86_64-pc-windows-msvc", "windows-x86_64-msvc"),
    HostSpec("windows-arm64-msvc", "aarch64-pc-windows-msvc", "windows-aarch64-msvc"),
)
CANONICAL_HOST_MAP: dict[str, HostSpec] = {h.platform_key: h for h in CANONICAL_HOSTS}
CANONICAL_PLATFORM_KEYS: tuple[str, ...] = tuple(
    h.platform_key for h in CANONICAL_HOSTS
)


def fetch_bytes(url: str) -> bytes:
    request = urllib.request.Request(url)
    request.add_header("User-Agent", USER_AGENT)
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read()


def parse_semver(value: str) -> tuple[int, int, int]:
    match = _SEMVER_RE.fullmatch(value)
    if match is None:
        raise ValueError(f"invalid semver version: {value!r}")
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def parse_train(value: str) -> tuple[int, int]:
    match = _TRAIN_RE.fullmatch(value)
    if match is None:
        raise ValueError(f"invalid Rust train (expected MAJOR.MINOR): {value!r}")
    return (int(match.group(1)), int(match.group(2)))


def parse_nightly_release_train(rustc_release: str) -> tuple[int, int]:
    match = _NIGHTLY_RELEASE_RE.fullmatch(rustc_release)
    if match is None:
        raise ValueError(
            f"invalid nightly rustc_release (expected X.Y.Z-nightly): {rustc_release!r}"
        )
    return (int(match.group(1)), int(match.group(2)))


def rust_manifest_url(channel: str) -> str:
    parse_semver(channel)
    return f"{RUST_DIST_BASE}/channel-rust-{channel}.toml"


def parse_manifest_date(manifest: bytes, *, source_url: str) -> str:
    for raw_line in manifest.decode("utf-8", errors="strict").splitlines():
        line = raw_line.strip()
        if line.startswith("date") and "=" in line:
            value = line.split("=", 1)[1].strip().strip('"')
            if _DATE_RE.fullmatch(value):
                return value
    raise ValueError(f"{source_url} has no valid top-level date")


def verify_rust_manifest(
    channel: str,
    expected_date: str,
    expected_sha256: str,
    *,
    fetch: Callable[[str], bytes] = fetch_bytes,
) -> str:
    """Fetch and cryptographically verify ``channel-rust-<channel>.toml``."""
    url = rust_manifest_url(channel)
    manifest = fetch(url)
    checksum_payload = fetch(f"{url}.sha256")
    checksum_text = checksum_payload.decode("utf-8", errors="strict")
    match = _SHA256_SEARCH_RE.search(checksum_text)
    if match is None:
        raise ValueError(f"{url}.sha256 contains no SHA-256 digest")
    upstream_sha = match.group(1).lower()
    actual_sha = hashlib.sha256(manifest).hexdigest()
    if actual_sha != upstream_sha:
        raise ValueError(
            f"{url} SHA-256 mismatch against upstream .sha256: "
            f"expected {upstream_sha}, got {actual_sha}"
        )
    if actual_sha != expected_sha256.lower():
        raise ValueError(
            f"{url} SHA-256 mismatch against source pin: "
            f"pinned {expected_sha256.lower()}, live {actual_sha}"
        )
    declared_date = parse_manifest_date(manifest, source_url=url)
    if declared_date != expected_date:
        raise ValueError(
            f"{url} date mismatch: pinned {expected_date}, live {declared_date}"
        )
    return actual_sha


_ASSETS_URL_RE = re.compile(
    r"^https://(?:media\.githubusercontent\.com/media|raw\.githubusercontent\.com)/"
    r"[^/]+/[^/]+/assets/(?P<rel>.+)$"
)


def _extract_assets_rel(url: str) -> str | None:
    match = _ASSETS_URL_RE.fullmatch(url)
    return match.group("rel") if match is not None else None


def index_inventory_assets(
    inventory: Mapping[str, Any],
) -> tuple[dict[str, dict[str, str]], dict[str, list[dict[str, str]]]]:
    """Index catalogued archive rows by canonical relative path and asset filename."""
    entries = inventory.get("entries")
    if not isinstance(entries, list):
        raise ValueError("source inventory `entries` must be a list")

    by_rel: dict[str, dict[str, str]] = {}
    by_name: dict[str, list[dict[str, str]]] = {}
    for i, row in enumerate(entries):
        if not isinstance(row, Mapping):
            raise ValueError(f"source inventory entries[{i}] must be an object")
        asset = row.get("asset")
        sha256 = row.get("sha256")
        url = row.get("url")
        if not isinstance(asset, str) or not asset:
            continue
        if not isinstance(sha256, str) or not _SHA256_RE.fullmatch(sha256):
            raise ValueError(
                f"source inventory entries[{i}] ({asset}) has invalid sha256: {sha256!r}"
            )
        if not isinstance(url, str) or not url:
            raise ValueError(f"source inventory entries[{i}] ({asset}) missing url")
        record = {
            "asset": asset,
            "sha256": sha256,
            "url": url,
            "owner": str(row.get("owner", "")),
            "repo": str(row.get("repo", "")),
            "tag": str(row.get("tag", "")),
        }
        rel = _extract_assets_rel(url)
        if rel is not None:
            prior = by_rel.get(rel)
            if prior is not None and prior["sha256"] != sha256:
                raise ValueError(
                    f"conflicting SHA-256 digests in inventory for path {rel!r}: "
                    f"{prior['sha256']} vs {sha256}"
                )
            by_rel[rel] = record
        by_name.setdefault(asset, []).append(record)
    return by_rel, by_name


def _require_inventory_asset(
    indexed_assets: tuple[dict[str, dict[str, str]], dict[str, list[dict[str, str]]]],
    *,
    tool: str,
    version_dir: str,
    host: HostSpec,
    filename: str,
    assets_dir: Path | None,
) -> dict[str, str]:
    by_rel, by_name = indexed_assets
    expected_rel = f"{tool}/{version_dir}/{host.assets_dir_name}/{filename}"
    row = by_rel.get(expected_rel)
    if row is None:
        candidates = by_name.get(filename, [])
        if not candidates:
            raise ValueError(
                f"missing catalogued asset for {tool} ({host.platform_key}): {filename}"
            )
        digests = {c["sha256"] for c in candidates}
        if len(digests) > 1:
            raise ValueError(
                f"conflicting SHA-256 digests in inventory for {tool} "
                f"({host.platform_key}) asset {filename}: {sorted(digests)}"
            )
        row = candidates[0]
    sha256 = row["sha256"]
    if not _SHA256_RE.fullmatch(sha256):
        raise ValueError(
            f"invalid sha256 for {tool} ({host.platform_key}) asset {filename}: {sha256!r}"
        )
    if assets_dir is not None:
        expected_disk = (
            assets_dir / tool / version_dir / host.assets_dir_name / filename
        )
        if not expected_disk.is_file():
            raise ValueError(
                f"catalogued asset missing on disk for {tool} ({host.platform_key}): "
                f"{expected_disk}"
            )
    return {
        "target": host.target,
        "asset": filename,
        "sha256": sha256,
    }


def _validate_bundle_against_nightlies(
    bundle_id: str,
    bundle: Mapping[str, Any],
    nightly_versions: Mapping[str, Any],
) -> None:
    nightlies = nightly_versions.get("nightlies")
    if not isinstance(nightlies, Mapping):
        raise ValueError("rust-nightly-versions `nightlies` must be an object")
    nightly = bundle["nightly"]
    observed = nightlies.get(nightly)
    if not isinstance(observed, Mapping):
        raise ValueError(
            f"dylint_bundles[{bundle_id!r}] references nightly {nightly!r} "
            "not found in rust-nightly-versions.v1.json"
        )
    if observed.get("rustc_release") != bundle["rustc_release"]:
        raise ValueError(
            f"dylint_bundles[{bundle_id!r}] rustc_release {bundle['rustc_release']!r} "
            f"does not match rust-nightly-versions.v1.json ({observed.get('rustc_release')!r})"
        )
    if observed.get("rustc_commit_hash") != bundle["rustc_commit_hash"]:
        raise ValueError(
            f"dylint_bundles[{bundle_id!r}] rustc_commit_hash {bundle['rustc_commit_hash']!r} "
            f"does not match rust-nightly-versions.v1.json ({observed.get('rustc_commit_hash')!r})"
        )


def build_channels_document(
    source: Mapping[str, Any],
    *,
    inventory: Mapping[str, Any],
    nightly_versions: Mapping[str, Any] | None = None,
    assets_dir: Path | None = None,
    verify_rust_manifests: bool = False,
    fetch: Callable[[str], bytes] = fetch_bytes,
    origin: str = DEFAULT_ORIGIN,
    source_name: str = "toolchain-channels.source.json",
) -> dict[str, Any]:
    """Build and fail-closed verify ``toolchain-channels.v1.json`` from source."""
    if source.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(
            f"unsupported source schema_version: {source.get('schema_version')!r}"
        )

    default_channel = source.get("default_channel")
    if not isinstance(default_channel, str) or not default_channel:
        raise ValueError("source must declare a non-empty `default_channel`")

    raw_channels = source.get("channels")
    if not isinstance(raw_channels, Mapping) or not raw_channels:
        raise ValueError("source `channels` must be a non-empty object")

    raw_bundles = source.get("dylint_bundles")
    if not isinstance(raw_bundles, Mapping) or not raw_bundles:
        raise ValueError("source `dylint_bundles` must be a non-empty object")

    indexed_assets = index_inventory_assets(inventory)

    built_bundles: dict[str, dict[str, Any]] = {}
    for bundle_id, raw_bundle in raw_bundles.items():
        if not isinstance(bundle_id, str) or _BUNDLE_ID_RE.fullmatch(bundle_id) is None:
            raise ValueError(f"invalid dylint bundle id: {bundle_id!r}")
        if not isinstance(raw_bundle, Mapping):
            raise ValueError(f"dylint_bundles[{bundle_id!r}] must be an object")

        cargo_dylint_ver = raw_bundle.get("cargo_dylint_version")
        dylint_link_ver = raw_bundle.get("dylint_link_version")
        dylint_linting_ver = raw_bundle.get("dylint_linting_version")
        dylint_testing_ver = raw_bundle.get("dylint_testing_version")
        nightly = raw_bundle.get("nightly")
        rustc_release = raw_bundle.get("rustc_release")
        rustc_commit_hash = raw_bundle.get("rustc_commit_hash")
        min_train = raw_bundle.get("min_supported_rust_train")
        max_train = raw_bundle.get("max_supported_rust_train")
        status = raw_bundle.get("status")

        for field_name, val in (
            ("cargo_dylint_version", cargo_dylint_ver),
            ("dylint_link_version", dylint_link_ver),
            ("dylint_linting_version", dylint_linting_ver),
            ("dylint_testing_version", dylint_testing_ver),
        ):
            if not isinstance(val, str):
                raise ValueError(
                    f"dylint_bundles[{bundle_id!r}].{field_name} must be a string"
                )
            parse_semver(val)

        if not isinstance(nightly, str) or _NIGHTLY_RE.fullmatch(nightly) is None:
            raise ValueError(
                f"dylint_bundles[{bundle_id!r}].nightly is invalid: {nightly!r}"
            )
        expected_bundle_id = f"{cargo_dylint_ver}-{nightly}"
        if bundle_id != expected_bundle_id:
            raise ValueError(
                f"dylint_bundles key {bundle_id!r} does not match "
                f"cargo_dylint_version + nightly ({expected_bundle_id!r})"
            )
        if not isinstance(rustc_release, str):
            raise ValueError(
                f"dylint_bundles[{bundle_id!r}].rustc_release must be a string"
            )
        parse_nightly_release_train(rustc_release)
        if (
            not isinstance(rustc_commit_hash, str)
            or _COMMIT_RE.fullmatch(rustc_commit_hash) is None
        ):
            raise ValueError(
                f"dylint_bundles[{bundle_id!r}].rustc_commit_hash is invalid: {rustc_commit_hash!r}"
            )
        if not isinstance(min_train, str) or not isinstance(max_train, str):
            raise ValueError(
                f"dylint_bundles[{bundle_id!r}] min/max_supported_rust_train must be strings"
            )
        if status not in BUNDLE_STATUSES:
            raise ValueError(
                f"dylint_bundles[{bundle_id!r}].status must be one of {sorted(BUNDLE_STATUSES)}"
            )

        if nightly_versions is not None:
            _validate_bundle_against_nightlies(bundle_id, raw_bundle, nightly_versions)

        # Verify cargo-dylint, dylint-link, and dylint-driver across all 8 canonical hosts.
        pinned_driver_assets = raw_bundle.get("driver_assets")
        if pinned_driver_assets is not None and not isinstance(
            pinned_driver_assets, Mapping
        ):
            raise ValueError(
                f"dylint_bundles[{bundle_id!r}].driver_assets must be an object"
            )

        driver_assets: dict[str, dict[str, str]] = {}
        for host in CANONICAL_HOSTS:
            _require_inventory_asset(
                indexed_assets,
                tool="cargo-dylint",
                version_dir=f"v{cargo_dylint_ver}",
                host=host,
                filename=f"cargo-dylint-{cargo_dylint_ver}-{host.target}.tar.gz",
                assets_dir=assets_dir,
            )
            _require_inventory_asset(
                indexed_assets,
                tool="dylint-link",
                version_dir=f"v{dylint_link_ver}",
                host=host,
                filename=f"dylint-link-{dylint_link_ver}-{host.target}.tar.gz",
                assets_dir=assets_dir,
            )
            driver_entry = _require_inventory_asset(
                indexed_assets,
                tool="dylint-driver",
                version_dir=f"v{bundle_id}",
                host=host,
                filename=f"dylint-driver-{bundle_id}-{host.target}.tar.gz",
                assets_dir=assets_dir,
            )
            if pinned_driver_assets is not None:
                pinned = pinned_driver_assets.get(host.platform_key)
                if pinned is None:
                    raise ValueError(
                        f"dylint_bundles[{bundle_id!r}].driver_assets missing "
                        f"platform {host.platform_key!r}"
                    )
                if pinned != driver_entry:
                    raise ValueError(
                        f"dylint_bundles[{bundle_id!r}].driver_assets[{host.platform_key!r}] "
                        f"mismatch against inventory: pinned={pinned!r}, inventory={driver_entry!r}"
                    )
            driver_assets[host.platform_key] = driver_entry

        built_bundles[bundle_id] = {
            "cargo_dylint_version": cargo_dylint_ver,
            "dylint_link_version": dylint_link_ver,
            "dylint_linting_version": dylint_linting_ver,
            "dylint_testing_version": dylint_testing_ver,
            "nightly": nightly,
            "rustc_release": rustc_release,
            "rustc_commit_hash": rustc_commit_hash,
            "min_supported_rust_train": min_train,
            "max_supported_rust_train": max_train,
            "status": status,
            "driver_assets": driver_assets,
        }

    verified_rust_channels: set[tuple[str, str, str]] = set()
    built_channels: dict[str, dict[str, Any]] = {}
    for ch_name, raw_ch in raw_channels.items():
        if not isinstance(ch_name, str) or _CHANNEL_KEY_RE.fullmatch(ch_name) is None:
            raise ValueError(f"invalid channel name: {ch_name!r}")
        if not isinstance(raw_ch, Mapping):
            raise ValueError(f"channels[{ch_name!r}] must be an object")

        raw_rust = raw_ch.get("rust")
        if not isinstance(raw_rust, Mapping):
            raise ValueError(f"channels[{ch_name!r}].rust must be an object")
        rust_channel = raw_rust.get("channel")
        msrv_train = raw_rust.get("msrv_train")
        manifest_date = raw_rust.get("manifest_date")
        manifest_sha256 = raw_rust.get("manifest_sha256")
        if not isinstance(rust_channel, str):
            raise ValueError(f"channels[{ch_name!r}].rust.channel must be a string")
        if not isinstance(msrv_train, str):
            raise ValueError(f"channels[{ch_name!r}].rust.msrv_train must be a string")
        if (
            not isinstance(manifest_date, str)
            or _DATE_RE.fullmatch(manifest_date) is None
        ):
            raise ValueError(
                f"channels[{ch_name!r}].rust.manifest_date is invalid: {manifest_date!r}"
            )
        if (
            not isinstance(manifest_sha256, str)
            or _SHA256_RE.fullmatch(manifest_sha256) is None
        ):
            raise ValueError(
                f"channels[{ch_name!r}].rust.manifest_sha256 is invalid: {manifest_sha256!r}"
            )

        if verify_rust_manifests:
            cache_key = (rust_channel, manifest_date, manifest_sha256)
            if cache_key not in verified_rust_channels:
                verify_rust_manifest(
                    rust_channel, manifest_date, manifest_sha256, fetch=fetch
                )
                verified_rust_channels.add(cache_key)

        raw_tools = raw_ch.get("tools")
        if not isinstance(raw_tools, Mapping):
            raise ValueError(f"channels[{ch_name!r}].tools must be an object")
        nextest_ver = raw_tools.get("cargo_nextest")
        chef_ver = raw_tools.get("cargo_chef")
        if not isinstance(nextest_ver, str):
            raise ValueError(
                f"channels[{ch_name!r}].tools.cargo_nextest must be a string"
            )
        if not isinstance(chef_ver, str):
            raise ValueError(f"channels[{ch_name!r}].tools.cargo_chef must be a string")
        parse_semver(nextest_ver)
        parse_semver(chef_ver)

        for host in CANONICAL_HOSTS:
            _require_inventory_asset(
                indexed_assets,
                tool="cargo-nextest",
                version_dir=nextest_ver,
                host=host,
                filename=f"cargo-nextest-{nextest_ver}-{host.target}.tar.gz",
                assets_dir=assets_dir,
            )
            _require_inventory_asset(
                indexed_assets,
                tool="cargo-chef",
                version_dir=f"v{chef_ver}",
                host=host,
                filename=f"cargo-chef-{chef_ver}-{host.target}.tar.gz",
                assets_dir=assets_dir,
            )

        rust_entry: dict[str, str] = {
            "channel": rust_channel,
            "msrv_train": msrv_train,
            "manifest_date": manifest_date,
            "manifest_sha256": manifest_sha256,
            "manifest_url": raw_rust.get("manifest_url")
            or rust_manifest_url(rust_channel),
        }
        channel_entry: dict[str, Any] = {
            "rust": rust_entry,
            "dylint_bundle": raw_ch.get("dylint_bundle"),
            "tools": {
                "cargo_nextest": nextest_ver,
                "cargo_chef": chef_ver,
            },
        }
        if "status" in raw_ch:
            channel_entry["status"] = raw_ch["status"]
        if "description" in raw_ch:
            channel_entry["description"] = raw_ch["description"]
        built_channels[ch_name] = channel_entry

    document: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "default_channel": default_channel,
        "origin": origin,
        "source": source_name,
        "channels": built_channels,
        "dylint_bundles": built_bundles,
    }
    errors = validate_document(document)
    if errors:
        raise ValueError(
            f"generated toolchain-channels.v1.json failed validation: {'; '.join(errors)}"
        )
    return document


def _iter_jsonschema_errors(
    document: Mapping[str, Any],
    schema: Mapping[str, Any],
    *,
    require_jsonschema: bool,
) -> list[str]:
    try:
        from jsonschema import Draft202012Validator
    except ImportError:
        if require_jsonschema:
            raise
        return []
    validator = Draft202012Validator(schema)
    out: list[str] = []
    for err in sorted(
        validator.iter_errors(document), key=lambda e: list(e.absolute_path)
    ):
        path = "/".join(str(p) for p in err.absolute_path) or "<root>"
        out.append(f"schema at {path}: {err.message}")
    return out


def validate_document(
    document: Mapping[str, Any],
    *,
    schema: Mapping[str, Any] | None = None,
    require_jsonschema: bool = False,
) -> list[str]:
    """Validate structural, schema, and semantic invariants of ``toolchain-channels.v1.json``.

    Returns a list of human-readable error strings (empty when valid).
    Runs strict stdlib structural + semantic checks unconditionally, and also
    validates against ``schemas/toolchain-channels.v1.schema.json`` whenever
    ``jsonschema`` is importable (or fails loudly if ``require_jsonschema=True``).
    """
    errors: list[str] = []
    if not isinstance(document, Mapping):
        return ["document root must be a JSON object"]

    if schema is None and DEFAULT_SCHEMA_PATH.is_file():
        schema = json.loads(DEFAULT_SCHEMA_PATH.read_text(encoding="utf-8"))
    if schema is not None:
        errors.extend(
            _iter_jsonschema_errors(
                document, schema, require_jsonschema=require_jsonschema
            )
        )
    elif require_jsonschema:
        errors.append(f"schema file not found: {DEFAULT_SCHEMA_PATH}")

    allowed_top = {
        "schema_version",
        "default_channel",
        "origin",
        "source",
        "channels",
        "dylint_bundles",
    }
    extra_top = sorted(set(document.keys()) - allowed_top)
    if extra_top:
        errors.append(f"unexpected top-level field(s): {extra_top}")

    if document.get("schema_version") != SCHEMA_VERSION:
        errors.append(
            f"schema_version must be {SCHEMA_VERSION}, got {document.get('schema_version')!r}"
        )

    origin = document.get("origin")
    if origin is not None and (
        not isinstance(origin, str) or _HTTPS_URL_RE.fullmatch(origin) is None
    ):
        errors.append(f"origin must be an https URL, got {origin!r}")

    source_name = document.get("source")
    if source_name is not None and (
        not isinstance(source_name, str) or not source_name
    ):
        errors.append(f"source must be a non-empty string, got {source_name!r}")

    default_channel = document.get("default_channel")
    if (
        not isinstance(default_channel, str)
        or _CHANNEL_KEY_RE.fullmatch(default_channel) is None
    ):
        errors.append(f"default_channel is invalid: {default_channel!r}")

    channels = document.get("channels")
    if not isinstance(channels, Mapping) or not channels:
        errors.append("channels must be a non-empty object")
        channels = {}

    bundles = document.get("dylint_bundles")
    if not isinstance(bundles, Mapping) or not bundles:
        errors.append("dylint_bundles must be a non-empty object")
        bundles = {}

    if (
        isinstance(default_channel, str)
        and channels
        and default_channel not in channels
    ):
        errors.append(
            f"default_channel {default_channel!r} is not present in channels "
            f"(available: {sorted(channels)})"
        )

    parsed_bundle_trains: dict[
        str, tuple[tuple[int, int], tuple[int, int], tuple[int, int]]
    ] = {}
    for bundle_id, bundle in bundles.items():
        if not isinstance(bundle_id, str) or _BUNDLE_ID_RE.fullmatch(bundle_id) is None:
            errors.append(f"invalid dylint bundle id {bundle_id!r}")
            continue
        if not isinstance(bundle, Mapping):
            errors.append(f"dylint_bundles[{bundle_id!r}] must be an object")
            continue
        required_bundle_fields = {
            "cargo_dylint_version",
            "dylint_link_version",
            "dylint_linting_version",
            "dylint_testing_version",
            "nightly",
            "rustc_release",
            "rustc_commit_hash",
            "min_supported_rust_train",
            "max_supported_rust_train",
            "status",
            "driver_assets",
        }
        missing_b = sorted(required_bundle_fields - set(bundle.keys()))
        extra_b = sorted(set(bundle.keys()) - required_bundle_fields)
        if missing_b:
            errors.append(
                f"dylint_bundles[{bundle_id!r}] missing field(s): {missing_b}"
            )
        if extra_b:
            errors.append(
                f"dylint_bundles[{bundle_id!r}] unexpected field(s): {extra_b}"
            )

        cargo_dylint_ver = bundle.get("cargo_dylint_version")
        nightly = bundle.get("nightly")
        for ver_field in (
            "cargo_dylint_version",
            "dylint_link_version",
            "dylint_linting_version",
            "dylint_testing_version",
        ):
            val = bundle.get(ver_field)
            if not isinstance(val, str) or _SEMVER_RE.fullmatch(val) is None:
                errors.append(
                    f"dylint_bundles[{bundle_id!r}].{ver_field} invalid semver: {val!r}"
                )
        if not isinstance(nightly, str) or _NIGHTLY_RE.fullmatch(nightly) is None:
            errors.append(f"dylint_bundles[{bundle_id!r}].nightly invalid: {nightly!r}")
        elif (
            isinstance(cargo_dylint_ver, str)
            and bundle_id != f"{cargo_dylint_ver}-{nightly}"
        ):
            errors.append(
                f"dylint_bundles[{bundle_id!r}] key must equal "
                f"'{cargo_dylint_ver}-{nightly}'"
            )

        commit = bundle.get("rustc_commit_hash")
        if not isinstance(commit, str) or _COMMIT_RE.fullmatch(commit) is None:
            errors.append(
                f"dylint_bundles[{bundle_id!r}].rustc_commit_hash invalid: {commit!r}"
            )

        status = bundle.get("status")
        if status not in BUNDLE_STATUSES:
            errors.append(f"dylint_bundles[{bundle_id!r}].status invalid: {status!r}")

        rustc_release = bundle.get("rustc_release")
        min_train_s = bundle.get("min_supported_rust_train")
        max_train_s = bundle.get("max_supported_rust_train")
        try:
            rustc_train = parse_nightly_release_train(str(rustc_release))
            min_train = parse_train(str(min_train_s))
            max_train = parse_train(str(max_train_s))
        except ValueError as exc:
            errors.append(f"dylint_bundles[{bundle_id!r}]: {exc}")
        else:
            if min_train > max_train:
                errors.append(
                    f"dylint_bundles[{bundle_id!r}] min_supported_rust_train "
                    f"({min_train_s}) > max_supported_rust_train ({max_train_s})"
                )
            if max_train > rustc_train:
                errors.append(
                    f"dylint_bundles[{bundle_id!r}] max_supported_rust_train "
                    f"({max_train_s}) exceeds rustc_release ({rustc_release})"
                )
            parsed_bundle_trains[bundle_id] = (rustc_train, min_train, max_train)

        driver_assets = bundle.get("driver_assets")
        if not isinstance(driver_assets, Mapping):
            errors.append(
                f"dylint_bundles[{bundle_id!r}].driver_assets must be an object"
            )
        else:
            missing_hosts = [
                h.platform_key
                for h in CANONICAL_HOSTS
                if h.platform_key not in driver_assets
            ]
            extra_hosts = sorted(
                set(driver_assets.keys()) - set(CANONICAL_PLATFORM_KEYS)
            )
            if missing_hosts:
                errors.append(
                    f"dylint_bundles[{bundle_id!r}].driver_assets missing host(s): {missing_hosts}"
                )
            if extra_hosts:
                errors.append(
                    f"dylint_bundles[{bundle_id!r}].driver_assets unexpected host(s): {extra_hosts}"
                )
            for host in CANONICAL_HOSTS:
                entry = driver_assets.get(host.platform_key)
                if not isinstance(entry, Mapping):
                    if host.platform_key in driver_assets:
                        errors.append(
                            f"dylint_bundles[{bundle_id!r}].driver_assets[{host.platform_key!r}] "
                            "must be an object"
                        )
                    continue
                if entry.get("target") != host.target:
                    errors.append(
                        f"dylint_bundles[{bundle_id!r}].driver_assets[{host.platform_key!r}].target "
                        f"must be {host.target!r}, got {entry.get('target')!r}"
                    )
                expected_asset = f"dylint-driver-{bundle_id}-{host.target}.tar.gz"
                if entry.get("asset") != expected_asset:
                    errors.append(
                        f"dylint_bundles[{bundle_id!r}].driver_assets[{host.platform_key!r}].asset "
                        f"must be {expected_asset!r}, got {entry.get('asset')!r}"
                    )
                sha = entry.get("sha256")
                if not isinstance(sha, str) or _SHA256_RE.fullmatch(sha) is None:
                    errors.append(
                        f"dylint_bundles[{bundle_id!r}].driver_assets[{host.platform_key!r}].sha256 "
                        f"invalid: {sha!r}"
                    )

    for ch_name, ch in channels.items():
        if not isinstance(ch_name, str) or _CHANNEL_KEY_RE.fullmatch(ch_name) is None:
            errors.append(f"invalid channel key: {ch_name!r}")
            continue
        if not isinstance(ch, Mapping):
            errors.append(f"channels[{ch_name!r}] must be an object")
            continue
        allowed_ch = {"rust", "dylint_bundle", "tools", "status", "description"}
        extra_ch = sorted(set(ch.keys()) - allowed_ch)
        if extra_ch:
            errors.append(f"channels[{ch_name!r}] unexpected field(s): {extra_ch}")
        if "status" in ch and ch["status"] not in CHANNEL_STATUSES:
            errors.append(f"channels[{ch_name!r}].status invalid: {ch['status']!r}")

        rust = ch.get("rust")
        msrv_parsed: tuple[int, int] | None = None
        if not isinstance(rust, Mapping):
            errors.append(f"channels[{ch_name!r}].rust must be an object")
        else:
            rust_channel = rust.get("channel")
            msrv_train = rust.get("msrv_train")
            manifest_date = rust.get("manifest_date")
            manifest_sha = rust.get("manifest_sha256")
            try:
                major, minor, _patch = parse_semver(str(rust_channel))
            except ValueError as exc:
                errors.append(f"channels[{ch_name!r}].rust.channel: {exc}")
                major = minor = -1
            try:
                msrv_parsed = parse_train(str(msrv_train))
            except ValueError as exc:
                errors.append(f"channels[{ch_name!r}].rust.msrv_train: {exc}")
            if msrv_parsed is not None and major >= 0 and (major, minor) != msrv_parsed:
                errors.append(
                    f"channels[{ch_name!r}].rust.channel ({rust_channel}) "
                    f"does not match msrv_train ({msrv_train})"
                )
            if (
                not isinstance(manifest_date, str)
                or _DATE_RE.fullmatch(manifest_date) is None
            ):
                errors.append(
                    f"channels[{ch_name!r}].rust.manifest_date invalid: {manifest_date!r}"
                )
            if (
                not isinstance(manifest_sha, str)
                or _SHA256_RE.fullmatch(manifest_sha) is None
            ):
                errors.append(
                    f"channels[{ch_name!r}].rust.manifest_sha256 invalid: {manifest_sha!r}"
                )
            manifest_url = rust.get("manifest_url")
            if manifest_url is not None and (
                not isinstance(manifest_url, str)
                or _HTTPS_URL_RE.fullmatch(manifest_url) is None
            ):
                errors.append(
                    f"channels[{ch_name!r}].rust.manifest_url invalid: {manifest_url!r}"
                )

        bundle_id = ch.get("dylint_bundle")
        if not isinstance(bundle_id, str) or bundle_id not in bundles:
            errors.append(
                f"channels[{ch_name!r}].dylint_bundle {bundle_id!r} not found in dylint_bundles"
            )
        elif msrv_parsed is not None and bundle_id in parsed_bundle_trains:
            rustc_train, min_train, max_train = parsed_bundle_trains[bundle_id]
            if rustc_train < msrv_parsed:
                errors.append(
                    f"channels[{ch_name!r}] dylint_bundle {bundle_id!r} has "
                    f"rustc_release {bundles[bundle_id]['rustc_release']} < "
                    f"rust.msrv_train {rust['msrv_train']}"
                )
            if not (min_train <= msrv_parsed <= max_train):
                errors.append(
                    f"channels[{ch_name!r}] rust.msrv_train {rust['msrv_train']} "
                    f"outside dylint_bundle {bundle_id!r} supported range "
                    f"[{bundles[bundle_id]['min_supported_rust_train']}, "
                    f"{bundles[bundle_id]['max_supported_rust_train']}]"
                )

        tools = ch.get("tools")
        if not isinstance(tools, Mapping):
            errors.append(f"channels[{ch_name!r}].tools must be an object")
        else:
            for tool_key in ("cargo_nextest", "cargo_chef"):
                val = tools.get(tool_key)
                if not isinstance(val, str) or _SEMVER_RE.fullmatch(val) is None:
                    errors.append(
                        f"channels[{ch_name!r}].tools.{tool_key} invalid semver: {val!r}"
                    )

    return errors


def verify_document_against_inventory(
    document: Mapping[str, Any],
    inventory: Mapping[str, Any],
    *,
    assets_dir: Path | None = None,
) -> list[str]:
    """Verify every asset referenced by ``document`` exists in ``inventory`` with matching SHA-256."""
    errors: list[str] = []
    try:
        indexed = index_inventory_assets(inventory)
    except ValueError as exc:
        return [str(exc)]

    bundles = document.get("dylint_bundles")
    if isinstance(bundles, Mapping):
        for bundle_id, bundle in bundles.items():
            if not isinstance(bundle, Mapping):
                continue
            cargo_dylint_ver = str(bundle.get("cargo_dylint_version", ""))
            dylint_link_ver = str(bundle.get("dylint_link_version", ""))
            driver_assets = bundle.get("driver_assets")
            for host in CANONICAL_HOSTS:
                for tool, ver_dir, filename in (
                    (
                        "cargo-dylint",
                        f"v{cargo_dylint_ver}",
                        f"cargo-dylint-{cargo_dylint_ver}-{host.target}.tar.gz",
                    ),
                    (
                        "dylint-link",
                        f"v{dylint_link_ver}",
                        f"dylint-link-{dylint_link_ver}-{host.target}.tar.gz",
                    ),
                ):
                    try:
                        _require_inventory_asset(
                            indexed,
                            tool=tool,
                            version_dir=ver_dir,
                            host=host,
                            filename=filename,
                            assets_dir=assets_dir,
                        )
                    except ValueError as exc:
                        errors.append(f"dylint_bundles[{bundle_id!r}]: {exc}")

                try:
                    inv_driver = _require_inventory_asset(
                        indexed,
                        tool="dylint-driver",
                        version_dir=f"v{bundle_id}",
                        host=host,
                        filename=f"dylint-driver-{bundle_id}-{host.target}.tar.gz",
                        assets_dir=assets_dir,
                    )
                except ValueError as exc:
                    errors.append(f"dylint_bundles[{bundle_id!r}]: {exc}")
                    continue

                if isinstance(driver_assets, Mapping):
                    declared = driver_assets.get(host.platform_key)
                    if declared != inv_driver:
                        errors.append(
                            f"dylint_bundles[{bundle_id!r}].driver_assets[{host.platform_key!r}] "
                            f"does not match inventory: declared={declared!r}, inventory={inv_driver!r}"
                        )

    channels = document.get("channels")
    if isinstance(channels, Mapping):
        checked_tools: set[tuple[str, str]] = set()
        for ch_name, ch in channels.items():
            if not isinstance(ch, Mapping):
                continue
            tools = ch.get("tools")
            if not isinstance(tools, Mapping):
                continue
            for tool_key, tool_name, ver_prefix in (
                ("cargo_nextest", "cargo-nextest", ""),
                ("cargo_chef", "cargo-chef", "v"),
            ):
                ver = tools.get(tool_key)
                if not isinstance(ver, str) or (tool_name, ver) in checked_tools:
                    continue
                checked_tools.add((tool_name, ver))
                for host in CANONICAL_HOSTS:
                    try:
                        _require_inventory_asset(
                            indexed,
                            tool=tool_name,
                            version_dir=f"{ver_prefix}{ver}",
                            host=host,
                            filename=f"{tool_name}-{ver}-{host.target}.tar.gz",
                            assets_dir=assets_dir,
                        )
                    except ValueError as exc:
                        errors.append(f"channels[{ch_name!r}].tools.{tool_key}: {exc}")

    return errors


def resolve_channel(
    document: Mapping[str, Any],
    channel_name: str | None = None,
) -> dict[str, Any]:
    """Resolve a named channel (or ``default_channel``) together with its Dylint bundle."""
    errors = validate_document(document)
    if errors:
        raise ValueError(f"invalid toolchain-channels document: {'; '.join(errors)}")

    selected = channel_name or str(document["default_channel"])
    channels = document["channels"]
    if selected not in channels:
        raise KeyError(
            f"unknown toolchain channel {selected!r}; "
            f"available: {', '.join(sorted(channels))}"
        )
    channel_spec = channels[selected]
    bundle_id = channel_spec["dylint_bundle"]
    return {
        "channel": selected,
        "rust": dict(channel_spec["rust"]),
        "dylint_bundle_id": bundle_id,
        "dylint_bundle": dict(document["dylint_bundles"][bundle_id]),
        "tools": dict(channel_spec["tools"]),
        **({"status": channel_spec["status"]} if "status" in channel_spec else {}),
        **(
            {"description": channel_spec["description"]}
            if "description" in channel_spec
            else {}
        ),
    }


def encode_document(document: Mapping[str, Any]) -> bytes:
    """Encode ``toolchain-channels.v1.json`` deterministically as UTF-8 bytes."""
    ordered: dict[str, Any] = {
        "schema_version": document["schema_version"],
        "default_channel": document["default_channel"],
    }
    if "origin" in document:
        ordered["origin"] = document["origin"]
    if "source" in document:
        ordered["source"] = document["source"]
    ordered["channels"] = dict(document["channels"])
    ordered["dylint_bundles"] = {
        bundle_id: {
            **bundle,
            "driver_assets": {
                host: bundle["driver_assets"][host] for host in CANONICAL_PLATFORM_KEYS
            },
        }
        for bundle_id, bundle in document["dylint_bundles"].items()
    }
    return (json.dumps(ordered, indent=2) + "\n").encode("utf-8")


def catalogue_entry(doc_bytes: bytes) -> dict[str, str]:
    digest = hashlib.sha256(doc_bytes).hexdigest()
    return {
        "owner": "zackees",
        "repo": "soldr-toolchain",
        "tag": "assets",
        "asset": ASSET_NAME,
        "url": f"{PAGES_ORIGIN}/sha256/{digest}/{ASSET_NAME}",
        "sha256": digest,
    }


def publish_document(output: Path, doc_bytes: bytes) -> Path:
    """Write both the mutable alias and its immutable content-addressed copy."""
    digest = hashlib.sha256(doc_bytes).hexdigest()
    immutable = output.parent / "sha256" / digest / ASSET_NAME
    immutable.parent.mkdir(parents=True, exist_ok=True)
    if immutable.exists() and immutable.read_bytes() != doc_bytes:
        raise ValueError(
            f"immutable toolchain-channels path has different bytes: {immutable}"
        )
    immutable.write_bytes(doc_bytes)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(doc_bytes)
    return immutable


def url_serves(
    url: str, sha256: str, fetch: Callable[[str], bytes] | None = None
) -> bool:
    """True only when ``url`` is live and serves bytes matching ``sha256``."""
    try:
        body = (fetch or fetch_bytes)(url)
    except (OSError, ValueError):
        return False
    return hashlib.sha256(body).hexdigest() == sha256


def _matching_rows(
    catalogue: Mapping[str, Any] | None,
    entry: Mapping[str, str],
) -> list[dict[str, Any]]:
    if catalogue is None:
        return []
    entries = catalogue.get("entries")
    if not isinstance(entries, list):
        return []
    return [
        item
        for item in entries
        if isinstance(item, dict)
        and item.get("owner") == entry["owner"]
        and item.get("repo") == entry["repo"]
        and item.get("tag") == entry["tag"]
        and item.get("asset") == entry["asset"]
    ]


def select_live_entry(
    catalogue: Mapping[str, Any],
    entry: dict[str, str],
    fetch: Callable[[str], bytes] | None = None,
    previous: Mapping[str, Any] | None = None,
    *,
    allow_bootstrap: bool = False,
) -> dict[str, str] | None:
    """Pick the catalogue row to publish, never one whose URL is not live.

    Mirrors ``scripts/build_rust_nightly_versions.py::select_live_entry``:
    a freshly generated content-addressed copy is only live on GitHub Pages
    after ``publish-multipart.yml`` deploys it. Until then, keep the previous
    live row. If ``allow_bootstrap=True`` and neither ``catalogue`` nor
    ``previous`` has ever carried a row for ``toolchain-channels.v1.json``,
    return ``None`` so the first-ever deploy stages the immutable blob without
    advertising a 404 in ``catalogue.v1.json``.
    """
    if url_serves(entry["url"], entry["sha256"], fetch):
        return entry
    existing_rows = _matching_rows(catalogue, entry) + _matching_rows(previous, entry)
    for item in existing_rows:
        if (
            isinstance(item.get("url"), str)
            and isinstance(item.get("sha256"), str)
            and url_serves(item["url"], item["sha256"], fetch)
        ):
            sys.stderr.write(
                f"toolchain-channels: {entry['url']} is not live yet; "
                f"keeping the live catalogue row {item['url']} until Pages deploys\n"
            )
            return {key: str(value) for key, value in item.items()}
    if allow_bootstrap and not existing_rows:
        sys.stderr.write(
            f"toolchain-channels: {entry['url']} is staged for initial Pages deploy; "
            "omitting catalogue row until live\n"
        )
        return None
    raise ValueError(
        f"{entry['url']} is not live and the catalogue has no live previous row"
    )


def update_catalogue(catalogue: dict[str, Any], entry: dict[str, str]) -> None:
    entries = catalogue.get("entries")
    if not isinstance(entries, list):
        raise ValueError("catalogue entries must be a list")
    entries[:] = [
        item
        for item in entries
        if not (
            isinstance(item, dict)
            and item.get("owner") == entry["owner"]
            and item.get("repo") == entry["repo"]
            and item.get("tag") == entry["tag"]
            and item.get("asset") == entry["asset"]
        )
    ]
    entries.append(entry)
    entries.sort(
        key=lambda item: (
            item.get("owner", ""),
            item.get("repo", ""),
            item.get("tag", ""),
            item.get("asset", ""),
            item.get("url", ""),
        )
    )


def write_catalogue(path: Path, catalogue: Mapping[str, Any]) -> None:
    path.write_text(json.dumps(catalogue, indent=2) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--source",
        type=Path,
        help="Path to curated toolchain-channels.source.json (build/publish mode).",
    )
    mode.add_argument(
        "--validate",
        type=Path,
        metavar="DOCUMENT",
        help="Validate an existing toolchain-channels.v1.json document.",
    )
    mode.add_argument(
        "--resolve",
        type=Path,
        metavar="DOCUMENT",
        help="Resolve a channel from a toolchain-channels.v1.json document.",
    )

    parser.add_argument("--source-inventory", type=Path)
    parser.add_argument("--nightly-versions", type=Path)
    parser.add_argument("--assets-dir", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--catalogue", type=Path)
    parser.add_argument("--previous-catalogue", type=Path)
    parser.add_argument("--origin", default=DEFAULT_ORIGIN)
    parser.add_argument("--verify-rust-manifests", action="store_true")
    parser.add_argument("--allow-bootstrap", action="store_true")
    parser.add_argument("--schema", type=Path, default=DEFAULT_SCHEMA_PATH)
    parser.add_argument("--require-jsonschema", action="store_true")
    parser.add_argument("--channel", default=None)
    args = parser.parse_args(argv)

    try:
        if args.validate is not None:
            if not args.validate.is_file():
                sys.stderr.write(
                    f"build_toolchain_channels.py: not a file: {args.validate}\n"
                )
                return 2
            schema = (
                json.loads(args.schema.read_text(encoding="utf-8"))
                if args.schema and args.schema.is_file()
                else None
            )
            doc = json.loads(args.validate.read_text(encoding="utf-8"))
            errors = validate_document(
                doc, schema=schema, require_jsonschema=args.require_jsonschema
            )
            if errors:
                sys.stderr.write(
                    f"build_toolchain_channels.py: {len(errors)} validation error(s) in "
                    f"{args.validate}:\n"
                )
                for err in errors:
                    sys.stderr.write(f"  {err}\n")
                return 1
            sys.stdout.write(
                f"build_toolchain_channels.py: {args.validate} OK "
                f"({len(doc['channels'])} channels, {len(doc['dylint_bundles'])} dylint bundles, "
                f"default={doc['default_channel']})\n"
            )
            return 0

        if args.resolve is not None:
            if not args.resolve.is_file():
                sys.stderr.write(
                    f"build_toolchain_channels.py: not a file: {args.resolve}\n"
                )
                return 2
            doc = json.loads(args.resolve.read_text(encoding="utf-8"))
            resolved = resolve_channel(doc, args.channel)
            sys.stdout.write(json.dumps(resolved, indent=2) + "\n")
            return 0

        # Build / publish mode.
        if args.source_inventory is None or args.output is None:
            parser.error("--source requires --source-inventory and --output")

        prior_bytes = args.output.read_bytes() if args.output.is_file() else None
        source_doc = json.loads(args.source.read_text(encoding="utf-8"))
        inventory_doc = json.loads(args.source_inventory.read_text(encoding="utf-8"))
        nightly_doc = (
            json.loads(args.nightly_versions.read_text(encoding="utf-8"))
            if args.nightly_versions is not None
            else None
        )
        document = build_channels_document(
            source_doc,
            inventory=inventory_doc,
            nightly_versions=nightly_doc,
            assets_dir=args.assets_dir,
            verify_rust_manifests=args.verify_rust_manifests,
            origin=args.origin,
            source_name=args.source.name,
        )
        doc_bytes = encode_document(document)
        immutable = publish_document(args.output, doc_bytes)

        if args.catalogue is not None:
            catalogue = json.loads(args.catalogue.read_text(encoding="utf-8"))
            previous = (
                json.loads(args.previous_catalogue.read_text(encoding="utf-8"))
                if args.previous_catalogue and args.previous_catalogue.is_file()
                else None
            )
            if prior_bytes is not None and prior_bytes != doc_bytes:
                catalogue["entries"].insert(0, catalogue_entry(prior_bytes))
            chosen = select_live_entry(
                catalogue,
                catalogue_entry(doc_bytes),
                previous=previous,
                allow_bootstrap=args.allow_bootstrap,
            )
            if chosen is not None:
                update_catalogue(catalogue, chosen)
                write_catalogue(args.catalogue, catalogue)

    except (
        OSError,
        UnicodeError,
        ValueError,
        KeyError,
        json.JSONDecodeError,
        ImportError,
    ) as exc:
        sys.stderr.write(f"build_toolchain_channels.py: {exc}\n")
        return 1

    sys.stderr.write(
        f"toolchain-channels: wrote {args.output} and {immutable} "
        f"({len(document['channels'])} channels, {len(document['dylint_bundles'])} dylint bundles)\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
