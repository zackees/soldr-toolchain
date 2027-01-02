"""Regression checks for the exact-host Forge compiler plugin publisher."""
import hashlib
import io
import json
import subprocess
import tarfile

import pytest

from scripts import forge_codegen as forge


def keypair(directory, name):
    key = directory / name
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", str(key)],
                   check=True)
    return key


def sign(key, path):
    subprocess.run(["ssh-keygen", "-q", "-Y", "sign", "-f", str(key), "-n", forge.NAMESPACE,
                    str(path)], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    return path.with_name(path.name + ".sig")


def trust(monkeypatch, key):
    """Make `key` stand in for upstream's release key."""
    public = key.with_name(key.name + ".pub").read_text().split()
    monkeypatch.setattr(forge, "SIGNING_KEY", " ".join(public[:2]))


def archive(tmp_path, monkeypatch, *, missing=False, target=None,
            host="x86_64-unknown-linux-gnu"):
    metadata = {
        "name": "forge",
        "version": forge.TAG,
        "target": target or host,
        "git_sha": forge.SOURCE,
        "rustc_toolchain": "1.101.0",
        "rustc_toolchains": list(forge.COMPILERS),
    }
    path = tmp_path / "release.tar.gz"
    with tarfile.open(path, "w:gz") as out:
        payloads = {"manifest.json": json.dumps(metadata).encode(),
                    "LICENSE-MIT": b"MIT", "LICENSE-APACHE": b"Apache"}
        for channel in forge.COMPILERS:
            if missing and channel.startswith("nightly"):
                continue
            payloads[forge.member(channel, host)] = channel.encode()
        for name, data in payloads.items():
            info = tarfile.TarInfo("./" + name)
            info.size = len(data)
            out.addfile(info, io.BytesIO(data))
    monkeypatch.setitem(forge.ARCHIVES, host, hashlib.sha256(path.read_bytes()).hexdigest())
    key = keypair(tmp_path, "upstream")
    trust(monkeypatch, key)
    sign(key, path)
    return host, path


def test_pinned_key_is_upstream_release_key():
    # Fingerprint published in 0xtlt/forge SECURITY.md.
    result = subprocess.run(["ssh-keygen", "-lf", "-"], input=forge.SIGNING_KEY,
                            capture_output=True, text=True, check=True)
    assert "SHA256:5fpb1Y0tJP7e8RoNyjAgQFWKK8eUx10bqI0J1/6Tyfc" in result.stdout
    assert forge.SIGNER == "releases@forge.prismsdk.dev"


@pytest.mark.parametrize("reason", ["missing", "signer", "tampered"])
def test_refuse_unsigned_release(tmp_path, monkeypatch, reason):
    host, path = archive(tmp_path, monkeypatch)
    signature = path.with_name(path.name + ".sig")
    if reason == "missing":
        signature.unlink()
    elif reason == "signer":
        signature.unlink()  # ssh-keygen -Y sign will not overwrite unprompted
        sign(keypair(tmp_path, "impostor"), path)
    else:
        # The pin is re-taken from the changed bytes, so only the signature
        # can catch the change.
        path.write_bytes(path.read_bytes() + b"\0")
        monkeypatch.setitem(forge.ARCHIVES, host, hashlib.sha256(path.read_bytes()).hexdigest())
    with pytest.raises(ValueError, match="signature"):
        forge.publish(path, host, tmp_path / "assets", signature)
    assert not (tmp_path / "assets").exists()


@pytest.mark.parametrize("host", sorted(forge.ARCHIVES))
def test_exact_plugins(tmp_path, monkeypatch, host):
    host, path = archive(tmp_path, monkeypatch, host=host)
    out = tmp_path / "assets"
    forge.publish(path, host, out)
    bundles = list(out.rglob("*.tar.gz"))
    assert len(bundles) == 4
    for bundle in bundles:
        with tarfile.open(bundle) as tar:
            assert set(tar.getnames()) == {"manifest.json", "LICENSE-MIT", "LICENSE-APACHE",
                                           forge.lib(host)}
            data = tar.extractfile(forge.lib(host)).read()
            manifest = json.load(tar.extractfile("manifest.json"))
            assert manifest["host"] == host
            assert manifest["rustc_commit"] == forge.COMPILERS[data.decode()]
            assert manifest["payload_sha256"] == hashlib.sha256(data).hexdigest()
            assert manifest["rustc_commit"] in bundle.name
    forge.publish(path, host, out)
    bundles[0].write_bytes(b"changed")
    with pytest.raises(ValueError, match="immutable"):
        forge.publish(path, host, out)


@pytest.mark.parametrize("reason", ["digest", "missing", "target"])
def test_refuse_bad_release(tmp_path, monkeypatch, reason):
    host, path = archive(tmp_path, monkeypatch, missing=reason == "missing",
                         target="wrong" if reason == "target" else None)
    if reason == "digest":
        path.write_bytes(b"bad")
    with pytest.raises(ValueError, match=reason):
        forge.publish(path, host, tmp_path / "assets")
    assert not (tmp_path / "assets").exists()


def test_published_plugin_identity(tmp_path, monkeypatch):
    host, path = archive(tmp_path, monkeypatch)
    out = tmp_path / "assets"
    forge.publish(path, host, out)
    channel = "1.100.1"
    bundle = next(out.rglob(f"*{forge.COMPILERS[channel]}*.tar.gz")).read_bytes()
    assert forge.verify(bundle, channel, host) == channel.encode()
    with pytest.raises(ValueError, match="rustc_commit"):
        forge.verify(bundle, "1.99.1", host)
    with pytest.raises(ValueError, match="host"):
        forge.verify(bundle, channel, "aarch64-unknown-linux-gnu")
    with tarfile.open(fileobj=io.BytesIO(bundle)) as tar:
        contents = {name: tar.extractfile(name).read() for name in tar.getnames()}
    contents[forge.lib(host)] = b"changed"
    with pytest.raises(ValueError, match="digest"):
        forge.verify(forge.bundle(contents), channel, host)


def test_the_root_plugin_belongs_to_the_release_default_compiler():
    host = "x86_64-unknown-linux-gnu"
    assert forge.member("1.101.0", host) == "backend/librustc_codegen_forge.so"
    assert forge.member("1.100.1", host) == "backend/1.100.1/librustc_codegen_forge.so"


def test_plugin_names_follow_the_host_loader():
    assert forge.lib("x86_64-unknown-linux-gnu") == "librustc_codegen_forge.so"
    assert forge.lib("aarch64-unknown-linux-gnu") == "librustc_codegen_forge.so"
    assert forge.lib("aarch64-apple-darwin") == "librustc_codegen_forge.dylib"
    assert forge.lib("x86_64-pc-windows-msvc") == "rustc_codegen_forge.dll"
    assert forge.member("1.99.1", "x86_64-pc-windows-msvc") == "backend/1.99.1/rustc_codegen_forge.dll"
    with pytest.raises(ValueError, match="no Forge plugin"):
        forge.lib("x86_64-unknown-linux-musl")


def test_published_smoke_runs_on_every_pinned_host():
    import re
    from pathlib import Path

    workflow = (Path(__file__).resolve().parents[1] /
                ".github/workflows/validate-dylint-published.yml").read_text()
    assert "scripts.validate_forge_published --host" in workflow
    hosts = re.findall(r"contains\(fromJSON\('(\[[^']*\])'\), matrix\.target\)", workflow)
    # Setup and probe steps share one gate, and it names exactly the pinned hosts.
    assert len(hosts) == 2 and len(set(hosts)) == 1
    assert sorted(json.loads(hosts[0])) == sorted(forge.ARCHIVES)
