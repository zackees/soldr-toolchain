# `alsa-linux-arm64-gnu`

Forge-built Conan recipe for `alsa` (`alsa-lib` `1.2.13`) targeting
`aarch64-unknown-linux-gnu` at the glibc 2.17 floor.

The shared implementation lives in `recipes/_alsa.py`.

## Source

https://www.alsa-project.org/files/pub/lib/alsa-lib-1.2.13.tar.bz2

## Dispatch

```bash
gh workflow run forge-dispatch.yml --repo zackees/soldr-toolchain \
    -f tool=alsa \
    -f version=1.2.13 \
    -f recipe_ref=main \
    -f shape=linux-arm64-gnu
```

Ingested catalogue path:
`alsa/1.2.13/linux-arm64-gnu/bundle.tar.zst`
