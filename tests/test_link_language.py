"""Tests for the language that targets are linked as."""

import platform
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from cja.generator import configure

EXE_EXT = ".exe" if platform.system() == "Windows" else ""


def test_linked_as_cxx_with_cxx_sources_of_static_libraries(tmp_path: Path) -> None:
    """Like CMake, a target is linked as C++ if a static library that it
    links has C++ sources, also through another one or as objects, but not
    if it's a shared library. LINKER_LANGUAGE decides if it's set."""
    (tmp_path / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.15)\n"
        "project(LinkLanguage C CXX)\n"
        "add_library(cxx_static STATIC lib.cpp)\n"
        "add_library(c_static STATIC lib.c)\n"
        "target_link_libraries(c_static PRIVATE cxx_static)\n"
        "add_library(cxx_shared SHARED lib.cpp)\n"
        "add_library(cxx_objects OBJECT lib.cpp)\n"
        "add_executable(direct main.c)\n"
        "target_link_libraries(direct PRIVATE cxx_static)\n"
        "add_executable(transitive main.c)\n"
        "target_link_libraries(transitive PRIVATE c_static)\n"
        "add_executable(objects main.c $<TARGET_OBJECTS:cxx_objects>)\n"
        "add_executable(shared main.c)\n"
        "target_link_libraries(shared PRIVATE cxx_shared)\n"
        "add_executable(own main.c lib.cpp)\n"
        "add_executable(forced main.c lib.cpp)\n"
        "set_target_properties(forced PROPERTIES LINKER_LANGUAGE C)\n"
        "add_executable(plain main.c)\n"
        "add_library(shared_on_static SHARED lib.c)\n"
        "target_link_libraries(shared_on_static PRIVATE cxx_static)\n"
    )
    for name in ("main.c", "lib.c", "lib.cpp"):
        (tmp_path / name).write_text("int f(void);\n")

    configure(tmp_path, "build", strict=True, quiet=True)

    ninja = re.sub(r"\$\n\s*", "", (tmp_path / "build.ninja").read_text())
    rules = dict(re.findall(r"^build \$builddir/(\S+): (\w+) ", ninja, re.MULTILINE))
    for name in ("direct", "transitive", "objects", "own"):
        assert rules[name + EXE_EXT] == "link_cxx", name
    for name in ("shared", "forced", "plain"):
        assert rules[name + EXE_EXT] == "link", name
    shared_library = next(o for o in rules if o.startswith("libshared_on_static."))
    assert rules[shared_library] == "solink_cxx"


@pytest.mark.skipif(shutil.which("ninja") is None, reason="ninja is not installed")
def test_c_program_with_cxx_static_library(tmp_path: Path) -> None:
    """The C++ runtime that the library needs is linked."""
    (tmp_path / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.15)\n"
        "project(LinkLanguage C CXX)\n"
        "add_library(greeting STATIC greeting.cpp)\n"
        "add_executable(app main.c)\n"
        "target_link_libraries(app PRIVATE greeting)\n"
    )
    (tmp_path / "greeting.cpp").write_text(
        "#include <string>\n"
        'extern "C" int greeting_length(void) {\n'
        '    return static_cast<int>(std::string("hello").size());\n'
        "}\n"
    )
    (tmp_path / "main.c").write_text(
        "int greeting_length(void);\nint main(void) { return greeting_length() - 5; }\n"
    )

    configure(tmp_path, "build", quiet=True)
    subprocess.run(["ninja"], cwd=tmp_path, check=True)
    subprocess.run([str(tmp_path / "build" / f"app{EXE_EXT}")], check=True)
