"""Tests for add_test command."""

import os
import platform
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from cja.generator import (
    BuildContext,
    generate_ninja,
    process_commands,
    run_test_include,
)
from cja.parser import Command

EXE_EXT = ".exe" if platform.system() == "Windows" else ""


def _in_dir(directory: str, command: str) -> str:
    """The ninja command that runs command in directory, as the generator writes it."""
    if platform.system() == "Windows":
        return (
            'python -c "import os,subprocess,sys;os.chdir(sys.argv[1]);'
            f'sys.exit(subprocess.call(sys.argv[2:]))" {directory} {command}'
        )
    return f"cd {directory} && {command}"


def _unwrap(ninja_content: str) -> str:
    """Join the lines that ninja_syntax wraps with a trailing $."""
    return re.sub(r" \$\n +", " ", ninja_content)


def test_add_test(tmp_path: Path) -> None:
    """Test that add_test correctly creates test targets in Ninja."""
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")

    commands = [
        Command(name="add_executable", args=["myapp", "main.cpp"], line=1),
        Command(
            name="add_test",
            args=["NAME", "mytest", "COMMAND", "myapp", "--arg"],
            line=2,
        ),
        Command(name="add_test", args=["simple_test", "echo", "hello"], line=3),
    ]
    process_commands(commands, ctx)

    assert len(ctx.tests) == 2
    assert ctx.tests[0].name == "mytest"
    assert ctx.tests[0].command == ["myapp", "--arg"]
    assert ctx.tests[1].name == "simple_test"
    assert ctx.tests[1].command == ["echo", "hello"]

    # Test propagation to Ninja file
    ninja_path = tmp_path / "build.ninja"
    generate_ninja(ctx, ninja_path, "build")

    ninja_content = ninja_path.read_text()

    # Check for test rule
    assert "rule test_run" in ninja_content
    assert "command = $cmd" in ninja_content
    assert "pool = console" in ninja_content

    # Check for individual test build statements
    assert "build test_mytest: test_run" in ninja_content
    # It should have resolved 'myapp' to './myapp' (since we cd to $builddir)
    assert _in_dir("$builddir", f"./myapp{EXE_EXT} --arg") in _unwrap(ninja_content)
    assert (
        f"implicit = $builddir/myapp{EXE_EXT}" in ninja_content
        or f"| $builddir/myapp{EXE_EXT}" in ninja_content
    )

    assert "build test_simple_test: test_run" in ninja_content
    assert "echo hello" in ninja_content

    # Check for phony test target
    assert "build test: phony test_mytest test_simple_test" in ninja_content

    # Parallel variant runs outside the console pool
    assert "rule test_run_parallel" in ninja_content
    assert "build test-parallel_mytest: test_run_parallel" in ninja_content
    assert (
        "build test-parallel: phony test-parallel_mytest test-parallel_simple_test"
        in ninja_content
    )


def test_add_test_working_directory(tmp_path: Path) -> None:
    """Test that add_test supports WORKING_DIRECTORY."""
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")

    commands = [
        Command(name="add_executable", args=["myapp", "main.cpp"], line=1),
        Command(
            name="add_test",
            args=[
                "NAME",
                "mytest",
                "COMMAND",
                "myapp",
                "WORKING_DIRECTORY",
                "/tmp/testdir",
            ],
            line=2,
        ),
    ]
    process_commands(commands, ctx)

    assert len(ctx.tests) == 1
    assert ctx.tests[0].name == "mytest"
    assert ctx.tests[0].command == ["myapp"]
    assert ctx.tests[0].working_directory == "/tmp/testdir"

    ninja_path = tmp_path / "build.ninja"
    generate_ninja(ctx, ninja_path, "build")

    ninja_content = _unwrap(ninja_path.read_text())

    # Absolute path outside source dir: cd with full path, and like CMake,
    # the executable is run by its absolute path then.
    executable = (tmp_path / "build" / f"myapp{EXE_EXT}").as_posix()
    assert _in_dir("/tmp/testdir", executable) in ninja_content.replace("\\", "/")


@pytest.mark.skipif(shutil.which("ninja") is None, reason="ninja is not installed")
def test_run_executable_in_working_directory(tmp_path: Path) -> None:
    """The executable of a test is found in whichever directory it runs."""
    from cja.generator import configure

    (tmp_path / "data").mkdir()
    (tmp_path / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\n"
        "project(WorkingDirectories C)\n"
        "enable_testing()\n"
        "add_executable(app main.c)\n"
        "file(MAKE_DIRECTORY ${CMAKE_BINARY_DIR}/sub)\n"
        "add_test(NAME in_build COMMAND app)\n"
        "add_test(NAME in_build_sub COMMAND app WORKING_DIRECTORY ${CMAKE_BINARY_DIR}/sub)\n"
        "add_test(NAME in_source COMMAND app WORKING_DIRECTORY ${CMAKE_SOURCE_DIR})\n"
        "add_test(NAME in_source_sub COMMAND app\n"
        "    WORKING_DIRECTORY ${CMAKE_SOURCE_DIR}/data)\n"
    )
    (tmp_path / "main.c").write_text("int main(void) { return 0; }\n")

    configure(tmp_path, "build", quiet=True)
    subprocess.run(["ninja", "test"], cwd=tmp_path, check=True, capture_output=True)


@pytest.mark.skipif(shutil.which("ninja") is None, reason="ninja is not installed")
def test_run_executable_with_cmake_command_env(tmp_path: Path) -> None:
    """${CMAKE_COMMAND} -E env runs the executable of a test in a modified
    environment."""
    from cja.generator import configure

    (tmp_path / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\n"
        "project(Environment C)\n"
        "enable_testing()\n"
        "add_executable(app main.c)\n"
        "add_test(NAME greeted COMMAND ${CMAKE_COMMAND} -E env GREETING=hello\n"
        "    --modify GREETING=string_append:-world --unset=UNWANTED\n"
        "    $<TARGET_FILE:app> 1)\n"
        "add_test(NAME not_greeted COMMAND app 0)\n"
    )
    (tmp_path / "main.c").write_text(
        "#include <stdlib.h>\n"
        "#include <string.h>\n"
        "int main(int argc, char** argv) {\n"
        '    const char* greeting = getenv("GREETING");\n'
        '    int greeted = greeting && strcmp(greeting, "hello-world") == 0\n'
        '        && !getenv("UNWANTED");\n'
        "    return argc == 2 && greeted == atoi(argv[1]) ? 0 : 1;\n"
        "}\n"
    )

    configure(tmp_path, "build", quiet=True)
    environment = {name: value for name, value in os.environ.items() if name != "GREETING"}
    environment["UNWANTED"] = "1"
    subprocess.run(
        ["ninja", "test"], cwd=tmp_path, env=environment, check=True, capture_output=True
    )


def test_add_test_working_directory_source_dir(tmp_path: Path) -> None:
    """Test that WORKING_DIRECTORY equal to source dir omits cd."""
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")

    commands = [
        Command(
            name="add_test",
            args=[
                "NAME",
                "mytest",
                "COMMAND",
                "echo",
                "hello",
                "WORKING_DIRECTORY",
                str(tmp_path),
            ],
            line=1,
        ),
    ]
    process_commands(commands, ctx)

    ninja_path = tmp_path / "build.ninja"
    generate_ninja(ctx, ninja_path, "build")

    ninja_content = ninja_path.read_text()
    # No cd prefix when working directory is the source directory
    assert "cmd = echo hello\n" in ninja_content


def test_add_test_working_directory_subdir(tmp_path: Path) -> None:
    """Test that WORKING_DIRECTORY below source dir uses relative cd."""
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    subdir = tmp_path / "sub" / "dir"
    subdir.mkdir(parents=True)

    commands = [
        Command(
            name="add_test",
            args=[
                "NAME",
                "mytest",
                "COMMAND",
                "echo",
                "hello",
                "WORKING_DIRECTORY",
                str(subdir),
            ],
            line=1,
        ),
    ]
    process_commands(commands, ctx)

    ninja_path = tmp_path / "build.ninja"
    generate_ninja(ctx, ninja_path, "build")

    ninja_content = ninja_path.read_text()
    # Should cd to relative path
    assert _in_dir("sub/dir", "echo hello") in _unwrap(ninja_content)


def test_add_test_target_file_in_command(tmp_path: Path) -> None:
    """Test that $<TARGET_FILE:target> is resolved in test COMMAND."""
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")

    commands = [
        Command(name="add_executable", args=["myapp", "main.cpp"], line=1),
        Command(
            name="add_test",
            args=[
                "NAME",
                "mytest",
                "COMMAND",
                "$<TARGET_FILE:myapp>",
                "--arg",
            ],
            line=2,
        ),
    ]
    process_commands(commands, ctx)

    ninja_path = tmp_path / "build.ninja"
    generate_ninja(ctx, ninja_path, "build")

    ninja_content = ninja_path.read_text()

    assert "TARGET_FILE" not in ninja_content
    expected_path = (tmp_path / "build" / f"myapp{EXE_EXT}").as_posix()
    assert expected_path in ninja_content.replace("\\", "/")
    assert "--arg" in ninja_content


def test_add_test_target_property(tmp_path: Path) -> None:
    """$<TARGET_PROPERTY:tgt,prop> is evaluated in the command and the
    working directory of a test, like in CMake."""
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    process_commands(
        [
            Command(name="add_executable", args=["myapp", "main.cpp"], line=1),
            Command(
                name="set_target_properties",
                args=["myapp", "PROPERTIES", "MYPROP", "hello"],
                line=2,
            ),
            Command(
                name="add_test",
                args=[
                    *("NAME", "mytest", "COMMAND", "echo"),
                    "$<TARGET_PROPERTY:myapp,MYPROP>",
                    "$<TARGET_PROPERTY:myapp,NAME>",
                    "WORKING_DIRECTORY",
                    "/tmp/$<TARGET_PROPERTY:myapp,MYPROP>",
                ],
                line=3,
            ),
        ],
        ctx,
    )

    ninja_path = tmp_path / "build.ninja"
    generate_ninja(ctx, ninja_path, "build")

    assert _in_dir("/tmp/hello", "echo hello myapp") in _unwrap(ninja_path.read_text())


def test_set_tests_properties_fixtures(tmp_path: Path) -> None:
    """FIXTURES_SETUP tests run before FIXTURES_REQUIRED ones, cleanup after."""
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")

    commands = [
        Command(name="add_test", args=["NAME", "persist", "COMMAND", "a"], line=1),
        Command(name="add_test", args=["NAME", "unpersist", "COMMAND", "b"], line=2),
        Command(name="add_test", args=["NAME", "other", "COMMAND", "c"], line=3),
        Command(name="add_test", args=["NAME", "cleanup", "COMMAND", "d"], line=4),
        Command(
            name="set_tests_properties",
            args=["persist", "PROPERTIES", "FIXTURES_SETUP", "eris_data"],
            line=5,
        ),
        Command(
            name="set_tests_properties",
            args=["unpersist", "PROPERTIES", "FIXTURES_REQUIRED", "eris_data"],
            line=6,
        ),
        Command(
            name="set_property",
            args=["TEST", "cleanup", "PROPERTY", "FIXTURES_CLEANUP", "eris_data"],
            line=7,
        ),
    ]
    process_commands(commands, ctx)

    assert ctx.tests[0].properties == {"FIXTURES_SETUP": "eris_data"}
    assert ctx.tests[1].properties == {"FIXTURES_REQUIRED": "eris_data"}

    ninja_path = tmp_path / "build.ninja"
    generate_ninja(ctx, ninja_path, "build")
    ninja_content = _unwrap(ninja_path.read_text())

    assert "build test_persist: test_run\n" in ninja_content
    assert "build test_unpersist: test_run || test_persist\n" in ninja_content
    assert "build test_other: test_run\n" in ninja_content
    assert (
        "build test_cleanup: test_run || test_persist test_unpersist\n"
        in ninja_content
    )
    assert (
        "build test-parallel_unpersist: test_run_parallel || test-parallel_persist\n"
        in ninja_content
    )


def test_add_test_quotes_arguments(tmp_path: Path) -> None:
    """Arguments with spaces, shell metacharacters or $ reach the test unchanged."""
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")

    commands = [
        Command(name="add_executable", args=["myapp", "main.cpp"], line=1),
        Command(
            name="add_test",
            args=["NAME", "mytest", "COMMAND", "myapp", "a b", "x && y", "$HOME"],
            line=2,
        ),
    ]
    process_commands(commands, ctx)

    ninja_path = tmp_path / "build.ninja"
    generate_ninja(ctx, ninja_path, "build")
    ninja_content = _unwrap(ninja_path.read_text())

    if platform.system() == "Windows":
        args = '"a b" "x && y" $$HOME'
    else:
        args = "'a b' 'x && y' '$$HOME'"
    assert _in_dir("$builddir", f"./myapp{EXE_EXT} {args}") in ninja_content


def test_add_test_arguments_are_expanded_once(tmp_path: Path) -> None:
    """Like in CMake, the "${...}" of a bracket argument reaches the test as it
    is, instead of being expanded again."""
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    ctx.variables["VAR"] = "value"

    commands = [
        Command(name="add_executable", args=["myapp", "main.cpp"], line=1),
        # Only the first "${VAR}" is a bracket argument.
        Command(
            name="add_test",
            args=["NAME", "mytest", "COMMAND", "myapp", "${VAR}", "${VAR}"],
            is_bracket=[False, False, False, False, True, False],
            line=2,
        ),
    ]
    process_commands(commands, ctx)

    ninja_path = tmp_path / "build.ninja"
    generate_ninja(ctx, ninja_path, "build")
    ninja_content = _unwrap(ninja_path.read_text())

    literal = "$${VAR}" if platform.system() == "Windows" else "'$${VAR}'"
    assert _in_dir("$builddir", f"./myapp{EXE_EXT} {literal} value") in ninja_content


def test_test_include_files(tmp_path: Path) -> None:
    """TEST_INCLUDE_FILES, as written by gtest/doctest_discover_tests(), are
    run after building everything, since that's when the tests are known."""
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    include_file = (tmp_path / "build" / "app_include.cmake").as_posix()
    commands = [
        Command(name="add_executable", args=["app", "main.cpp"], line=1),
        Command(
            name="set_property",
            args=["DIRECTORY", "APPEND", "PROPERTY", "TEST_INCLUDE_FILES", include_file],
            line=2,
        ),
    ]
    process_commands(commands, ctx)

    ninja_path = tmp_path / "build.ninja"
    generate_ninja(ctx, ninja_path, "build")
    ninja_content = _unwrap(ninja_path.read_text())

    assert (
        f"build test_app_include: test_run | $builddir/app{EXE_EXT}\n" in ninja_content
    )
    assert f"--run-test-include {include_file} $builddir\n" in ninja_content
    assert "build test: phony test_app_include\n" in ninja_content
    assert "build test-parallel: phony test-parallel_app_include\n" in ninja_content


def test_run_test_include(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """The tests of a TEST_INCLUDE_FILES script run like with CTest."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "build").mkdir()
    working_directory = tmp_path / "wd"
    working_directory.mkdir()
    python = f"[==[{sys.executable}]==]"
    include_file = tmp_path / "include.cmake"
    include_file.write_text(
        f"""\
add_test(passes {python} -c [==[import os; open("cwd.txt", "w").write(os.getcwd())]==])
set_tests_properties(passes PROPERTIES WORKING_DIRECTORY [==[{working_directory}]==] LABELS)
add_test(fails {python} -c [==[print("oops"); raise SystemExit(1)]==])
add_test(expected_failure {python} -c [==[raise SystemExit(1)]==])
set_tests_properties(expected_failure PROPERTIES WILL_FAIL TRUE)
add_test(disabled does-not-exist)
set_tests_properties(disabled PROPERTIES DISABLED TRUE)
"""
    )

    assert run_test_include(include_file, tmp_path / "build") == 1

    output = re.sub(r"\x1b\[[0-9;]*m", "", capfd.readouterr().out)
    assert "1/4 passes Passed" in output
    assert "2/4 fails Failed" in output
    assert "oops" in output
    assert "3/4 expected_failure Passed" in output
    assert "4/4 disabled Disabled" in output
    assert "1 of 4 tests failed:\n    fails\n" in output
    assert (working_directory / "cwd.txt").read_text() == str(working_directory)
