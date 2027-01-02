"""Publish one immutable Forge backend per (rustc commit, compiler host).

Read only named regular files from the pinned upstream distribution. The
archive must match its pinned sha256 and carry a valid upstream OpenSSH
signature. The existing source-inventory generator discovers these bundles
under assets/.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile

TAG = "v0.3.0"
SOURCE = "8c138bdd015732478a8384ad46eb0735d962d50d"
LIB = "librustc_codegen_forge.so"  # GNU Linux; see lib() for other hosts
# Full commit hashes from the channel-rust-*.toml distribution manifests.
COMPILERS = {
    "1.101.0": "4fe83d837d4fb63f0c49e9bf5c74ea07cb8ced25",
    "1.100.1": "20ddd01716a87c0fcf06ae4752d85a4abc15bcdf",
    "1.99.1": "58cf8f9c35b355199727627d07ae34a4e2846d67",
    "nightly-2026-11-13": "8eb778d04094d3af4b26580cab327e0413eb1e02",
}
# Upstream signs every release asset with this key (0xtlt/forge SECURITY.md,
# keys/allowed_signers), fingerprint
# SHA256:5fpb1Y0tJP7e8RoNyjAgQFWKK8eUx10bqI0J1/6Tyfc. The sha256 pins below
# prove the bytes are the ones reviewed; the signature proves upstream
# published them (zackees/soldr-toolchain#255).
SIGNER = "releases@forge.prismsdk.dev"
SIGNING_KEY = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPxKcLxTyESB03w5BRvfMhwcy0bmDVygSPo6IH/Ulu2f"
)
NAMESPACE = "file"
ARCHIVES = {
    "x86_64-unknown-linux-gnu": "e2f921c2a88765954240a2792266e385a6cbb1c0570dd123e7ba763e0b007ceb",
    "aarch64-unknown-linux-gnu": "76e9ace42aec461f8e4ea5b189078f10dde161746b4520e2f121835abbeb47d5",
    "aarch64-apple-darwin": "f0a09017ce229f696278d63c19e6d25d1ed1023b75352d53e3baacda987d0e09",
    "x86_64-pc-windows-msvc": "3bb2cedaa376d4e7dc5ddaf18bcce19fee4857116dd26e8ece3187c8da981367",
}

# The compiler whose plugin sits at the archive's `backend/` root.
DEFAULT_COMPILER = "1.101.0"


def lib(host: str) -> str:
    """The plugin's file name, as the host's dynamic loader names it."""
    if host.endswith("-apple-darwin"):
        return "librustc_codegen_forge.dylib"
    if host.endswith("-windows-msvc"):
        return "rustc_codegen_forge.dll"
    if host.endswith("-linux-gnu"):
        return LIB
    raise ValueError(f"no Forge plugin for host {host}")


def member(channel: str, host: str) -> str:
    name = lib(host)
    return f"backend/{name}" if channel == DEFAULT_COMPILER else f"backend/{channel}/{name}"


def read_file(archive: tarfile.TarFile, path: str) -> bytes:
    try:
        info = archive.getmember("./" + path)
    except KeyError as exc:
        raise ValueError(f"missing {path}") from exc
    if not info.isfile():
        raise ValueError(f"expected regular file {path}")
    with archive.extractfile(info) as stream:
        return stream.read()


def bundle(files: dict[str, bytes]) -> bytes:
    output = io.BytesIO()
    with gzip.GzipFile(fileobj=output, mode="wb", mtime=0) as compressed:
        with tarfile.open(fileobj=compressed, mode="w") as writer:
            for name, data in sorted(files.items()):
                info = tarfile.TarInfo(name)
                info.size = len(data)
                writer.addfile(info, io.BytesIO(data))
    return output.getvalue()


def filename(channel: str, host: str) -> str:
    return f"rustc-codegen-forge-{TAG}-{COMPILERS[channel]}-{host}.tar.gz"


def verify(data: bytes, channel: str, host: str) -> bytes:
    """Verify package identity and the exact bytes that rustc will load."""
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        names = {lib(host), "manifest.json", "LICENSE-MIT", "LICENSE-APACHE"}
        members = archive.getmembers()
        if (len(members) != len(names) or {m.name for m in members} != names
                or not all(m.isfile() for m in members)):
            raise ValueError("unexpected Forge bundle members")
        manifest = json.load(archive.extractfile("manifest.json"))
        plugin = archive.extractfile(lib(host)).read()
    expected = {
        "schema_version": 1, "host": host, "rustc_commit": COMPILERS[channel],
        "rustc_toolchain": channel, "source_repo": "0xtlt/forge",
        "source_ref": SOURCE, "version": TAG, "archive_sha256": ARCHIVES[host],
    }
    for key, value in expected.items():
        if manifest.get(key) != value:
            raise ValueError(f"unexpected plugin {key}: {manifest.get(key)!r}")
    if hashlib.sha256(plugin).hexdigest() != manifest.get("payload_sha256"):
        raise ValueError("plugin digest mismatch")
    return plugin


def verify_signature(data: bytes, signature: Path) -> None:
    """Fail closed unless `signature` is upstream's signature over `data`."""
    if not signature.is_file():
        raise ValueError(f"missing upstream signature {signature}")
    with tempfile.TemporaryDirectory() as scratch:
        signers = Path(scratch) / "allowed_signers"
        signers.write_text(f'{SIGNER} namespaces="{NAMESPACE}" {SIGNING_KEY}\n')
        result = subprocess.run(
            ["ssh-keygen", "-Y", "verify", "-f", str(signers), "-I", SIGNER,
             "-n", NAMESPACE, "-s", str(signature)],
            input=data, capture_output=True, check=False, timeout=60,
        )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).decode(errors="replace").strip()
        raise ValueError(f"bad upstream signature {signature}: {detail}")


def publish(path: Path, host: str, assets: Path, signature: Path | None = None) -> None:
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != ARCHIVES[host]:
        raise ValueError(f"unexpected archive digest for {host}: {digest}")
    verify_signature(raw, signature or path.with_name(path.name + ".sig"))
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
        meta = json.loads(read_file(archive, "manifest.json"))
        expected = {
            "name": "forge", "version": TAG, "git_sha": SOURCE, "target": host,
            "rustc_toolchain": DEFAULT_COMPILER, "rustc_toolchains": list(COMPILERS),
        }
        for key, value in expected.items():
            if meta.get(key) != value:
                raise ValueError(f"incompatible Forge release {key}: {meta.get(key)!r}")
        licenses = {name: read_file(archive, name) for name in ("LICENSE-MIT", "LICENSE-APACHE")}
        plugins = {channel: read_file(archive, member(channel, host)) for channel in COMPILERS}

    pending = {}
    for channel, plugin in plugins.items():
        commit = COMPILERS[channel]
        manifest = {
            "schema_version": 1, "source_repo": "0xtlt/forge", "source_ref": SOURCE,
            "version": TAG, "archive_sha256": digest, "host": host,
            "rustc_toolchain": channel, "rustc_commit": commit,
            "payload_sha256": hashlib.sha256(plugin).hexdigest(),
        }
        name = filename(channel, host)
        output = assets / "rustc-codegen-forge" / TAG / host / name
        data = bundle({**licenses, lib(host): plugin, "manifest.json": json.dumps(
            manifest, sort_keys=True, indent=2
        ).encode()})
        if output.exists():
            if output.read_bytes() != data:
                raise ValueError(f"immutable asset changed: {output}")
        else:
            pending[output] = data
    for output, data in pending.items():
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("xb") as stream:
            stream.write(data)
        print(hashlib.sha256(data).hexdigest(), output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--host", choices=ARCHIVES, required=True)
    parser.add_argument("--assets-root", type=Path, required=True)
    parser.add_argument("--signature", type=Path,
                        help="upstream OpenSSH signature (default: <archive>.sig)")
    args = parser.parse_args()
    publish(args.archive, args.host, args.assets_root, args.signature)
