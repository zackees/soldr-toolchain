"""Regression checks for the exact-host Forge compiler plugin publisher."""
import hashlib
import io
import json
import tarfile

import pytest

from scripts import forge_codegen as forge


def archive(tmp_path, monkeypatch, *, missing=False, target=None):
    host = "x86_64-unknown-linux-gnu"
    metadata = {
        "name": "forge",
        "version": forge.TAG,
        "target": target or host,
        "git_sha": forge.SOURCE,
        "rustc_toolchain": "1.100.1",
        "rustc_toolchains": list(forge.COMPILERS),
    }
    path = tmp_path / "release.tar.gz"
    with tarfile.open(path, "w:gz") as out:
        payloads = {"manifest.json": json.dumps(metadata).encode(),
                    "LICENSE-MIT": b"MIT", "LICENSE-APACHE": b"Apache"}
        for channel in forge.COMPILERS:
            if missing and channel.startswith("nightly"):
                continue
            payloads[forge.member(channel)] = channel.encode()
        for name, data in payloads.items():
            info = tarfile.TarInfo("./" + name)
            info.size = len(data)
            out.addfile(info, io.BytesIO(data))
    monkeypatch.setitem(forge.ARCHIVES, host, hashlib.sha256(path.read_bytes()).hexdigest())
    return host, path


def test_exact_plugins(tmp_path, monkeypatch):
    host, path = archive(tmp_path, monkeypatch)
    out = tmp_path / "assets"
    forge.publish(path, host, out)
    bundles = list(out.rglob("*.tar.gz"))
    assert len(bundles) == 3
    for bundle in bundles:
        with tarfile.open(bundle) as tar:
            assert set(tar.getnames()) == {"manifest.json", "LICENSE-MIT", "LICENSE-APACHE", forge.LIB}
            data = tar.extractfile(forge.LIB).read()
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
