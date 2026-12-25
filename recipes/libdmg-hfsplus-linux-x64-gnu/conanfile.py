"""mkfs.hfsplus, hfsplus and dmg for Linux x64 hosts (#253)."""
from __future__ import annotations
import importlib.util
import sys
from pathlib import Path
from conan import ConanFile
from conan.errors import ConanInvalidConfiguration
from conan.tools.files import copy

_HERE = Path(__file__).resolve().parent


def _load(name):
    """Load a helper exported beside this file, or one directory up in the repository."""
    path = next(p for p in (_HERE / f"{name}.py", _HERE.parent / f"{name}.py") if p.is_file())
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


_load("_linux_tool")  # _dmg_tools imports it by this name
helper = _load("_dmg_tools")


class DmgToolsLinuxX64Gnu(ConanFile):
    name = "libdmg-hfsplus-linux-x64-gnu"
    description = "mkfs.hfsplus, hfsplus and dmg: make a macOS disk image on Linux without root"
    license = "GPL-3.0-only AND APSL-2.0 AND Zlib AND bzip2-1.0.6 AND 0BSD AND BSD-3-Clause"
    package_type = "application"
    settings = "os", "arch"
    no_copy_source = True

    def export(self):
        for filename in ("_dmg_tools.py", "_linux_tool.py"):
            copy(self, filename, src=str(_HERE.parent), dst=self.export_folder)

    def validate(self):
        if str(self.settings.os) != "Linux" or str(self.settings.arch) != "x86_64":
            raise ConanInvalidConfiguration("producer requires Linux x86_64")
        if str(self.version) != helper.VERSION:
            raise ConanInvalidConfiguration("unsupported version; producer is pinned to " + helper.VERSION)

    def build(self):
        helper.build(Path(self.build_folder))

    def package(self):
        copy(self, "*", src=str(Path(self.build_folder) / "package"), dst=self.package_folder)
        copy(self, "meta.json", src=self.build_folder, dst=self.package_folder)
