from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import build_rust_nightly_versions as brnv


MANIFEST = b"""manifest-version = "2"
date = "2026-05-26"
"""
VERBOSE = """rustc 1.98.0-nightly (31a9463c6 2026-05-25)
binary: rustc
commit-hash: 31a9463c6e2794a59ce57a8f37abc6966afc2a58
commit-date: 2026-05-25
host: x86_64-unknown-linux-gnu
release: 1.98.0-nightly
LLVM version: 21.1.0
"""


def _identity(date: str) -> dict[str, str]:
    return {
        "manifest_date": date,
        **brnv.parse_rustc_verbose(
            VERBOSE.replace("2026-05-25", date),
            channel=f"nightly-{date}",
        ),
        "manifest_url": brnv.dated_manifest_url(date),
        "manifest_sha256": "a" * 64,
    }


def test_verify_manifest_and_parse_date() -> None:
    digest = hashlib.sha256(MANIFEST).hexdigest()
    assert (
        brnv.verify_manifest(
            MANIFEST,
            f"{digest}  channel-rust-nightly.toml\n".encode(),
            source_url="https://example.invalid/manifest",
        )
        == digest
    )
    assert (
        brnv.parse_manifest_date(
            MANIFEST, source_url="https://example.invalid/manifest"
        )
        == "2026-05-26"
    )


def test_checksum_mismatch_is_rejected() -> None:
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        brnv.verify_manifest(
            MANIFEST,
            ("0" * 64).encode(),
            source_url="https://example.invalid/manifest",
        )


def test_parse_rustc_verbose_records_version_line_and_full_commit() -> None:
    identity = brnv.parse_rustc_verbose(
        VERBOSE, channel="nightly-2026-05-26"
    )
    assert identity["rust_version"] == "1.98"
    assert identity["rustc_release"] == "1.98.0-nightly"
    assert (
        identity["rustc_commit_hash"]
        == "31a9463c6e2794a59ce57a8f37abc6966afc2a58"
    )


def test_existing_nightly_is_never_downloaded_or_reprobed() -> None:
    payload = {
        "nightlies": {"nightly-2026-05-26": _identity("2026-05-26")}
    }
    called = False

    def probe(_channel: str) -> dict[str, str]:
        nonlocal called
        called = True
        raise AssertionError("existing nightly must not be probed")

    assert not brnv.ensure_nightly(payload, "2026-05-26", probe=probe)
    assert not called


def test_new_nightly_is_downloaded_and_probed_once(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {"nightlies": {}}
    digest = hashlib.sha256(MANIFEST).hexdigest()
    monkeypatch.setattr(
        brnv,
        "fetch_verified_manifest",
        lambda _url: (MANIFEST, digest),
    )
    calls: list[str] = []

    def probe(channel: str) -> dict[str, str]:
        calls.append(channel)
        return brnv.parse_rustc_verbose(VERBOSE, channel=channel)

    assert brnv.ensure_nightly(payload, "2026-05-26", probe=probe)
    assert calls == ["nightly-2026-05-26"]
    assert not brnv.ensure_nightly(payload, "2026-05-26", probe=probe)
    assert calls == ["nightly-2026-05-26"]


def test_probe_uses_disposable_private_rustup_home(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed_homes: list[str] = []

    def run(_args: list[str], **kwargs: object) -> SimpleNamespace:
        rustup_home = str(kwargs["env"]["RUSTUP_HOME"])  # type: ignore[index]
        observed_homes.append(rustup_home)
        assert Path(rustup_home).is_dir()
        return SimpleNamespace(stdout=VERBOSE)

    monkeypatch.setattr(brnv.subprocess, "run", run)
    identity = brnv.probe_nightly("nightly-2026-05-26")
    assert identity["rust_version"] == "1.98"
    assert len(observed_homes) == 2
    assert observed_homes[0] == observed_homes[1]
    assert not Path(observed_homes[0]).exists()


def test_versions_are_descending_and_select_first() -> None:
    previous_train = _identity("2026-04-01")
    previous_train["rust_version"] = "1.97"
    previous_train["rustc_release"] = "1.97.0-nightly"
    payload = {
        "nightlies": {
            "nightly-2026-04-01": previous_train,
            "nightly-2026-05-01": _identity("2026-05-01"),
            "nightly-2026-05-26": _identity("2026-05-26"),
            "nightly-2026-04-15": _identity("2026-04-15"),
        }
    }
    drivers = {c: "6.0.3" for c in payload["nightlies"]}
    brnv.rebuild_versions(payload, drivers)
    bucket = payload["versions"]["1.98"]
    assert bucket["nightlies"] == [
        "nightly-2026-05-26",
        "nightly-2026-05-01",
        "nightly-2026-04-15",
    ]
    assert bucket["selected"] == bucket["nightlies"][0]
    assert "nightly-2026-04-01" not in bucket["nightlies"]
    assert payload["versions"]["1.97"]["nightlies"] == ["nightly-2026-04-01"]


def test_selected_nightly_always_has_a_published_dylint_driver() -> None:
    # soldr-toolchain#191: the newest nightly of a bucket had no driver.
    payload = {
        "nightlies": {
            "nightly-2026-05-26": _identity("2026-05-26"),
            "nightly-2026-05-01": _identity("2026-05-01"),
            "nightly-2026-04-15": _identity("2026-04-15"),
        }
    }
    brnv.rebuild_versions(payload, {"nightly-2026-05-01": "6.0.3"})
    bucket = payload["versions"]["1.98"]
    assert bucket["selected"] == "nightly-2026-05-01"
    # Soldr's select_from_map contract: first == selected, strictly descending.
    assert bucket["nightlies"] == ["nightly-2026-05-01", "nightly-2026-04-15"]
    assert bucket["skipped_without_dylint_driver"] == ["nightly-2026-05-26"]
    assert bucket["dylint_driver"] == "6.0.3"
    assert payload["dylint_unavailable"] == {}


def test_bucket_without_any_dylint_driver_is_absent_and_marked() -> None:
    old = _identity("2026-02-28")
    old["rust_version"] = "1.95"
    old["rustc_release"] = "1.95.0-nightly"
    payload = {
        "nightlies": {
            "nightly-2026-02-28": old,
            "nightly-2026-05-28": _identity("2026-05-28"),
        }
    }
    map_bytes = brnv.encode_map(payload, {"nightly-2026-05-28": "6.0.3"})
    decoded = __import__("json").loads(map_bytes)
    assert "1.95" not in decoded["versions"]
    assert decoded["dylint_unavailable"]["1.95"]["nightlies"] == ["nightly-2026-02-28"]
    assert "dylint" in decoded["dylint_unavailable"]["1.95"]["reason"]
    # The identity row stays, so an explicit pin still resolves via the map.
    assert "nightly-2026-02-28" in decoded["nightlies"]
    assert decoded["versions"]["1.98"]["selected"] == "nightly-2026-05-28"


def test_discover_dylint_driver_nightlies_reads_assets_layout(tmp_path: Path) -> None:
    (tmp_path / "v6.0.3-nightly-2026-05-28" / "linux-x86_64-glibc").mkdir(parents=True)
    (tmp_path / "v6.0.3-nightly-2026-02-28").mkdir()  # no platforms: not published
    (tmp_path / "manifest.json").write_text("{}", encoding="utf-8")
    assert brnv.discover_dylint_driver_nightlies(tmp_path) == {
        "nightly-2026-05-28": "6.0.3"
    }
    with pytest.raises(ValueError):
        brnv.discover_dylint_driver_nightlies(tmp_path / "missing")


def test_backfill_catches_oldest_missed_days_without_rechecking() -> None:
    payload = {
        "nightlies": {
            "nightly-2026-05-01": _identity("2026-05-01"),
            "nightly-2026-05-05": _identity("2026-05-05"),
        },
        "unavailable_dates": ["2026-05-02"],
    }
    checked: list[str] = []

    def ensure(target: dict[str, object], candidate: str) -> bool:
        checked.append(candidate)
        target["nightlies"][f"nightly-{candidate}"] = _identity(candidate)  # type: ignore[index]
        return True

    assert (
        brnv.backfill_nightlies(
            payload,
            "2026-05-01",
            "2026-05-05",
            max_checks=2,
            ensure=ensure,
        )
        == 2
    )
    assert checked == ["2026-05-03", "2026-05-04"]
    checked.clear()
    assert (
        brnv.backfill_nightlies(
            payload,
            "2026-05-01",
            "2026-05-05",
            max_checks=2,
            ensure=ensure,
        )
        == 0
    )
    assert checked == []


def test_backfill_retries_transient_failure_and_keeps_other_progress() -> None:
    payload: dict[str, object] = {
        "nightlies": {"nightly-2026-05-01": _identity("2026-05-01")},
        "unavailable_dates": [],
    }
    checked: list[str] = []

    def ensure(target: dict[str, object], candidate: str) -> bool:
        checked.append(candidate)
        if candidate == "2026-05-02":
            raise subprocess.CalledProcessError(1, ["rustup", candidate])
        target["nightlies"][f"nightly-{candidate}"] = _identity(candidate)  # type: ignore[index]
        return True

    assert (
        brnv.backfill_nightlies(
            payload,
            "2026-05-01",
            "2026-05-03",
            max_checks=2,
            ensure=ensure,
        )
        == 2
    )
    assert checked == ["2026-05-02", "2026-05-03"]
    assert "nightly-2026-05-02" not in payload["nightlies"]  # type: ignore[operator]
    assert "nightly-2026-05-03" in payload["nightlies"]  # type: ignore[operator]
    assert payload["unavailable_dates"] == []


def test_catalogue_entry_is_replaced_and_sha_verified() -> None:
    map_bytes = brnv.encode_map(
        {"nightlies": {"nightly-2026-05-26": _identity("2026-05-26")}},
        {"nightly-2026-05-26": "6.0.3"},
    )
    entry = brnv.catalogue_entry(map_bytes)
    catalogue = {
        "entries": [
            {**entry, "sha256": "0" * 64},
            {
                "owner": "zackees",
                "repo": "zccache",
                "tag": "1",
                "asset": "zccache.zip",
                "url": "https://example.invalid/zccache.zip",
                "sha256": "1" * 64,
            },
        ]
    }
    brnv.update_catalogue(catalogue, entry)
    rows = [
        row
        for row in catalogue["entries"]
        if row["asset"] == brnv.ASSET_NAME
    ]
    assert rows == [entry]
    assert entry["sha256"] == hashlib.sha256(map_bytes).hexdigest()


def test_map_publication_uses_an_immutable_digest_url_and_keeps_old_bytes(
    tmp_path: Path,
) -> None:
    output = tmp_path / brnv.ASSET_NAME
    old_bytes = b'{"generation":"old"}\n'
    new_bytes = b'{"generation":"new"}\n'

    old_path = brnv.publish_map(output, old_bytes)
    new_path = brnv.publish_map(output, new_bytes)
    entry = brnv.catalogue_entry(new_bytes)

    assert old_path.read_bytes() == old_bytes
    assert new_path.read_bytes() == new_bytes
    assert output.read_bytes() == new_bytes
    assert old_path != new_path
    assert entry["url"] == (
        "https://zackees.github.io/soldr-toolchain/sha256/"
        f"{hashlib.sha256(new_bytes).hexdigest()}/{brnv.ASSET_NAME}"
    )
    assert hashlib.sha256(new_path.read_bytes()).hexdigest() == entry["sha256"]


def test_main_publishes_immutable_map_before_catalogue_and_stops_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / brnv.ASSET_NAME
    catalogue = tmp_path / "catalogue.v1.json"
    catalogue.write_text('{"entries": []}\n', encoding="utf-8")
    monkeypatch.setattr(
        brnv, "fetch_verified_manifest", lambda _url: (MANIFEST, "a" * 64)
    )
    monkeypatch.setattr(
        brnv,
        "ensure_nightly",
        lambda payload, date: payload["nightlies"].setdefault(
            f"nightly-{date}", _identity(date)
        ),
    )

    writes: list[str] = []
    monkeypatch.setattr(
        brnv,
        "publish_map",
        lambda _output, _bytes: writes.append("immutable")
        or tmp_path / "immutable.json",
    )
    monkeypatch.setattr(
        brnv,
        "write_catalogue",
        lambda _path, _catalogue: writes.append("catalogue"),
    )
    monkeypatch.setattr(brnv, "url_serves", lambda *_args: True)
    drivers = tmp_path / "dylint-driver"
    (drivers / "v6.0.3-nightly-2026-05-26" / "linux-x86_64-glibc").mkdir(parents=True)
    argv = [
        "--output", str(output),
        "--catalogue", str(catalogue),
        "--dylint-driver-dir", str(drivers),
    ]

    assert brnv.main(argv) == 0
    assert writes == ["immutable", "catalogue"]

    writes.clear()

    def fail_publish(_output: Path, _bytes: bytes) -> Path:
        writes.append("immutable-failed")
        raise OSError("simulated immutable publication failure")

    monkeypatch.setattr(brnv, "publish_map", fail_publish)
    assert brnv.main(argv) == 1
    assert writes == ["immutable-failed"]


def _live(urls: dict[str, bytes]):
    def fetch(url: str) -> bytes:
        if url not in urls:
            raise OSError(f"HTTP Error 404: {url}")
        return urls[url]

    return fetch


def test_catalogue_keeps_live_entry_when_new_digest_url_is_not_deployed() -> None:
    """zackees/soldr-toolchain#198: never point the catalogue at a 404."""
    old_bytes = b'{"generation":"old"}\n'
    new_bytes = b'{"generation":"new"}\n'
    old_entry = brnv.catalogue_entry(old_bytes)
    new_entry = brnv.catalogue_entry(new_bytes)
    catalogue = {"entries": [dict(old_entry)]}

    chosen = brnv.select_live_entry(
        catalogue, new_entry, fetch=_live({old_entry["url"]: old_bytes})
    )
    assert chosen == old_entry

    chosen = brnv.select_live_entry(
        catalogue,
        new_entry,
        fetch=_live({old_entry["url"]: old_bytes, new_entry["url"]: new_bytes}),
    )
    assert chosen == new_entry


def test_catalogue_falls_back_to_previous_committed_catalogue() -> None:
    """The regenerated catalogue lacks the old row; the committed one has it."""
    old_bytes = b'{"generation":"old"}\n'
    new_bytes = b'{"generation":"new"}\n'
    old_entry = brnv.catalogue_entry(old_bytes)
    new_entry = brnv.catalogue_entry(new_bytes)
    fetch = _live({old_entry["url"]: old_bytes})
    with pytest.raises(ValueError, match="not live"):
        brnv.select_live_entry({"entries": []}, new_entry, fetch=fetch)
    chosen = brnv.select_live_entry(
        {"entries": []},
        new_entry,
        fetch=fetch,
        previous={"entries": [dict(old_entry)]},
    )
    assert chosen == old_entry


def test_catalogue_rejects_digest_mismatch_and_refuses_when_nothing_is_live() -> None:
    new_bytes = b'{"generation":"new"}\n'
    new_entry = brnv.catalogue_entry(new_bytes)
    with pytest.raises(ValueError, match="not live"):
        brnv.select_live_entry(
            {"entries": []},
            new_entry,
            fetch=_live({new_entry["url"]: b"tampered"}),
        )


def test_main_never_writes_a_catalogue_row_for_an_undeployed_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / brnv.ASSET_NAME
    old_bytes = b'{"generation":"old"}\n'
    old_entry = brnv.catalogue_entry(old_bytes)
    catalogue = tmp_path / "catalogue.v1.json"
    catalogue.write_text(
        __import__("json").dumps({"entries": [old_entry]}), encoding="utf-8"
    )
    monkeypatch.setattr(
        brnv, "fetch_verified_manifest", lambda _url: (MANIFEST, "a" * 64)
    )
    monkeypatch.setattr(
        brnv,
        "ensure_nightly",
        lambda payload, date: payload["nightlies"].setdefault(
            f"nightly-{date}", _identity(date)
        ),
    )
    monkeypatch.setattr(brnv, "fetch_bytes", _live({old_entry["url"]: old_bytes}))

    drivers = tmp_path / "dylint-driver"
    (drivers / "v6.0.3-nightly-2026-05-26" / "linux-x86_64-glibc").mkdir(parents=True)
    argv = [
        "--output", str(output),
        "--catalogue", str(catalogue),
        "--dylint-driver-dir", str(drivers),
    ]
    assert brnv.main(argv) == 0
    rows = __import__("json").loads(catalogue.read_text(encoding="utf-8"))["entries"]
    assert rows == [old_entry]
    # The new immutable copy is still staged so the next Pages deploy serves it.
    assert len(list((tmp_path / "sha256").iterdir())) == 1

    # Tomorrow's map has a new digest again. Promote today's live map
    # instead of keeping the original catalogue row forever.
    staged_bytes = output.read_bytes()
    staged = brnv.catalogue_entry(staged_bytes)
    monkeypatch.setattr(
        brnv, "fetch_bytes", _live({old_entry["url"]: old_bytes, staged["url"]: staged_bytes})
    )
    assert brnv.main([*argv, "--seed", "2026-06-02"]) == 0
    assert output.read_bytes() != staged_bytes
    assert __import__("json").loads(catalogue.read_text())["entries"] == [staged]
