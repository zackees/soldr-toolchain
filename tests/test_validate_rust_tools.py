import json
from pathlib import Path
import pytest
from scripts.validate_rust_tools import validate

ROOT = Path(__file__).parents[1]


def test_pinned_vertical_slice_has_dylint_triplet_and_eight_platforms():
    doc = validate(ROOT / "managed-rust-tools.json")
    assert set(doc["tools"]) == {
        "cargo-binstall",
        "cargo-chef",
        "cargo-nextest",
        "crgx",
        "cargo-dylint",
        "dylint-link",
        "dylint-driver",
        "soldr-maturin",
    }
    # cargo-chef and crgx are built by forge-rust.yml but their upstream
    # releases are already catalogued through build_manifest's own pin list,
    # so the managed entry must not add a second release query.
    for tool in ("cargo-chef", "crgx"):
        assert doc["tools"][tool]["catalogue_from_release"] is False
    assert len(doc["platforms"]) == 8
    assert doc["tools"]["dylint-driver"]["driver_identity"] == {
        "dylint_version": "6.6.0",
        "toolchain": "nightly-2026-11-13",
        "rustc_release": "1.102.0-nightly",
        "rustc_commit": "8eb778d04094d3af4b26580cab327e0413eb1e02",
    }


def test_latest_is_rejected(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "platforms": [str(i) for i in range(8)],
                "tools": {
                    "cargo-binstall": {
                        "version": "latest",
                        "source": "x",
                        "binary": "x",
                    },
                    "cargo-nextest": {"version": "1", "source": "x", "binary": "x"},
                },
            }
        )
    )
    with pytest.raises(ValueError):
        validate(path)
