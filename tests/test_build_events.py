"""Tests for add_custom_command(TARGET ... PRE_BUILD|PRE_LINK|POST_BUILD)."""

import platform
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from cja.generator import configure

EXE_EXT = ".exe" if platform.system() == "Windows" else ""
LIB_EXT = ".lib" if platform.system() == "Windows" else ".a"


def _configure(root: Path, body: str, strict: bool = True) -> str:
    """The build.ninja of a project, with unwrapped lines."""
    (root / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\nproject(BuildEvents C)\n" + body
    )
    (root / "main.c").write_text("int main(void) { return 0; }\n")
    (root / "lib.c").write_text("int f(void) { return 0; }\n")
    configure(root, "build", strict=strict, quiet=True)
    return re.sub(r"\$\n\s*", "", (root / "build.ninja").read_text())


def _edge(ninja: str, output: str) -> tuple[str, str]:
    """The build statement of an output and its command."""
    lines = ninja.splitlines()
    index = next(i for i, line in enumerate(lines) if line.startswith(f"build {output}"))
    cmd = next(
        (line for line in lines[index + 1 :] if line.startswith("  cmd = ")), ""
    )
    return lines[index], cmd


def test_pre_build_and_pre_link_of_an_executable(tmp_path: Path) -> None:
    """Like in CMake with Ninja, PRE_BUILD is the same as PRE_LINK: after the
    objects are compiled and before linking, PRE_BUILD commands first."""
    ninja = _configure(
        tmp_path,
        "add_executable(app main.c)\n"
        "add_custom_command(TARGET app PRE_LINK COMMAND echo pre-link)\n"
        "add_custom_command(TARGET app PRE_BUILD COMMAND echo pre-build\n"
        "    BYPRODUCTS ${CMAKE_BINARY_DIR}/by.txt)\n",
    )

    stamp = "$builddir/CMakeFiles/app.pre_link"
    edge, cmd = _edge(ninja, stamp)
    assert edge.startswith(f"build {stamp} | $builddir/by.txt: custom_command ")
    assert "$builddir/app_main.o" in edge
    assert cmd.index("echo pre-build") < cmd.index("echo pre-link")
    link, _ = _edge(ninja, f"$builddir/app{EXE_EXT}:")
    assert f"| {stamp}" in link


def test_pre_build_of_libraries(tmp_path: Path) -> None:
    ninja = _configure(
        tmp_path,
        "add_library(static STATIC lib.c)\n"
        "add_custom_command(TARGET static PRE_BUILD COMMAND echo static)\n"
        "add_library(shared SHARED lib.c)\n"
        "add_custom_command(TARGET shared PRE_LINK COMMAND echo shared)\n",
    )

    for name in ("static", "shared"):
        stamp = f"$builddir/CMakeFiles/{name}.pre_link"
        edge, cmd = _edge(ninja, stamp)
        assert f"$builddir/{name}_lib.o" in edge
        assert f"echo {name}" in cmd
        library = next(
            line
            for line in ninja.splitlines()
            if re.match(rf"build \$builddir/(lib)?{name}\.\w+: (ar|solink)", line)
        )
        assert f"| {stamp}" in library


def test_build_events_of_custom_targets(tmp_path: Path) -> None:
    """Like in CMake, they run after the target's own commands: PRE_BUILD
    ones, then POST_BUILD ones. PRE_LINK ones are ignored."""
    ninja = _configure(
        tmp_path,
        "add_custom_target(custom COMMAND echo own)\n"
        "add_custom_command(TARGET custom POST_BUILD COMMAND echo post)\n"
        "add_custom_command(TARGET custom PRE_LINK COMMAND echo ignored)\n"
        "add_custom_command(TARGET custom PRE_BUILD COMMAND echo pre\n"
        "    BYPRODUCTS ${CMAKE_BINARY_DIR}/by.txt)\n"
        "add_custom_target(empty)\n"
        "add_custom_command(TARGET empty PRE_BUILD COMMAND echo only)\n",
    )

    edge, cmd = _edge(ninja, "$builddir/CMakeFiles/custom")
    assert "$builddir/by.txt" in edge
    assert cmd.index("echo own") < cmd.index("echo pre") < cmd.index("echo post")
    assert "ignored" not in cmd
    _, cmd = _edge(ninja, "$builddir/CMakeFiles/empty")
    assert "echo only" in cmd


def test_build_events_using_their_target(tmp_path: Path) -> None:
    """What they use of the target itself doesn't make them wait for it."""
    ninja = _configure(
        tmp_path,
        "add_executable(app main.c)\n"
        "add_custom_command(TARGET app PRE_LINK COMMAND echo $<TARGET_FILE:app>)\n"
        "add_custom_command(TARGET app POST_BUILD COMMAND echo $<TARGET_FILE:app>)\n",
    )

    pre_link, _ = _edge(ninja, "$builddir/CMakeFiles/app.pre_link")
    post_build, _ = _edge(ninja, "$builddir/CMakeFiles/app.post_build")
    assert "||" not in pre_link
    assert "||" not in post_build


def test_waiting_for_an_executable_waits_for_its_post_build(tmp_path: Path) -> None:
    """Like in CMake, what waits for an executable waits for its POST_BUILD
    commands too, also through an alias."""
    ninja = _configure(
        tmp_path,
        "enable_testing()\n"
        "add_executable(app main.c)\n"
        "add_executable(ns::app ALIAS app)\n"
        "add_custom_command(TARGET app POST_BUILD COMMAND echo post)\n"
        "add_custom_target(after COMMAND echo after)\n"
        "add_dependencies(after app)\n"
        "add_custom_command(OUTPUT runs.txt COMMAND ns::app)\n"
        "add_custom_command(OUTPUT depends.txt COMMAND echo DEPENDS app)\n"
        "add_custom_target(outputs ALL DEPENDS runs.txt depends.txt)\n"
        "add_test(NAME test COMMAND app)\n",
    )

    step = "$builddir/CMakeFiles/app.post_build"
    assert _edge(ninja, "$builddir/CMakeFiles/after")[0].endswith(f"|| {step}")
    assert _edge(ninja, "$builddir/runs.txt")[0].endswith(f"|| {step}")
    assert _edge(ninja, "$builddir/depends.txt")[0].endswith(f"custom_command {step}")
    assert _edge(ninja, "test_test:")[0].endswith(f"| {step}")


@pytest.mark.parametrize("kind", ["INTERFACE", "OBJECT"])
def test_libraries_without_build_events(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    source = "" if kind == "INTERFACE" else " lib.c"
    with pytest.raises(SystemExit):
        _configure(
            tmp_path,
            f"add_library(lib {kind}{source})\n"
            "add_custom_command(TARGET lib PRE_BUILD COMMAND echo hi)\n",
        )

    assert (
        f'Target "lib" is an {kind} library that may not have PRE_BUILD, PRE_LINK,'
        " or POST_BUILD commands."
    ) in capsys.readouterr().err


@pytest.mark.skipif(shutil.which("ninja") is None, reason="ninja is not installed")
def test_build(tmp_path: Path) -> None:
    """The commands run in their order, before the target is linked or
    archived, and again when it's linked again. Like in CMake, the ones of a
    custom target run every time."""
    log = (tmp_path / "log.txt").as_posix()
    append = "${CMAKE_COMMAND} -E echo_append"
    _configure(
        tmp_path,
        "add_library(lib STATIC lib.c)\n"
        f'add_custom_command(TARGET lib PRE_BUILD COMMAND {append} "lib " >> {log})\n'
        "add_executable(app main.c)\n"
        "target_link_libraries(app PRIVATE lib)\n"
        f'add_custom_command(TARGET app PRE_LINK COMMAND {append} "link " >> {log})\n'
        f'add_custom_command(TARGET app PRE_BUILD COMMAND {append} "build " >> {log})\n'
        f'add_custom_command(TARGET app POST_BUILD COMMAND {append} "post " >> {log})\n'
        f'add_custom_target(custom ALL COMMAND {append} "own " >> {log})\n'
        f'add_custom_command(TARGET custom PRE_BUILD COMMAND {append} "pre " >> {log})\n'
        "add_dependencies(custom app)\n",
        strict=False,
    )

    subprocess.run(["ninja", "-j1"], cwd=tmp_path, check=True, capture_output=True)
    assert (tmp_path / "log.txt").read_text() == "lib build link post own pre "

    # Linking again runs them again.
    (tmp_path / "log.txt").unlink()
    (tmp_path / "main.c").write_text("int main(void) { return 1 - 1; }\n")
    subprocess.run(["ninja", "-j1"], cwd=tmp_path, check=True, capture_output=True)
    assert (tmp_path / "log.txt").read_text() == "build link post own pre "
