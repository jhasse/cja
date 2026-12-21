"""Tests for add_custom_target support."""

import platform
import re
from pathlib import Path

from cja.generator import BuildContext, process_commands
from cja.parser import Command
from tests.helpers import cd_command, join_command_lines

EXE_EXT = ".exe" if platform.system() == "Windows" else ""


def test_add_custom_target_minimal() -> None:
    """Test minimal add_custom_target with just a name."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(
            name="add_custom_target",
            args=["my_target"],
            line=1,
        ),
    ]

    process_commands(commands, ctx)

    assert len(ctx.custom_targets) == 1
    ct = ctx.custom_targets[0]
    assert ct.name == "my_target"
    assert ct.commands == []
    assert ct.depends == []
    assert ct.properties == {"EXCLUDE_FROM_ALL": "TRUE"}


def test_add_custom_target_all() -> None:
    """Test add_custom_target with ALL keyword."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(
            name="add_custom_target",
            args=["my_target", "ALL"],
            line=1,
        ),
    ]

    process_commands(commands, ctx)

    assert len(ctx.custom_targets) == 1
    ct = ctx.custom_targets[0]
    assert ct.name == "my_target"
    assert ct.properties == {}


def test_add_custom_target_with_command() -> None:
    """Test add_custom_target with COMMAND."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(
            name="add_custom_target",
            args=[
                "generate",
                "COMMAND",
                "echo",
                "hello",
            ],
            line=1,
        ),
    ]

    process_commands(commands, ctx)

    assert len(ctx.custom_targets) == 1
    ct = ctx.custom_targets[0]
    assert ct.name == "generate"
    assert ct.commands == [["echo", "hello"]]


def test_add_custom_target_with_depends() -> None:
    """Test add_custom_target with DEPENDS."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(
            name="add_custom_target",
            args=[
                "my_target",
                "DEPENDS",
                "file1.txt",
                "file2.txt",
            ],
            line=1,
        ),
    ]

    process_commands(commands, ctx)

    assert len(ctx.custom_targets) == 1
    ct = ctx.custom_targets[0]
    assert ct.depends == ["file1.txt", "file2.txt"]


def test_add_custom_target_all_command_depends() -> None:
    """Test add_custom_target with ALL, COMMAND, and DEPENDS."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(
            name="add_custom_target",
            args=[
                "my_target",
                "ALL",
                "COMMAND",
                "echo",
                "hello",
                "DEPENDS",
                "input.txt",
            ],
            line=1,
        ),
    ]

    process_commands(commands, ctx)

    ct = ctx.custom_targets[0]
    assert ct.name == "my_target"
    assert ct.properties == {}
    assert ct.commands == [["echo", "hello"]]
    assert ct.depends == ["input.txt"]


def test_add_custom_target_multiple_commands() -> None:
    """Test add_custom_target with multiple COMMAND sections."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(
            name="add_custom_target",
            args=[
                "my_target",
                "COMMAND",
                "echo",
                "first",
                "COMMAND",
                "echo",
                "second",
            ],
            line=1,
        ),
    ]

    process_commands(commands, ctx)

    ct = ctx.custom_targets[0]
    assert ct.commands == [["echo", "first"], ["echo", "second"]]


def test_add_custom_target_working_directory_verbatim() -> None:
    """Test add_custom_target with WORKING_DIRECTORY and VERBATIM."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(
            name="add_custom_target",
            args=[
                "my_target",
                "COMMAND",
                "echo",
                "hello",
                "WORKING_DIRECTORY",
                "subdir",
                "VERBATIM",
            ],
            line=1,
        ),
    ]

    process_commands(commands, ctx)

    ct = ctx.custom_targets[0]
    # Like in CMake, relative to the binary directory
    assert ct.working_directory == "build/subdir"
    assert ct.verbatim is True


def test_add_custom_target_integration(tmp_path: Path) -> None:
    """Integration test: verify custom target generates build.ninja correctly."""
    from cja.generator import configure

    source_dir = tmp_path
    cmake_content = """cmake_minimum_required(VERSION 3.10)
project(CustomTargetTest)

add_custom_target(
    run_script
    COMMAND echo "Running script"
)
"""
    (source_dir / "CMakeLists.txt").write_text(cmake_content)

    configure(source_dir, "build")

    ninja_file = source_dir / "build.ninja"
    assert ninja_file.exists()
    ninja_content = ninja_file.read_text()

    # Custom target should create a phony rule
    assert "build run_script: phony" in ninja_content


def test_add_custom_target_all_in_default(tmp_path: Path) -> None:
    """Test that ALL custom targets appear in default build."""
    from cja.generator import configure

    source_dir = tmp_path
    cmake_content = """cmake_minimum_required(VERSION 3.10)
project(CustomTargetAllTest)

add_custom_target(
    always_build ALL
    COMMAND echo "Always built"
)
"""
    (source_dir / "CMakeLists.txt").write_text(cmake_content)

    configure(source_dir, "build")

    ninja_file = source_dir / "build.ninja"
    ninja_content = ninja_file.read_text()

    # The custom target with ALL should be in the "all" phony target
    assert "build all: phony" in ninja_content
    assert "always_build" in ninja_content


def test_add_custom_target_depends_on_custom_command(tmp_path: Path) -> None:
    """Test custom target depending on custom command outputs."""
    from cja.generator import configure

    source_dir = tmp_path
    cmake_content = """cmake_minimum_required(VERSION 3.10)
project(DepTest)

add_custom_command(
    OUTPUT generated.txt
    COMMAND echo "hello" > generated.txt
)

add_custom_target(gen_target DEPENDS generated.txt)
"""
    (source_dir / "CMakeLists.txt").write_text(cmake_content)

    configure(source_dir, "build")

    ninja_file = source_dir / "build.ninja"
    ninja_content = ninja_file.read_text()

    # The custom target should depend on the custom command output with $builddir prefix
    assert "build gen_target: phony $builddir/generated.txt" in ninja_content


def test_add_custom_target_target_file_dir_working_directory(tmp_path: Path) -> None:
    """Test that $<TARGET_FILE_DIR:target> is resolved in WORKING_DIRECTORY."""
    from cja.generator import configure

    source_dir = tmp_path
    cmake_content = """\
cmake_minimum_required(VERSION 3.10)
project(TargetFileDirTest)

add_executable(myapp main.c)

add_custom_target(
    run_in_output_dir
    COMMAND echo hello
    WORKING_DIRECTORY $<TARGET_FILE_DIR:myapp>
)
"""
    (source_dir / "CMakeLists.txt").write_text(cmake_content)
    (source_dir / "main.c").write_text("int main() { return 0; }\n")

    configure(source_dir, "build")

    ninja_file = source_dir / "build.ninja"
    ninja_content = ninja_file.read_text()

    assert f"{cd_command('$builddir')} && echo hello" in ninja_content


def test_add_custom_target_target_file_in_command(tmp_path: Path) -> None:
    """Test that $<TARGET_FILE:target> is resolved in COMMAND arguments."""
    from cja.generator import configure

    source_dir = tmp_path
    cmake_content = """\
cmake_minimum_required(VERSION 3.10)
project(TargetFileTest)

add_executable(myapp main.c)

add_custom_target(
    run_app
    COMMAND $<TARGET_FILE:myapp> --flag
    VERBATIM
)
"""
    (source_dir / "CMakeLists.txt").write_text(cmake_content)
    (source_dir / "main.c").write_text("int main() { return 0; }\n")

    configure(source_dir, "build")

    ninja_file = source_dir / "build.ninja"
    ninja_content = ninja_file.read_text()

    assert "$builddir/myapp" in ninja_content
    assert "TARGET_FILE" not in ninja_content


def test_add_custom_target_target_file_with_working_directory(
    tmp_path: Path, monkeypatch
) -> None:
    """$<TARGET_FILE:...> must stay valid after a WORKING_DIRECTORY cd."""
    from cja.generator import configure

    cmake_content = """\
cmake_minimum_required(VERSION 3.10)
project(TargetFileWorkingDirTest)

add_executable(myapp main.c)

add_custom_target(
    run_app
    COMMAND env FOO=1 $<TARGET_FILE:myapp> --flag
    DEPENDS myapp
    WORKING_DIRECTORY ${CMAKE_BINARY_DIR}
    VERBATIM
)
"""
    (tmp_path / "CMakeLists.txt").write_text(cmake_content)
    (tmp_path / "main.c").write_text("int main() { return 0; }\n")

    # The CLI passes a relative source dir, so build paths must still end up absolute
    monkeypatch.chdir(tmp_path)
    configure(Path("."), "build")

    # Join ninja's "$\n" line continuations
    ninja_content = re.sub(r"\$\n *", "", (tmp_path / "build.ninja").read_text())
    build_dir = (tmp_path / "build").as_posix()

    cmd_line = next(line for line in ninja_content.splitlines() if "--flag" in line)
    run_app = f"env FOO=1 {build_dir}/myapp{EXE_EXT} --flag"
    assert cmd_line.strip() == f"cmd = {join_command_lines(cd_command('build'), run_app)}"
    assert "'$builddir/myapp'" not in cmd_line


def test_add_custom_target_uses_terminal(tmp_path: Path) -> None:
    """USES_TERMINAL runs the target's commands in ninja's console pool."""
    from cja.generator import configure

    (tmp_path / "CMakeLists.txt").write_text("""\
cmake_minimum_required(VERSION 3.10)
project(UsesTerminalTest)

add_custom_target(interactive COMMAND echo interactive USES_TERMINAL VERBATIM)
add_custom_target(plain COMMAND echo plain)
""")

    configure(tmp_path, "build")

    ninja_content = (tmp_path / "build.ninja").read_text()

    assert (
        "build $builddir/CMakeFiles/interactive: custom_command\n"
        "  pool = console\n"
    ) in ninja_content
    assert (
        "build $builddir/CMakeFiles/plain: custom_command\n  cmd =" in ninja_content
    )


def test_add_custom_target_without_arguments_is_skipped() -> None:
    """A call without arguments doesn't stop processing the rest of the file."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="add_custom_target", args=[], line=1),
        Command(name="set", args=["AFTER", "1"], line=2),
    ]
    process_commands(commands, ctx)
    assert ctx.variables["AFTER"] == "1"


def test_custom_target_properties(capsys) -> None:
    """Properties of custom targets can be set and read like those of other targets."""
    from cja.parser import parse

    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    process_commands(
        parse(
            "add_custom_target(docs COMMAND echo docs)\n"
            "add_custom_target(lint ALL COMMAND echo lint)\n"
            "set_target_properties(docs lint PROPERTIES FOLDER tools FILES a.md)\n"
            "set_property(TARGET docs APPEND PROPERTY FILES b.md c.md)\n"
            "get_target_property(DOCS_TYPE docs TYPE)\n"
            "get_target_property(DOCS_FILES docs FILES)\n"
            "get_target_property(LINT_FILES lint FILES)\n"
            "get_target_property(DOCS_EXCLUDED docs EXCLUDE_FROM_ALL)\n"
            "get_target_property(LINT_EXCLUDED lint EXCLUDE_FROM_ALL)\n"
            "get_property(DOCS_FOLDER TARGET docs PROPERTY FOLDER)\n"
            "get_property(DOCS_HAS_LABELS TARGET docs PROPERTY LABELS SET)\n"
            "add_library(mylib STATIC lib.c)\n"
            "target_compile_definitions(mylib PRIVATE"
            " FOLDER=$<TARGET_PROPERTY:docs,FOLDER>)\n"
        ),
        ctx,
        strict=True,
    )

    assert ctx.variables["DOCS_TYPE"] == "UTILITY"
    assert ctx.variables["DOCS_FILES"] == "a.md;b.md;c.md"
    assert ctx.variables["LINT_FILES"] == "a.md"
    assert ctx.variables["DOCS_EXCLUDED"] == "TRUE"
    assert ctx.variables["LINT_EXCLUDED"] == "LINT_EXCLUDED-NOTFOUND"
    assert ctx.variables["DOCS_FOLDER"] == "tools"
    assert ctx.variables["DOCS_HAS_LABELS"] == "0"
    lib = ctx.get_library("mylib")
    assert lib is not None
    assert lib.compile_definitions == ["FOLDER=tools"]
    assert capsys.readouterr().err == ""


def test_custom_target_exclude_from_all_property(tmp_path: Path) -> None:
    """EXCLUDE_FROM_ALL decides whether the default build runs a custom target."""
    from cja.generator import configure

    (tmp_path / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.10)\n"
        "project(CustomTargetExcludeTest NONE)\n"
        "add_custom_target(opted_in COMMAND echo in)\n"
        "add_custom_target(opted_out ALL COMMAND echo out)\n"
        "add_custom_target(untouched ALL COMMAND echo untouched)\n"
        "set_target_properties(opted_in PROPERTIES EXCLUDE_FROM_ALL FALSE)\n"
        "set_property(TARGET opted_out PROPERTY EXCLUDE_FROM_ALL ON)\n"
    )

    configure(tmp_path, "build")

    ninja_content = (tmp_path / "build.ninja").read_text()
    assert "build all: phony opted_in untouched\n" in ninja_content


def test_custom_target_escaped_semicolon_in_list(tmp_path: Path) -> None:
    r"""Like in CMake, an element "a\;b" of a list is one argument "a;b"."""
    from cja.generator import _quote_ninja_cmd_part, configure

    (tmp_path / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.10)\n"
        "project(EscapedSemicolonTest NONE)\n"
        r'set(ARGS "a\;b" c)' "\n"
        "add_custom_target(escaped COMMAND echo ${ARGS} VERBATIM)\n"
    )

    configure(tmp_path, "build")

    ninja_content = (tmp_path / "build.ninja").read_text()
    echo = f"echo {_quote_ninja_cmd_part('a;b')} c"
    assert f"cmd = {join_command_lines(cd_command('build'), echo)}\n" in ninja_content
