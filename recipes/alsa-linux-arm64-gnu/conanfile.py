"""glibc-2.17 ALSA (alsa-lib) syslib for the managed GNU/Linux sysroot."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

from conan import ConanFile
from conan.errors import ConanInvalidConfiguration
from conan.tools.files import copy


def _load_helper():
    recipe_dir = Path(__file__).resolve().parent
    for candidate in (recipe_dir, recipe_dir.parent):
        path = candidate / "_alsa.py"
        if path.is_file():
            spec = importlib.util.spec_from_file_location("soldr_recipe__alsa", path)
            module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = module
            spec.loader.exec_module(module)
            return module
    raise ImportError("_alsa.py was not exported beside the recipe")


helper = _load_helper()


class AlsaLinuxArm64(ConanFile):
    name = "alsa-linux-arm64-gnu"
    description = "glibc-2.17 ALSA (libasound.so.2) headers, shared library, and pkg-config for linux-arm64-gnu"
    license = "LGPL-2.1-or-later"
    package_type = "shared-library"
    no_copy_source = True
    settings = "os", "arch"
    SHAPE = "linux-arm64-gnu"

    def export(self):
        copy(
            self,
            "_alsa.py",
            src=Path(__file__).resolve().parent.parent.as_posix(),
            dst=self.export_folder,
        )

    def validate(self):
        if str(self.version) not in helper.PINNED_VERSIONS:
            raise ConanInvalidConfiguration(
                f"unsupported version {self.version}; supported: {helper.PINNED_VERSIONS}"
            )

    def build(self):
        helper.build_bundle(
            version=str(self.version),
            shape=self.SHAPE,
            build_folder=Path(self.build_folder),
            output=self.output,
        )

    def package(self):
        copy(
            self,
            "*",
            src=Path(self.build_folder, "package").as_posix(),
            dst=self.package_folder,
            symlinks=True,
        )
        copy(self, "meta.json", src=self.build_folder, dst=self.package_folder)
