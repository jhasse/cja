"""Tests for $<TARGET_FILE:...> and $<TARGET_FILE_DIR:...> in what targets are
built with."""

import platform
import re
from pathlib import Path

import pytest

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


def test_compile_definitions(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """They're evaluated once all targets are known, also those that a library
    passes on to the targets using it."""
    ninja = _configure(
        tmp_path,
        "add_executable(tool main.c)\n"
        "add_executable(imported IMPORTED)\n"
        'set_target_properties(imported PROPERTIES IMPORTED_LOCATION "/opt/imported")\n'
        "add_library(lib STATIC lib.c)\n"
        "target_compile_definitions(lib\n"
        '    PRIVATE OWN="$<TARGET_FILE:tool>"\n'
        '    INTERFACE USED="$<TARGET_FILE:lib>"\n'
        '    PUBLIC -DBOTH="$<TARGET_FILE:imported>")\n'
        "add_executable(app main.c)\n"
        "target_link_libraries(app PRIVATE lib)\n"
        "target_compile_definitions(app PRIVATE\n"
        '    "$<JOIN:FIRST=$<TARGET_FILE:tool>;SECOND,;>")\n',
    )

    build = (tmp_path / "build").as_posix()
    tool = f'\\"{build}/tool{EXE_EXT}\\"'
    lib_flags = _flags(ninja, "$builddir/lib_lib.o", "cflags")
    assert f"-DOWN={tool}" in lib_flags
    assert '-DBOTH=\\"/opt/imported\\"' in lib_flags
    assert "-DUSED" not in lib_flags
    app_flags = _flags(ninja, "$builddir/app_main.o", "cflags")
    assert f'-DUSED=\\"{build}/liblib{LIB_EXT}\\"' in app_flags
    assert '-DBOTH=\\"/opt/imported\\"' in app_flags
    assert "-DOWN" not in app_flags
    # A generator expression may stand for several definitions.
    assert f"-DFIRST={build}/tool{EXE_EXT} -DSECOND" in app_flags
    assert "not yet supported" not in capsys.readouterr().err


def test_include_and_link_directories(tmp_path: Path) -> None:
    ninja = _configure(
        tmp_path,
        "add_library(generated STATIC lib.c)\n"
        "set_target_properties(generated PROPERTIES ARCHIVE_OUTPUT_DIRECTORY gen)\n"
        "add_library(lib STATIC lib.c)\n"
        "target_include_directories(lib PUBLIC $<TARGET_FILE_DIR:generated>)\n"
        "target_link_directories(lib INTERFACE $<TARGET_FILE_DIR:generated>/sub)\n"
        "add_executable(app main.c)\n"
        "target_link_libraries(app PRIVATE lib)\n",
    )

    assert "-Ibuild/gen" in _flags(ninja, "$builddir/lib_lib.o", "cflags")
    assert "-Ibuild/gen" in _flags(ninja, "$builddir/app_main.o", "cflags")
    assert "-Lbuild/gen/sub" in _flags(ninja, f"$builddir/app{EXE_EXT}", "libs")


def test_link_libraries(tmp_path: Path) -> None:
    """Like in CMake, the file of a target among the link libraries is built
    before linking, also when it's what a library passes on."""
    ninja = _configure(
        tmp_path,
        "add_library(lib STATIC lib.c)\n"
        "set_target_properties(lib PROPERTIES ARCHIVE_OUTPUT_DIRECTORY libs)\n"
        "add_library(wrapper INTERFACE)\n"
        "target_link_libraries(wrapper INTERFACE $<TARGET_FILE:lib>)\n"
        "add_executable(app main.c)\n"
        "target_link_libraries(app PRIVATE $<TARGET_FILE:lib>)\n"
        "add_executable(user main.c)\n"
        "target_link_libraries(user PRIVATE wrapper)\n",
    )

    archive = f"$builddir/libs/liblib{LIB_EXT}"
    assert archive in _edge(ninja, f"$builddir/app{EXE_EXT}").split(" || ")[0]
    assert archive in _edge(ninja, f"$builddir/user{EXE_EXT}").split(" || ")[0]


def test_library_alias(tmp_path: Path) -> None:
    """An alias of a library stands for its file and directory too: in what
    targets are built with, in custom commands and their DEPENDS, and in
    tests."""
    ninja = _configure(
        tmp_path,
        "enable_testing()\n"
        "add_library(lib STATIC lib.c)\n"
        "set_target_properties(lib PROPERTIES ARCHIVE_OUTPUT_DIRECTORY libs)\n"
        "add_library(ns::lib ALIAS lib)\n"
        "add_custom_command(OUTPUT out.txt\n"
        "    COMMAND ${CMAKE_COMMAND} -E echo $<TARGET_FILE:ns::lib>\n"
        "        $<TARGET_FILE_DIR:ns::lib>\n"
        "    DEPENDS ns::lib VERBATIM)\n"
        "add_custom_target(out ALL DEPENDS out.txt)\n"
        "add_executable(app main.c)\n"
        'target_compile_definitions(app PRIVATE LIB="$<TARGET_FILE:ns::lib>")\n'
        "add_test(NAME t COMMAND ${CMAKE_COMMAND} -E echo $<TARGET_FILE:ns::lib>)\n",
    )

    libs = (tmp_path / "build" / "libs").as_posix()
    archive = f"{libs}/liblib{LIB_EXT}"
    assert _edge(ninja, "$builddir/out.txt").endswith(f": custom_command $builddir/libs/liblib{LIB_EXT}")
    assert f"echo {archive} {libs}" in _flags(ninja, "$builddir/out.txt", "cmd")
    assert f'-DLIB=\\"{archive}\\"' in _flags(ninja, "$builddir/app_main.o", "cflags")
    assert _flags(ninja, "test_t", "cmd").endswith(f"echo {archive}")


def test_other_target_expressions(tmp_path: Path) -> None:
    """They're evaluated once all targets are known, like in CMake: a target
    that's added later exists."""
    ninja = _configure(
        tmp_path,
        "add_executable(app main.c)\n"
        "target_compile_definitions(app PRIVATE\n"
        "    LATER=$<TARGET_EXISTS:later> NOPE=$<TARGET_EXISTS:nope>\n"
        '    NAME="$<TARGET_FILE_NAME:later>" BASE=$<TARGET_FILE_BASE_NAME:later>)\n'
        "add_custom_command(OUTPUT out.txt\n"
        "    COMMAND ${CMAKE_COMMAND} -E echo $<TARGET_LINKER_FILE:later> VERBATIM)\n"
        "add_custom_target(out ALL DEPENDS out.txt)\n"
        "add_library(later STATIC lib.c)\n",
    )

    cflags = _flags(ninja, "$builddir/app_main.o", "cflags")
    assert "-DLATER=1 -DNOPE=0" in cflags
    assert f'-DNAME=\\"liblater{LIB_EXT}\\" -DBASE=later' in cflags
    archive = f"$builddir/liblater{LIB_EXT}"
    assert _edge(ninja, "$builddir/out.txt").endswith(f"|| {archive}")
