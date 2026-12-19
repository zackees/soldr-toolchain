"""Mirror the exact upstream Rust dist files for each pinned nightly.

rustup stays the installer (forge-ci/soldr#4833). A consumer looks an archive
up by the sha256 that rustup's channel manifest names for it (`xz_hash`) and
seeds rustup's `downloads/` with these bytes (forge-ci/soldr#4854, #5176), so
rustup verifies and installs them as usual. Nothing is rebuilt, repacked or
bundled: every published file is the upstream file, byte for byte.

For each pinned nightly this writes, under `rust-dist/<date>/` of an `assets`
checkout, the channel manifest with its `.sha256` and `.asc`, and the `.tar.xz`
archives in `plan()`. `rustup-init` goes to `rustup-init/<version>/<host>/`.
The existing source-inventory generator discovers them like any other blob.

The channel manifest must match its pinned sha256 and carry a valid signature
by the Rust release key; every archive must match the manifest's `xz_hash`.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Callable, NamedTuple
import urllib.request

DIST = "https://static.rust-lang.org"
TOOL = "rust-dist"
RUSTUP_TOOL = "rustup-init"
# The Rust release signing key, https://static.rust-lang.org/rust-key.gpg.ascii
# (https://forge.rust-lang.org/infra/docs/rust-release-signing.html).
RUST_KEY_FINGERPRINT = "108F66205EAEB0AAA8DD5E1C85AB96E6FA1BE5FE"
# sha256 of dist/<date>/channel-rust-nightly.toml for every nightly a managed
# pin names (see pinned_nightlies()). Dropping a pin here drops its mirror.
NIGHTLIES = {
    "nightly-2026-11-13": "f40c762a71846e6c75cf351f9c30b1f9d0d5119ca46673a90bfde100f4eae3e2",
}
# Compiler hosts obs-rust/obs-studio CI runs on: GNU Linux (hosted and Dell),
# macos-26 (arm64) and windows-2025 (x64).
HOSTS = ("x86_64-unknown-linux-gnu", "aarch64-apple-darwin", "x86_64-pc-windows-msvc")
HOST_PACKAGES = ("rustc", "cargo", "rust-std", "rustfmt-preview", "clippy-preview")
# Dylint libraries (rustc-dev, llvm-tools-preview, rust-src) only build on Linux.
DEV_HOSTS = ("x86_64-unknown-linux-gnu",)
DEV_PACKAGES = ("rustc-dev", "llvm-tools-preview")
# `rustup target add` targets of the obs cross, link and lint lanes.
CROSS_TARGETS = (
    "x86_64-pc-windows-msvc",
    "aarch64-pc-windows-msvc",
    "x86_64-pc-windows-gnu",
    "aarch64-apple-darwin",
    "x86_64-apple-darwin",
    "aarch64-unknown-linux-gnu",
)
RUSTUP_VERSION = "1.29.4"
# sha256 from rustup/archive/<version>/<host>/rustup-init[.exe].sha256.
RUSTUP_INIT = {
    "x86_64-unknown-linux-gnu": "dd881cd289f588cae10e098b675fe77e2dc66cba7246a2ef2381f33a0f363c13",
    "aarch64-apple-darwin": "217d1f3386b158fa54c14e234bf59b060abfb955d511e2603e94ace0467796f8",
    "x86_64-pc-windows-msvc": "0dc87b5146cae6cc2f7dd73ba0c44d5937cdbb50b3937d6a5bb3b9a8f303876b",
}


class Planned(NamedTuple):
    path: str  # relative to the assets root
    url: str
    sha256: str


Fetch = Callable[[str, Path], None]


def date_of(nightly: str) -> str:
    prefix = "nightly-"
    if not nightly.startswith(prefix) or len(nightly) != len(prefix) + 10:
        raise ValueError(f"not a dated nightly: {nightly}")
    return nightly[len(prefix):]


def pinned_nightlies(repo_root: Path) -> set[str]:
    """Nightlies a managed pin names: the Dylint driver and Forge plugins."""
    from scripts import forge_codegen

    tools = json.loads((repo_root / "managed-rust-tools.json").read_text())["tools"]
    names = {tool["driver_identity"]["toolchain"] for tool in tools.values()
             if "driver_identity" in tool}
    names.update(name for name in forge_codegen.COMPILERS if name.startswith("nightly-"))
    return names


def rustup_init_name(host: str) -> str:
    return "rustup-init.exe" if host.endswith("-windows-msvc") else "rustup-init"


def parse_manifest(data: bytes) -> dict:
    import tomllib  # Python 3.11+

    return tomllib.loads(data.decode())


def plan(nightly: str, manifest: dict) -> list[Planned]:
    """Every archive to mirror for `nightly`, with the manifest's xz_hash."""
    date = date_of(nightly)
    if manifest.get("manifest-version") != "2" or manifest.get("date") != date:
        raise ValueError(f"channel manifest is not the {nightly} v2 manifest")
    wanted = [(package, host) for host in HOSTS for package in HOST_PACKAGES]
    wanted += [(package, host) for host in DEV_HOSTS for package in DEV_PACKAGES]
    wanted += [("rust-std", target) for target in CROSS_TARGETS]
    wanted.append(("rust-src", "*"))
    prefix = f"{DIST}/dist/{date}/"
    result: dict[str, Planned] = {}
    for package, target in wanted:
        try:
            entry = manifest["pkg"][package]["target"][target]
        except KeyError as exc:
            raise ValueError(f"{nightly} has no {package} for {target}") from exc
        if not entry.get("available"):
            raise ValueError(f"{nightly} {package} is not available for {target}")
        url, digest = entry.get("xz_url", ""), entry.get("xz_hash", "")
        name = url[len(prefix):]
        if not url.startswith(prefix) or not name or "/" in name or not name.endswith(".tar.xz"):
            raise ValueError(f"unexpected {package} {target} url: {url}")
        if len(digest) != 64 or digest.strip("0123456789abcdef"):
            raise ValueError(f"bad {package} {target} xz_hash: {digest!r}")
        result[name] = Planned(f"{TOOL}/{date}/{name}", url, digest)
    return sorted(result.values())


def rustup_plan() -> list[Planned]:
    base = f"{DIST}/rustup/archive/{RUSTUP_VERSION}"
    return [
        Planned(f"{RUSTUP_TOOL}/{RUSTUP_VERSION}/{host}/{rustup_init_name(host)}",
                f"{base}/{host}/{rustup_init_name(host)}", digest)
        for host, digest in sorted(RUSTUP_INIT.items())
    ]


def stale(assets: Path) -> list[str]:
    """Mirrored nightlies and rustup versions that no pin names any more."""
    keep = {TOOL: {date_of(name) for name in NIGHTLIES}, RUSTUP_TOOL: {RUSTUP_VERSION}}
    found = []
    for tool, versions in keep.items():
        root = assets / tool
        if root.is_dir():
            found += [f"{tool}/{p.name}" for p in sorted(root.iterdir())
                      if p.is_dir() and p.name not in versions]
    return found


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def download(url: str, output: Path) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": "soldr-toolchain"})
    with urllib.request.urlopen(request, timeout=120) as response, output.open("wb") as stream:
        shutil.copyfileobj(response, stream, 1 << 20)


def verify_signature(data: Path, signature: Path, key: Path) -> None:
    """Fail closed unless the Rust release key made `signature` over `data`."""
    with tempfile.TemporaryDirectory() as home:
        subprocess.run(["gpg", "--homedir", home, "--batch", "--quiet", "--import", str(key)],
                       check=True, capture_output=True)
        result = subprocess.run(
            ["gpg", "--homedir", home, "--batch", "--status-fd", "1",
             "--verify", str(signature), str(data)],
            capture_output=True, text=True, check=False,
        )
    status = result.stdout.splitlines()
    valid = [line.split() for line in status if line.startswith("[GNUPG:] VALIDSIG ")]
    if (result.returncode != 0 or len(valid) != 1
            or RUST_KEY_FINGERPRINT not in (valid[0][2], valid[0][-1])):
        raise ValueError(f"{data.name} is not signed by the Rust release key")


def fetch_verified(item: Planned, cache: Path, fetch: Fetch) -> Path:
    """Return a cached file whose bytes hash to item.sha256."""
    path = cache / item.path
    if path.is_file() and sha256_of(path) == item.sha256:
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".partial")
    fetch(item.url, partial)
    actual = sha256_of(partial)
    if actual != item.sha256:
        partial.unlink()
        raise ValueError(f"{item.url}: sha256 {actual}, expected {item.sha256}")
    partial.replace(path)
    return path


def write_immutable(source: Path, assets: Path, item: Planned) -> bool:
    output = assets / item.path
    if output.exists():
        if sha256_of(output) != item.sha256:
            raise ValueError(f"immutable asset changed: {output}")
        return False
    output.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, output)
    return True


def channel(nightly: str, cache: Path, fetch: Fetch,
            verify: Callable[[Path, Path, Path], None] = verify_signature) -> tuple[list[Planned], dict]:
    """Fetch and verify the channel manifest; return its files and contents."""
    date = date_of(nightly)
    base = f"{DIST}/dist/{date}/channel-rust-nightly.toml"
    toml = fetch_verified(Planned(f"{TOOL}/{date}/channel-rust-nightly.toml", base,
                                  NIGHTLIES[nightly]), cache, fetch)
    files = [Planned(f"{TOOL}/{date}/channel-rust-nightly.toml", base, NIGHTLIES[nightly])]
    for suffix in (".sha256", ".asc"):
        path = cache / TOOL / date / f"channel-rust-nightly.toml{suffix}"
        fetch(base + suffix, path)
        files.append(Planned(f"{TOOL}/{date}/{path.name}", base + suffix, sha256_of(path)))
    if (cache / TOOL / date / "channel-rust-nightly.toml.sha256").read_text().split()[0] != NIGHTLIES[nightly]:
        raise ValueError(f"{nightly} channel manifest .sha256 does not match the pin")
    key = cache / "rust-key.gpg.ascii"
    fetch(f"{DIST}/rust-key.gpg.ascii", key)
    verify(toml, cache / TOOL / date / "channel-rust-nightly.toml.asc", key)
    return files, parse_manifest(toml.read_bytes())


def publish(nightly: str, assets: Path, cache: Path, fetch: Fetch = download,
            verify: Callable[[Path, Path, Path], None] = verify_signature) -> list[Planned]:
    files, manifest = channel(nightly, cache, fetch, verify)
    items = files + plan(nightly, manifest)
    for item in items:
        source = fetch_verified(item, cache, fetch) if item.url.endswith(".tar.xz") else cache / item.path
        if write_immutable(source, assets, item):
            print(item.sha256, item.path)
    return items


def publish_rustup(assets: Path, cache: Path, fetch: Fetch = download) -> list[Planned]:
    items = rustup_plan()
    for item in items:
        checksum = cache / (item.path + ".sha256")
        checksum.parent.mkdir(parents=True, exist_ok=True)
        fetch(item.url + ".sha256", checksum)
        if checksum.read_text().split()[0] != item.sha256:
            raise ValueError(f"{item.url}: upstream .sha256 does not match the pin")
        if write_immutable(fetch_verified(item, cache, fetch), assets, item):
            print(item.sha256, item.path)
    return items


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--assets-root", type=Path, required=True)
    parser.add_argument("--cache", type=Path, required=True,
                        help="download directory, reused across runs")
    parser.add_argument("--nightly", action="append", choices=sorted(NIGHTLIES),
                        help="default: every pinned nightly")
    args = parser.parse_args()
    for nightly in args.nightly or sorted(NIGHTLIES):
        publish(nightly, args.assets_root, args.cache)
    publish_rustup(args.assets_root, args.cache)
    if leftovers := stale(args.assets_root):
        raise SystemExit("no pin names these mirrors; remove them: " + ", ".join(leftovers))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
