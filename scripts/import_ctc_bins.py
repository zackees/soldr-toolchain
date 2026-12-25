#!/usr/bin/env python3
"""Generate multipart external entries from clang-tool-chain-bins (#271).

``clang-tool-chain-bins-imports.v1.json`` lists what to take. Each import
names a tool, platform, arch, version and the full source commit::

    {"tool": "nodejs", "platform": "linux", "arch": "x86_64",
     "version": "22.11.0", "commit": "<40 hex>"}

For every import this reads the tool's manifest and the archive's Git LFS
pointer at that commit, requires their sha256 to agree, and writes the row to
``multipart-external-entries.v1.json``. No archive bytes are downloaded.

Entries are append-only. Released soldr versions look an entry up by its URL,
so changing an import's commit or dropping it would break them. A new version
is a new import with its own commit.

Merging a changed ``multipart-external-entries.v1.json`` publishes the new
archives: the nightly refresh copies it to ``assets`` and the multipart
publisher then uploads the parts.

Run ``uv run --group dev python -m scripts.import_ctc_bins`` to update, or add
``--check`` to only report drift. Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.request
from pathlib import Path
from typing import Any, Callable

from scripts.publication_model import parse_lfs_pointer

OWNER, REPO = "zackees", "clang-tool-chain-bins"
MEDIA_ROOT = f"https://media.githubusercontent.com/media/{OWNER}/{REPO}"
RAW_ROOT = f"https://raw.githubusercontent.com/{OWNER}/{REPO}"

_REPO_ROOT = Path(__file__).resolve().parents[1]
IMPORTS_PATH = _REPO_ROOT / "clang-tool-chain-bins-imports.v1.json"
ENTRIES_PATH = _REPO_ROOT / "multipart-external-entries.v1.json"

_IMPORT_KEYS = {"tool", "platform", "arch", "version", "commit"}
_COMMIT = re.compile(r"[0-9a-f]{40}")
_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_HREF = re.compile(re.escape(MEDIA_ROOT) + r"/main/assets/(?P<path>.+)")

Fetch = Callable[[str], bytes]


def _http_fetch(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "soldr-toolchain-import/1"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read(1024 * 1024)


def _validated_import(row: Any) -> dict[str, str]:
    if not isinstance(row, dict) or set(row) != _IMPORT_KEYS:
        raise ValueError(f"import must have exactly the keys {sorted(_IMPORT_KEYS)}: {row}")
    if not isinstance(row["commit"], str) or _COMMIT.fullmatch(row["commit"]) is None:
        raise ValueError(f"import commit must be a full commit hash: {row}")
    for key in ("tool", "platform", "arch", "version"):
        if not isinstance(row[key], str) or _SEGMENT.fullmatch(row[key]) is None:
            raise ValueError(f"import {key} is not a safe name: {row}")
    return row


def entry_for(row: Any, fetch: Fetch = _http_fetch) -> dict[str, Any]:
    """Resolve one import to its catalogue entry."""
    row = _validated_import(row)
    commit, version = row["commit"], row["version"]
    folder = f"{row['tool']}/{row['platform']}/{row['arch']}"
    manifest = json.loads(fetch(f"{RAW_ROOT}/{commit}/assets/{folder}/manifest.json"))
    # Two manifest shapes exist: versions under "versions", or at the top level.
    release = manifest.get("versions", manifest).get(version)
    if not isinstance(release, dict):
        raise ValueError(f"{folder} has no version {version} at {commit}")
    match = _HREF.fullmatch(str(release.get("href")))
    path = match.group("path") if match else ""
    asset = path.removeprefix(folder + "/")
    if path == asset or _SEGMENT.fullmatch(asset) is None:
        raise ValueError(f"{folder} {version} has an unexpected href: {release.get('href')}")
    oid, size = parse_lfs_pointer(fetch(f"{RAW_ROOT}/{commit}/assets/{path}"))
    if oid != release.get("sha256"):
        raise ValueError(f"{path}: manifest sha256 differs from the LFS pointer")
    return {
        "owner": OWNER,
        "repo": REPO,
        "tag": commit,
        "asset": asset,
        "url": f"{MEDIA_ROOT}/{commit}/assets/{path}",
        "sha256": oid,
        "size_bytes": size,
    }


def generate(imports: dict[str, Any], current: dict[str, Any], fetch: Fetch = _http_fetch) -> dict[str, Any]:
    """Return the external inventory with every import present."""
    if imports.get("schema_version") != 1 or not isinstance(imports.get("imports"), list):
        raise ValueError("imports document must use schema_version 1 and an imports list")
    generated = [entry_for(row, fetch) for row in imports["imports"]]
    urls = [entry["url"] for entry in generated]
    if len(set(urls)) != len(urls):
        raise ValueError("the same archive is imported twice")
    # The first LLVM rows predate this generator and track the main branch.
    legacy = [entry for entry in current["entries"] if entry["tag"] == "main"]
    entries = legacy + generated
    missing = [entry["url"] for entry in current["entries"] if entry not in entries]
    if missing:
        raise ValueError(f"published entries must not change or disappear: {missing}")
    if entries == current["entries"]:
        return current
    return {
        **current,
        "policy_revision": current["policy_revision"] + 1,
        "expected_external_entries": len(entries),
        "entries": entries,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="exit 1 if the entries are out of date")
    args = parser.parse_args(argv)
    current = json.loads(ENTRIES_PATH.read_text(encoding="utf-8"))
    updated = generate(json.loads(IMPORTS_PATH.read_text(encoding="utf-8")), current)
    if updated == current:
        print("external entries are up to date")
        return 0
    known = {entry["url"] for entry in current["entries"]}
    for entry in updated["entries"]:
        if entry["url"] not in known:
            print(f"new: {entry['asset']} ({entry['size_bytes'] / 1e6:.1f} MB)")
    if args.check:
        print("external entries are out of date; run scripts.import_ctc_bins", file=sys.stderr)
        return 1
    ENTRIES_PATH.write_text(json.dumps(updated, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
