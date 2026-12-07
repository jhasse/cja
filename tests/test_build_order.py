"""Tests for compiling the sources of a target after what they may need."""

import platform
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from cja.generator import configure

EXE_EXT = ".exe" if platform.system() == "Windows" else ""


def _order_only(ninja_file: Path) -> dict[str, list[str]]:
    """The order-only dependencies of the build statements, by their first
    output."""
    ninja = re.sub(r"\$\n\s*", "", ninja_file.read_text())
    edges: dict[str, list[str]] = {}
    for line in ninja.splitlines():
        match = re.match(r"build (\S+)[^:]*:[^|]*(?:\|\| (.*))?$", line)
        if match:
            edges[match.group(1)] = (match.group(2) or "").split()
    return edges


def _write_project(root: Path) -> None:
    """A generated header of a library, which a library linking it and an
    executable linking that one include."""
    (root / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\n"
        "project(BuildOrder C)\n"
        "add_custom_command(OUTPUT ${CMAKE_CURRENT_BINARY_DIR}/version.h\n"
        "    COMMAND ${CMAKE_COMMAND} -E copy ${CMAKE_CURRENT_SOURCE_DIR}/version.h.in\n"
        "        ${CMAKE_CURRENT_BINARY_DIR}/version.h\n"
        "    DEPENDS version.h.in)\n"
        "add_library(base STATIC base.c)\n"
        "add_library(version STATIC version.c ${CMAKE_CURRENT_BINARY_DIR}/version.h)\n"
        "target_include_directories(version PUBLIC ${CMAKE_CURRENT_BINARY_DIR})\n"
        "target_link_libraries(version PRIVATE base)\n"
        "add_library(ns::version ALIAS version)\n"
        "add_library(mid STATIC mid.c)\n"
        "target_link_libraries(mid PUBLIC ns::version)\n"
        "add_custom_target(prepare COMMAND ${CMAKE_COMMAND} -E echo prepare)\n"
        "add_executable(app main.c)\n"
        "target_link_libraries(app PRIVATE mid)\n"
        "add_dependencies(app prepare)\n"
    )
    (root / "version.h.in").write_text("#define VERSION 3\n")
    (root / "base.c").write_text("int base(void) { return 1; }\n")
    (root / "version.c").write_text(
        '#include "version.h"\nint base(void);\nint version(void) { return VERSION - base(); }\n'
    )
    (root / "mid.c").write_text('#include "version.h"\nint mid(void) { return VERSION; }\n')
    (root / "main.c").write_text(
        '#include "version.h"\n'
        "int version(void);\nint mid(void);\n"
        "int main(void) { return version() + mid() - 2 * VERSION + 1; }\n"
    )


def test_objects_are_compiled_after_what_linked_libraries_generate(
    tmp_path: Path,
) -> None:
    """Like CMake, the objects of a target wait for a phony node that stands
    for the targets it depends on, its generated sources and the nodes of
    the libraries it links."""
    _write_project(tmp_path)

    configure(tmp_path, "build", strict=True, quiet=True)

    edges = _order_only(tmp_path / "build.ninja")
    version = "$builddir/CMakeFiles/version.order"
    mid = "$builddir/CMakeFiles/mid.order"
    app = "$builddir/CMakeFiles/app.order"
    assert edges[version] == ["$builddir/version.h"]
    # Through the alias
    assert edges[mid] == [version]
    assert edges[app] == ["prepare", mid]
    assert edges["$builddir/version_version.o"] == [version]
    assert edges["$builddir/mid_mid.o"] == [mid]
    assert edges["$builddir/app_main.o"] == [app]
    # Not for a target without anything to wait for
    assert "$builddir/CMakeFiles/base.order" not in edges
    assert edges["$builddir/base_base.o"] == []


@pytest.mark.skipif(shutil.which("ninja") is None, reason="ninja is not installed")
def test_build(tmp_path: Path) -> None:
    """A single ninja run builds what includes the generated header, also
    when ninja would compile the sources first otherwise."""
    _write_project(tmp_path)

    configure(tmp_path, "build", quiet=True)
    subprocess.run(["ninja", "build/app" + EXE_EXT], cwd=tmp_path, check=True)
    subprocess.run([str(tmp_path / "build" / f"app{EXE_EXT}")], check=True)
