"""The exact upstream Rust dist mirror for pinned nightlies (#264)."""
import hashlib
import json
from pathlib import Path

import pytest

from scripts import rust_dist as rd
from tests.test_parity import ASSETS_DIR, _SKIP_REASON

ROOT = Path(__file__).resolve().parents[1]
LOCAL = "https://media.githubusercontent.com/media/zackees/soldr-toolchain/assets/"
NIGHTLY = "nightly-2026-11-13"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def manifest(date="2026-11-13", drop=None, **override):
    """A channel manifest naming every package plan() asks for."""
    pkg = {}
    wanted = [(p, h) for h in rd.HOSTS for p in rd.HOST_PACKAGES]
    wanted += [(p, h) for h in rd.DEV_HOSTS for p in rd.DEV_PACKAGES]
    wanted += [("rust-std", t) for t in rd.CROSS_TARGETS] + [("rust-src", "*")]
    for package, target in wanted:
        if (package, target) == drop:
            continue
        name = f"{package}-nightly{'' if target == '*' else '-' + target}.tar.xz"
        entry = {"available": True, "xz_url": f"{rd.DIST}/dist/{date}/{name}",
                 "xz_hash": sha(name.encode())}
        entry.update(override.get(f"{package}:{target}", {}))
        pkg.setdefault(package, {"target": {}})["target"][target] = entry
    return {"manifest-version": "2", "date": date, "pkg": pkg}


def test_plan_names_every_obs_archive_once_with_its_xz_hash():
    items = rd.plan(NIGHTLY, manifest())
    paths = [item.path for item in items]
    assert len(paths) == len(set(paths))
    rustc = "rust-dist/2026-11-13/rustc-nightly-x86_64-unknown-linux-gnu.tar.xz"
    found = {item.path: item for item in items}
    assert found[rustc].sha256 == sha(b"rustc-nightly-x86_64-unknown-linux-gnu.tar.xz")
    assert "rust-dist/2026-11-13/rust-src-nightly.tar.xz" in found
    assert "rust-dist/2026-11-13/rustc-dev-nightly-x86_64-unknown-linux-gnu.tar.xz" in found
    for target in rd.CROSS_TARGETS:
        assert f"rust-dist/2026-11-13/rust-std-nightly-{target}.tar.xz" in found
    # rust-std for the macOS and Windows hosts is also a cross target: 22 files.
    assert len(items) == 3 * 5 + 2 + 6 + 1 - 2


@pytest.mark.parametrize("change", [
    {"date": "2026-11-14"},
    {"drop": ("rustc-dev", "x86_64-unknown-linux-gnu")},
    {"cargo:aarch64-apple-darwin": {"available": False}},
    {"cargo:aarch64-apple-darwin": {"xz_url": f"{rd.DIST}/dist/2026-11-12/cargo.tar.xz"}},
    {"cargo:aarch64-apple-darwin": {"xz_url": f"{rd.DIST}/dist/2026-11-13/x/cargo.tar.xz"}},
    {"cargo:aarch64-apple-darwin": {"xz_hash": "ABC"}},
])
def test_plan_refuses_a_manifest_it_cannot_mirror_exactly(change):
    with pytest.raises(ValueError):
        rd.plan(NIGHTLY, manifest(**change))


class Upstream:
    """A fake static.rust-lang.org serving `files` and counting requests."""

    def __init__(self, files):
        self.files, self.requests = files, []

    def __call__(self, url, output):
        self.requests.append(url)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(self.files[url])


def upstream(monkeypatch, tamper=None):
    doc = manifest()
    toml = json.dumps(doc).encode()  # parse_manifest is patched to read JSON
    monkeypatch.setattr(rd, "parse_manifest", lambda data: json.loads(data))
    monkeypatch.setitem(rd.NIGHTLIES, NIGHTLY, sha(toml))
    base = f"{rd.DIST}/dist/2026-11-13/channel-rust-nightly.toml"
    files = {base: toml, base + ".sha256": f"{sha(toml)}  channel-rust-nightly.toml\n".encode(),
             base + ".asc": b"signature", f"{rd.DIST}/rust-key.gpg.ascii": b"key"}
    for item in rd.plan(NIGHTLY, doc):
        files[item.url] = Path(item.url).name.encode()
    if tamper:
        files[tamper] = b"tampered"
    return Upstream(files)


def no_check(data, signature, key):
    assert signature.read_bytes() == b"signature" and key.read_bytes() == b"key"


def test_publish_writes_the_exact_upstream_bytes(tmp_path, monkeypatch):
    server = upstream(monkeypatch)
    items = rd.publish(NIGHTLY, tmp_path / "assets", tmp_path / "cache", server, no_check)
    for item in items:
        written = (tmp_path / "assets" / item.path).read_bytes()
        assert sha(written) == item.sha256
        assert written == server.files[item.url]
    names = {Path(item.path).name for item in items}
    assert {"channel-rust-nightly.toml", "channel-rust-nightly.toml.sha256",
            "channel-rust-nightly.toml.asc"} <= names
    # A second run reuses the download cache: no archive is fetched again.
    server.requests.clear()
    rd.publish(NIGHTLY, tmp_path / "assets", tmp_path / "cache", server, no_check)
    assert not [url for url in server.requests if url.endswith(".tar.xz")]


def test_publish_refuses_bytes_that_do_not_match_the_manifest(tmp_path, monkeypatch):
    url = f"{rd.DIST}/dist/2026-11-13/cargo-nightly-aarch64-apple-darwin.tar.xz"
    server = upstream(monkeypatch, tamper=url)
    with pytest.raises(ValueError, match="sha256"):
        rd.publish(NIGHTLY, tmp_path / "assets", tmp_path / "cache", server, no_check)
    assert not (tmp_path / "assets" / "rust-dist/2026-11-13/cargo-nightly-aarch64-apple-darwin.tar.xz").exists()


def test_publish_refuses_an_unpinned_channel_manifest(tmp_path, monkeypatch):
    server = upstream(monkeypatch)
    monkeypatch.setitem(rd.NIGHTLIES, NIGHTLY, "0" * 64)
    with pytest.raises(ValueError, match="sha256"):
        rd.publish(NIGHTLY, tmp_path / "assets", tmp_path / "cache", server, no_check)


def test_publish_refuses_an_unsigned_channel_manifest(tmp_path, monkeypatch):
    def bad(data, signature, key):
        raise ValueError("not signed")

    with pytest.raises(ValueError, match="not signed"):
        rd.publish(NIGHTLY, tmp_path / "assets", tmp_path / "cache", upstream(monkeypatch), bad)


def test_published_files_are_immutable(tmp_path, monkeypatch):
    server = upstream(monkeypatch)
    rd.publish(NIGHTLY, tmp_path / "assets", tmp_path / "cache", server, no_check)
    target = tmp_path / "assets" / "rust-dist/2026-11-13/rustc-nightly-x86_64-unknown-linux-gnu.tar.xz"
    target.write_bytes(b"changed")
    with pytest.raises(ValueError, match="immutable"):
        rd.publish(NIGHTLY, tmp_path / "assets", tmp_path / "cache", server, no_check)


def test_rustup_init_matches_its_pin_and_upstream_checksum(tmp_path):
    files = {}
    for item in rd.rustup_plan():
        files[item.url] = b"rustup " + item.path.encode()
        files[item.url + ".sha256"] = f"{item.sha256} *./rustup-init\n".encode()
    with pytest.raises(ValueError, match="sha256"):
        rd.publish_rustup(tmp_path / "assets", tmp_path / "cache", Upstream(files))
    hosts = {item.path.split("/")[2] for item in rd.rustup_plan()}
    assert hosts == set(rd.HOSTS)
    assert [item.path for item in rd.rustup_plan()
            if item.path.endswith(".exe")] == ["rustup-init/1.29.4/x86_64-pc-windows-msvc/rustup-init.exe"]


def test_mirrored_nightlies_are_exactly_the_managed_pins():
    """Retention: a nightly is mirrored while a managed pin names it."""
    assert set(rd.NIGHTLIES) == rd.pinned_nightlies(ROOT)


def test_stale_lists_mirrors_no_pin_names(tmp_path):
    for rel in ("rust-dist/2026-11-13", "rust-dist/2026-05-28", "rustup-init/1.28.2",
                f"rustup-init/{rd.RUSTUP_VERSION}"):
        (tmp_path / rel).mkdir(parents=True)
    assert rd.stale(tmp_path) == ["rust-dist/2026-05-28", "rustup-init/1.28.2"]


@pytest.mark.skipif(ASSETS_DIR is None, reason=_SKIP_REASON)
@pytest.mark.parametrize("nightly", sorted(rd.NIGHTLIES))
def test_catalogue_mirrors_every_pinned_dist_file(nightly):
    """Every archive of a pinned nightly is in the catalogue with upstream's sha256."""
    inventory = json.loads((ASSETS_DIR / "source-inventory.v1.json").read_text())
    catalogued = {entry["url"][len(LOCAL):]: entry["sha256"]
                  for entry in inventory["entries"] if entry["url"].startswith(LOCAL)}
    date = rd.date_of(nightly)
    rustc = f"rust-dist/{date}/rustc-nightly-x86_64-unknown-linux-gnu.tar.xz"
    assert rustc in catalogued, f"the catalogue has no entry for {rustc}"
    toml = ASSETS_DIR / f"rust-dist/{date}/channel-rust-nightly.toml"
    assert hashlib.sha256(toml.read_bytes()).hexdigest() == rd.NIGHTLIES[nightly]
    for item in rd.plan(nightly, rd.parse_manifest(toml.read_bytes())) + rd.rustup_plan():
        assert catalogued.get(item.path) == item.sha256, item.path
    for suffix in ("", ".sha256", ".asc"):
        assert f"rust-dist/{date}/channel-rust-nightly.toml{suffix}" in catalogued
    assert rd.stale(ASSETS_DIR) == []
