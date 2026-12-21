"""Tests for BISON_TARGET() command."""

import platform
import shutil
import subprocess
from pathlib import Path

import pytest

from cja.generator import BuildContext, configure, process_commands
from cja.parser import Command


def has_bison() -> bool:
    return shutil.which("bison") is not None


def test_bison_target_creates_custom_command() -> None:
    """BISON_TARGET adds a custom_command invoking bison with --defines."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="find_package", args=["BISON"], line=1),
        Command(
            name="bison_target",
            args=["MyParser", "parser.y", "parser.c"],
            line=2,
        ),
    ]
    process_commands(commands, ctx)

    assert len(ctx.custom_commands) == 1
    custom = ctx.custom_commands[0]
    assert custom.outputs == ["parser.c", "parser.h"]
    bison_argv = custom.commands[0]
    assert any(arg.startswith("--defines=") for arg in bison_argv)
    assert "-o" in bison_argv
    output_index = bison_argv.index("-o") + 1
    assert Path(bison_argv[output_index]).name == "parser.c"
    assert Path(bison_argv[-1]).name == "parser.y"
    # Like in CMake's FindBISON, it depends on the full path of the input
    input_path = Path("parser.y").resolve().as_posix()
    assert custom.depends == [input_path]

    assert ctx.variables["BISON_MyParser_DEFINED"] == "TRUE"
    assert ctx.variables["BISON_MyParser_INPUT"] == input_path
    # Like in CMake's FindBISON, the outputs are as they're given, which is
    # about the binary directory, where they're generated.
    assert ctx.variables["BISON_MyParser_OUTPUT_SOURCE"] == "parser.c"
    assert ctx.variables["BISON_MyParser_OUTPUT_HEADER"] == "parser.h"
    assert ctx.variables["BISON_MyParser_OUTPUTS"] == "parser.c;parser.h"


def test_bison_target_cpp_default_header() -> None:
    """A .cpp output picks .hpp as the default header extension."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="find_package", args=["BISON"], line=1),
        Command(
            name="bison_target",
            args=["MyParser", "parser.yy", "parser.cpp"],
            line=2,
        ),
    ]
    process_commands(commands, ctx)

    assert ctx.variables["BISON_MyParser_OUTPUT_HEADER"] == "parser.hpp"
    assert "parser.hpp" in ctx.custom_commands[0].outputs


def test_bison_target_defines_file_override() -> None:
    """DEFINES_FILE overrides the default header path."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="find_package", args=["BISON"], line=1),
        Command(
            name="bison_target",
            args=[
                "MyParser",
                "parser.y",
                "parser.c",
                "DEFINES_FILE",
                "tokens.h",
            ],
            line=2,
        ),
    ]
    process_commands(commands, ctx)

    assert ctx.variables["BISON_MyParser_OUTPUT_HEADER"] == "tokens.h"
    assert "tokens.h" in ctx.custom_commands[0].outputs
    assert any(
        arg.startswith("--defines=")
        and Path(arg.split("=", 1)[1]).name == "tokens.h"
        for arg in ctx.custom_commands[0].commands[0]
    )


def test_bison_target_report_file() -> None:
    """REPORT_FILE adds the output and the --report-file flag."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="find_package", args=["BISON"], line=1),
        Command(
            name="bison_target",
            args=[
                "MyParser",
                "parser.y",
                "parser.c",
                "REPORT_FILE",
                "parser.output",
            ],
            line=2,
        ),
    ]
    process_commands(commands, ctx)

    assert (
        ctx.variables["BISON_MyParser_REPORT_FILE"]
        == Path("build", "parser.output").resolve().as_posix()
    )
    assert "parser.output" in ctx.custom_commands[0].outputs
    assert any(
        arg.startswith("--report-file=")
        and Path(arg.split("=", 1)[1]).name == "parser.output"
        for arg in ctx.custom_commands[0].commands[0]
    )


@pytest.mark.skipif(not has_bison(), reason="bison not found")
@pytest.mark.parametrize("output_dir", ["BINARY", "SOURCE"])
def test_bison_target_end_to_end(tmp_path: Path, output_dir: str) -> None:
    """Verify a full configure/build cycle using BISON_TARGET, also with the
    output in the source directory."""
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "parser.y").write_text(
        "%{\n"
        "#include <stdio.h>\n"
        "int yylex(void);\n"
        "void yyerror(const char *s);\n"
        "%}\n"
        "%token NUM\n"
        "%%\n"
        "input: NUM { printf(\"got num\\n\"); } ;\n"
        "%%\n"
        "int yylex(void) { return 0; }\n"
        "void yyerror(const char *s) { (void)s; }\n"
        "int main(void) { return yyparse(); }\n"
    )
    (source_dir / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.10)\n"
        "project(bison_demo C)\n"
        "find_package(BISON REQUIRED)\n"
        "BISON_TARGET(MyParser parser.y "
        f"${{CMAKE_CURRENT_{output_dir}_DIR}}/parser.c)\n"
        "add_executable(demo ${BISON_MyParser_OUTPUT_SOURCE})\n"
    )

    configure(source_dir, "build")
    ninja_manifest = source_dir / "build.ninja"
    assert ninja_manifest.exists()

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
    output_path = source_dir / "build" if output_dir == "BINARY" else source_dir
    assert (output_path / "parser.c").exists()
    assert (output_path / "parser.h").exists()
    rebuild = subprocess.run(
        [ninja, "-f", str(ninja_manifest)],
        cwd=source_dir,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "no work to do" in rebuild.stdout


@pytest.mark.skipif(
    not has_bison() or shutil.which("flex") is None or shutil.which("ninja") is None,
    reason="bison, flex or ninja not found",
)
def test_bison_and_flex_targets_in_subdirectory(tmp_path: Path) -> None:
    """Like in CMake, the variables of BISON_TARGET() and FLEX_TARGET() can
    be the sources of a target in a subdirectory: the outputs of BISON_TARGET()
    are as they're given, about its binary directory, and the ones of
    FLEX_TARGET() are full paths."""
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
    (sub / "main.c").write_text(
        "int yyparse(void);\nint main(void) { return yyparse(); }\n"
    )
    (sub / "CMakeLists.txt").write_text(
        "find_package(BISON REQUIRED)\n"
        "find_package(FLEX REQUIRED)\n"
        "BISON_TARGET(parser calc.y parser.c)\n"
        "FLEX_TARGET(lexer lex.l lexer.c)\n"
        "include_directories(${CMAKE_CURRENT_BINARY_DIR})\n"
        "add_executable(calc main.c ${BISON_parser_OUTPUTS} ${FLEX_lexer_OUTPUTS})\n"
    )
    (tmp_path / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\n"
        "project(calc C)\n"
        "add_subdirectory(sub other_build)\n"
    )

    configure(tmp_path, "build", strict=True)

    def ninja() -> str:
        result = subprocess.run(
            ["ninja"], cwd=tmp_path, capture_output=True, text=True, check=False
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout

    ninja()
    assert "no work to do" in ninja()
    exe = "calc.exe" if platform.system() == "Windows" else "calc"
    assert (tmp_path / "build" / "other_build" / exe).exists()
