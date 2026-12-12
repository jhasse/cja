"""Tests for CMAKE_C_FLAGS and CMAKE_CXX_FLAGS."""

import platform
import re
from pathlib import Path

import pytest

from cja.generator import configure


def test_cmake_c_flags(tmp_path: Path) -> None:
    """Test that CMAKE_C_FLAGS are included in the ninja file."""
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "CMakeLists.txt").write_text(
        "project(test_flags)\n"
        'set(CMAKE_C_FLAGS "-Wall -Wextra")\n'
        "add_executable(main main.c)"
    )
    (source_dir / "main.c").write_text("int main() { return 0; }")

    configure(source_dir, "build")

    ninja_file = source_dir / "build.ninja"
    content = ninja_file.read_text()

    # Check that flags are in the rule or build statement
    # Our implementation will put them in the rule for simplicity
    assert "-Wall -Wextra" in content


def test_cmake_cxx_flags(tmp_path: Path) -> None:
    """Test that CMAKE_CXX_FLAGS are included in the ninja file."""
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "CMakeLists.txt").write_text(
        "project(test_flags)\n"
        'set(CMAKE_CXX_FLAGS "-std=c++17")\n'
        "add_executable(main main.cpp)"
    )
    (source_dir / "main.cpp").write_text("int main() { return 0; }")

    configure(source_dir, "build")

    ninja_file = source_dir / "build.ninja"
    content = ninja_file.read_text()

    assert "-std=c++17" in content


def test_cmake_cxx_flags_from_cli(tmp_path: Path) -> None:
    """-DCMAKE_CXX_FLAGS must survive project() and appear in compile rules."""
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.10)\n"
        "project(test_cli_flags)\n"
        'string(APPEND CMAKE_CXX_FLAGS " -ffp-contract=off")\n'
        "add_executable(main main.cpp)"
    )
    (source_dir / "main.cpp").write_text("int main() { return 0; }")

    configure(
        source_dir,
        "build",
        variables={"CMAKE_CXX_FLAGS": "-stdlib=libc++"},
    )

    content = (source_dir / "build.ninja").read_text()
    # The flag also appears in the reconfigure -D line; assert on the cxx rule.
    cxx_rule = content.split("rule cxx", 1)[1].split("\nrule ", 1)[0]
    assert "-stdlib=libc++" in cxx_rule
    assert "-ffp-contract=off" in cxx_rule


@pytest.mark.parametrize(
    ("build_type", "of_build_type", "of_variable"),
    [
        ("Debug", "-g -O0 ", " -DC_DEBUG"),
        ("Release", "-O3 -DNDEBUG ", " -DC_RELEASE"),
        ("Custom", "", " -DC_CUSTOM"),
    ],
)
def test_compile_flags_are_passed_when_linking(
    tmp_path: Path, build_type: str, of_build_type: str, of_variable: str
) -> None:
    """Like in CMake, what's linked gets the flags that the language it's
    linked as is compiled with: the ones of the build type and
    CMAKE_<LANG>_FLAGS. -fsanitize=address is for the linker as well, for
    example, which doesn't link the runtime of the sanitizer without it."""
    (tmp_path / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\n"
        "project(link_flags C CXX)\n"
        'set(CMAKE_C_FLAGS "-fsanitize=address")\n'
        'set(CMAKE_C_FLAGS_DEBUG "-DC_DEBUG")\n'
        'set(CMAKE_C_FLAGS_RELEASE "-DC_RELEASE")\n'
        'set(CMAKE_C_FLAGS_CUSTOM "-DC_CUSTOM")\n'
        'set(CMAKE_CXX_FLAGS "-fsanitize=undefined")\n'
        "add_executable(main main.c)\n"
    )
    (tmp_path / "main.c").write_text("int main(void) { return 0; }\n")

    configure(tmp_path, "build", variables={"CMAKE_BUILD_TYPE": build_type}, strict=True)

    # Unwrap the lines that ninja_syntax continues with a trailing "$"
    ninja = re.sub(r" \$\n +", " ", (tmp_path / "build.ninja").read_text())

    def command(rule: str) -> str:
        match = re.search(rf"^rule {rule}\n  command = (.*)$", ninja, re.MULTILINE)
        assert match, f"no rule {rule}"
        return match.group(1)

    c = f"$cc -fdiagnostics-color {of_build_type}-fsanitize=address{of_variable}"
    cxx = f"$cxx -fdiagnostics-color {of_build_type}-fsanitize=undefined"
    shared = "-dynamiclib" if platform.system() == "Darwin" else "-shared"
    assert command("link") == f"{c} $in -o $out $ldflags $libs"
    assert command("link_cxx") == f"{cxx} $in -o $out $ldflags $libs"
    assert command("solink") == f"{c} {shared} $in -o $out $shared_ldflags $libs"
    assert command("solink_cxx") == f"{cxx} {shared} $in -o $out $shared_ldflags $libs"
    # Static libraries aren't linked, they're archived.
    assert "-fsanitize" not in command("ar")


def test_link_rules_without_compile_flags(tmp_path: Path) -> None:
    (tmp_path / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\n"
        "project(link_flags C)\n"
        "add_executable(main main.c)\n"
    )
    (tmp_path / "main.c").write_text("int main(void) { return 0; }\n")

    configure(tmp_path, "build", variables={"CMAKE_BUILD_TYPE": "Other"}, strict=True)

    ninja = (tmp_path / "build.ninja").read_text()
    assert "  command = $cc -fdiagnostics-color $in -o $out $ldflags $libs\n" in ninja
    assert "  command = $cxx -fdiagnostics-color $in -o $out $ldflags $libs\n" in ninja


def test_cmake_linker_flags(tmp_path: Path) -> None:
    """Test that CMAKE_LINKER_FLAGS are included in the ninja file."""
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "CMakeLists.txt").write_text(
        "project(test_linker_flags)\n"
        'set(CMAKE_LINKER_FLAGS "-Wl,--as-needed")\n'
        "add_executable(main main.c)"
    )
    (source_dir / "main.c").write_text("int main() { return 0; }")

    configure(source_dir, "build")

    ninja_file = source_dir / "build.ninja"
    content = ninja_file.read_text()

    assert "-Wl,--as-needed" in content


def test_cmake_exe_linker_flags(tmp_path: Path) -> None:
    """Test that CMAKE_EXE_LINKER_FLAGS are included in the ninja file."""
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "CMakeLists.txt").write_text(
        "project(test_exe_linker_flags)\n"
        'set(CMAKE_EXE_LINKER_FLAGS "-fuse-ld=lld")\n'
        "add_executable(main main.c)"
    )
    (source_dir / "main.c").write_text("int main() { return 0; }")

    configure(source_dir, "build")

    ninja_file = source_dir / "build.ninja"
    content = ninja_file.read_text()

    assert "-fuse-ld=lld" in content


def test_linker_flags_of_shared_libraries_and_modules(tmp_path: Path) -> None:
    """Like in CMake, executables are linked with CMAKE_EXE_LINKER_FLAGS,
    shared libraries with CMAKE_SHARED_LINKER_FLAGS and modules with
    CMAKE_MODULE_LINKER_FLAGS."""
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "CMakeLists.txt").write_text(
        "project(test_linker_flags C)\n"
        'set(CMAKE_EXE_LINKER_FLAGS "-Wl,--exe")\n'
        'set(CMAKE_SHARED_LINKER_FLAGS "-Wl,--shared")\n'
        'set(CMAKE_MODULE_LINKER_FLAGS "-Wl,--module")\n'
        "add_executable(main main.c)\n"
        "add_library(shared SHARED lib.c)\n"
        "add_library(module MODULE lib.c)\n"
    )
    (source_dir / "main.c").write_text("int main() { return 0; }")
    (source_dir / "lib.c").write_text("int lib() { return 0; }")

    configure(source_dir, "build")

    # Unwrap the lines that ninja_syntax continues with a trailing "$"
    ninja = re.sub(r" \$\n +", " ", (source_dir / "build.ninja").read_text())
    lines = ninja.splitlines()
    def variable(name: str) -> str:
        """The value of the top-level variable."""
        return next(line for line in lines if line.startswith(f"{name} = ")).removeprefix(f"{name} = ")

    # On Windows the defaults like -Wl,/INCREMENTAL:NO come first
    assert variable("ldflags").endswith("-Wl,--exe")
    assert variable("shared_ldflags").endswith("-Wl,--shared")
    assert variable("module_ldflags").endswith("-Wl,--module")
    assert "--shared" not in variable("ldflags")
    assert "--module" not in variable("shared_ldflags")

    def following(start: str) -> str:
        """The line after the one that starts like that."""
        return lines[next(i for i, line in enumerate(lines) if line.startswith(start)) + 1]

    assert following("rule link").endswith(" $ldflags $libs")
    assert following("rule solink").endswith(" $shared_ldflags $libs")
    shared = next(line for line in lines if line.startswith("build ") and ": solink " in line)
    assert "module" not in shared
    assert not following(shared).startswith("  shared_ldflags")
    module = next(
        line for line in lines if line.startswith("build ") and "module" in line and ": solink " in line
    )
    assert "  shared_ldflags = $module_ldflags" in lines[lines.index(module) + 1 :][:3]


@pytest.mark.parametrize(
    ("build_type", "suffix"),
    [("Debug", "debug"), ("Release", "release"), ("RelWithDebInfo", "relwithdebinfo")],
)
def test_linker_flags_of_the_build_type(
    tmp_path: Path, build_type: str, suffix: str
) -> None:
    """Like in CMake, CMAKE_<kind>_LINKER_FLAGS_<CONFIG> of the build type
    follow CMAKE_<kind>_LINKER_FLAGS. They're all cache entries."""
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "CMakeLists.txt").write_text(
        "project(test_linker_flags C)\n"
        "foreach(kind EXE SHARED MODULE)\n"
        "  string(TOLOWER ${kind} name)\n"
        '  set(CMAKE_${kind}_LINKER_FLAGS "${CMAKE_${kind}_LINKER_FLAGS} -Wl,--${name}")\n'
        "  foreach(config DEBUG RELEASE RELWITHDEBINFO MINSIZEREL)\n"
        "    string(TOLOWER ${config} suffix)\n"
        "    set(CMAKE_${kind}_LINKER_FLAGS_${config}\n"
        '      "${CMAKE_${kind}_LINKER_FLAGS_${config}} -Wl,--${name}-${suffix}")\n'
        "  endforeach()\n"
        "endforeach()\n"
        "add_executable(main main.c)\n"
    )
    (source_dir / "main.c").write_text("int main() { return 0; }")

    ctx = configure(
        source_dir, "build", variables={"CMAKE_BUILD_TYPE": build_type}, strict=True
    )

    # Unwrap the lines that ninja_syntax continues with a trailing "$"
    ninja = re.sub(r" \$\n +", " ", (source_dir / "build.ninja").read_text())
    lines = ninja.splitlines()
    for variable, name in (
        ("ldflags", "exe"),
        ("shared_ldflags", "shared"),
        ("module_ldflags", "module"),
    ):
        line = next(line for line in lines if line.startswith(f"{variable} = "))
        flags = [flag for flag in line.split() if flag.startswith("-Wl,--")]
        assert flags == [f"-Wl,--{name}", f"-Wl,--{name}-{suffix}"]
    for kind in ("EXE", "SHARED", "MODULE"):
        for config in ("", "_DEBUG", "_RELEASE", "_RELWITHDEBINFO", "_MINSIZEREL"):
            assert ctx.cache_values[f"CMAKE_{kind}_LINKER_FLAGS{config}"] == ""


def test_dollar_sign_in_linker_flags(tmp_path: Path) -> None:
    """Like in CMake, a "$" of the linker flags isn't one of Ninja's, so that
    the linker gets e.g. $ORIGIN. The flags of LINK_FLAGS are also escaped for
    the shell, as they're divided like by one."""
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "CMakeLists.txt").write_text(
        "project(test_linker_flags_dollar C)\n"
        "set(CMAKE_EXE_LINKER_FLAGS \"-Wl,-rpath,'\\$ORIGIN/exe'\")\n"
        "add_executable(main main.c)\n"
        "set_target_properties(main PROPERTIES\n"
        "  LINK_FLAGS \"-Wl,-rpath,'\\$ORIGIN/prop' '-Wl,-rpath,/with space'\")\n"
    )
    (source_dir / "main.c").write_text("int main() { return 0; }")

    configure(source_dir, "build")

    content = (source_dir / "build.ninja").read_text()
    # On Windows the defaults like -Wl,/INCREMENTAL:NO come first
    assert re.search(r"^ldflags = (.* )?-Wl,-rpath,'\$\$ORIGIN/exe'$", content, re.MULTILINE)
    if platform.system() == "Windows":
        expected = '-Wl,-rpath,$$ORIGIN/prop "-Wl,-rpath,/with space"'
    else:
        expected = r"-Wl,-rpath,\$$ORIGIN/prop -Wl,-rpath,/with\ space"
    assert f" {expected}" in content


def test_cmake_linker_flags_append(tmp_path: Path) -> None:
    """Test that appending to CMAKE_LINKER_FLAGS works without warnings."""
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "CMakeLists.txt").write_text(
        "project(test_append)\n"
        'set(CMAKE_LINKER_FLAGS "${CMAKE_LINKER_FLAGS} -fsanitize=address")\n'
        "add_executable(main main.c)"
    )
    (source_dir / "main.c").write_text("int main() { return 0; }")

    configure(source_dir, "build")

    ninja_file = source_dir / "build.ninja"
    content = ninja_file.read_text()

    assert "-fsanitize=address" in content


def test_cmake_c_flags_debug(tmp_path: Path) -> None:
    """Test that CMAKE_C_FLAGS_DEBUG are included in the ninja file."""
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "CMakeLists.txt").write_text(
        "project(test_flags_debug)\n"
        'set(CMAKE_C_FLAGS_DEBUG "-fsanitize=undefined")\n'
        "add_executable(main main.c)"
    )
    (source_dir / "main.c").write_text("int main() { return 0; }")

    configure(source_dir, "build")

    ninja_file = source_dir / "build.ninja"
    content = ninja_file.read_text()

    assert "-fsanitize=undefined" in content
