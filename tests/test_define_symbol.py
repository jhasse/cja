"""Tests for the symbol that's defined for the sources of a library that
exports symbols."""

import re
from pathlib import Path

from cja import configure


def _definitions(ninja: str, obj: str) -> list[str]:
    """The definitions that an object is compiled with."""
    edge = re.search(
        rf"^build \$builddir/{re.escape(obj)}: .*\n((?:  .*\n)*)", ninja, re.MULTILINE
    )
    assert edge, f"no edge for {obj}"
    cflags = re.search(r"^  cflags = (.*)$", edge.group(1), re.MULTILINE)
    flags = cflags.group(1).split() if cflags else []
    return [flag for flag in flags if flag.startswith("-D")]


def test_define_symbol(tmp_path: Path) -> None:
    """Like in CMake, the sources of a shared or module library are compiled
    with <target>_EXPORTS, or with its DEFINE_SYMBOL, so that its headers know
    whether to export or to import."""
    (tmp_path / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\n"
        "project(demo C)\n"
        "add_library(shared SHARED f.c)\n"
        "add_library(module MODULE f.c)\n"
        "add_library(static STATIC f.c)\n"
        "add_library(objects OBJECT f.c)\n"
        # Like in CMake, a name that can be defined
        "add_library(my-lib.2 SHARED f.c)\n"
        "add_library(custom SHARED f.c)\n"
        "set_target_properties(custom PROPERTIES DEFINE_SYMBOL BUILDING_CUSTOM)\n"
        'add_library(none SHARED f.c)\n'
        'set_target_properties(none PROPERTIES DEFINE_SYMBOL "")\n'
        "add_library(twice SHARED f.c)\n"
        "target_compile_definitions(twice PRIVATE twice_EXPORTS OTHER)\n"
    )
    configure(tmp_path, "build", strict=True, quiet=True)
    ninja = re.sub(r" \$\n +", " ", (tmp_path / "build.ninja").read_text())

    assert _definitions(ninja, "shared_f.o") == ["-Dshared_EXPORTS"]
    assert _definitions(ninja, "module_f.o") == ["-Dmodule_EXPORTS"]
    assert _definitions(ninja, "static_f.o") == []
    assert _definitions(ninja, "objects_f.o") == []
    assert _definitions(ninja, "my-lib.2_f.o") == ["-Dmy_lib_2_EXPORTS"]
    assert _definitions(ninja, "custom_f.o") == ["-DBUILDING_CUSTOM"]
    assert _definitions(ninja, "none_f.o") == []
    assert _definitions(ninja, "twice_f.o") == ["-Dtwice_EXPORTS", "-DOTHER"]
