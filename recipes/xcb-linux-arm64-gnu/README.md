# `xcb-linux-arm64-gnu`

Forge-built Conan recipe for `xcb` (`libxcb` `1.17.0` + `xorgproto` `2024.1` +
`libXau` `1.0.12` + `libXdmcp` `1.1.5`) targeting `aarch64-unknown-linux-gnu` at
the glibc 2.17 floor.

The shared implementation lives in `recipes/_xcb.py`.

## Sources

- https://xorg.freedesktop.org/archive/individual/proto/xorgproto-2024.1.tar.xz
- https://xorg.freedesktop.org/archive/individual/lib/libXau-1.0.12.tar.xz
- https://xorg.freedesktop.org/archive/individual/lib/libXdmcp-1.1.5.tar.xz
- https://xorg.freedesktop.org/archive/individual/proto/xcb-proto-1.17.0.tar.xz
- https://xorg.freedesktop.org/archive/individual/lib/libxcb-1.17.0.tar.xz

## Dispatch

```bash
gh workflow run forge-dispatch.yml --repo zackees/soldr-toolchain \
    -f tool=xcb \
    -f version=1.17.0 \
    -f recipe_ref=main \
    -f shape=linux-arm64-gnu
```

Ingested catalogue path:
`xcb/1.17.0/linux-arm64-gnu/bundle.tar.zst`
