# DMG tools for Linux x64 hosts

`mkfs.hfsplus`, `hfsplus` and `dmg` make a compressed HFS+ disk image for macOS on
Linux, without `hdiutil`, root, a loop device or FUSE (#253).

| Program | Source |
|---|---|
| `mkfs.hfsplus` | Apple's `newfs_hfs`, `diskdev_cmds` 540.1 in the Linux port of hfsplus-tools |
| `hfsplus`, `dmg` | [mozilla/libdmg-hfsplus](https://github.com/mozilla/libdmg-hfsplus) at `fa1f1561`, the revision Firefox pins |

```sh
truncate -s 600M app.hfs        # larger than the staged directory; the file stays sparse
mkfs.hfsplus -v "App 1.0" app.hfs
hfsplus --symlinks clone_link --special-modes no app.hfs addall staged/
hfsplus app.hfs attr / C        # only if staged/.VolumeIcon.icns is the volume icon
dmg --compression bzip2 build app.hfs App.dmg
```

- **`--symlinks clone_link` is required.** By default `addall` follows symlinks, which
  copies `/Applications` or fails, and doubles the content of every framework.
- **`--special-modes no`** stops `addall` from changing the mode of files in paths such
  as `/bin`.
- **File names must be ASCII.** `hfsplus` stores each byte of a UTF-8 name as its own
  character.
- `addall` copies content, modes and symlinks. It does not copy extended attributes or
  modification times.
- `dmg` returns 0 for some errors. Check that the image exists, or read it back with
  `dmg extract App.dmg app.raw` and `hfsplus app.raw extractall / out/`.

## Compression

`dmg` writes `zlib` (UDZO), `bzip2` (UDBZ), `lzma` (ULMO) and `lzfse` (ULFO). **Use
`bzip2`**, the format of the Firefox release DMGs, which Mozilla makes with these tools.
`lzfse` is what `hdiutil convert -format ULFO` makes, but no Linux check here covers how
macOS reads it. **No format has been mounted on macOS 26 yet**; that needs a Mac:
`hdiutil verify App.dmg` and `hdiutil attach -readonly App.dmg`.

## Checks

The producer builds in Forge's manylinux2014 lane with zlib, bzip2, liblzma and lzfse
linked in, checks the glibc 2.17 floor, and reads an image of each compression back. To
read images with 7-Zip as well, which shares no code with these tools (`7zz` 26 on `PATH`):

```sh
DMG_UNIT=/path/to/unit/package uv run --group dev pytest tests/test_dmg_tools_recipe.py
```

## Licenses

`hfsplus` and `dmg` are GPL-3.0. `mkfs.hfsplus` is under the Apple Public Source License
2.0, a separate program. Both licenses oblige whoever distributes the programs to supply
the source, so `share/source` has all of it and `share/licenses` every license text. Do
not publish the programs without those two directories. The DMGs that the tools make are
not covered by these licenses.

```sh
gh workflow run forge-dispatch.yml --repo zackees/soldr-toolchain --ref main \
  -f tool=libdmg-hfsplus -f version=20261207-fa1f1561 -f shape=linux-x64-gnu -f recipe_ref=main
```

Catalogue: `libdmg-hfsplus/20261207-fa1f1561/linux-x64-gnu/bundle.tar.zst`.
