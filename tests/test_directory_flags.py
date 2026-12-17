"""Tests for CMAKE_<LANG>_FLAGS and the linker flags of subdirectories."""

import subprocess
from pathlib import Path, PurePath

import pytest

from cja.generator import configure


def _write(root: Path, files: dict[str, str]) -> None:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)


def _configure(root: Path, build_type: str = "Debug") -> None:
    configure(root, "build", variables={"CMAKE_BUILD_TYPE": build_type}, strict=True)


def _command(root: Path, output: str, link: bool = False) -> str:
    """The command that compiles or links the only file with that in its name."""
    commands = subprocess.check_output(
        ["ninja", "-t", "commands"], cwd=root, text=True
    ).splitlines()
    matching = [
        command
        for command in commands
        if " -o " in command  # not the ones of the archiver
        and (" -c " not in command) == link
        and output in PurePath(command.split(" -o ")[1].split()[0]).name
    ]
    assert len(matching) == 1, (output, commands)
    return matching[0]


def test_compile_flags_of_a_subdirectory(tmp_path: Path) -> None:
    """Like in CMake, what a subdirectory adds to the flags is only for its own
    targets and the ones of its subdirectories."""
    _write(
        tmp_path,
        {
            "CMakeLists.txt": "cmake_minimum_required(VERSION 3.20)\n"
            "project(directory_flags C CXX)\n"
            'string(APPEND CMAKE_C_FLAGS " -DTOP")\n'
            "add_subdirectory(sub)\n"
            "add_subdirectory(sibling)\n"
            "add_executable(main main.c)\n",
            "main.c": "int main(void) { return 0; }\n",
            "sub/CMakeLists.txt": 'set(CMAKE_C_FLAGS "${CMAKE_C_FLAGS} -DSUB")\n'
            'set(CMAKE_C_FLAGS_RELEASE "${CMAKE_C_FLAGS_RELEASE} -ffast-math")\n'
            'set(CMAKE_C_FLAGS_DEBUG "${CMAKE_C_FLAGS_DEBUG} -DONLY_DEBUG")\n'
            'set(CMAKE_CXX_FLAGS "-DSUB_CXX")\n'
            "add_library(sub STATIC sub.c subcxx.cpp)\n"
            "target_compile_options(sub PRIVATE -fno-fast-math)\n"
            "add_subdirectory(nested)\n",
            "sub/sub.c": "int sub(void) { return 0; }\n",
            "sub/subcxx.cpp": "int subcxx() { return 0; }\n",
            "sub/nested/CMakeLists.txt": "add_library(nested STATIC nested.c)\n",
            "sub/nested/nested.c": "int nested(void) { return 0; }\n",
            "sibling/CMakeLists.txt": "add_library(sibling STATIC sibling.c)\n",
            "sibling/sibling.c": "int sibling(void) { return 0; }\n",
        },
    )

    _configure(tmp_path, "Release")

    sub = _command(tmp_path, "sub_sub.o").split()
    # The options of the target come last, so that they can override the flags.
    flags = ["-O3", "-DTOP", "-DSUB", "-ffast-math", "-fno-fast-math"]
    assert [flag for flag in sub if flag in flags] == flags
    assert "-DONLY_DEBUG" not in sub
    assert "-DSUB_CXX" not in sub
    subcxx = _command(tmp_path, "sub_subcxx.o").split()
    assert "-DSUB_CXX" in subcxx
    assert "-ffast-math" not in subcxx
    nested = _command(tmp_path, "nested_nested.o").split()
    assert {"-DTOP", "-DSUB", "-ffast-math"} <= set(nested)
    for output in ("sibling_sibling.o", "main_main.o"):
        other = _command(tmp_path, output).split()
        assert "-DTOP" in other
        assert "-DSUB" not in other
        assert "-ffast-math" not in other


def test_directories_with_the_same_flags_share_rules(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "CMakeLists.txt": "cmake_minimum_required(VERSION 3.20)\n"
            "project(directory_flags C)\n"
            'set(CMAKE_C_FLAGS "-DTOP")\n'
            "add_subdirectory(a)\n"
            "add_subdirectory(b)\n"
            "add_subdirectory(c)\n"
            "add_executable(main main.c)\n",
            "main.c": "int main(void) { return 0; }\n",
            "a/CMakeLists.txt": "add_library(a STATIC a.c)\n",
            "a/a.c": "int a(void) { return 0; }\n",
            "b/CMakeLists.txt": 'set(CMAKE_C_FLAGS "-DOTHER")\nadd_library(b STATIC b.c)\n',
            "b/b.c": "int b(void) { return 0; }\n",
            "c/CMakeLists.txt": 'set(CMAKE_C_FLAGS "-DOTHER")\nadd_library(c STATIC c.c)\n',
            "c/c.c": "int c(void) { return 0; }\n",
        },
    )

    _configure(tmp_path)

    lines = (tmp_path / "build.ninja").read_text().splitlines()
    rules = [line for line in lines if line.startswith("rule cc")]
    assert rules == ["rule cc", "rule cc_1"]


def test_flags_at_the_end_of_the_directory(tmp_path: Path) -> None:
    """Like in CMake, the targets of a directory get the flags that it ends with,
    also if they're set after the target, but not what the directory above sets
    after add_subdirectory()."""
    _write(
        tmp_path,
        {
            "CMakeLists.txt": "cmake_minimum_required(VERSION 3.20)\n"
            "project(directory_flags C)\n"
            'set(CMAKE_C_FLAGS "-DBEFORE")\n'
            "add_subdirectory(sub)\n"
            'string(APPEND CMAKE_C_FLAGS " -DAFTER")\n'
            "add_executable(main main.c)\n"
            'string(APPEND CMAKE_C_FLAGS " -DEND")\n',
            "main.c": "int main(void) { return 0; }\n",
            "sub/CMakeLists.txt": "add_library(sub STATIC sub.c)\n"
            'string(APPEND CMAKE_C_FLAGS " -DSUB_END")\n'
            'set(CMAKE_C_FLAGS "${CMAKE_C_FLAGS} -DTO_PARENT" PARENT_SCOPE)\n'
            "return()\n"
            'string(APPEND CMAKE_C_FLAGS " -DUNREACHABLE")\n',
            "sub/sub.c": "int sub(void) { return 0; }\n",
        },
    )

    _configure(tmp_path)

    def defines(output: str) -> list[str]:
        return [a for a in _command(tmp_path, output).split() if a.startswith("-D")]

    assert defines("sub_sub.o") == ["-DBEFORE", "-DSUB_END"]
    assert defines("main_main.o") == [
        "-DBEFORE",
        "-DSUB_END",
        "-DTO_PARENT",
        "-DAFTER",
        "-DEND",
    ]


def test_cached_flags_set_after_the_subdirectory(tmp_path: Path) -> None:
    """Like in CMake, a cache entry is for all directories whenever it's set,
    unless they have a normal variable of the same name."""
    _write(
        tmp_path,
        {
            "CMakeLists.txt": "cmake_minimum_required(VERSION 3.20)\n"
            "project(directory_flags C)\n"
            "add_subdirectory(cached)\n"
            "add_subdirectory(normal)\n"
            'set(CMAKE_C_FLAGS "-DCACHED" CACHE STRING "" FORCE)\n',
            "cached/CMakeLists.txt": "add_library(cached STATIC cached.c)\n",
            "cached/cached.c": "int cached(void) { return 0; }\n",
            "normal/CMakeLists.txt": 'set(CMAKE_C_FLAGS "-DNORMAL")\n'
            "add_library(normal STATIC normal.c)\n",
            "normal/normal.c": "int normal(void) { return 0; }\n",
        },
    )

    _configure(tmp_path)

    assert "-DCACHED" in _command(tmp_path, "cached_cached.o")
    normal = _command(tmp_path, "normal_normal.o")
    assert "-DNORMAL" in normal
    assert "-DCACHED" not in normal


def test_link_flags_of_a_subdirectory(tmp_path: Path) -> None:
    """Like in CMake, a target is linked with the flags of its directory: the ones
    of the language and the ones of the linker."""
    targets = (
        "add_executable({0}_exe main.c)\n"
        "add_library({0}_shared SHARED lib.c)\n"
        "add_library({0}_module MODULE lib.c)\n"
    )
    sources = {
        "main.c": "int main(void) { return 0; }\n",
        "lib.c": "int lib(void) { return 0; }\n",
    }
    _write(
        tmp_path,
        {
            "CMakeLists.txt": "cmake_minimum_required(VERSION 3.20)\n"
            "project(directory_flags C)\n"
            "foreach(kind EXE SHARED MODULE)\n"
            '  set(CMAKE_${kind}_LINKER_FLAGS "-DTOP_${kind}")\n'
            "endforeach()\n"
            "add_subdirectory(sub)\n" + targets.format("top"),
            "sub/CMakeLists.txt": 'set(CMAKE_C_FLAGS "-DSUB_LANG")\n'
            "foreach(kind EXE SHARED MODULE)\n"
            '  string(APPEND CMAKE_${kind}_LINKER_FLAGS " -DSUB_${kind}")\n'
            '  set(CMAKE_${kind}_LINKER_FLAGS_DEBUG "-DSUB_${kind}_DEBUG")\n'
            "endforeach()\n" + targets.format("sub"),
            **sources,
            **{f"sub/{name}": content for name, content in sources.items()},
        },
    )

    _configure(tmp_path)

    for name, kind in (("exe", "EXE"), ("shared", "SHARED"), ("module", "MODULE")):
        for directory, flags in (
            ("top", [f"-DTOP_{kind}"]),
            ("sub", ["-DSUB_LANG", f"-DTOP_{kind}", f"-DSUB_{kind}", f"-DSUB_{kind}_DEBUG"]),
        ):
            command = _command(tmp_path, f"{directory}_{name}", link=True)
            assert [a for a in command.split() if a.startswith("-D")] == flags


def test_precompiled_header_of_a_subdirectory(tmp_path: Path) -> None:
    """A precompiled header needs the same flags as the sources that use it."""
    _write(
        tmp_path,
        {
            "CMakeLists.txt": "cmake_minimum_required(VERSION 3.20)\n"
            "project(directory_flags CXX)\n"
            "add_subdirectory(sub)\n",
            "sub/CMakeLists.txt": 'set(CMAKE_CXX_FLAGS "-DSUB")\n'
            "add_library(sub STATIC sub.cpp)\n"
            "target_precompile_headers(sub PRIVATE <cstddef>)\n",
            "sub/sub.cpp": "int sub() { return SUB; }\n",
        },
    )

    _configure(tmp_path)

    assert "-DSUB" in _command(tmp_path, "cmake_pch.hxx.gch").split()
    assert "-DSUB" in _command(tmp_path, "sub_sub.o").split()
    subprocess.run(["ninja"], cwd=tmp_path, check=True, capture_output=True)


def test_flags_of_fetched_content(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "project/CMakeLists.txt": "cmake_minimum_required(VERSION 3.20)\n"
            "project(directory_flags C)\n"
            "include(FetchContent)\n"
            f'FetchContent_Declare(dep SOURCE_DIR "{(tmp_path / "dep").as_posix()}")\n'
            "FetchContent_MakeAvailable(dep)\n"
            "add_executable(main main.c)\n",
            "project/main.c": "int main(void) { return 0; }\n",
            "dep/CMakeLists.txt": 'set(CMAKE_C_FLAGS "-DDEP")\nadd_library(dep STATIC dep.c)\n',
            "dep/dep.c": "int dep(void) { return 0; }\n",
        },
    )

    _configure(tmp_path / "project")

    assert "-DDEP" in _command(tmp_path / "project", "dep_dep.o").split()
    assert "-DDEP" not in _command(tmp_path / "project", "main_main.o").split()


@pytest.mark.parametrize("flags", ["", "-DSAME"])
def test_no_additional_rules_for_the_same_flags(tmp_path: Path, flags: str) -> None:
    _write(
        tmp_path,
        {
            "CMakeLists.txt": "cmake_minimum_required(VERSION 3.20)\n"
            "project(directory_flags C)\n"
            f'set(CMAKE_C_FLAGS "{flags}")\n'
            "add_subdirectory(sub)\n",
            "sub/CMakeLists.txt": "add_library(sub STATIC sub.c)\n",
            "sub/sub.c": "int sub(void) { return 0; }\n",
        },
    )

    _configure(tmp_path)

    ninja = (tmp_path / "build.ninja").read_text()
    assert "rule cc\n" in ninja
    assert "rule cc_1\n" not in ninja
