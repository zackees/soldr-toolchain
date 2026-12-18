"""Compile and run through a verified Forge bundle from the public catalogue."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import subprocess
import tempfile

from scripts import forge_codegen as forge
from scripts.validate_dylint_published import (
    CATALOGUE_URL,
    _download_verified_entry,
    _load_generation,
)


def smoke(plugin: bytes, channel: str, host: str) -> None:
    env = dict(os.environ, RUSTUP_TOOLCHAIN=channel)
    if host.endswith("-windows-msvc"):
        # Forge v0.2.2 refuses this target unless the caller opts in
        # ("experimental in Forge"). Opt in here only to prove the published
        # bundle loads and generates working code; Soldr itself does not
        # select Forge on Windows (forge-ci/soldr#5161).
        env["FORGE_EXPERIMENTAL_WINDOWS"] = "1"
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        identity = subprocess.check_output(
            ["soldr", "rustc", "-vV"], cwd=root, env=env, text=True, timeout=60
        ).splitlines()
        if f"host: {host}" not in identity or f"commit-hash: {forge.COMPILERS[channel]}" not in identity:
            raise ValueError(f"compiler mismatch for {channel} {host}")
        backend = root / forge.lib(host)
        backend.write_bytes(plugin)
        (root / "probe.rs").write_text(
            'fn main() { println!("{}", (1..=10).sum::<u32>()); }', encoding="utf-8"
        )
        # Stable rustc gates plugin loading. Scope the opt-in to this probe.
        if not channel.startswith("nightly"):
            env["RUSTC_BOOTSTRAP"] = "1"
        subprocess.run(
            ["soldr", "rustc", f"-Zcodegen-backend={backend}", "-O", "probe.rs"],
            cwd=root, env=env, check=True, timeout=120,
        )
        probe = root / ("probe.exe" if host.endswith("-windows-msvc") else "probe")
        if subprocess.check_output([probe], cwd=root, timeout=10) != b"55\n":
            raise ValueError("compiled Forge probe returned unexpected output")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True, choices=forge.ARCHIVES)
    parser.add_argument("--catalogue-url", default=CATALOGUE_URL)
    args = parser.parse_args()
    generation = _load_generation(args.catalogue_url)
    for channel in forge.COMPILERS:
        name = forge.filename(channel, args.host)
        entry = generation.find("zackees", "soldr-toolchain", "assets", name)
        plugin = forge.verify(_download_verified_entry(entry), channel, args.host)
        smoke(plugin, channel, args.host)
        print(f"passed {name} sha256={entry.sha256}")


if __name__ == "__main__":
    main()
