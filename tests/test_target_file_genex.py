"""Tests for $<TARGET_FILE:...> and $<TARGET_FILE_DIR:...> in what targets are
built with."""

import platform
import re
from pathlib import Path

from cja.generator import configure

EXE_EXT = ".exe" if platform.system() == "Windows" else ""
LIB_EXT = ".lib" if platform.system() == "Windows" else ".a"


def _configure(root: Path, body: str) -> str:
    """The build.ninja of a project, with unwrapped lines."""
    (root / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\nproject(TargetFileTest C)\n" + body
    )
    (root / "main.c").write_text("int main(void) { return 0; }\n")
    (root / "lib.c").write_text("int f(void) { return 0; }\n")
    configure(root, "build", strict=True, quiet=True)
    return re.sub(r"\$\n\s*", "", (root / "build.ninja").read_text())


def _edge(ninja: str, output: str) -> str:
    """The build statement of an output."""
    return next(line for line in ninja.splitlines() if line.startswith(f"build {output}:"))


def _flags(ninja: str, output: str, variable: str) -> str:
    """A variable of the build statement of an output."""
    lines = ninja.splitlines()
    index = lines.index(_edge(ninja, output))
    for line in lines[index + 1 :]:
        if not line.startswith("  "):
            break
        if line.startswith(f"  {variable} = "):
            return line.removeprefix(f"  {variable} = ")
    return ""


def test_compile_options(tmp_path: Path) -> None:
    """Like in CMake, they're the absolute paths of the target's file and
    directory, also of the target being built and through an alias."""
    ninja = _configure(
        tmp_path,
        "add_executable(tool main.c)\n"
        "add_executable(ns::tool ALIAS tool)\n"
        "add_library(lib STATIC lib.c)\n"
        "set_target_properties(lib PROPERTIES ARCHIVE_OUTPUT_DIRECTORY libs)\n"
        'add_compile_options(-DDIRECTORY="$<TARGET_FILE:tool>")\n'
        "add_executable(app main.c)\n"
        "target_compile_options(app PRIVATE\n"
        '    -DALIAS="$<TARGET_FILE:ns::tool>" -DSELF="$<TARGET_FILE:app>"\n'
        '    -DLIB_DIR="$<TARGET_FILE_DIR:lib>"\n'
        '    $<$<COMPILE_LANGUAGE:C>:-DC_ONLY="$<TARGET_FILE:tool>">)\n',
    )

    build = (tmp_path / "build").as_posix()
    cflags = _flags(ninja, "$builddir/app_main.o", "cflags")
    assert f'-DDIRECTORY=\\"{build}/tool{EXE_EXT}\\"' in cflags
    assert f'-DALIAS=\\"{build}/tool{EXE_EXT}\\"' in cflags
    assert f'-DSELF=\\"{build}/app{EXE_EXT}\\"' in cflags
    assert f'-DLIB_DIR=\\"{build}/libs\\"' in cflags
    assert f'-DC_ONLY=\\"{build}/tool{EXE_EXT}\\"' in cflags
    # Like in CMake, the objects don't wait for the target.
    assert "tool" not in _edge(ninja, "$builddir/app_main.o")


def test_link_options(tmp_path: Path) -> None:
    ninja = _configure(
        tmp_path,
        "add_library(lib STATIC lib.c)\n"
        "add_executable(app main.c)\n"
        "target_link_options(app PRIVATE -Wl,--version-script=$<TARGET_FILE_DIR:lib>/x)\n",
    )

    libs = _flags(ninja, f"$builddir/app{EXE_EXT}", "libs")
    assert f"-Wl,--version-script={(tmp_path / 'build').as_posix()}/x" in libs
