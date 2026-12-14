"""Tests for add_custom_command(DEPFILE)."""

import hashlib
import os
import re
import subprocess
import time
from pathlib import Path

import pytest

from cja.depfile import DepfileRule, format_depfile, parse_depfile, transform_depfile
from cja.generator import BuildContext, configure, process_commands
from cja.parser import parse


def _configure(root: Path, body: str) -> str:
    """The build.ninja of a project, with unwrapped lines."""
    (root / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\nproject(Depfile NONE)\n" + body
    )
    configure(root, "build", strict=True, quiet=True)
    return re.sub(r"\$\n\s*", "", (root / "build.ninja").read_text())


def _edge(ninja: str, output: str) -> list[str]:
    """The build statement of an output with its variables."""
    lines = ninja.splitlines()
    index = next(i for i, line in enumerate(lines) if line.startswith(f"build {output}"))
    end = next(i for i in range(index + 1, len(lines)) if not lines[i].startswith("  "))
    return lines[index:end]


def _transformed(depfile: str) -> str:
    """The depfile that ninja reads for a DEPFILE, in the build directory."""
    return f"CMakeFiles/d/{hashlib.sha256(depfile.encode()).hexdigest()}.d"


def test_depfile_is_kept_with_its_binary_dir(tmp_path: Path) -> None:
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    process_commands(
        parse("add_custom_command(OUTPUT out.txt COMMAND gen DEPFILE out.d VERBATIM)"),
        ctx,
        strict=True,
    )

    (custom,) = ctx.custom_commands
    assert custom.depfile == "out.d"
    assert custom.binary_dir == (tmp_path / "build").as_posix()
    assert custom.verbatim


def test_depfile_is_transformed_for_ninja(tmp_path: Path) -> None:
    """Ninja gets a depfile with the paths it knows, written after the
    commands, and keeps what's in there in its deps log."""
    root = tmp_path.resolve().as_posix()
    ninja = _configure(
        tmp_path,
        "add_custom_command(OUTPUT out.txt COMMAND gen out.txt out.d DEPFILE out.d)\n",
    )

    transformed = _transformed(f"{root}/build/out.d")
    edge = _edge(ninja, "$builddir/out.txt")
    assert f"  depfile = $builddir/{transformed}" in edge
    assert "  deps = gcc" in edge
    (cmd,) = (line for line in edge if line.startswith("  cmd = "))
    assert " && gen out.txt out.d && " in cmd
    assert cmd.rstrip('"').endswith(
        f" --transform-depfile {root}/build/out.d {root}/build/{transformed}"
        f" {root}/build {root}"
    )


def test_command_without_depfile_has_none(tmp_path: Path) -> None:
    ninja = _configure(tmp_path, "add_custom_command(OUTPUT out.txt COMMAND gen)\n")

    edge = _edge(ninja, "$builddir/out.txt")
    assert not any("depfile" in line or "deps" in line for line in edge)


def test_relative_depfile_is_in_the_current_binary_dir(tmp_path: Path) -> None:
    """Like in CMake, also for the relative paths in it."""
    root = tmp_path.resolve().as_posix()
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "CMakeLists.txt").write_text(
        "add_custom_command(OUTPUT out.txt COMMAND gen DEPFILE deps/out.d)\n"
    )
    ninja = _configure(tmp_path, "add_subdirectory(sub)\n")

    transformed = _transformed(f"{root}/build/sub/deps/out.d")
    edge = _edge(ninja, "$builddir/sub/out.txt")
    assert f"  depfile = $builddir/{transformed}" in edge
    (cmd,) = (line for line in edge if line.startswith("  cmd = "))
    assert cmd.rstrip('"').endswith(
        f" --transform-depfile {root}/build/sub/deps/out.d"
        f" {root}/build/{transformed} {root}/build/sub {root}"
    )


def test_depfile_with_generator_expression(tmp_path: Path) -> None:
    root = tmp_path.resolve().as_posix()
    ninja = _configure(
        tmp_path,
        "add_custom_command(OUTPUT out.txt COMMAND gen\n"
        "    DEPFILE ${CMAKE_BINARY_DIR}/$<1:gen>/out.d)\n"
        "add_custom_command(OUTPUT none.txt COMMAND gen DEPFILE $<0:none.d>)\n",
    )

    transformed = _transformed(f"{root}/build/gen/out.d")
    assert f"  depfile = $builddir/{transformed}" in _edge(ninja, "$builddir/out.txt")
    none = _edge(ninja, "$builddir/none.txt")
    assert not any("depfile" in line for line in none)


def test_changed_file_of_the_depfile_runs_the_command_again(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    # The paths in the depfile are relative to the binary directory of the
    # command, build/sub
    (tmp_path / "sub" / "CMakeLists.txt").write_text("""\
add_custom_command(
    OUTPUT out.txt second.txt
    BYPRODUCTS out.d
    COMMAND ${CMAKE_COMMAND} -E copy ${CMAKE_SOURCE_DIR}/in.txt out.txt
    COMMAND ${CMAKE_COMMAND} -E copy ${CMAKE_SOURCE_DIR}/in.txt second.txt
    COMMAND ${CMAKE_COMMAND} -E echo "out.txt: ../../in.txt" > out.d
    WORKING_DIRECTORY ${CMAKE_CURRENT_BINARY_DIR}
    DEPFILE out.d
    VERBATIM)
add_custom_target(gen ALL DEPENDS out.txt)
""")
    source = tmp_path / "in.txt"
    output = tmp_path / "build" / "sub" / "out.txt"

    def write_source(content: str, age: int) -> None:
        """In the past, as the copies get the time of the source."""
        source.write_text(content)
        modified = time.time() - age
        os.utime(source, (modified, modified))

    def ninja() -> str:
        result = subprocess.run(
            ["ninja"], cwd=tmp_path, check=True, capture_output=True, text=True
        )
        return result.stdout

    write_source("first\n", 100)
    _configure(tmp_path, "add_subdirectory(sub)\n")
    ninja()
    assert output.read_text() == "first\n"
    # The depfile of the command itself is left alone
    assert (tmp_path / "build" / "sub" / "out.d").exists()
    assert "no work to do" in ninja()

    write_source("second\n", 50)
    ninja()
    assert output.read_text() == "second\n"
    assert "no work to do" in ninja()


def test_parse_depfile() -> None:
    rules = parse_depfile(
        "out.txt other.txt: a.txt \\\n"
        "  dir/b.txt\\\n"
        " with\\ space.txt hash\\#.txt dollar$$.txt\n"
        "\n"
        "C:/out.txt: C:/in.txt C:\\dir\\in.txt\r\n"
        "nothing:\n"
        "last: end"
    )

    assert rules == [
        DepfileRule(
            ["out.txt", "other.txt"],
            ["a.txt", "dir/b.txt", "with space.txt", "hash#.txt", "dollar$.txt"],
        ),
        DepfileRule(["C:/out.txt"], ["C:/in.txt", "C:\\dir\\in.txt"]),
        DepfileRule(["nothing"], []),
        DepfileRule(["last"], ["end"]),
    ]


def test_parse_depfile_backslashes_before_a_space() -> None:
    """Like in CMake and ninja, an odd number of them escapes the space."""
    (rule,) = parse_depfile("out: a\\\\ b\\\\\\ c\n")

    assert rule.dependencies == ["a\\\\", "b\\ c"]


def test_parse_depfile_without_colon() -> None:
    with pytest.raises(ValueError, match="expected ':' after 'out.txt in.txt'"):
        parse_depfile("out.txt in.txt\n")


def test_format_depfile() -> None:
    rules = [
        DepfileRule(["out.txt", "other.txt"], ["a.txt", "with space.txt"]),
        DepfileRule(["nothing"], []),
        DepfileRule(["out"], ["hash#.txt", "dollar$.txt", "back\\ slash.txt"]),
    ]

    content = format_depfile(rules)

    assert content == (
        "out.txt \\\n  other.txt: \\\n  a.txt \\\n  with\\ space.txt\n"
        "nothing:\n"
        "out: \\\n  hash\\#.txt \\\n  dollar$$.txt \\\n  back\\\\\\ slash.txt\n"
    )
    assert parse_depfile(content) == rules


def test_transform_depfile(tmp_path: Path) -> None:
    """Relative paths are about the binary directory of the command. Ninja
    knows the files in the top-level source directory by their relative paths
    and the other ones by their absolute paths."""
    source_dir = tmp_path / "project"
    binary_dir = source_dir / "build" / "sub"
    outside = (tmp_path / "outside.txt").as_posix()
    depfile = binary_dir / "out.d"
    depfile.parent.mkdir(parents=True)
    depfile.write_text(
        f"out.txt: generated.h ../../sub/in.txt {source_dir.as_posix()}/src/a.txt"
        f" {binary_dir.as_posix()}/../b.h ../../../outside.txt {outside}\n"
    )
    output = source_dir / "build" / "CMakeFiles" / "d" / "hash.d"

    assert transform_depfile(depfile, output, binary_dir, source_dir) == 0

    assert parse_depfile(output.read_text()) == [
        DepfileRule(
            ["build/sub/out.txt"],
            [
                "build/sub/generated.h",
                "sub/in.txt",
                "src/a.txt",
                "build/b.h",
                outside,
                outside,
            ],
        )
    ]


def test_transform_missing_depfile(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Like in CMake, that's a warning, and the command has no dependencies
    from it."""
    depfile = tmp_path / "build" / "out.d"
    output = tmp_path / "build" / "CMakeFiles" / "d" / "hash.d"

    assert transform_depfile(depfile, output, tmp_path / "build", tmp_path) == 0

    assert output.read_text() == ""
    assert capsys.readouterr().err == (
        f"warning: Expected depfile does not exist: {depfile.as_posix()}\n"
    )


def test_transform_invalid_depfile(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    depfile = tmp_path / "out.d"
    depfile.write_text("out.txt in.txt\n")
    output = tmp_path / "hash.d"

    assert transform_depfile(depfile, output, tmp_path, tmp_path) == 1

    assert not output.exists()
    assert capsys.readouterr().err == (
        f"error: {depfile.as_posix()}: expected ':' after 'out.txt in.txt'\n"
    )
