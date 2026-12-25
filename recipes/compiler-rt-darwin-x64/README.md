# Darwin x86_64 compiler-rt builtins 21.1.5, built on Linux x64

Sibling of [`compiler-rt-darwin-arm64`](../compiler-rt-darwin-arm64/) for
`x86_64-apple-darwin` (#254). Same pinned LLVM **21.1.5** source, same managed
clang, same checks, through the shared `_darwin_cross.py`. No Darwin program
executes.

The unit is a **builtins overlay**: `lib/clang/21/lib/darwin/libclang_rt.osx.a`
and the LLVM license. It has no sanitizer runtimes and no sanitizer headers.
Every `@available` and `__builtin_available` check on x86_64 calls
`__isPlatformVersionAtLeast`, which only this archive defines. Packaging rejects
an archive with another architecture or without that symbol.

Hosted builds provision `llvm-tools/21.1.5/linux-x64-gnu` and
`apple-sdk/14.5/darwin-x86_64` from the verified catalogue. To override, supply
both SOLDR_LLVM_ROOT and SOLDR_APPLE_SDK_ROOT.

```sh
gh workflow run forge-dispatch.yml --repo zackees/soldr-toolchain --ref main \
  -f tool=compiler-rt -f version=21.1.5 -f shape=darwin-x64 -f recipe_ref=main
```

Catalogue: `compiler-rt/21.1.5/darwin-x64/bundle.tar.zst`.
See [the cross-build guide](../../docs/LINUX_DARWIN_CROSS.md) for the link proof.
