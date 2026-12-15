"""Tests for execute_process command."""

import sys
from pathlib import Path

import pytest

from cja.generator import BuildContext, process_commands
from cja.parser import Command


def test_execute_process_basic() -> None:
    """Test basic execute_process with output variable."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(
            name="execute_process",
            args=[
                "COMMAND",
                sys.executable,
                "-c",
                "print('hello')",
                "OUTPUT_VARIABLE",
                "OUT",
            ],
            line=1,
        )
    ]
    process_commands(commands, ctx)

    assert "OUT" in ctx.variables
    assert "hello" in ctx.variables["OUT"]


def test_execute_process_result_variable() -> None:
    """Test execute_process with result variable."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(
            name="execute_process",
            args=[
                "COMMAND",
                sys.executable,
                "-c",
                "import sys; sys.exit(0)",
                "RESULT_VARIABLE",
                "RES",
            ],
            line=1,
        )
    ]
    process_commands(commands, ctx)

    assert ctx.variables["RES"] == "0"


def test_execute_process_strip_whitespace() -> None:
    """Test execute_process with OUTPUT_STRIP_TRAILING_WHITESPACE."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(
            name="execute_process",
            args=[
                "COMMAND",
                sys.executable,
                "-c",
                "print('hello')",
                "OUTPUT_VARIABLE",
                "OUT",
                "OUTPUT_STRIP_TRAILING_WHITESPACE",
            ],
            line=1,
        )
    ]
    process_commands(commands, ctx)

    assert ctx.variables["OUT"] == "hello"


def test_execute_process_working_directory(tmp_path: Path) -> None:
    """Test execute_process with WORKING_DIRECTORY."""
    # Create a subdirectory
    subdir = tmp_path / "subdir"
    subdir.mkdir()

    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(
            name="execute_process",
            args=[
                "COMMAND",
                sys.executable,
                "-c",
                "import os\nprint(os.getcwd())",
                "WORKING_DIRECTORY",
                str(subdir),
                "OUTPUT_VARIABLE",
                "OUT",
                "OUTPUT_STRIP_TRAILING_WHITESPACE",
            ],
            line=1,
        )
    ]
    process_commands(commands, ctx)

    assert ctx.variables["OUT"] == str(subdir)


def test_execute_process_error_variable() -> None:
    """Test execute_process with ERROR_VARIABLE."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(
            name="execute_process",
            args=[
                "COMMAND",
                sys.executable,
                "-c",
                "import sys\nprint('error', file=sys.stderr)",
                "ERROR_VARIABLE",
                "ERR",
                "ERROR_STRIP_TRAILING_WHITESPACE",
            ],
            line=1,
        )
    ]
    process_commands(commands, ctx)

    assert ctx.variables["ERR"] == "error"


def test_execute_process_output_quiet(capsys: pytest.CaptureFixture[str]) -> None:
    """Test execute_process with OUTPUT_QUIET."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(
            name="execute_process",
            args=[
                "COMMAND",
                sys.executable,
                "-c",
                "print('quiet-stdout')",
                "OUTPUT_QUIET",
                "OUTPUT_VARIABLE",
                "OUT",
            ],
            line=1,
        )
    ]
    process_commands(commands, ctx)

    captured = capsys.readouterr()
    assert captured.out == ""
    assert ctx.variables["OUT"] == ""


def test_execute_process_error_quiet(capsys: pytest.CaptureFixture[str]) -> None:
    """Test execute_process with ERROR_QUIET."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(
            name="execute_process",
            args=[
                "COMMAND",
                sys.executable,
                "-c",
                "import sys\nprint('quiet-stderr', file=sys.stderr)",
                "ERROR_QUIET",
                "ERROR_VARIABLE",
                "ERR",
            ],
            line=1,
        )
    ]
    process_commands(commands, ctx)

    captured = capsys.readouterr()
    assert captured.err == ""
    assert ctx.variables["ERR"] == ""


def test_execute_process_command_not_found() -> None:
    """Test execute_process with non-existent command."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(
            name="execute_process",
            args=[
                "COMMAND",
                "nonexistent_command_12345",
                "RESULT_VARIABLE",
                "RES",
            ],
            line=1,
        )
    ]
    process_commands(commands, ctx)

    assert ctx.variables["RES"] == "1"


def test_execute_process_empty_argument_filtered() -> None:
    """An empty argument (e.g. from an undefined variable expansion) must not
    crash and should be filtered out, matching CMake's behavior where an
    unquoted ``${UNDEFINED}`` produces no argument at all.
    """
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(
            name="execute_process",
            args=[
                "COMMAND",
                "",  # simulates ${CMAKE_LINKER} expanding to empty
                sys.executable,
                "-c",
                "print('ok')",
                "OUTPUT_VARIABLE",
                "OUT",
                "OUTPUT_STRIP_TRAILING_WHITESPACE",
                "RESULT_VARIABLE",
                "RES",
            ],
            line=1,
        )
    ]
    process_commands(commands, ctx)

    assert ctx.variables["RES"] == "0"
    assert ctx.variables["OUT"] == "ok"


def test_execute_process_all_empty_command() -> None:
    """A command made entirely of empty arguments should not crash and should
    set RESULT_VARIABLE to a non-zero value.
    """
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(
            name="execute_process",
            args=[
                "COMMAND",
                "",
                "RESULT_VARIABLE",
                "RES",
                "OUTPUT_VARIABLE",
                "OUT",
                "ERROR_VARIABLE",
                "ERR",
            ],
            line=1,
        )
    ]
    process_commands(commands, ctx)

    assert ctx.variables["RES"] == "1"
    assert ctx.variables["OUT"] == ""
    assert ctx.variables["ERR"] == ""


def test_execute_process_oserror_does_not_crash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A generic OSError from ``subprocess.run`` (e.g. WinError 87 on Windows
    when an invalid executable path is given) must be handled gracefully.
    """
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))

    def fake_run(cmd, **kwargs):  # type: ignore[no-untyped-def]
        raise OSError(87, "The parameter is incorrect")

    monkeypatch.setattr("cja.generator.subprocess.run", fake_run)

    commands = [
        Command(
            name="execute_process",
            args=[
                "COMMAND",
                "some_command",
                "RESULT_VARIABLE",
                "RES",
            ],
            line=1,
        )
    ]
    process_commands(commands, ctx)

    assert ctx.variables["RES"] == "1"


def test_execute_process_command_error_is_fatal_any(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """COMMAND_ERROR_IS_FATAL ANY should raise on non-zero exit."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))

    def fake_run(cmd, **kwargs):  # type: ignore[no-untyped-def]
        return type(
            "Result",
            (),
            {"returncode": 1, "stdout": "", "stderr": "boom"},
        )()

    monkeypatch.setattr("cja.generator.subprocess.run", fake_run)

    commands = [
        Command(
            name="execute_process",
            args=[
                "COMMAND",
                "git",
                "submodule",
                "update",
                "--init",
                "subprojects/spine-runtimes",
                "COMMAND_ERROR_IS_FATAL",
                "ANY",
            ],
            line=1,
        )
    ]

    with pytest.raises(SystemExit):
        process_commands(commands, ctx)


def test_execute_process_pipeline() -> None:
    """Multiple COMMANDs share the error output, and each one has a result."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    # No ";" as that would split the arguments.
    first = "import sys\nsys.stderr.write('e1\\n')\nsys.exit(3)"
    last = "import sys\nprint(repr(sys.stdin.read()))\nsys.stderr.write('e2\\n')"
    commands = [
        Command(
            name="execute_process",
            args=[
                *["COMMAND", sys.executable, "-c", first],
                *["COMMAND", "nonexistent_command_xyz"],
                *["COMMAND", sys.executable, "-c", last],
                *["OUTPUT_VARIABLE", "OUT", "ERROR_VARIABLE", "ERR"],
                *["RESULT_VARIABLE", "RES", "RESULTS_VARIABLE", "ALL"],
            ],
            line=1,
        )
    ]
    process_commands(commands, ctx)

    assert ctx.variables["OUT"].strip() == "''"
    # The commands run concurrently, so their errors can come in any order.
    assert sorted(ctx.variables["ERR"].splitlines()) == ["e1", "e2"]
    assert ctx.variables["RES"] == "0"
    assert ctx.variables["ALL"] == "3;1;0"


def test_execute_process_pipeline_output() -> None:
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    second = "import sys\nprint(''.join(sorted(sys.stdin.read().splitlines())))"
    commands = [
        Command(
            name="execute_process",
            args=[
                *["COMMAND", sys.executable, "-c", "print('b')\nprint('a')"],
                *["COMMAND", sys.executable, "-c", second],
                *["OUTPUT_VARIABLE", "OUT", "OUTPUT_STRIP_TRAILING_WHITESPACE"],
            ],
            line=1,
        )
    ]
    process_commands(commands, ctx)
    assert ctx.variables["OUT"] == "ab"


def test_execute_process_arguments_are_expanded_once(tmp_path: Path) -> None:
    """Like in CMake, the "${...}" of a bracket argument reaches the command
    and the working directory as it is, instead of being expanded again."""
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    ctx.variables["VAR"] = "value"
    (tmp_path / "${VAR}").mkdir()
    script = "import os, sys; print(sys.argv[1], os.path.basename(os.getcwd()))"
    args = [
        "COMMAND",
        sys.executable,
        "-c",
        script,
        "${VAR}",
        "WORKING_DIRECTORY",
        f"{tmp_path.as_posix()}/${{VAR}}",
        "OUTPUT_VARIABLE",
        "OUT",
        "OUTPUT_STRIP_TRAILING_WHITESPACE",
    ]
    bracket = [arg == script or "${VAR}" in arg for arg in args]
    commands = [Command(name="execute_process", args=args, is_bracket=bracket, line=1)]

    process_commands(commands, ctx, strict=True)

    assert ctx.variables["OUT"] == "${VAR} ${VAR}"


def test_execute_process_output_files(tmp_path: Path) -> None:
    """Like in CMake, OUTPUT_FILE and ERROR_FILE are relative to the working
    directory, can be the same, and leave nothing for the variables."""
    (tmp_path / "sub").mkdir()
    code = "import sys; print('out', flush=True); print('err', file=sys.stderr)"
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    base = ["COMMAND", sys.executable, "-c", code, "WORKING_DIRECTORY", str(tmp_path / "sub")]
    for files in (
        ["OUTPUT_FILE", "out.txt", "ERROR_FILE", "err.txt"],
        ["OUTPUT_FILE", "both.txt", "ERROR_FILE", "both.txt", "OUTPUT_VARIABLE", "OUT"],
    ):
        args = [*base, *files]
        command = Command(
            name="execute_process", args=args, is_quoted=[True] * len(args), line=1
        )
        process_commands([command], ctx, strict=True)

    assert (tmp_path / "sub" / "out.txt").read_text() == "out\n"
    assert (tmp_path / "sub" / "err.txt").read_text() == "err\n"
    assert (tmp_path / "sub" / "both.txt").read_text() == "out\nerr\n"
    assert ctx.variables["OUT"] == ""


def test_execute_process_output_file_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    path = str(tmp_path / "missing" / "out.txt")
    args = ["COMMAND", sys.executable, "--version", "OUTPUT_FILE", path]
    with pytest.raises(SystemExit):
        process_commands([Command(name="execute_process", args=args, line=1)], ctx)
    assert "execute_process could not open" in capsys.readouterr().err


def test_execute_process_cmake_command(tmp_path: Path) -> None:
    """CMAKE_COMMAND is one argument, also if cja is started with several."""
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    ctx.cja_cmd = [sys.executable, "-m", "cja"]
    ctx.variables["CMAKE_COMMAND"] = " ".join(ctx.cja_cmd)
    args = ["COMMAND", "${CMAKE_COMMAND}", "-E", "echo", "hi", "OUTPUT_VARIABLE", "OUT"]
    process_commands([Command(name="execute_process", args=args, line=1)], ctx)
    assert ctx.variables["OUT"] == "hi\n"
