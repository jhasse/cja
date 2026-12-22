"""Tests for POSITION_INDEPENDENT_CODE, CMAKE_POSITION_INDEPENDENT_CODE,
INTERFACE_POSITION_INDEPENDENT_CODE and check_pie_supported()."""

import platform
import re
import subprocess
from pathlib import Path

import pytest

from cja import configurator
from cja.generator import BuildContext, configure, process_commands
from cja.parser import parse
from cja.utils import (
    UNDEFINED_VAR_SENTINEL,
    pie_link_flags,
    pie_link_options,
    position_independent_flags,
)

NOT_WINDOWS = pytest.mark.skipif(
    platform.system() == "Windows", reason="there are no flags for it on Windows"
)
FLAGS = ("-fPIC", "-fPIE", "-pie", "-no-pie", "-no_pie")
PIE = ["-fPIE", "-pie"]
NO_PIE = ["-no_pie" if platform.system() == "Darwin" else "-no-pie"]
# As if check_pie_supported() was called and found that the linker supports both
SUPPORTED = {
    f"CMAKE_{language}_LINK_{mode}_SUPPORTED": "1"
    for language in ("C", "CXX")
    for mode in ("PIE", "NO_PIE")
}


def _write_project(source_dir: Path, cmake: str) -> None:
    (source_dir / "CMakeLists.txt").write_text(
        f"cmake_minimum_required(VERSION 3.24)\nproject(test C CXX ASM)\n{cmake}"
    )
    (source_dir / "a.c").write_text("int a(void) { return 0; }\n")
    (source_dir / "b.cpp").write_text("int b() { return 0; }\n")
    (source_dir / "c.S").write_text("")
    (source_dir / "main.c").write_text("int main(void) { return 0; }\n")


def _flags(source_dir: Path, output: str, variable: str = "cflags") -> list[str]:
    """The flags about position-independent code of a build edge."""
    # Undo the wrapping of long lines
    ninja = re.sub(r"\$\n +", "", (source_dir / "build.ninja").read_text())
    edge = re.search(
        rf"^build \S*/{re.escape(output)}: .*\n((?:  .*\n)*)", ninja, re.MULTILINE
    )
    assert edge, f"no build edge for {output}"
    value = re.search(rf"^  {variable} = (.*)$", edge.group(1), re.MULTILINE)
    return [f for f in value.group(1).split() if f in FLAGS] if value else []


def _link_flags(source_dir: Path, executable: str) -> list[str]:
    suffix = ".exe" if platform.system() == "Windows" else ""
    return _flags(source_dir, f"{executable}{suffix}", "libs")


@NOT_WINDOWS
def test_variable_initializes_the_property(tmp_path: Path) -> None:
    """The variable is about the targets created after it, but not about
    shared libraries and modules."""
    _write_project(
        tmp_path,
        "add_library(before STATIC a.c)\n"
        "set(CMAKE_POSITION_INDEPENDENT_CODE ON)\n"
        "add_library(lib STATIC a.c b.cpp c.S)\n"
        "add_library(object OBJECT a.c)\n"
        "add_executable(app main.c c.S)\n"
        "set(CMAKE_POSITION_INDEPENDENT_CODE OFF)\n"
        "add_library(after STATIC a.c)\n"
        "add_executable(app_after main.c)\n"
        "add_library(shared SHARED a.c)\n"
        "add_library(module MODULE a.c)\n"
        "add_library(shared_off SHARED a.c)\n"
        "set_target_properties(shared_off PROPERTIES POSITION_INDEPENDENT_CODE OFF)\n",
    )

    configure(tmp_path, "build", strict=True)

    for output in ("lib_a.o", "lib_b.o", "lib_c.o", "object_a.o"):
        assert _flags(tmp_path, output) == ["-fPIC"], output
    for output in ("shared_a.o", "module_a.o"):
        assert _flags(tmp_path, output) == ["-fPIC"], output
    for output in ("app_main.o", "app_c.o"):
        assert _flags(tmp_path, output) == ["-fPIE"], output
    for output in ("before_a.o", "after_a.o", "app_after_main.o", "shared_off_a.o"):
        assert _flags(tmp_path, output) == [], output


@NOT_WINDOWS
def test_variable_of_a_subdirectory(tmp_path: Path) -> None:
    _write_project(tmp_path, "add_subdirectory(sub)\nadd_library(lib STATIC a.c)\n")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "CMakeLists.txt").write_text(
        "set(CMAKE_POSITION_INDEPENDENT_CODE ON)\nadd_library(sub STATIC ../a.c)\n"
    )

    configure(tmp_path, "build", strict=True)

    ninja = (tmp_path / "build.ninja").read_text()
    assert ninja.count("-fPIC") == 1
    assert _flags(tmp_path, "lib_a.o") == []


def test_value_of_the_property() -> None:
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    process_commands(
        parse(
            "add_library(unset STATIC a.c)\n"
            "set(CMAKE_POSITION_INDEPENDENT_CODE OFF)\n"
            "add_library(shared SHARED a.c)\n"
            "add_library(module MODULE a.c)\n"
            "add_library(static STATIC a.c)\n"
            "add_library(interface INTERFACE)\n"
            "add_executable(app main.c)\n"
            "foreach(target unset shared module static interface app)\n"
            "  get_target_property(${target} ${target} POSITION_INDEPENDENT_CODE)\n"
            "endforeach()\n"
        ),
        ctx,
    )

    assert ctx.variables["unset"] == "unset-NOTFOUND"
    assert ctx.variables["shared"] == "True"
    assert ctx.variables["module"] == "True"
    assert ctx.variables["static"] == "OFF"
    assert ctx.variables["interface"] == "interface-NOTFOUND"
    assert ctx.variables["app"] == "OFF"


@pytest.mark.parametrize(
    ("value", "enabled"),
    [
        ("ON", True),
        ("True", True),
        ("1", True),
        ("", False),
        ("OFF", False),
        ("2", False),
        ("$<BOOL:1>", False),
    ],
)
def test_compile_flags(value: str, enabled: bool) -> None:
    """Like in CMake, only the true constants enable it."""
    expected = (["-fPIC"], ["-fPIE"]) if enabled else ([], [])
    assert (
        position_independent_flags({}, value, executable=False),
        position_independent_flags({}, value, executable=True),
    ) == expected
    assert position_independent_flags({"WIN32": "TRUE"}, value, executable=False) == []


@pytest.mark.parametrize(
    ("variables", "pie", "no_pie"),
    [
        ({"CMAKE_C_COMPILER_ID": "Clang"}, ["-fPIE", "-pie"], ["-no-pie"]),
        ({"CMAKE_C_COMPILER_ID": "GNU"}, ["-fPIE", "-pie"], ["-no-pie"]),
        (
            {"CMAKE_C_COMPILER_ID": "AppleClang", "APPLE": "TRUE"},
            ["-fPIE", "-Xlinker", "-pie"],
            ["-Xlinker", "-no_pie"],
        ),
        (
            {"CMAKE_C_COMPILER_ID": "GNU", "APPLE": "TRUE"},
            ["-fPIE", "-pie"],
            ["-no-pie"],
        ),
        ({"CMAKE_C_COMPILER_ID": "Clang", "WIN32": "TRUE"}, [], []),
    ],
)
def test_link_options(
    variables: dict[str, str], pie: list[str], no_pie: list[str]
) -> None:
    assert pie_link_options(variables, "C", True) == pie
    assert pie_link_options(variables, "C", False) == no_pie

    # Only used if check_pie_supported() has found out that they're supported
    assert pie_link_flags(variables, "C", "ON") == []
    assert pie_link_flags(variables, "C", "OFF") == []
    supported = {**variables, **SUPPORTED}
    assert pie_link_flags(supported, "C", "ON") == pie
    assert pie_link_flags(supported, "C", "OFF") == no_pie
    assert pie_link_flags(supported, "C", "") == no_pie
    assert pie_link_flags(supported, "C", None) == []
    assert pie_link_flags(supported, "C", UNDEFINED_VAR_SENTINEL) == []


@NOT_WINDOWS
def test_executables_are_linked_like_the_property(tmp_path: Path) -> None:
    """Without check_pie_supported(), only what they're compiled with changes."""
    _write_project(
        tmp_path,
        "add_executable(unset main.c)\n"
        "add_executable(on main.c)\n"
        "target_link_options(on PRIVATE -no-pie)\n"
        "set_target_properties(on PROPERTIES POSITION_INDEPENDENT_CODE ON)\n"
        "add_executable(off main.c)\n"
        "set_target_properties(off PROPERTIES POSITION_INDEPENDENT_CODE OFF)\n"
        "add_library(shared SHARED a.c)\n",
    )

    configure(tmp_path, "build", strict=True)

    assert _flags(tmp_path, "on_main.o") == ["-fPIE"]
    assert _link_flags(tmp_path, "unset") == []
    assert _link_flags(tmp_path, "on") == ["-no-pie"]
    assert _link_flags(tmp_path, "off") == []

    configure(tmp_path, "build", variables=dict(SUPPORTED), strict=True)

    assert _link_flags(tmp_path, "unset") == []
    # Like in CMake, after the options of the target
    assert _link_flags(tmp_path, "on") == ["-no-pie", *PIE]
    assert _link_flags(tmp_path, "off") == NO_PIE


@pytest.mark.skipif(platform.system() != "Linux", reason="reads ELF files")
def test_build_executables(tmp_path: Path) -> None:
    _write_project(
        tmp_path,
        "include(CheckPIESupported)\n"
        "check_pie_supported(OUTPUT_VARIABLE output)\n"
        "if(NOT CMAKE_C_LINK_PIE_SUPPORTED OR NOT CMAKE_C_LINK_NO_PIE_SUPPORTED)\n"
        '  message(FATAL_ERROR "${output}")\n'
        "endif()\n"
        "add_executable(on main.c)\n"
        "set_target_properties(on PROPERTIES POSITION_INDEPENDENT_CODE ON)\n"
        "add_executable(off main.c)\n"
        "set_target_properties(off PROPERTIES POSITION_INDEPENDENT_CODE OFF)\n",
    )

    configure(tmp_path, "build", strict=True)
    subprocess.run(["ninja"], cwd=tmp_path, check=True, capture_output=True)

    def elf_type(name: str) -> int:
        header = (tmp_path / "build" / name).read_bytes()[:18]
        return int.from_bytes(header[16:18], "little" if header[5] == 1 else "big")

    # ET_DYN and ET_EXEC
    assert elf_type("on") == 3
    assert elf_type("off") == 2


@NOT_WINDOWS
def test_interface_property(tmp_path: Path) -> None:
    """What a target links decides about its property, unless it's a private
    dependency of a library."""
    _write_project(
        tmp_path,
        "add_library(on INTERFACE)\n"
        "set_target_properties(on PROPERTIES INTERFACE_POSITION_INDEPENDENT_CODE ON)\n"
        "add_library(off INTERFACE)\n"
        "set_target_properties(off PROPERTIES\n"
        '  INTERFACE_POSITION_INDEPENDENT_CODE "$<NOT:1>")\n'
        "add_library(chain INTERFACE)\n"
        "target_link_libraries(chain INTERFACE on)\n"
        "add_library(alias ALIAS chain)\n"
        "add_library(imported UNKNOWN IMPORTED)\n"
        "set_target_properties(imported PROPERTIES\n"
        "  IMPORTED_LOCATION ${CMAKE_CURRENT_SOURCE_DIR}/libx.a\n"
        "  INTERFACE_POSITION_INDEPENDENT_CODE ON)\n"
        "add_library(lib STATIC a.c)\n"
        "target_link_libraries(lib PRIVATE alias)\n"
        "add_executable(app_on main.c)\n"
        "target_link_libraries(app_on PRIVATE imported)\n"
        "target_compile_options(app_on PRIVATE\n"
        "  -DPIC=$<TARGET_PROPERTY:POSITION_INDEPENDENT_CODE>)\n"
        "add_executable(app_off main.c)\n"
        "target_link_libraries(app_off PRIVATE off)\n"
        "add_executable(app_lib main.c)\n"
        "target_link_libraries(app_lib PRIVATE lib)\n",
    )

    configure(tmp_path, "build", variables=dict(SUPPORTED), strict=True)

    assert _flags(tmp_path, "lib_a.o") == ["-fPIC"]
    assert _flags(tmp_path, "app_on_main.o") == ["-fPIE"]
    assert _link_flags(tmp_path, "app_on") == PIE
    assert "-DPIC=1" in (tmp_path / "build.ninja").read_text()
    assert _flags(tmp_path, "app_off_main.o") == []
    assert _link_flags(tmp_path, "app_off") == NO_PIE
    assert _flags(tmp_path, "app_lib_main.o") == []
    assert _link_flags(tmp_path, "app_lib") == []


OWN_CONFLICT = (
    'Property POSITION_INDEPENDENT_CODE on target "{}" does not match the'
    " INTERFACE_POSITION_INDEPENDENT_CODE property requirement of dependency"
    ' "{}".'
)
DEPENDENCY_CONFLICT = (
    'The INTERFACE_POSITION_INDEPENDENT_CODE property of "{}" does not agree with'
    ' the value of POSITION_INDEPENDENT_CODE already determined for "{}".'
)


@pytest.mark.parametrize(
    ("target", "message"),
    [
        (
            """add_executable(app main.c)
            set_target_properties(app PROPERTIES POSITION_INDEPENDENT_CODE OFF)
            target_link_libraries(app PRIVATE on)
            """,
            OWN_CONFLICT.format("app", "on"),
        ),
        (
            """add_library(shared SHARED a.c)
            target_link_libraries(shared PRIVATE off)
            """,
            OWN_CONFLICT.format("shared", "off"),
        ),
        (
            """add_executable(app main.c)
            target_link_libraries(app PRIVATE on off)
            """,
            DEPENDENCY_CONFLICT.format("off", "app"),
        ),
    ],
)
def test_conflicting_requirements(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], target: str, message: str
) -> None:
    _write_project(
        tmp_path,
        "add_library(on INTERFACE)\n"
        "set_target_properties(on PROPERTIES INTERFACE_POSITION_INDEPENDENT_CODE ON)\n"
        "add_library(off INTERFACE)\n"
        "set_target_properties(off PROPERTIES\n"
        f"  INTERFACE_POSITION_INDEPENDENT_CODE OFF)\n{target}",
    )

    configure(tmp_path, "build")
    assert f"warning: {message}" in capsys.readouterr().err

    with pytest.raises(SystemExit):
        configure(tmp_path, "build", strict=True)
    assert f"error: {message}" in capsys.readouterr().err


def _run_checks(
    monkeypatch: pytest.MonkeyPatch,
    content: str,
    variables: dict[str, str] | None = None,
    returncode: int = 0,
) -> tuple[BuildContext, list[list[str]]]:
    """Process commands without running the compiler, whose command lines are
    returned."""
    commands: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(cmd)
        return subprocess.CompletedProcess(cmd, returncode, "", "ld: failed")

    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    ctx.variables.update({"WIN32": "", "APPLE": "", "CMAKE_C_COMPILER_ID": "GNU"})
    for name, value in (variables or {}).items():
        ctx.variables[name] = value
    monkeypatch.setattr(configurator.subprocess, "run", fake_run)
    process_commands(parse(content), ctx, strict=True)
    return ctx, commands


def _only_flags(commands: list[list[str]]) -> list[list[str]]:
    return [[arg for arg in command if arg in FLAGS] for command in commands]


def test_check_pie_supported(monkeypatch: pytest.MonkeyPatch) -> None:
    """The check is about the linker and not what the project has chosen."""
    content = (
        "include(CheckPIESupported)\n"
        "check_pie_supported(OUTPUT_VARIABLE output LANGUAGES C)\n"
        # Like in CMake, the results are cached.
        "check_pie_supported(LANGUAGES C)\n"
    )
    variables = {
        "CMAKE_POSITION_INDEPENDENT_CODE": "ON",
        "CMAKE_REQUIRED_FLAGS": "-DFOO",
    }
    ctx, commands = _run_checks(monkeypatch, content, variables)

    assert _only_flags(commands) == [["-fPIE", "-fPIE", "-pie"], ["-no-pie"]]
    assert not any("-DFOO" in command for command in commands)
    assert ctx.cache_values["CMAKE_C_LINK_PIE_SUPPORTED"] == "1"
    assert ctx.cache_values["CMAKE_C_LINK_NO_PIE_SUPPORTED"] == "1"
    assert "CMAKE_CXX_LINK_PIE_SUPPORTED" not in ctx.variables
    assert ctx.variables["output"] == ""
    for name, value in variables.items():
        assert ctx.variables[name] == value


def test_check_pie_supported_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, _ = _run_checks(
        monkeypatch,
        "include(CheckPIESupported)\n"
        "check_pie_supported(OUTPUT_VARIABLE output LANGUAGES C)\n",
        returncode=1,
    )

    assert ctx.variables["CMAKE_C_LINK_PIE_SUPPORTED"] == ""
    assert ctx.variables["CMAKE_C_LINK_NO_PIE_SUPPORTED"] == ""
    assert ctx.variables["output"] == "PIE (C): ld: failed\nNO_PIE (C): ld: failed\n"


def test_check_pie_supported_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, commands = _run_checks(
        monkeypatch,
        "include(CheckPIESupported)\ncheck_pie_supported(OUTPUT_VARIABLE output)\n",
        {"WIN32": "TRUE"},
    )

    assert commands == []
    assert ctx.variables["CMAKE_C_LINK_PIE_SUPPORTED"] == "NO"
    assert ctx.variables["CMAKE_CXX_LINK_NO_PIE_SUPPORTED"] == "NO"
    assert ctx.variables["output"] == (
        "PIE and NO_PIE are not supported by linker for C\n"
        "PIE and NO_PIE are not supported by linker for CXX\n"
    )


def test_check_pie_supported_with_unknown_arguments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(SystemExit):
        _run_checks(monkeypatch, "check_pie_supported(LANGUAGES Fortran)\n")


@pytest.mark.parametrize(
    ("variables", "expected"),
    [
        ({}, []),
        ({"CMAKE_POSITION_INDEPENDENT_CODE": "OFF"}, []),
        ({"CMAKE_POSITION_INDEPENDENT_CODE": "ON"}, ["-fPIE"]),
        (
            {
                "CMAKE_POSITION_INDEPENDENT_CODE": "ON",
                "CMAKE_TRY_COMPILE_TARGET_TYPE": "STATIC_LIBRARY",
            },
            ["-fPIC"],
        ),
        (
            {"CMAKE_POSITION_INDEPENDENT_CODE": "ON", **SUPPORTED},
            ["-fPIE", "-fPIE", "-pie"],
        ),
        ({"CMAKE_POSITION_INDEPENDENT_CODE": "OFF", **SUPPORTED}, ["-no-pie"]),
    ],
)
def test_configure_checks_use_the_variable(
    monkeypatch: pytest.MonkeyPatch, variables: dict[str, str], expected: list[str]
) -> None:
    """Like try_compile() of CMake."""
    _, commands = _run_checks(
        monkeypatch,
        "include(CheckCSourceCompiles)\n"
        'check_c_source_compiles("int main(void) { return 0; }" OK)\n',
        variables,
    )

    assert _only_flags(commands) == [expected]


def test_export_the_interface_property(tmp_path: Path) -> None:
    _write_project(
        tmp_path,
        "add_library(lib STATIC a.c)\n"
        "set_target_properties(lib PROPERTIES POSITION_INDEPENDENT_CODE ON\n"
        "  INTERFACE_POSITION_INDEPENDENT_CODE ON)\n"
        "install(TARGETS lib EXPORT targets DESTINATION lib)\n"
        "install(EXPORT targets DESTINATION lib/cmake)\n",
    )

    configure(tmp_path, "build", strict=True)

    (exported,) = (tmp_path / "build" / "CMakeFiles" / "Export").rglob("targets.cmake")
    text = exported.read_text()
    assert '  INTERFACE_POSITION_INDEPENDENT_CODE "ON"\n' in text
    assert "  POSITION_INDEPENDENT_CODE" not in text
