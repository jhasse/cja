"""Tests for the flags of the project that configure checks are compiled with:
CMAKE_<LANG>_FLAGS and the standard of CMAKE_<LANG>_STANDARD."""

import subprocess
from pathlib import Path

import pytest

from cja import configurator, generator
from cja.generator import (
    BuildContext,
    configure,
    default_std_flags,
    process_commands,
)
from cja.parser import parse


def _make_ctx(tmp_path: Path) -> BuildContext:
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    ctx.c_compiler = "my-cc"
    ctx.cxx_compiler = "my-c++"
    return ctx


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """The commands of the checks, which all succeed without being run."""
    commands: list[list[str]] = []

    def fake_run(
        cmd: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        commands.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(configurator.subprocess, "run", fake_run)
    return commands


def test_default_std_flags() -> None:
    """The standard of CMAKE_<LANG>_STANDARD with the extensions a target has."""
    variables = {"CMAKE_C_STANDARD": "11", "CMAKE_CXX_STANDARD": "17"}
    assert default_std_flags(variables, "C", "c++") == ["-std=gnu11"]
    assert default_std_flags(variables, "CXX", "c++") == ["-std=c++17"]

    variables = {
        "CMAKE_C_STANDARD": "99",
        "CMAKE_C_EXTENSIONS": "OFF",
        "CMAKE_CXX_STANDARD": "20",
        "CMAKE_CXX_EXTENSIONS": "ON",
    }
    assert default_std_flags(variables, "C", "c++") == ["-std=c99"]
    assert default_std_flags(variables, "CXX", "c++") == ["-std=gnu++20"]

    assert default_std_flags({}, "C", "c++") == []
    assert default_std_flags({}, "CXX", "c++") == []
    assert default_std_flags({"CMAKE_CXX_STANDARD": ""}, "CXX", "c++") == []


def test_default_std_flags_without_the_default_of_the_compiler() -> None:
    """Like for a target, the standard the compiler uses anyway isn't passed,
    and no extensions without a standard is the default one without them."""
    variables = {
        "CMAKE_C_STANDARD_DEFAULT": "17",
        "CMAKE_CXX_STANDARD_DEFAULT": "17",
        "CMAKE_C_STANDARD": "17",
        "CMAKE_CXX_STANDARD": "17",
    }
    assert default_std_flags(variables, "C", "c++") == []
    assert default_std_flags(variables, "CXX", "c++") == ["-std=c++17"]

    variables["CMAKE_CXX_EXTENSIONS"] = "ON"
    assert default_std_flags(variables, "CXX", "c++") == []

    variables = {
        "CMAKE_C_STANDARD_DEFAULT": "17",
        "CMAKE_CXX_STANDARD_DEFAULT": "14",
        "CMAKE_C_EXTENSIONS": "OFF",
        "CMAKE_CXX_EXTENSIONS": "OFF",
    }
    assert default_std_flags(variables, "C", "c++") == ["-std=c17"]
    assert default_std_flags(variables, "CXX", "c++") == ["-std=c++14"]


def test_default_std_flags_of_clang_on_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Like for a target, C++11 is C++14 there, which the headers need."""
    monkeypatch.setattr(generator.platform, "system", lambda: "Windows")
    variables = {"CMAKE_CXX_STANDARD": "11"}
    assert default_std_flags(variables, "CXX", "clang++") == ["-std=c++14"]
    assert default_std_flags(variables, "CXX", "g++") == ["-std=c++11"]


def test_source_check_flags(tmp_path: Path, calls: list[list[str]]) -> None:
    """CMAKE_<LANG>_FLAGS come first, the standard after CMAKE_REQUIRED_FLAGS,
    so it's the one of CMAKE_<LANG>_STANDARD that counts, like in CMake."""
    content = (
        'set(CMAKE_C_FLAGS "-DC_FLAG -fno-common")\n'
        'set(CMAKE_CXX_FLAGS "-DCXX_FLAG \\"-DQUOTED=a b\\"")\n'
        "set(CMAKE_C_STANDARD 99)\n"
        "set(CMAKE_CXX_STANDARD 17)\n"
        'set(CMAKE_REQUIRED_FLAGS "-DREQUIRED -std=c++20")\n'
        "set(CMAKE_REQUIRED_DEFINITIONS -DDEFINITION)\n"
        "check_c_source_compiles([==[int main(void) { return 0; }]==] C_OK)\n"
        "check_cxx_source_compiles([==[int main() { return 0; }]==] CXX_OK)\n"
    )
    ctx = _make_ctx(tmp_path)
    process_commands(parse(content), ctx, strict=True)

    assert ctx.variables["C_OK"] == "1"
    assert ctx.variables["CXX_OK"] == "1"
    assert calls[0][:8] == [
        "my-cc",
        "-DC_FLAG",
        "-fno-common",
        "-DREQUIRED",
        "-std=c++20",
        "-std=gnu99",
        "-DDEFINITION",
        "-o",
    ]
    assert calls[1][:8] == [
        "my-c++",
        "-DCXX_FLAG",
        "-DQUOTED=a b",
        "-DREQUIRED",
        "-std=c++20",
        "-std=c++17",
        "-DDEFINITION",
        "-o",
    ]


def test_check_without_flags_of_the_project(
    tmp_path: Path, calls: list[list[str]]
) -> None:
    """Nothing is added without the variables, and the flags of a build type
    aren't passed, like in CMake."""
    content = (
        "set(CMAKE_BUILD_TYPE Debug)\n"
        "set(CMAKE_C_FLAGS_DEBUG -DDEBUG_FLAG)\n"
        "set(CMAKE_CXX_FLAGS_DEBUG -DDEBUG_FLAG)\n"
        "check_c_source_compiles([==[int main(void) { return 0; }]==] C_OK)\n"
        "check_cxx_source_compiles([==[int main() { return 0; }]==] CXX_OK)\n"
    )
    ctx = _make_ctx(tmp_path)
    process_commands(parse(content), ctx, strict=True)

    assert calls[0][:2] == ["my-cc", "-o"]
    assert calls[1][:2] == ["my-c++", "-o"]


@pytest.mark.parametrize(
    ("check", "language"),
    [
        ("check_c_source_runs([==[int main(void) { return 0; }]==] R)", "C"),
        ("check_cxx_source_runs([==[int main() { return 0; }]==] R)", "CXX"),
        ("check_objc_source_compiles([==[int main(void) { return 0; }]==] R)", "C"),
        ("check_objcxx_source_compiles([==[int main() { return 0; }]==] R)", "CXX"),
        ("check_symbol_exists(printf stdio.h R)", "C"),
        ("check_cxx_symbol_exists(printf cstdio R)", "CXX"),
        ("check_function_exists(printf R)", "C"),
        ('check_library_exists(m cos "" R)', "C"),
        ('check_struct_has_member("struct lconv" decimal_point locale.h R)', "C"),
        ("check_struct_has_member(lconv decimal_point clocale R LANGUAGE CXX)", "CXX"),
        ("check_linker_flag(C -Wl,-s R)", "C"),
        ("check_linker_flag(CXX -Wl,-s R)", "CXX"),
        ("check_include_file(stdio.h R)", "C"),
        ('check_include_files("stdio.h;stdlib.h" R)', "C"),
        ("check_include_files(cstdio R LANGUAGE CXX)", "CXX"),
        ("check_c_compiler_flag(-Wall R)", "C"),
        ("check_cxx_compiler_flag(-Wall R)", "CXX"),
    ],
)
def test_every_check_gets_the_flags_of_its_language(
    tmp_path: Path, calls: list[list[str]], check: str, language: str
) -> None:
    """Objective-C(++) is compiled like C(++)."""
    content = (
        "set(CMAKE_C_FLAGS -DC_FLAG)\n"
        "set(CMAKE_CXX_FLAGS -DCXX_FLAG)\n"
        "set(CMAKE_C_STANDARD 11)\n"
        "set(CMAKE_CXX_STANDARD 17)\n"
        f"{check}\n"
    )
    ctx = _make_ctx(tmp_path)
    process_commands(parse(content), ctx)

    assert ctx.variables["R"] == "1"
    assert calls[0][:3] == {
        "C": ["my-cc", "-DC_FLAG", "-std=gnu11"],
        "CXX": ["my-c++", "-DCXX_FLAG", "-std=c++17"],
    }[language]


def test_compiler_flag_check_order(tmp_path: Path, calls: list[list[str]]) -> None:
    """Like in CMake, the checked flag comes after the standard."""
    content = (
        "set(CMAKE_C_FLAGS -DC_FLAG)\n"
        "set(CMAKE_CXX_FLAGS -DCXX_FLAG)\n"
        "set(CMAKE_C_STANDARD 11)\n"
        "set(CMAKE_CXX_STANDARD 17)\n"
        "check_c_compiler_flag(-std=c99 C_OK)\n"
        "check_cxx_compiler_flag(-std=c++20 CXX_OK)\n"
    )
    ctx = _make_ctx(tmp_path)
    process_commands(parse(content), ctx, strict=True)

    assert calls[0][:4] == ["my-cc", "-DC_FLAG", "-std=gnu11", "-std=c99"]
    assert calls[1][:4] == ["my-c++", "-DCXX_FLAG", "-std=c++17", "-std=c++20"]


def test_include_file_check_order(tmp_path: Path, calls: list[list[str]]) -> None:
    """Like in CMake, the flags of check_include_file() come before the
    standard."""
    content = (
        "set(CMAKE_C_FLAGS -DC_FLAG)\n"
        "set(CMAKE_C_STANDARD 11)\n"
        'check_include_file(stdio.h HAVE_STDIO_H "-DOWN -std=c99")\n'
    )
    ctx = _make_ctx(tmp_path)
    process_commands(parse(content), ctx, strict=True)

    assert calls[0][:5] == ["my-cc", "-DC_FLAG", "-DOWN", "-std=c99", "-std=gnu11"]


def test_try_compile_flags(tmp_path: Path, calls: list[list[str]]) -> None:
    (tmp_path / "ok.c").write_text("int main(void) { return 0; }\n")
    (tmp_path / "ok.cpp").write_text("int main() { return 0; }\n")
    content = (
        "set(CMAKE_C_FLAGS -DC_FLAG)\n"
        "set(CMAKE_CXX_FLAGS -DCXX_FLAG)\n"
        "set(CMAKE_C_STANDARD 11)\n"
        "set(CMAKE_CXX_STANDARD 17)\n"
        "set(CMAKE_CXX_EXTENSIONS ON)\n"
        "try_compile(C_OK build SOURCES ok.c)\n"
        "try_compile(CXX_OK build SOURCES ok.cpp)\n"
    )
    ctx = _make_ctx(tmp_path)
    process_commands(parse(content), ctx, strict=True)

    assert ctx.variables["C_OK"] == "TRUE"
    assert ctx.variables["CXX_OK"] == "TRUE"
    assert calls[0][:4] == ["my-cc", "-DC_FLAG", "-std=gnu11", "-c"]
    assert calls[1][:4] == ["my-c++", "-DCXX_FLAG", "-std=gnu++17", "-c"]


def test_checks_see_the_flags(tmp_path: Path) -> None:
    """With the real compilers: only the checks of the language see its flags."""
    source = tmp_path / "ok.c"
    source.write_text("#ifndef C_FLAG\n#error not defined\n#endif\nint x;\n")
    (tmp_path / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.16)\n"
        "project(flags C CXX)\n"
        "check_c_source_compiles([==[\n"
        "#ifndef C_FLAG\n#error not defined\n#endif\n"
        "int main(void) { return 0; }\n"
        "]==] C_SEES_C_FLAG)\n"
        "check_c_source_compiles([==[\n"
        "#ifndef CXX_FLAG\n#error not defined\n#endif\n"
        "int main(void) { return 0; }\n"
        "]==] C_SEES_CXX_FLAG)\n"
        "check_cxx_source_compiles([==[\n"
        "#ifndef CXX_FLAG\n#error not defined\n#endif\n"
        "int main() { return 0; }\n"
        "]==] CXX_SEES_CXX_FLAG)\n"
        "check_cxx_source_compiles([==[\n"
        "#ifndef C_FLAG\n#error not defined\n#endif\n"
        "int main() { return 0; }\n"
        "]==] CXX_SEES_C_FLAG)\n"
        "check_symbol_exists(a_function_of_the_flags stdio.h SYMBOL)\n"
        "check_function_exists(a_function_of_the_flags FUNCTION)\n"
        "check_include_file(stdio.h INCLUDE_FILE)\n"
        "check_c_compiler_flag(-Wall C_COMPILER_FLAG)\n"
        "check_cxx_compiler_flag(-Wall CXX_COMPILER_FLAG)\n"
        "try_compile(TRY_COMPILE ${CMAKE_BINARY_DIR}/try SOURCES"
        " ${CMAKE_SOURCE_DIR}/ok.c)\n"
    )

    ctx = configure(tmp_path, "build", quiet=True)
    assert ctx.variables["C_SEES_C_FLAG"] == ""
    assert ctx.variables["CXX_SEES_CXX_FLAG"] == ""
    assert ctx.variables["SYMBOL"] == ""
    assert ctx.variables["FUNCTION"] == ""
    assert ctx.variables["INCLUDE_FILE"] == "1"
    assert ctx.variables["C_COMPILER_FLAG"] == "1"
    assert ctx.variables["CXX_COMPILER_FLAG"] == "1"
    assert ctx.variables["TRY_COMPILE"] == "FALSE"

    ctx = configure(
        tmp_path,
        "build-flags",
        variables={
            "CMAKE_C_FLAGS": "-DC_FLAG -Da_function_of_the_flags=printf",
            "CMAKE_CXX_FLAGS": "-DCXX_FLAG",
        },
        quiet=True,
    )
    assert ctx.variables["C_SEES_C_FLAG"] == "1"
    assert ctx.variables["C_SEES_CXX_FLAG"] == ""
    assert ctx.variables["CXX_SEES_CXX_FLAG"] == "1"
    assert ctx.variables["CXX_SEES_C_FLAG"] == ""
    assert ctx.variables["SYMBOL"] == "1"
    assert ctx.variables["FUNCTION"] == "1"
    assert ctx.variables["TRY_COMPILE"] == "TRUE"

    # Flags that nothing compiles with
    ctx = configure(
        tmp_path,
        "build-broken",
        variables={
            "CMAKE_C_FLAGS": "-Dint=syntax_error",
            "CMAKE_CXX_FLAGS": "-Dint=syntax_error",
        },
        quiet=True,
    )
    assert ctx.variables["INCLUDE_FILE"] == ""
    assert ctx.variables["C_COMPILER_FLAG"] == ""
    assert ctx.variables["CXX_COMPILER_FLAG"] == ""


def test_checks_use_the_standard(tmp_path: Path) -> None:
    """With the real compilers: a check for the standard, like the one of
    Abseil, passes with the CMAKE_CXX_STANDARD it's given and not with a
    lower one."""
    (tmp_path / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.16)\n"
        "project(standard C CXX)\n"
        "check_cxx_source_compiles([==[\n"
        "#if __cplusplus < 201703L\n"
        '#error "The compiler defaults or is configured for C++ < 17"\n'
        "#endif\n"
        "int main() { return 0; }\n"
        "]==] AT_LEAST_CXX17)\n"
        "check_c_source_compiles([==[\n"
        "#if __STDC_VERSION__ != 199901L\n#error not C99\n#endif\n"
        "int main(void) { return 0; }\n"
        "]==] IS_C99)\n"
    )

    ctx = configure(
        tmp_path,
        "build-17",
        variables={"CMAKE_CXX_STANDARD": "17", "CMAKE_C_STANDARD": "99"},
        quiet=True,
    )
    assert ctx.variables["AT_LEAST_CXX17"] == "1"
    assert ctx.variables["IS_C99"] == "1"

    ctx = configure(
        tmp_path,
        "build-14",
        variables={"CMAKE_CXX_STANDARD": "14", "CMAKE_C_STANDARD": "11"},
        quiet=True,
    )
    assert ctx.variables["AT_LEAST_CXX17"] == ""
    assert ctx.variables["IS_C99"] == ""


def test_standard_set_by_the_project(tmp_path: Path) -> None:
    """With the real compilers: what counts is the standard at the check."""
    (tmp_path / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.16)\n"
        "project(standard CXX)\n"
        "set(CMAKE_CXX_STANDARD 14)\n"
        "check_cxx_source_compiles([==[\n"
        "#if __cplusplus < 201703L\n#error too old\n#endif\n"
        "int main() { return 0; }\n"
        "]==] FIRST)\n"
        "set(CMAKE_CXX_STANDARD 17)\n"
        "check_cxx_source_compiles([==[\n"
        "#if __cplusplus < 201703L\n#error too old\n#endif\n"
        "int main() { return 0; }\n"
        "]==] SECOND)\n"
    )

    ctx = configure(tmp_path, "build", strict=True, quiet=True)
    assert ctx.variables["FIRST"] == ""
    assert ctx.variables["SECOND"] == "1"
