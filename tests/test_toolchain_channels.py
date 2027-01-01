from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from scripts import build_toolchain_channels as btc
from scripts import lint_assets
from scripts.publish_multipart import build_publication

REPO_ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = REPO_ROOT / "schemas" / "toolchain-channels.v1.schema.json"
SOURCE_PATH = REPO_ROOT / "toolchain-channels.source.json"
EXAMPLE_PATH = REPO_ROOT / "examples" / "toolchain-channels.v1.json"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fake_sha(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _build_full_inventory(
    *,
    dylint_versions: tuple[str, ...] = ("6.8.0", "6.6.0", "6.2.0", "6.0.3"),
    driver_bundles: tuple[str, ...] = (
        "6.8.0-nightly-2026-11-13",
        "6.6.0-nightly-2026-11-13",
        "6.2.0-nightly-2026-08-15",
        "6.0.3-nightly-2026-05-28",
    ),
    nextest_version: str = "0.9.140",
    chef_version: str = "0.1.73",
    omit_assets: set[str] | None = None,
    assets_dir: Path | None = None,
) -> dict[str, Any]:
    omit = omit_assets or set()
    entries: list[dict[str, Any]] = []

    def add_row(
        owner: str,
        repo: str,
        tag: str,
        tool: str,
        ver_dir: str,
        host: btc.HostSpec,
        filename: str,
    ) -> None:
        if filename in omit:
            return
        rel = f"{tool}/{ver_dir}/{host.assets_dir_name}/{filename}"
        entries.append(
            {
                "owner": owner,
                "repo": repo,
                "tag": tag,
                "asset": filename,
                "url": f"https://media.githubusercontent.com/media/zackees/soldr-toolchain/assets/{rel}",
                "sha256": _fake_sha(rel),
            }
        )
        if assets_dir is not None:
            target = assets_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"stub")

    for ver in dylint_versions:
        for host in btc.CANONICAL_HOSTS:
            add_row(
                "trailofbits",
                "dylint",
                f"v{ver}",
                "cargo-dylint",
                f"v{ver}",
                host,
                f"cargo-dylint-{ver}-{host.target}.tar.gz",
            )
            add_row(
                "trailofbits",
                "dylint",
                f"v{ver}",
                "dylint-link",
                f"v{ver}",
                host,
                f"dylint-link-{ver}-{host.target}.tar.gz",
            )

    for bundle_id in driver_bundles:
        for host in btc.CANONICAL_HOSTS:
            add_row(
                "zackees",
                "soldr-toolchain",
                "assets",
                "dylint-driver",
                f"v{bundle_id}",
                host,
                f"dylint-driver-{bundle_id}-{host.target}.tar.gz",
            )

    for host in btc.CANONICAL_HOSTS:
        add_row(
            "nextest-rs",
            "nextest",
            nextest_version,
            "cargo-nextest",
            nextest_version,
            host,
            f"cargo-nextest-{nextest_version}-{host.target}.tar.gz",
        )
        add_row(
            "LukeMathWalker",
            "cargo-chef",
            f"v{chef_version}",
            "cargo-chef",
            f"v{chef_version}",
            host,
            f"cargo-chef-{chef_version}-{host.target}.tar.gz",
        )

    # Unrelated generic-filename collisions (like real source-inventory.v1.json)
    # must not break inventory indexing.
    entries.extend(
        [
            {
                "owner": "LukeMathWalker",
                "repo": "cargo-chef",
                "tag": f"v{chef_version}",
                "asset": "bundle.tar.zst",
                "url": f"https://media.githubusercontent.com/media/zackees/soldr-toolchain/assets/cargo-chef/v{chef_version}/darwin-aarch64/bundle.tar.zst",
                "sha256": _fake_sha("bundle-darwin"),
            },
            {
                "owner": "LukeMathWalker",
                "repo": "cargo-chef",
                "tag": f"v{chef_version}",
                "asset": "bundle.tar.zst",
                "url": f"https://media.githubusercontent.com/media/zackees/soldr-toolchain/assets/cargo-chef/v{chef_version}/linux-x86_64-glibc/bundle.tar.zst",
                "sha256": _fake_sha("bundle-linux"),
            },
        ]
    )
    return {"schema_version": 5, "entries": entries}


def _fake_nightlies() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "nightlies": {
            "nightly-2026-11-13": {
                "rust_version": "1.102",
                "rustc_release": "1.102.0-nightly",
                "rustc_commit_hash": "8eb778d04094d3af4b26580cab327e0413eb1e02",
            },
            "nightly-2026-08-15": {
                "rust_version": "1.99",
                "rustc_release": "1.99.0-nightly",
                "rustc_commit_hash": "d453bdd8f092d099bc336f0bda4163f809ad18e0",
            },
            "nightly-2026-05-28": {
                "rust_version": "1.98",
                "rustc_release": "1.98.0-nightly",
                "rustc_commit_hash": "57d06900fd7d9ee06d3a7f323bb77f17ab3cfaf8",
            },
        },
    }


def _load_source() -> dict[str, Any]:
    return json.loads(SOURCE_PATH.read_text(encoding="utf-8"))


def _live(urls: dict[str, bytes]):
    def fetch(url: str) -> bytes:
        if url not in urls:
            raise OSError(f"HTTP Error 404: {url}")
        return urls[url]

    return fetch


# ---------------------------------------------------------------------------
# Schema & repository artifacts
# ---------------------------------------------------------------------------


def test_schema_and_example_validate_with_jsonschema() -> None:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    example = json.loads(EXAMPLE_PATH.read_text(encoding="utf-8"))
    errors = btc.validate_document(example, schema=schema, require_jsonschema=True)
    assert errors == []
    assert example["schema_version"] == 1
    assert example["default_channel"] == "latest"
    assert {"latest", "floating", "canary", "1.101", "1.98"} <= set(example["channels"])
    assert {
        "6.8.0-nightly-2026-11-13",
        "6.6.0-nightly-2026-11-13",
        "6.2.0-nightly-2026-08-15",
        "6.0.3-nightly-2026-05-28",
    } <= set(example["dylint_bundles"])
    for bundle in example["dylint_bundles"].values():
        assert set(bundle["driver_assets"]) == set(btc.CANONICAL_PLATFORM_KEYS)


def test_bundles_sharing_a_nightly_have_one_active_version() -> None:
    """Released Soldr takes the newest active Dylint, not the one it pins."""
    source = json.loads((REPO_ROOT / "toolchain-channels.source.json").read_text("utf-8"))
    active = [b["nightly"] for b in source["dylint_bundles"].values() if b["status"] == "active"]
    assert len(active) == len(set(active))


def test_source_manifest_builds_against_full_inventory_and_disk(tmp_path: Path) -> None:
    inventory = _build_full_inventory(assets_dir=tmp_path)
    doc = btc.build_channels_document(
        _load_source(),
        inventory=inventory,
        nightly_versions=_fake_nightlies(),
        assets_dir=tmp_path,
    )
    assert btc.validate_document(doc, require_jsonschema=True) == []
    assert (
        btc.verify_document_against_inventory(doc, inventory, assets_dir=tmp_path) == []
    )


def test_schema_rejects_malformed_documents() -> None:
    base = json.loads(EXAMPLE_PATH.read_text(encoding="utf-8"))

    # Wrong schema_version
    bad_ver = copy.deepcopy(base)
    bad_ver["schema_version"] = 2
    assert btc.validate_document(bad_ver, require_jsonschema=True)

    # Unexpected top-level key
    extra_key = copy.deepcopy(base)
    extra_key["unexpected"] = True
    assert btc.validate_document(extra_key, require_jsonschema=True)

    # Bad sha256 digest
    bad_sha = copy.deepcopy(base)
    bad_sha["channels"]["latest"]["rust"]["manifest_sha256"] = "ZZZZ"
    assert btc.validate_document(bad_sha, require_jsonschema=True)

    # Missing host in driver_assets
    missing_host = copy.deepcopy(base)
    del missing_host["dylint_bundles"]["6.6.0-nightly-2026-11-13"]["driver_assets"][
        "darwin-arm64"
    ]
    assert btc.validate_document(missing_host, require_jsonschema=True)

    # Invalid commit hash
    bad_commit = copy.deepcopy(base)
    bad_commit["dylint_bundles"]["6.6.0-nightly-2026-11-13"]["rustc_commit_hash"] = (
        "short"
    )
    assert btc.validate_document(bad_commit, require_jsonschema=True)


# ---------------------------------------------------------------------------
# Channel resolution
# ---------------------------------------------------------------------------


def test_channel_resolution_latest_1_101_floating_canary_1_98() -> None:
    doc = json.loads(EXAMPLE_PATH.read_text(encoding="utf-8"))

    default_res = btc.resolve_channel(doc)
    latest_res = btc.resolve_channel(doc, "latest")
    assert default_res == latest_res
    assert latest_res["channel"] == "latest"
    assert latest_res["rust"]["channel"] == "1.101.0"
    assert latest_res["rust"]["msrv_train"] == "1.101"
    assert latest_res["dylint_bundle_id"] == "6.6.0-nightly-2026-11-13"
    assert latest_res["dylint_bundle"]["cargo_dylint_version"] == "6.6.0"
    assert latest_res["dylint_bundle"]["nightly"] == "nightly-2026-11-13"
    assert latest_res["dylint_bundle"]["rustc_release"] == "1.102.0-nightly"

    ch_1_101 = btc.resolve_channel(doc, "1.101")
    assert ch_1_101["rust"]["channel"] == "1.101.0"
    assert ch_1_101["dylint_bundle_id"] == "6.6.0-nightly-2026-11-13"

    ch_canary = btc.resolve_channel(doc, "canary")
    assert ch_canary["rust"]["channel"] == "1.101.0"
    assert ch_canary["dylint_bundle_id"] == "6.6.0-nightly-2026-11-13"

    ch_floating = btc.resolve_channel(doc, "floating")
    assert ch_floating["rust"]["channel"] == "1.100.1"
    assert ch_floating["rust"]["msrv_train"] == "1.100"
    assert ch_floating["dylint_bundle_id"] == "6.6.0-nightly-2026-11-13"

    ch_1_98 = btc.resolve_channel(doc, "1.98")
    assert ch_1_98["rust"]["channel"] == "1.98.1"
    assert ch_1_98["rust"]["msrv_train"] == "1.98"
    assert ch_1_98["dylint_bundle_id"] == "6.0.3-nightly-2026-05-28"
    assert ch_1_98["dylint_bundle"]["cargo_dylint_version"] == "6.0.3"
    assert ch_1_98["dylint_bundle"]["nightly"] == "nightly-2026-05-28"

    with pytest.raises(KeyError, match="unknown toolchain channel"):
        btc.resolve_channel(doc, "nonexistent")


# ---------------------------------------------------------------------------
# Fail-closed bundle, asset, and version compatibility checks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "missing_filename",
    [
        "cargo-dylint-6.6.0-aarch64-apple-darwin.tar.gz",
        "dylint-link-6.6.0-x86_64-pc-windows-msvc.tar.gz",
        "dylint-driver-6.6.0-nightly-2026-11-13-aarch64-unknown-linux-musl.tar.gz",
        "cargo-nextest-0.9.140-x86_64-unknown-linux-gnu.tar.gz",
        "cargo-chef-0.1.73-aarch64-pc-windows-msvc.tar.gz",
    ],
)
def test_missing_any_canonical_host_asset_fails_closed(missing_filename: str) -> None:
    inventory = _build_full_inventory(omit_assets={missing_filename})
    with pytest.raises(ValueError, match="missing catalogued asset"):
        btc.build_channels_document(_load_source(), inventory=inventory)


def test_missing_on_disk_asset_fails_closed_when_assets_dir_supplied(
    tmp_path: Path,
) -> None:
    inventory = _build_full_inventory(assets_dir=tmp_path)
    victim = (
        tmp_path
        / "dylint-driver"
        / "v6.6.0-nightly-2026-11-13"
        / "linux-x86_64-glibc"
        / "dylint-driver-6.6.0-nightly-2026-11-13-x86_64-unknown-linux-gnu.tar.gz"
    )
    victim.unlink()
    with pytest.raises(ValueError, match="missing on disk"):
        btc.build_channels_document(
            _load_source(), inventory=inventory, assets_dir=tmp_path
        )


def test_rustc_release_below_msrv_train_fails_closed() -> None:
    source = _load_source()
    # 6.2.0-nightly-2026-08-15 is 1.99.0-nightly, which is < 1.101!
    source["channels"]["latest"]["dylint_bundle"] = "6.2.0-nightly-2026-08-15"
    with pytest.raises(
        ValueError, match="rustc_release 1.99.0-nightly < rust.msrv_train 1.101"
    ):
        btc.build_channels_document(source, inventory=_build_full_inventory())


def test_msrv_train_outside_supported_range_fails_closed() -> None:
    source = _load_source()
    source["dylint_bundles"]["6.6.0-nightly-2026-11-13"]["min_supported_rust_train"] = (
        "1.101"
    )
    # floating is 1.100, below min_supported_rust_train=1.101.
    with pytest.raises(ValueError, match="outside dylint_bundle"):
        btc.build_channels_document(source, inventory=_build_full_inventory())


def test_rust_channel_msrv_train_mismatch_fails_closed() -> None:
    source = _load_source()
    source["channels"]["latest"]["rust"]["msrv_train"] = "1.100"
    with pytest.raises(ValueError, match="does not match msrv_train"):
        btc.build_channels_document(source, inventory=_build_full_inventory())


def test_default_channel_missing_from_channels_fails_closed() -> None:
    source = _load_source()
    source["default_channel"] = "missing"
    with pytest.raises(ValueError, match="default_channel 'missing' is not present"):
        btc.build_channels_document(source, inventory=_build_full_inventory())


def test_nightly_versions_commit_mismatch_fails_closed() -> None:
    nightlies = _fake_nightlies()
    nightlies["nightlies"]["nightly-2026-11-13"]["rustc_commit_hash"] = "0" * 40
    with pytest.raises(ValueError, match="rustc_commit_hash"):
        btc.build_channels_document(
            _load_source(),
            inventory=_build_full_inventory(),
            nightly_versions=nightlies,
        )


def test_invalid_inventory_sha256_fails_closed() -> None:
    inventory = _build_full_inventory()
    inventory["entries"][0]["sha256"] = "not-a-sha"
    with pytest.raises(ValueError, match="invalid sha256"):
        btc.build_channels_document(_load_source(), inventory=inventory)


def test_verify_rust_manifest_accepts_valid_and_rejects_mismatch() -> None:
    body = b'manifest-version = "2"\ndate = "2026-12-24"\n'
    digest = _sha(body)
    url = btc.rust_manifest_url("1.101.0")
    fetch = _live(
        {url: body, f"{url}.sha256": f"{digest}  channel-rust-1.101.0.toml\n".encode()}
    )

    assert (
        btc.verify_rust_manifest("1.101.0", "2026-12-24", digest, fetch=fetch) == digest
    )

    with pytest.raises(ValueError, match="source pin"):
        btc.verify_rust_manifest("1.101.0", "2026-12-24", "0" * 64, fetch=fetch)

    with pytest.raises(ValueError, match="date mismatch"):
        btc.verify_rust_manifest("1.101.0", "2026-12-23", digest, fetch=fetch)

    bad_upstream = _live({url: body, f"{url}.sha256": ("f" * 64).encode()})
    with pytest.raises(ValueError, match="upstream .sha256"):
        btc.verify_rust_manifest("1.101.0", "2026-12-24", digest, fetch=bad_upstream)


# ---------------------------------------------------------------------------
# Content-addressed publication & liveness gating
# ---------------------------------------------------------------------------


def test_publish_document_writes_immutable_digest_and_rejects_conflict(
    tmp_path: Path,
) -> None:
    output = tmp_path / btc.ASSET_NAME
    old_bytes = b'{"generation":"old"}\n'
    new_bytes = b'{"generation":"new"}\n'

    old_path = btc.publish_document(output, old_bytes)
    new_path = btc.publish_document(output, new_bytes)
    entry = btc.catalogue_entry(new_bytes)

    assert old_path.read_bytes() == old_bytes
    assert new_path.read_bytes() == new_bytes
    assert output.read_bytes() == new_bytes
    assert old_path != new_path
    assert (
        entry["url"] == f"{btc.PAGES_ORIGIN}/sha256/{_sha(new_bytes)}/{btc.ASSET_NAME}"
    )
    assert entry["sha256"] == _sha(new_bytes)

    # Corrupting an existing immutable path must fail closed on re-publish.
    new_path.write_bytes(b"tampered")
    with pytest.raises(ValueError, match="different bytes"):
        btc.publish_document(output, new_bytes)


def test_select_live_entry_liveness_gating_and_bootstrap() -> None:
    old_bytes = b'{"generation":"old"}\n'
    new_bytes = b'{"generation":"new"}\n'
    old_entry = btc.catalogue_entry(old_bytes)
    new_entry = btc.catalogue_entry(new_bytes)

    # New URL not deployed yet -> falls back to live previous row.
    chosen = btc.select_live_entry(
        {"entries": []},
        new_entry,
        fetch=_live({old_entry["url"]: old_bytes}),
        previous={"entries": [dict(old_entry)]},
    )
    assert chosen == old_entry

    # New URL is live -> promotes new row.
    chosen = btc.select_live_entry(
        {"entries": [dict(old_entry)]},
        new_entry,
        fetch=_live({old_entry["url"]: old_bytes, new_entry["url"]: new_bytes}),
    )
    assert chosen == new_entry

    # Tampered bytes at new URL -> rejected.
    with pytest.raises(ValueError, match="not live"):
        btc.select_live_entry(
            {"entries": []},
            new_entry,
            fetch=_live({new_entry["url"]: b"tampered"}),
        )

    # First-ever publish with allow_bootstrap=True -> stages without advertising 404.
    assert (
        btc.select_live_entry(
            {"entries": []},
            new_entry,
            fetch=_live({}),
            previous={"entries": []},
            allow_bootstrap=True,
        )
        is None
    )

    # Even with allow_bootstrap=True, if a previous row existed and is now dead, fail closed.
    with pytest.raises(ValueError, match="not live"):
        btc.select_live_entry(
            {"entries": []},
            new_entry,
            fetch=_live({}),
            previous={"entries": [dict(old_entry)]},
            allow_bootstrap=True,
        )


def test_cli_main_bootstrap_then_promote_and_validate_resolve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    inv_path = tmp_path / "source-inventory.v1.json"
    inv_path.write_text(json.dumps(_build_full_inventory()), encoding="utf-8")
    nightly_path = tmp_path / "rust-nightly-versions.v1.json"
    nightly_path.write_text(json.dumps(_fake_nightlies()), encoding="utf-8")
    catalogue_path = tmp_path / "catalogue.v1.json"
    catalogue_path.write_text(
        json.dumps({"schema_version": 1, "entries": []}), encoding="utf-8"
    )
    output_path = tmp_path / btc.ASSET_NAME

    # 1. Bootstrap run: nothing live on Pages yet -> writes sha256/<digest>/..., leaves catalogue clean.
    monkeypatch.setattr(btc, "fetch_bytes", _live({}))
    rc = btc.main(
        [
            "--source",
            str(SOURCE_PATH),
            "--source-inventory",
            str(inv_path),
            "--nightly-versions",
            str(nightly_path),
            "--output",
            str(output_path),
            "--catalogue",
            str(catalogue_path),
            "--allow-bootstrap",
        ]
    )
    assert rc == 0
    staged_bytes = output_path.read_bytes()
    staged_entry = btc.catalogue_entry(staged_bytes)
    assert (
        tmp_path / "sha256" / staged_entry["sha256"] / btc.ASSET_NAME
    ).read_bytes() == staged_bytes
    assert json.loads(catalogue_path.read_text(encoding="utf-8"))["entries"] == []

    # 2. Next run once Pages serves the staged digest -> promotes row into catalogue.v1.json.
    monkeypatch.setattr(btc, "fetch_bytes", _live({staged_entry["url"]: staged_bytes}))
    rc = btc.main(
        [
            "--source",
            str(SOURCE_PATH),
            "--source-inventory",
            str(inv_path),
            "--nightly-versions",
            str(nightly_path),
            "--output",
            str(output_path),
            "--catalogue",
            str(catalogue_path),
            "--allow-bootstrap",
        ]
    )
    assert rc == 0
    rows = json.loads(catalogue_path.read_text(encoding="utf-8"))["entries"]
    assert rows == [staged_entry]

    # 3. CLI --validate and --resolve
    capsys.readouterr()
    assert btc.main(["--validate", str(output_path), "--require-jsonschema"]) == 0
    assert "OK" in capsys.readouterr().out
    assert btc.main(["--resolve", str(output_path), "--channel", "1.98"]) == 0
    resolved = json.loads(capsys.readouterr().out)
    assert resolved["rust"]["channel"] == "1.98.1"
    assert resolved["dylint_bundle_id"] == "6.0.3-nightly-2026-05-28"


# ---------------------------------------------------------------------------
# Integration with lint_assets & publish_multipart
# ---------------------------------------------------------------------------


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _minimal_index() -> dict[str, Any]:
    return {"kind": "Index", "schema_version": 1, "tools": {}}


def test_lint_assets_accepts_valid_toolchain_channels_and_rejects_tampered(
    tmp_path: Path,
) -> None:
    _write_json(tmp_path / "manifest.json", _minimal_index())
    inventory = _build_full_inventory(assets_dir=tmp_path)
    # Remove unrelated bundle.tar.zst rows so R8 doesn't complain about missing stub files.
    inventory["entries"] = [
        e for e in inventory["entries"] if e["asset"] != "bundle.tar.zst"
    ]
    _write_json(tmp_path / "source-inventory.v1.json", inventory)

    doc = btc.build_channels_document(
        _load_source(),
        inventory=inventory,
        nightly_versions=_fake_nightlies(),
        assets_dir=tmp_path,
    )
    doc_bytes = btc.encode_document(doc)
    immutable = btc.publish_document(tmp_path / btc.ASSET_NAME, doc_bytes)

    issues = lint_assets.lint(tmp_path)
    assert not issues, [str(i) for i in issues]

    # Tampering a driver_assets sha256 triggers R13 error.
    bad_doc = copy.deepcopy(doc)
    bad_doc["dylint_bundles"]["6.6.0-nightly-2026-11-13"]["driver_assets"][
        "linux-x64-gnu"
    ]["sha256"] = "0" * 64
    _write_json(tmp_path / btc.ASSET_NAME, bad_doc)
    issues = lint_assets.lint(tmp_path)
    assert any(i.rule == "R13" and i.severity == "ERROR" for i in issues), [
        str(i) for i in issues
    ]

    # Tampering immutable sha256/<digest>/toolchain-channels.v1.json triggers R12 error.
    (tmp_path / btc.ASSET_NAME).write_bytes(doc_bytes)
    immutable.write_bytes(b"corrupt\n")
    issues = lint_assets.lint(tmp_path)
    assert any(i.rule == "R12" and i.severity == "ERROR" for i in issues), [
        str(i) for i in issues
    ]


def test_publish_multipart_stages_and_promotes_toolchain_channels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import publish_multipart as pm

    assets = tmp_path / "assets"
    assets.mkdir()
    _write_json(assets / "manifest.json", _minimal_index())
    _write_json(
        assets / "source-inventory.v1.json", {"schema_version": 5, "entries": []}
    )
    _write_json(
        assets / "multipart-external-entries.v1.json",
        {
            "schema_version": 1,
            "expected_source_entries": 0,
            "expected_external_entries": 0,
            "entries": [],
        },
    )

    doc_bytes = EXAMPLE_PATH.read_bytes()
    entry = btc.catalogue_entry(doc_bytes)
    relative = Path("sha256") / entry["sha256"] / btc.ASSET_NAME
    (assets / relative).parent.mkdir(parents=True, exist_ok=True)
    (assets / relative).write_bytes(doc_bytes)
    (assets / btc.ASSET_NAME).write_bytes(doc_bytes)

    monkeypatch.setattr(pm, "_EXTERNAL_POLICY", {})
    # Case 1: Unlisted staged copy preserves exact bytes on www/ and publishes schema.
    _write_json(assets / "catalogue.v1.json", {"schema_version": 1, "entries": []})
    www1 = tmp_path / "www1"
    build_publication(
        assets,
        tmp_path / "public1",
        www1,
        source_commit="a" * 40,
        source_tree="b" * 40,
        active_slot="public-a",
        generation="stage-1",
    )
    assert (www1 / relative).read_bytes() == doc_bytes
    assert (www1 / "schemas" / "toolchain-channels.v1.schema.json").is_file()

    # Case 2: Listed in catalogue.v1.json -> promoted into catalogue.v2.json with verified sha256 & size.
    _write_json(assets / "catalogue.v1.json", {"schema_version": 1, "entries": [entry]})
    www2 = tmp_path / "www2"
    build_publication(
        assets,
        tmp_path / "public2",
        www2,
        source_commit="a" * 40,
        source_tree="b" * 40,
        active_slot="public-a",
        generation="promote-2",
    )
    cat_v2 = json.loads((www2 / "catalogue.v2.json").read_text(encoding="utf-8"))
    rows = [e for e in cat_v2["entries"] if e["asset"] == btc.ASSET_NAME]
    assert len(rows) == 1
    assert rows[0]["sha256"] == entry["sha256"]
    assert rows[0]["size_bytes"] == len(doc_bytes)
    assert rows[0]["urls"] == [
        f"{btc.PAGES_ORIGIN}/generations/promote-2/sha256/{entry['sha256']}/{btc.ASSET_NAME}"
    ]
    assert (www2 / "generations" / "promote-2" / relative).read_bytes() == doc_bytes

    # Case 3: Digest mismatch in unlisted sha256/<digest>/toolchain-channels.v1.json fails closed.
    _write_json(assets / "catalogue.v1.json", {"schema_version": 1, "entries": []})
    (assets / relative).write_bytes(b"tampered")
    with pytest.raises(ValueError, match="digest mismatch"):
        build_publication(
            assets,
            tmp_path / "public3",
            tmp_path / "www3",
            source_commit="a" * 40,
            source_tree="b" * 40,
            active_slot="public-a",
            generation="corrupt-3",
        )
