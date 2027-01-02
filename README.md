# soldr-toolchain

Producer scripts + tests for a public catalogue of third-party tool
releases consumed by [`zackees/soldr`](https://github.com/zackees/soldr)'s
CI.

## Two-branch layout

The repo splits cleanly into a **code branch** and a **data branch**:

| Branch | Role | Contents |
|---|---|---|
| `main` | code only | producer scripts, tests, workflows, pyproject |
| `assets` | data only (orphan branch) | catalogue JSON + locally-hosted blobs (LFS) |

`main` has no manifest data, no LFS, no `deps/`. `assets` has no Python
code, no tests, no workflows.

### `assets` branch layout

```
/                                       # assets branch (orphan)
├── README.md
├── .gitattributes                      # LFS rules for deps/** blobs
├── manifest.json                       # top-level index: tools -> subdir
├── asset-index.json                    # flat (owner, repo, tag, asset, url, sha256) index
├── apple-sdk/
│   ├── manifest.json                   # vendored release entries
│   └── MacOSX11.3/                     # version
│       └── darwin/                     # platform
│           └── sdk.tar.zstd            # blob (LFS, ~51 MB)
├── zccache/
│   └── manifest.json                   # release metadata (URLs point to GitHub)
├── crgx/
│   └── manifest.json
├── cargo-chef/
│   └── manifest.json
├── cargo-zigbuild/
│   └── manifest.json
└── cargo-xwin/
    └── manifest.json
```

Locally-hosted blobs follow `<tool>/<version>/<platform>/<file>`:

- **`<tool>`** — directory name matches the top-level `tools` key.
- **`<version>`** — the release tag, used as-is (e.g. `1.12.9`, `v0.23.0`,
  `MacOSX11.3`).
- **`<platform>`** — the OS+arch part of the schema's platform key
  (e.g. `linux-x64`, `darwin-arm64`, `darwin`). No ABI suffix here.
- **variants flat inside the platform folder** — when a tool ships
  multiple ABIs for the same OS+arch (e.g. `linux-x64-gnu` and
  `linux-x64-musl`), both files live as flat siblings inside
  `<tool>/<version>/<platform>/`. The filename carries the ABI.

Today, the only blob actually hosted in-repo is the Apple SDK at
`apple-sdk/MacOSX11.3/darwin/sdk.tar.zstd`. The structure is set up
so the build scripts can host more tools locally in the future without
schema changes.

## Why this repo exists

soldr's `cross-compile-all-targets.yml` workflow used to have every
parallel matrix lane independently resolve tool download URLs against
the GitHub Releases REST API. With 7+ lanes hitting the same runner
IP, the unauthenticated 60-req/hour quota burned out fast and the
workflow 403-ed.

This repo breaks that:

1. A nightly workflow on `main` (`.github/workflows/refresh-manifest.yml`)
   runs `scripts/build_manifest.py`, which queries the GitHub API
   **once per tool** (authenticated, 5000 req/hour, `per_page=100`)
   and writes the resolved `browser_download_url` for every asset
   into the per-tool files on the `assets` branch.
2. The workflow commits any diff back to `assets`.
3. Consumer workflows fetch from
   `https://raw.githubusercontent.com/zackees/soldr-toolchain/assets/<path>`
   — that URL is CDN-served and **not** subject to the API rate limit.

Per-tool files only change when upstream actually publishes something
new (the script uses content equality, not timestamps). `git log` on
the `assets` branch is the source of truth for "when did this tool's
release set last change."

The same daily refresh publishes `rust-nightly-versions.v1.json`, a
metadata-only map from `nightly-YYYY-MM-DD` to the corresponding rustc
release and full commit identity. The map is a SHA-bearing asset in
`catalogue.v1.json`; its catalogue URL names an immutable
`sha256/<digest>/rust-nightly-versions.v1.json` copy so a CDN cannot pair a
cached catalogue with newer bytes at the mutable map URL. The mutable copy is
retained as the next refresh's incremental input. Both are stored as ordinary
Git JSON rather than LFS. Only a newly observed nightly is
downloaded with the minimal profile and queried for its verbose version;
known nightlies are never downloaded or probed again. The reverse
`versions` index selects, per Rust version, the newest nightly that has a
published `dylint-driver` under `assets/dylint-driver/` (see "Dylint toolchain
buckets" below).
If a scheduled run is missed, each later refresh checks up to eight
oldest unprocessed dates, records dates on which no nightly was
published, and eventually closes the gap without repeating prior work.
The incremental backfill begins at `nightly-2025-12-06`, the first observed
nightly in the Rust 1.94 train, and includes `nightly-2026-01-18`, its newest
observed nightly, so consumers pinned to Rust 1.94.x can
use the map immediately.

## Getting an asset by platform (dead simple, schema v5)

Each release in the per-tool manifest carries a normalized `platforms`
map keyed by `<os>-<arch>[-<extra>]`. Consumers ask for the host they
care about — no need to deal with each upstream tool's idiosyncratic
asset filename quirks.

```python
import json, urllib.request
m = json.loads(urllib.request.urlopen(
    "https://raw.githubusercontent.com/zackees/soldr-toolchain/assets/zccache/manifest.json"
).read())

latest = m[0]                                  # newest-first array
url    = latest["platforms"]["linux-x64-musl"]["url"]
```

Or via the bundled helper:

```sh
uv run --group dev python -m scripts.tool_query --platform linux --arch x86 --extra musl zccache
```

## Platform key shape

```
os    ∈ { linux, darwin, windows }
arch  ∈ { x64, arm64, universal2 }         # 32-bit lanes are not surfaced
extra ∈ { gnu, musl, msvc, gnullvm, … }    # only when meaningful
```

| Key | Meaning |
|---|---|
| `linux-x64-gnu` | Standard Linux x64 glibc build — **floor must be glibc 2.17** |
| `linux-x64-musl` | Linux x64 musl (static; runs on glibc hosts too) |
| `linux-arm64-gnu` | Linux aarch64 glibc — **floor must be glibc 2.17** |
| `linux-arm64-musl` | Linux aarch64 musl |
| `darwin-x64` | macOS x86_64 |
| `darwin-arm64` | macOS Apple Silicon |
| `darwin-universal2` | macOS fat binary |
| `windows-x64-msvc` | Windows x64, official MSVC ABI |
| `windows-arm64-msvc` | Windows ARM64, official MSVC ABI |
| `windows-x64-gnu` | Windows x64, GNU ABI |
| `windows-arm64-gnullvm` | Windows ARM64, gnullvm ABI |

Modern arch names (`x64` not `x86_64`; `arm64` not `aarch64`) match
the npm/Node.js convention. **32-bit binaries (i686 / armv7) are not
surfaced** — every modern process is 64-bit, the schema doesn't need
to fragment to track them.

## Linux glibc floor: 2.17, always

**Every catalogued Linux `-gnu` asset MUST have a glibc floor of 2.17 or
lower.** This applies to assets this repo builds *and* to prebuilt ones it
merely fetches and republishes.

This repo is the middle of a chain — `forge-ci/forge` builds the tools,
soldr-toolchain catalogues them, and `zackees/soldr` bundles them into its
release archive. The floor of that archive is the **highest** floor of any
binary in it, so a single 2.39 asset here caps everything downstream. That is
exactly what happened: `crgx` and `cargo-chef` are fetched prebuilt at glibc
2.39, which pins soldr's Linux archive at 2.39 no matter how soldr compiles
itself, and makes it unusable on RHEL 8 / Debian 10 (both 2.28).

**Deps currently above the floor must be recompiled**, not documented around.
Rebuilding them is upstream work in `forge-ci/forge`, whose recipes are now
required to build against glibc 2.17 — see that repo's README.

Rules:

- **musl assets are exempt** — statically linked, no glibc to floor.
- **Verify before cataloguing.** `readelf -V <binary> | grep -o 'GLIBC_[0-9.]*'
  | sort -Vu | tail -1` must print `GLIBC_2.17` or lower for every `-gnu`
  asset. Asserting the floor in a manifest is not the same as measuring it.
- **No zig, no `cargo-zigbuild`.** Both are being purged in favour of the
  blessed toolchain. Reaching 2.17 is a matter of building in an old sysroot,
  which needs no zig.

The `gnu-linux-toolchain` Forge recipes are that blessed source. They build GCC
13.3.0 and binutils 2.42 with crosstool-NG 1.27.0 in a digest-pinned
manylinux2014 x86_64 producer, for x86_64 and aarch64 targets. Each package
contains its crosstool-NG config, license files, and downloaded corresponding
source archives. The recipe measures both target `libc.so.6` and host tool ELF
version requirements and refuses any result above GLIBC 2.17.

## Rebuilding an already-published version

Published bytes are immutable. A consumer pins `(filename, sha256)` from
whatever catalogue it fetched, so replacing the bytes behind a published
filename breaks those pins until the catalogue republishes — and permanently
for any older catalogue that is still in use.

So a *rebuild of the same version* (for example the same tool recompiled with
a newer rustc) is published **beside** the original under a build label:

```sh
uv run --group dev python -m scripts.ingest_forge_rust_run \
    --forge-dir ../forge-artifacts --tool cargo-nextest --version 0.9.140 \
    --forge-run-id <run-id> --assets-root ../soldr-toolchain-assets \
    --schema schemas/catalogue.v1.schema.json --build-label rust1.98.1
```

That writes `cargo-nextest-0.9.140-rust1.98.1-<triple>.tar.gz`, repoints the
release in `cargo-nextest/manifest.json` at it, and leaves the original file
and its catalogue rows untouched and still resolvable. `forge-ingest.yml`
takes the same value as its `build_label` input.

`forge_to_catalogue.py` enforces this: an ingest whose asset filename is
already published with a *different* sha256 fails closed. `--replace` is the
deliberate, owner-approved override.

## Tracked tools

| Tool | Upstream | Pin source |
|---|---|---|
| zccache | `zackees/zccache` | soldr `MANAGED_ZCCACHE_VERSION` |
| crgx | `yfedoseev/crgx` | soldr `MANAGED_CRGX_VERSION` |
| cargo-chef | `LukeMathWalker/cargo-chef` | soldr `CARGO_CHEF_PINNED_VERSION`; binaries built by forge-rust |
| crgx (binaries) | `yfedoseev/crgx` | soldr `MANAGED_CRGX_VERSION`; binaries built by forge-rust |
| cargo-zigbuild | `rust-cross/cargo-zigbuild` | latest |
| cargo-xwin | `rust-cross/cargo-xwin` | latest |
| mingw-w64-gcc | `brechtsanders/winlibs_mingw` | pinned WinLibs release |
| gnu-linux-toolchain | crosstool-NG-built GCC/binutils/glibc/Linux | `gcc-13.3.0-glibc-2.17-1`; reproducible config + source archives included |
| apple-sdk | vendored under `apple-sdk/MacOSX11.3/darwin/` | manual |

The `scripts/build_manifest.py` script reads the three pinned versions
directly from a checkout of `zackees/soldr` so the manifest can never
drift from what soldr would fetch.

## Local development

This project is managed with [uv](https://docs.astral.sh/uv/). All
Python invocations go through `uv run` — no manual virtualenv
activation needed.

### Cloning both branches

```sh
git clone https://github.com/zackees/soldr-toolchain.git
git clone -b assets https://github.com/zackees/soldr-toolchain.git soldr-toolchain-assets
# The parity test auto-discovers ../soldr-toolchain-assets.
```

### Running the tests

```sh
uv run --group dev pytest
```

The parity test (`tests/test_parity.py`) auto-discovers the assets
checkout in this order:

1. `$SOLDR_TOOLCHAIN_ASSETS_DIR` environment variable
2. `../soldr-toolchain-assets` (sibling clone)
3. `../assets`

If none of those resolves to a directory containing `manifest.json`,
the parity tests skip — the pure-function tests still run.

### Forge codegen plugins

Download the [v0.3.0 release](https://github.com/0xtlt/forge/releases/tag/v0.3.0)
for each compiler host it ships: `x86_64-unknown-linux-gnu`,
`aarch64-unknown-linux-gnu`, `aarch64-apple-darwin` and `x86_64-pc-windows-msvc`.
Run the producer for each host against a clean assets checkout.

```sh
host=x86_64-unknown-linux-gnu
uv run --frozen python -m scripts.forge_codegen "forge-v0.3.0-$host.tar.gz" \
    --host "$host" --assets-root ../soldr-toolchain-assets
```

Download each archive's `.sig` beside it. The producer verifies the pinned
upstream archive digest, upstream's OpenSSH signature (signer
`releases@forge.prismsdk.dev`, key `SHA256:5fpb1Y0tJP7e8RoNyjAgQFWKK8eUx10bqI0J1/6Tyfc`)
and the manifest, and refuses a missing or invalid signature. It then writes
one immutable bundle per compiler commit and host. Each contains the library
(`librustc_codegen_forge.so`, `librustc_codegen_forge.dylib` or
`rustc_codegen_forge.dll`, as the host's loader names it), both licenses and
a provenance manifest with the plugin digest.
The root backend in the upstream archive belongs to 1.101.0. The other three
plugins match 1.100.1, 1.99.1 and nightly-2026-11-13. Use the host running rustc for
selection even when the compilation target differs.

Regenerate `source-inventory.v1.json` with `scripts.build_asset_index`
and `--include-legacy-local` as in the refresh workflow. Update the admission
count in both publication policy copies when admitting new files. Verify
each hosted plugin with a matching compiler before enabling it in Soldr.

### Rust dist mirror for pinned nightlies

`scripts/rust_dist.py` mirrors the exact upstream files rustup downloads for
each nightly in its `NIGHTLIES` pin (#264). Nothing is rebuilt or bundled:
rustup still installs and verifies the toolchain, and Soldr seeds rustup's
`downloads/` from these bytes (forge-ci/soldr#4833, #4854, #5176).

```sh
uv run --frozen python -m scripts.rust_dist \
    --assets-root ../soldr-toolchain-assets --cache ../rust-dist-cache
```

The producer checks the channel manifest against its pinned sha256 and the
Rust release key (`108F66205EAEB0AAA8DD5E1C85AB96E6FA1BE5FE`, needs `gpg`),
then writes `rust-dist/<date>/` with `channel-rust-nightly.toml`, its
`.sha256` and `.asc`, and every archive `plan()` names, each verified against
the manifest's `xz_hash`: `rustc`, `cargo`, `rust-std`, `rustfmt-preview` and
`clippy-preview` for the Linux x64, macOS arm64 and Windows x64 MSVC hosts;
`rustc-dev` and `llvm-tools-preview` for Linux x64; `rust-src`; and `rust-std`
for each cross target in `CROSS_TARGETS`. `rustup-init` for each host goes to
`rustup-init/<version>/<host>/`. Upstream file names are kept, so a consumer
finds an archive by the `xz_hash` rustup's manifest names, which is the
catalogue entry's `sha256`.

Retention: `NIGHTLIES` must equal the nightlies a managed pin names (the
Dylint driver toolchain and the Forge plugin compilers). Drop a nightly from
both and delete its `rust-dist/<date>/` in the same assets PR; the producer
and the parity test refuse a mirror no pin names. Regenerate
`source-inventory.v1.json` and update both policy copies as for Forge.

### Producing the Dylint 6.8.0 triplet

The `build and validate native Dylint release` workflow produces
`cargo-dylint`, `dylint-link`, and the exact-nightly `dylint-driver` together on
all eight canonical hosts. Windows ARM64 and both macOS architectures use native
hosted runners; GNU binaries use digest-pinned manylinux2014 containers; musl
binaries and drivers use digest-pinned Alpine containers on matching CPU
architectures.

The driver identity is immutable and includes Dylint `6.8.0`,
`nightly-2026-11-13`, rustc release `1.102.0-nightly`, full rustc commit
`8eb778d04094d3af4b26580cab327e0413eb1e02`, and the host triple. Every lane
relocates all three binaries, runs a clean custom-lint case, observes the known
`release_fixture_forbidden_io` violation, and repeats the violation with Cargo
offline. The warm run must leave the driver hash and timestamp unchanged.

The driver also contains Clippy, linked from `src/tools/clippy` of
rust-lang/rust at the same commit as the compiler. It is off by default. Two
variables control it, and `cargo dylint` without them behaves as upstream:

| Variable | Effect |
| --- | --- |
| `DYLINT_SOLDR_CLIPPY=1` | Run every Clippy lint in the same compile as the lint libraries. `CLIPPY_ARGS`, `clippy.toml`, `#[allow]`, `[lints]` and `cfg(clippy)` work as under `cargo clippy`. |
| `DYLINT_SOLDR_LIBRARY_TARGETS=lib,bins` | Load the lint libraries only for these target kinds. Clippy checks everything Cargo compiles. |

Every lane checks that one compile reports both families and that Clippy stays
silent without the switch. To move to another nightly, change
`DRIVER_IDENTITY`; the producer fetches the matching Clippy source.

The driver bundle intentionally contains only `dylint-driver`; rustc-private
libraries remain owned by the exact installed nightly. Consumers must place the
driver at
`$DYLINT_DRIVER_PATH/nightly-2026-11-13-<host>/dylint-driver` and expose that
nightly's private libraries while invoking Dylint: prepend the toolchain's
`bin` directory to `PATH` on Windows, its `lib` directory to `LD_LIBRARY_PATH`
on Linux, or its `lib` directory to `DYLD_LIBRARY_PATH` on macOS. Soldr owns
that runtime environment contract; the release fixture uses the same layout
and never treats the driver archive as a standalone rustc distribution.

After a green workflow run, download all eight workflow artifacts into one
directory and ingest the complete 24-bundle transaction into a clean sibling
checkout of the `assets` branch:

```sh
gh run download <run-id> --dir ../dylint-release-artifacts
uv run --frozen --group dev python -m scripts.produce_dylint_release ingest \
    --artifacts-dir ../dylint-release-artifacts \
    --assets-root ../soldr-toolchain-assets \
    --forge-run-id <run-id>
```

Ingest fails closed if any tool/host artifact, payload hash, real-lint evidence,
or driver identity is missing or inconsistent. Review the resulting assets diff,
run `scripts.lint_assets`, and publish it as one PR against `assets`; never merge
a partial target set. Unsupported nightlies are remediated by adding and proving
a new exact driver identity in this producer before a Soldr consumer pin changes.

Two bundles may share a nightly. Released Soldr versions then take the newest
Dylint among those with the best status, whatever version their own
`cargo-dylint` has. Publish the newer bundle as `supported` in
`toolchain-channels.source.json`, and make it `active` only when no Soldr in use
pins the older version. `6.8.0` is in that state now.

### Dylint toolchain buckets

Soldr's `select_from_map` picks `versions.<X.Y>.selected` for a repository whose
Rust version is `X.Y` and which does not pin a Dylint toolchain. It requires the
selected nightly to report Rust `X.Y` and to be `nightlies[0]`, so the producer
cannot fall back to a nightly from another bucket. Instead it:

- selects the newest nightly *in the bucket* that has a published
  `dylint-driver`, trims newer driverless nightlies out of `nightlies`, and
  lists them under `skipped_without_dylint_driver`; `dylint_driver` names the
  driver version;
- omits a bucket with no driver-backed nightly from `versions` and records it
  under the top-level `dylint_unavailable` object with the reason. Soldr then
  fails with "has no nightly mapping for Rust X.Y" rather than selecting a
  nightly whose driver asset does not exist (soldr-toolchain#191). The
  `nightlies` identity rows are unchanged, so explicit pins still resolve.

Keep existing driver identities available for older clients when publishing
the 6.8.0 triplet. The driver version and nightly must both match the consumer.

**Supported workaround for any `dylint_unavailable` version:** pin the Dylint
toolchain explicitly to a published driver's nightly that matches soldr's
pinned Dylint version (`nightly-2026-11-13` for Dylint 6.8.0). With
`zackees/setup-soldr`:

```yaml
with:
  dylint: true
  dylint-toolchain: nightly-2026-11-13
```

or set `SOLDR_DYLINT_TOOLCHAIN=nightly-2026-11-13` (or pin the lint libraries'
`rust-toolchain.toml` to that nightly). The pin goes through soldr's explicit
map lookup, which uses the `nightlies` identity rows, not the `versions`
buckets. Keep the pin until a newer Dylint release is produced and ingested
here with a driver for your bucket.

### Rebuilding the catalogue locally

```sh
# Needs both a soldr checkout (for pinned versions) and an assets-branch
# checkout (the destination tree).
uv run --group dev python -m scripts.build_manifest \
    --output-dir ../soldr-toolchain-assets \
    --repo-root ../soldr

uv run --group dev python -m scripts.build_asset_index \
    --manifest-checkout ../soldr-toolchain-assets \
    --output ../soldr-toolchain-assets/asset-index.json \
    --branch assets \
    --offline   # omit for the SHA256SUMS HTTP fetch pass
```

## Darwin artifacts compiled on Linux

See [Linux-hosted Darwin toolchain production](docs/LINUX_DARWIN_CROSS.md) for
LLVM 21.1.5 compiler-rt, Swift 6, SDK 26.x extraction, dsymutil aliases, prepared
Forge commands and the required cross-link evidence.

For Windows MSVC x64 builtins, intrinsic-header precedence and the Microsoft CRT
licensing boundary, see [Linux-hosted Windows cross compilation](docs/LINUX_WINDOWS_CROSS.md).
