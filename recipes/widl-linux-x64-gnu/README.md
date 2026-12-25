# widl for Linux x64 hosts

[`widl`](https://gitlab.winehq.org/wine/wine/-/tree/master/tools/widl), Wine's IDL
compiler, built from the mingw-w64 **13.0.0** release (widl 10.9). It takes the
place of `midl.exe` when Windows code is built on Linux (#268).

```sh
widl --win64 -h -o Api.h   Api.idl   # midl /h
widl --win64 -u -o Api_i.c Api.idl   # midl /iid
widl --win64 -t -o Api.tlb Api.idl   # midl /tlb
```

One output per call. Always pass `--win64` or `--win32`. No `-I` is needed for the
system files: `unknwn.idl`, `oaidl.idl`, `objidl.idl`, `wtypes.idl` and what they
import are in `x86_64-w64-mingw32/include`, which widl finds next to its `bin`
directory. Do not add that directory to a C or C++ include path, and do not add the
Windows SDK's to widl's: widl cannot parse Microsoft's `basetsd.h`.

The generated header is for the Windows SDK's compilers as well: it includes
`rpc.h`, `rpcndr.h` and `unknwn.h` from the SDK of the build that uses it.

The producer builds in Forge's manylinux2014 lane, checks the glibc 2.17 floor and
compiles a probe IDL from a moved copy of the unit. To also compile the output with
soldr's clang-cl:

```sh
WIDL_UNIT=/path/to/unit/package uv run --group dev pytest tests/test_widl_recipe.py
```

`widl` is LGPL-2.1-or-later. `share/licenses` has the license texts and
`share/source` the exact source files with their origin.

```sh
gh workflow run forge-dispatch.yml --repo zackees/soldr-toolchain --ref main \
  -f tool=widl -f version=13.0.0 -f shape=linux-x64-gnu -f recipe_ref=main
```

Catalogue: `widl/13.0.0/linux-x64-gnu/bundle.tar.zst`.
