from __future__ import annotations

import json

import pytest

from scripts import import_ctc_bins as ic
from scripts import publish_multipart as pm

COMMIT = "a" * 40
OID = "1" * 64
ROW = {"tool": "nodejs", "platform": "linux", "arch": "x86_64", "version": "22.11.0", "commit": COMMIT}
PATH = "nodejs/linux/x86_64/node.tar.zst"
RELEASE = {"href": f"{ic.MEDIA_ROOT}/main/assets/{PATH}", "sha256": OID}
LEGACY = {"tag": "main", "url": f"{ic.MEDIA_ROOT}/main/assets/clang/a.tar.zst"}


def _fetch(manifest: dict, oid: str = OID):
    def fetch(url: str) -> bytes:
        assert url.startswith(f"{ic.RAW_ROOT}/{COMMIT}/assets/nodejs/linux/x86_64/")
        if url.endswith("/manifest.json"):
            return json.dumps(manifest).encode()
        return f"version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize 42\n".encode()

    return fetch


def _current(*entries: dict) -> dict:
    return {"schema_version": 1, "policy_revision": 3, "expected_source_entries": 9,
            "expected_external_entries": len(entries), "entries": list(entries)}


def _imports(*rows: dict) -> dict:
    return {"schema_version": 1, "imports": list(rows)}


@pytest.mark.parametrize("manifest", [{"22.11.0": RELEASE}, {"versions": {"22.11.0": RELEASE}}])
def test_entry_is_pinned_to_the_commit_for_both_manifest_shapes(manifest: dict) -> None:
    assert ic.entry_for(ROW, _fetch(manifest)) == {
        "owner": "zackees", "repo": "clang-tool-chain-bins", "tag": COMMIT, "asset": "node.tar.zst",
        "url": f"{ic.MEDIA_ROOT}/{COMMIT}/assets/{PATH}", "sha256": OID, "size_bytes": 42,
    }


def test_manifest_and_lfs_pointer_must_agree() -> None:
    with pytest.raises(ValueError, match="differs from the LFS pointer"):
        ic.entry_for(ROW, _fetch({"22.11.0": RELEASE}, oid="2" * 64))


@pytest.mark.parametrize("change", [{"commit": "main"}, {"tool": "../x"}, {"arch": "a/b"}, {"extra": "1"}])
def test_unsafe_imports_are_rejected(change: dict) -> None:
    with pytest.raises(ValueError):
        ic.entry_for({**ROW, **change}, _fetch({"22.11.0": RELEASE}))


@pytest.mark.parametrize("href", [
    "https://example.test/node.tar.zst",
    f"{ic.MEDIA_ROOT}/main/assets/nodejs/linux/x86_64/../../node.tar.zst",
    f"{ic.MEDIA_ROOT}/main/assets/clang/linux/x86_64/node.tar.zst",
])
def test_href_must_stay_in_the_import_folder(href: str) -> None:
    with pytest.raises(ValueError, match="unexpected href"):
        ic.entry_for(ROW, _fetch({"22.11.0": {**RELEASE, "href": href}}))


def test_generate_appends_and_is_idempotent() -> None:
    fetch = _fetch({"22.11.0": RELEASE})
    updated = ic.generate(_imports(ROW), _current(LEGACY), fetch)
    assert updated["entries"][0] == LEGACY
    assert updated["entries"][1]["tag"] == COMMIT
    assert (updated["policy_revision"], updated["expected_external_entries"]) == (4, 2)
    assert updated["expected_source_entries"] == 9
    assert ic.generate(_imports(ROW), updated, fetch) == updated


def test_a_published_entry_cannot_disappear() -> None:
    published = ic.generate(_imports(ROW), _current(LEGACY), _fetch({"22.11.0": RELEASE}))
    with pytest.raises(ValueError, match="must not change or disappear"):
        ic.generate(_imports(), published)


def test_checked_in_imports_match_the_checked_in_entries() -> None:
    imports = json.loads(ic.IMPORTS_PATH.read_text(encoding="utf-8"))["imports"]
    entries = json.loads(ic.ENTRIES_PATH.read_text(encoding="utf-8"))["entries"]
    pinned = [entry for entry in entries if entry["tag"] != "main"]
    assert [row["commit"] for row in imports] == [entry["tag"] for entry in pinned]
    for row, entry in zip(imports, pinned):
        assert f"/assets/{row['tool']}/{row['platform']}/{row['arch']}/" in entry["url"]


def test_publisher_policy_accepts_generated_urls_only_at_main_or_a_commit() -> None:
    entry = ic.entry_for(ROW, _fetch({"22.11.0": RELEASE}))
    policy = pm._external_policy({"entries": [entry]})
    assert policy[entry["url"]] == {"path": PATH, "asset": "node.tar.zst", "sha256": OID, "size_bytes": 42}
    for bad in (entry["url"].replace(COMMIT, "dev"), entry["url"].replace("nodejs/", "../nodejs/"), "https://example.test/x"):
        with pytest.raises(ValueError, match="not an importable"):
            pm._external_policy({"entries": [{**entry, "url": bad}]})
