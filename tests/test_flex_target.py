"""Tests for FLEX_TARGET() command."""

import platform
import shutil
import subprocess
from pathlib import Path

import pytest

from cja.generator import BuildContext, configure, process_commands
from cja.parser import Command


def has_flex() -> bool:
    return shutil.which("flex") is not None


def test_flex_target_creates_custom_command() -> None:
    """FLEX_TARGET adds a custom_command running flex with -o."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="find_package", args=["FLEX"], line=1),
        Command(
            name="flex_target",
            args=["MyScanner", "scanner.l", "scanner.c"],
            line=2,
        ),
    ]
    process_commands(commands, ctx)

    assert len(ctx.custom_commands) == 1
    custom = ctx.custom_commands[0]
    assert custom.outputs == ["scanner.c"]
    assert len(custom.commands) == 1
    flex_argv = custom.commands[0]
    assert "-o" in flex_argv
    output_index = flex_argv.index("-o") + 1
    # Paths in the flex command are source-dir-relative; the FlexOutput is
    # anchored to the build dir (CMAKE_CURRENT_BINARY_DIR), not the source dir.
    assert flex_argv[output_index] == "build/scanner.c"
    assert flex_argv[-1] == "scanner.l"
    # Like in CMake's FindFLEX, it depends on the full path of the input
    input_path = Path("scanner.l").resolve().as_posix()
    assert custom.depends == [input_path]
    assert custom.main_dependency == input_path

    assert ctx.variables["FLEX_MyScanner_DEFINED"] == "TRUE"
    # Like in CMake's FindFLEX, these are full paths, so that they can be
    # used in other directories too, and FlexOutput is in the binary directory.
    assert ctx.variables["FLEX_MyScanner_INPUT"] == input_path
    assert (
        ctx.variables["FLEX_MyScanner_OUTPUTS"]
        == Path("build", "scanner.c").resolve().as_posix()
    )


def test_flex_target_with_defines_file() -> None:
    """FLEX_TARGET with DEFINES_FILE adds --header-file and sets OUTPUT_HEADER."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="find_package", args=["FLEX"], line=1),
        Command(
            name="flex_target",
            args=[
                "MyScanner",
                "scanner.l",
                "scanner.c",
                "DEFINES_FILE",
                "scanner.h",
            ],
            line=2,
        ),
    ]
    process_commands(commands, ctx)

    # As it's given, like in CMake
    assert ctx.variables["FLEX_MyScanner_OUTPUT_HEADER"] == "scanner.h"
    assert "scanner.h" in ctx.custom_commands[0].outputs
    assert any(
        arg.startswith("--header-file=")
        and Path(arg.split("=", 1)[1]).name == "scanner.h"
        for arg in ctx.custom_commands[0].commands[0]
    )


def test_flex_target_compile_flags() -> None:
    """COMPILE_FLAGS are split and passed through to the flex invocation."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="find_package", args=["FLEX"], line=1),
        Command(
            name="flex_target",
            args=[
                "MyScanner",
                "scanner.l",
                "scanner.c",
                "COMPILE_FLAGS",
                "--debug -B",
            ],
            line=2,
        ),
    ]
    process_commands(commands, ctx)

    cmd_args = ctx.custom_commands[0].commands[0]
    assert "--debug" in cmd_args
    assert "-B" in cmd_args


@pytest.mark.skipif(not has_flex(), reason="flex not found")
def test_flex_target_end_to_end(tmp_path: Path) -> None:
    """Verify a full configure/build/run cycle using FLEX_TARGET."""
    import subprocess

    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "scanner.l").write_text(
        "%%\n"
        '[a-z]+    { printf("word\\n"); }\n'
        '\\n        { return 0; }\n'
        ".         { }\n"
        "%%\n"
        "int yywrap(void) { return 1; }\n"
        "int main(void) { return yylex(); }\n"
    )
    (source_dir / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.10)\n"
        "project(flex_demo C)\n"
        "find_package(FLEX REQUIRED)\n"
        "FLEX_TARGET(MyScanner scanner.l scanner.c)\n"
        "add_executable(demo ${FLEX_MyScanner_OUTPUTS})\n"
    )

    configure(source_dir, "build")
    ninja_manifest = source_dir / "build.ninja"
    assert ninja_manifest.exists()

    # Sources written as "<build_rel>/<name>" (the form FLEX_<Name>_OUTPUTS
    # takes for a relative FlexOutput) should be normalized back to a
    # custom-command output, so the obj lands at $builddir/<target>_<stem>.o
    # rather than $builddir/<build_rel>/<target>_<stem>.o.
    manifest_text = ninja_manifest.read_text()
    assert "$builddir/demo_scanner.o: cc $builddir/scanner.c" in manifest_text
    assert "$builddir/build/demo_scanner.o" not in manifest_text

    ninja = shutil.which("ninja")
    if ninja is None:
        pytest.skip("ninja not available")
    result = subprocess.run(
        [ninja, "-f", str(ninja_manifest)],
        cwd=source_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (
        f"ninja failed: stdout={result.stdout!r} stderr={result.stderr!r}"
    )
    assert (source_dir / "build" / "scanner.c").exists()


@pytest.mark.skipif(
    not has_flex() or shutil.which("bison") is None or shutil.which("ninja") is None,
    reason="flex, bison or ninja not found",
)
@pytest.mark.parametrize(
    ("top_bison", "sub_bison"),
    [
        ("", "BISON_TARGET(parser calc.y parser.c)\n"),
        ("", "BISON_TARGET(parser calc.y ${CMAKE_CURRENT_BINARY_DIR}/parser.c)\n"),
        ("BISON_TARGET(parser sub/calc.y parser.c)\n", ""),
    ],
)
def test_add_flex_bison_dependency(
    tmp_path: Path, top_bison: str, sub_bison: str
) -> None:
    """Like in CMake, ADD_FLEX_BISON_DEPENDENCY() makes the header of the
    BISON_TARGET() a dependency of the outputs of the FLEX_TARGET(), for a
    target without the header among its sources too.

    A relative header is about the top-level binary directory, like in CMake,
    unless BISON_TARGET() makes it in the current one."""
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "calc.y").write_text(
        "%{\nint yylex(void);\nvoid yyerror(const char *s) { (void)s; }\n%}\n"
        "%token NUM\n%%\ninput: | input NUM ;\n%%\n"
    )
    (sub / "lex.l").write_text(
        '%option noyywrap\n%{\n#include "parser.h"\n%}\n%%\n'
        "[0-9]+ { return NUM; }\n.|\\n ;\n%%\n"
    )
    (sub / "CMakeLists.txt").write_text(
        f"{sub_bison}"
        "FLEX_TARGET(lexer lex.l lexer.c)\n"
        "ADD_FLEX_BISON_DEPENDENCY(lexer parser)\n"
        "add_library(lexer STATIC ${FLEX_lexer_OUTPUTS})\n"
        "target_include_directories(lexer\n"
        "  PRIVATE ${CMAKE_BINARY_DIR} ${CMAKE_CURRENT_BINARY_DIR})\n"
    )
    (tmp_path / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\n"
        "project(calc C)\n"
        "find_package(BISON REQUIRED)\n"
        "find_package(FLEX REQUIRED)\n"
        f"{top_bison}"
        "add_subdirectory(sub other_build)\n"
    )

    configure(tmp_path, "build", strict=True)

    library = "liblexer" + (".lib" if platform.system() == "Windows" else ".a")

    def ninja() -> str:
        result = subprocess.run(
            ["ninja", f"build/other_build/{library}"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout

    ninja()
    assert "no work to do" in ninja()


def test_add_flex_bison_dependency_without_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Like in CMake, it's an error if the targets don't exist, but configuring
    goes on before it fails."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "CMakeLists.txt").write_text(
        "ADD_FLEX_BISON_DEPENDENCY(lexer parser)\nmessage(STATUS after)\n"
    )
    with pytest.raises(SystemExit) as exc_info:
        configure(tmp_path, "build")
    assert exc_info.value.code == 1
    out, err = capsys.readouterr()
    assert "Flex target `lexer' does not exist." in err
    assert "Bison target `parser' does not exist." in err
    assert "after" in out
