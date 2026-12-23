"""Tests for COMPILE_WARNING_AS_ERROR and CMAKE_COMPILE_WARNING_AS_ERROR."""

import re
import subprocess
from pathlib import Path

import pytest

from cja.generator import configure


def _cflags(source_dir: Path, output: str) -> list[str]:
    """The flags that an object file or precompiled header is compiled with,
    without the MSVC runtime library that the toolchain adds on Windows."""
    # Undo the wrapping of long lines
    ninja = re.sub(r"\$\n +", "", (source_dir / "build.ninja").read_text())
    edge = re.search(
        rf"^build \S*/{re.escape(output)}: .*\n((?:  .*\n)*)", ninja, re.MULTILINE
    )
    assert edge, f"no build edge for {output}"
    cflags = re.search(r"^  cflags = (.*)$", edge.group(1), re.MULTILINE)
    flags = cflags.group(1).split() if cflags else []
    return [flag for flag in flags if not flag.startswith("-fms-runtime-lib=")]


def _write_project(source_dir: Path, cmake: str, *sources: str) -> None:
    (source_dir / "CMakeLists.txt").write_text(
        f"cmake_minimum_required(VERSION 3.24)\nproject(test C CXX ASM)\n{cmake}"
    )
    for source in sources:
        (source_dir / source).write_text("")


def test_variable_initializes_the_property(tmp_path: Path) -> None:
    """The variable is about the targets created after it, unless they change
    their property."""
    _write_project(
        tmp_path,
        "add_library(before STATIC a.c)\n"
        "set(CMAKE_COMPILE_WARNING_AS_ERROR ON)\n"
        "add_library(lib STATIC a.c b.cpp c.S)\n"
        "add_executable(app a.c)\n"
        "add_library(off STATIC a.c)\n"
        "set_target_properties(off PROPERTIES COMPILE_WARNING_AS_ERROR OFF)\n"
        "set(CMAKE_COMPILE_WARNING_AS_ERROR OFF)\n"
        "add_library(after STATIC a.c)\n"
        "add_library(on STATIC a.c)\n"
        "set_property(TARGET on PROPERTY COMPILE_WARNING_AS_ERROR ON)\n"
        "get_target_property(value app COMPILE_WARNING_AS_ERROR)\n"
        'if(NOT value STREQUAL "ON")\n'
        '  message(FATAL_ERROR "${value}")\n'
        "endif()\n",
        "a.c",
        "b.cpp",
        "c.S",
    )

    configure(tmp_path, "build", strict=True)

    for output in ("lib_a.o", "lib_b.o", "lib_c.o", "app_a.o", "on_a.o"):
        assert "-Werror" in _cflags(tmp_path, output), output
    for output in ("before_a.o", "off_a.o", "after_a.o"):
        assert "-Werror" not in _cflags(tmp_path, output), output


def test_variable_from_the_command_line(tmp_path: Path) -> None:
    _write_project(tmp_path, "add_library(lib STATIC a.c)\n", "a.c")

    configure(tmp_path, "build", variables={"CMAKE_COMPILE_WARNING_AS_ERROR": "ON"})

    assert _cflags(tmp_path, "lib_a.o") == ["-Werror"]


@pytest.mark.parametrize(
    ("value", "enabled"),
    [
        ("1", True),
        ("yes", True),
        ("", False),
        ("NO", False),
        ("2", False),
        ("foo", False),
        ("$<BOOL:1>", False),
    ],
)
def test_only_true_constants_enable_it(
    tmp_path: Path, value: str, enabled: bool
) -> None:
    """Like in CMake, which doesn't evaluate generator expressions here."""
    _write_project(
        tmp_path,
        "add_library(lib STATIC a.c)\n"
        "set_target_properties(lib PROPERTIES\n"
        f'  COMPILE_WARNING_AS_ERROR "{value}")\n',
        "a.c",
    )

    configure(tmp_path, "build")

    assert ("-Werror" in _cflags(tmp_path, "lib_a.o")) == enabled


def test_flag_comes_after_the_options_of_the_target(tmp_path: Path) -> None:
    """Like in CMake, also after the ones of what it links, but before the ones
    of a source."""
    _write_project(
        tmp_path,
        "set(CMAKE_COMPILE_WARNING_AS_ERROR ON)\n"
        "add_library(dep INTERFACE)\n"
        "target_compile_options(dep INTERFACE -Wextra)\n"
        "add_library(lib STATIC a.c b.c)\n"
        "target_compile_options(lib PRIVATE -Werror -Wno-error)\n"
        "target_link_libraries(lib PRIVATE dep)\n"
        "set_source_files_properties(b.c PROPERTIES COMPILE_OPTIONS -Wno-error)\n",
        "a.c",
        "b.c",
    )

    configure(tmp_path, "build")

    flags = ["-Werror", "-Wno-error", "-Wextra", "-Werror"]
    assert _cflags(tmp_path, "lib_a.o") == flags
    assert _cflags(tmp_path, "lib_b.o") == [*flags, "-Wno-error"]


def test_not_passed_on_to_what_links_the_target(tmp_path: Path) -> None:
    _write_project(
        tmp_path,
        "add_library(lib STATIC a.c)\n"
        "set_target_properties(lib PROPERTIES COMPILE_WARNING_AS_ERROR ON)\n"
        "add_executable(app a.c)\n"
        "target_link_libraries(app PRIVATE lib)\n",
        "a.c",
    )

    configure(tmp_path, "build")

    assert "-Werror" in _cflags(tmp_path, "lib_a.o")
    assert "-Werror" not in _cflags(tmp_path, "app_a.o")


def test_precompiled_header(tmp_path: Path) -> None:
    _write_project(
        tmp_path,
        "set(CMAKE_COMPILE_WARNING_AS_ERROR ON)\n"
        "add_library(lib STATIC a.c)\n"
        "target_precompile_headers(lib PRIVATE <stdio.h>)\n",
        "a.c",
    )

    configure(tmp_path, "build")

    assert "-Werror" in _cflags(tmp_path, "cmake_pch.h.gch")


@pytest.mark.parametrize("enabled", ["ON", "OFF"])
def test_warnings_fail_the_build(tmp_path: Path, enabled: str) -> None:
    """Only those of the targets: like in CMake, the checks when configuring
    ignore the variable."""
    _write_project(
        tmp_path,
        f"set(CMAKE_COMPILE_WARNING_AS_ERROR {enabled})\n"
        "include(CheckCSourceCompiles)\n"
        'check_c_source_compiles("#warning check\\nint main(void) { return 0; }" OK)\n'
        "if(NOT OK)\n"
        '  message(FATAL_ERROR "The check failed")\n'
        "endif()\n"
        "add_library(lib STATIC a.c)\n",
    )
    (tmp_path / "a.c").write_text("#warning from a.c\nint a(void) { return 0; }\n")

    configure(tmp_path, "build")
    result = subprocess.run(
        ["ninja"], cwd=tmp_path, capture_output=True, text=True, check=False
    )

    assert "from a.c" in result.stdout
    assert (result.returncode != 0) == (enabled == "ON"), result.stdout
