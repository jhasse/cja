"""Tests for the bash completion script in completions/cja.bash."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from cja.generator import configure
from tests.helpers import copy_unignored_tree

COMPLETION_SCRIPT = Path(__file__).parent.parent / "completions" / "cja.bash"
BASH_COMPLETION = Path("/usr/share/bash-completion/bash_completion")
EXAMPLES_DIR = Path(__file__).parent.parent / "examples"

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None or not BASH_COMPLETION.exists(),
    reason="bash-completion is not installed",
)


def complete(line: str, cwd: Path) -> list[str]:
    """Return the completions bash offers with the cursor at the end of line."""
    # Split like bash does with the default COMP_WORDBREAKS, where "=" is a
    # word of its own
    words = re.findall(r"=|[^\s=]+", line)
    if line.endswith(" "):
        words.append("")
    script = f"""
source {BASH_COMPLETION}
source {COMPLETION_SCRIPT}
COMP_LINE="$1"
COMP_POINT=${{#COMP_LINE}}
shift
COMP_WORDS=("$@")
COMP_CWORD=$((${{#COMP_WORDS[@]}} - 1))
_comp_cmd_cja cja "${{COMP_WORDS[COMP_CWORD]}}" "${{COMP_WORDS[COMP_CWORD - 1]}}"
printf '%s\\n' "${{COMPREPLY[@]}}"
"""
    result = subprocess.run(
        ["bash", "-c", script, "bash", line, *words],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return sorted(c for c in result.stdout.splitlines() if c)


def test_subcommands(tmp_path: Path) -> None:
    assert complete("cja ", tmp_path) == ["build", "format", "lsp", "run", "test"]
    assert complete("cja --release b", tmp_path) == ["build"]


def test_options(tmp_path: Path) -> None:
    assert "--trace" in complete("cja --", tmp_path)
    assert complete("cja test --p", tmp_path) == ["--parallel"]
    assert complete("cja format --i", tmp_path) == ["--in-place"]
    assert complete("cja build -D --re", tmp_path) == []


def test_build_dirs(tmp_path: Path) -> None:
    (tmp_path / "build.ninja").touch()
    (tmp_path / "build-release.ninja").touch()
    assert complete("cja -B ", tmp_path) == ["build", "build-release"]
    assert complete("cja build --build-dir=build-", tmp_path) == ["build-release"]


def test_command_mode(tmp_path: Path) -> None:
    assert complete("cja -E copy", tmp_path) == [
        "copy",
        "copy_directory",
        "copy_if_different",
    ]
    assert complete("cja -E re", tmp_path) == ["remove_directory"]


def test_cmake_options(tmp_path: Path) -> None:
    copy_unignored_tree(EXAMPLES_DIR / "libmath", tmp_path)
    (tmp_path / "cache.cmake").touch()
    assert complete("cja -S b", tmp_path) == []
    configure(tmp_path, "build")
    assert complete("cja -S b", tmp_path) == ["build"]
    assert complete("cja -C cache", tmp_path) == ["cache.cmake"]
    assert complete("cja -G ", tmp_path) == ["Ninja"]
    assert complete("cja --build b", tmp_path) == ["build"]
    assert complete("cja --build build --t", tmp_path) == ["--target"]
    assert "calculator" in "".join(complete("cja --build build --target ", tmp_path))
    assert complete("cja --install b", tmp_path) == ["build"]
    assert complete("cja --install build --p", tmp_path) == ["--parallel"]
    assert complete("cja --install build --component ", tmp_path) == []
    cmakelists = tmp_path / "CMakeLists.txt"
    cmakelists.write_text(
        cmakelists.read_text()
        + "install(TARGETS calculator COMPONENT tools)\n"
        + "install(FILES CMakeLists.txt DESTINATION share COMPONENT sources)\n"
    )
    configure(tmp_path, "build")
    assert complete("cja --install build --component ", tmp_path) == ["sources", "tools"]


def test_script_mode(tmp_path: Path) -> None:
    (tmp_path / "script.cmake").touch()
    (tmp_path / "data.txt").touch()
    assert complete("cja -P ", tmp_path) == ["script.cmake"]
    assert complete("cja -P script.cmake ", tmp_path) == ["data.txt", "script.cmake"]


def test_format_files(tmp_path: Path) -> None:
    (tmp_path / "CMakeLists.txt").touch()
    (tmp_path / "foo.cmake").touch()
    (tmp_path / "main.cpp").touch()
    assert complete("cja format ", tmp_path) == ["CMakeLists.txt", "foo.cmake"]


@pytest.mark.skipif(shutil.which("ninja") is None, reason="ninja is not installed")
def test_build_targets(tmp_path: Path) -> None:
    copy_unignored_tree(EXAMPLES_DIR / "libmath", tmp_path)
    configure(tmp_path, "build")
    configure(tmp_path, "out")
    expected = ["all", "build/calculator", "build/libmath.a"]
    assert complete("cja build ", tmp_path) == expected
    assert complete("cja build b", tmp_path) == expected[1:]
    assert complete("cja -B out build ", tmp_path) == [
        "all",
        "out/calculator",
        "out/libmath.a",
    ]
    assert complete("cja build --release ", tmp_path) == []


@pytest.mark.skipif(shutil.which("ninja") is None, reason="ninja is not installed")
def test_build_targets_without_internal_nodes(tmp_path: Path) -> None:
    """What cja keeps in CMakeFiles/ for itself isn't offered, e.g. the nodes
    that objects are compiled after."""
    (tmp_path / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.10)\n"
        "project(internal C)\n"
        "add_custom_command(OUTPUT gen.h COMMAND ${CMAKE_COMMAND} -E touch gen.h)\n"
        "add_executable(app main.c gen.h)\n"
        "add_custom_command(TARGET app POST_BUILD COMMAND ${CMAKE_COMMAND} -E echo done)\n"
    )
    (tmp_path / "main.c").write_text("int main(void) { return 0; }\n")
    configure(tmp_path, "build", quiet=True)

    ninja = (tmp_path / "build.ninja").read_text()
    assert "CMakeFiles/app.order" in ninja
    assert "CMakeFiles/app.post_build" in ninja
    assert [
        target for target in complete("cja build ", tmp_path) if "CMakeFiles" in target
    ] == []
    assert "build/app" in [
        target.removesuffix(".exe") for target in complete("cja build ", tmp_path)
    ]
