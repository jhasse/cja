"""Tests for CMAKE_BUILD_TYPE support."""

import platform
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from cja.generator import configure
from tests.helpers import copy_unignored_tree

EXAMPLES_DIR = Path(__file__).parent.parent / "examples"


def _ldflags(build_ninja_content: str) -> list[str]:
    for line in build_ninja_content.splitlines():
        if line.startswith("ldflags = "):
            return line.removeprefix("ldflags = ").split()
    return []


def _link_command(build_ninja_content: str) -> list[str]:
    """The command that links a C executable."""
    # Undo ninja_syntax's wrapping of long lines with "$" continuations
    unwrapped = re.sub(r" \$\n +", " ", build_ninja_content)
    match = re.search(r"^rule link\n  command = (.*)$", unwrapped, re.MULTILINE)
    assert match
    return match.group(1).split()


def test_build_type_debug(tmp_path: Path) -> None:
    """Test CMAKE_BUILD_TYPE=Debug adds -g -O0 flags."""
    source_dir = tmp_path / "hello"
    copy_unignored_tree(EXAMPLES_DIR / "hello", source_dir)

    # Add CMAKE_BUILD_TYPE to CMakeLists.txt
    cmake_file = source_dir / "CMakeLists.txt"
    content = cmake_file.read_text()
    content = content.replace(
        "project(hello)",
        "project(hello)\nset(CMAKE_BUILD_TYPE Debug)",
    )
    cmake_file.write_text(content)

    configure(source_dir, "build")

    build_ninja = source_dir / "build.ninja"
    content = build_ninja.read_text()
    assert "-g" in content
    assert "-O0" in content
    # Like in CMake, when linking as well. On Windows, clang only tells the
    # linker to write a PDB then.
    assert {"-g", "-O0"} <= set(_link_command(content))
    assert "-g" not in _ldflags(content)


@pytest.mark.skipif(platform.system() != "Windows", reason="Windows only")
@pytest.mark.parametrize("msvc_version", ["1930", ""])
def test_build_type_debug_no_incremental_link(
    tmp_path: Path, msvc_version: str
) -> None:
    """link.exe's .ilk survives `ninja -t clean`, so don't link incrementally."""
    source_dir = tmp_path / "hello"
    copy_unignored_tree(EXAMPLES_DIR / "hello", source_dir)

    cmake_file = source_dir / "CMakeLists.txt"
    content = cmake_file.read_text()
    content = content.replace(
        "project(hello)",
        "project(hello)\nset(CMAKE_BUILD_TYPE Debug)\n"
        f'set(MSVC_VERSION "{msvc_version}")',
    )
    cmake_file.write_text(content)

    configure(source_dir, "build")

    content = (source_dir / "build.ninja").read_text()
    # MinGW's ld doesn't know /INCREMENTAL:NO.
    assert ("-Wl,/INCREMENTAL:NO" in _ldflags(content)) == bool(msvc_version)


def test_build_type_release(tmp_path: Path) -> None:
    """Test CMAKE_BUILD_TYPE=Release adds -O3 -DNDEBUG flags."""
    source_dir = tmp_path / "hello"
    copy_unignored_tree(EXAMPLES_DIR / "hello", source_dir)

    cmake_file = source_dir / "CMakeLists.txt"
    content = cmake_file.read_text()
    content = content.replace(
        "project(hello)",
        "project(hello)\nset(CMAKE_BUILD_TYPE Release)",
    )
    cmake_file.write_text(content)

    configure(source_dir, "build")

    build_ninja = source_dir / "build.ninja"
    content = build_ninja.read_text()
    assert "-O3" in content
    assert "-DNDEBUG" in content
    assert {"-O3", "-DNDEBUG"} <= set(_link_command(content))
    assert "-g" not in _link_command(content) + _ldflags(content)


def test_build_type_relwithdebinfo(tmp_path: Path) -> None:
    """Test CMAKE_BUILD_TYPE=RelWithDebInfo adds -O2 -g -DNDEBUG flags."""
    source_dir = tmp_path / "hello"
    copy_unignored_tree(EXAMPLES_DIR / "hello", source_dir)

    cmake_file = source_dir / "CMakeLists.txt"
    content = cmake_file.read_text()
    content = content.replace(
        "project(hello)",
        "project(hello)\nset(CMAKE_BUILD_TYPE RelWithDebInfo)",
    )
    cmake_file.write_text(content)

    configure(source_dir, "build")

    build_ninja = source_dir / "build.ninja"
    content = build_ninja.read_text()
    assert "-O2" in content
    assert "-g" in content
    assert "-DNDEBUG" in content
    # Like in CMake, when linking as well. On Windows, clang only tells the
    # linker to write a PDB then.
    assert {"-O2", "-g", "-DNDEBUG"} <= set(_link_command(content))
    assert "-g" not in _ldflags(content)


def test_build_type_minsizerel(tmp_path: Path) -> None:
    """Test CMAKE_BUILD_TYPE=MinSizeRel adds -Os -DNDEBUG flags."""
    source_dir = tmp_path / "hello"
    copy_unignored_tree(EXAMPLES_DIR / "hello", source_dir)

    cmake_file = source_dir / "CMakeLists.txt"
    content = cmake_file.read_text()
    content = content.replace(
        "project(hello)",
        "project(hello)\nset(CMAKE_BUILD_TYPE MinSizeRel)",
    )
    cmake_file.write_text(content)

    configure(source_dir, "build")

    build_ninja = source_dir / "build.ninja"
    content = build_ninja.read_text()
    assert "-Os" in content
    assert "-DNDEBUG" in content
    assert {"-Os", "-DNDEBUG"} <= set(_link_command(content))


def test_build_type_default_debug(tmp_path: Path) -> None:
    """Test CMAKE_BUILD_TYPE defaults to Debug."""
    source_dir = tmp_path / "hello"
    copy_unignored_tree(EXAMPLES_DIR / "hello", source_dir)

    ctx = configure(source_dir, "build")

    build_ninja = source_dir / "build.ninja"
    content = build_ninja.read_text()
    # Default should be Debug
    assert "-g" in content
    assert "-O0" in content
    assert ctx.variables["CMAKE_BUILD_TYPE"] == "Debug"


def test_ipo_release_variable_enabled_for_release(tmp_path: Path) -> None:
    """Test CMAKE_INTERPROCEDURAL_OPTIMIZATION_RELEASE enables -flto in Release."""
    source_dir = tmp_path / "hello"
    copy_unignored_tree(EXAMPLES_DIR / "hello", source_dir)

    cmake_file = source_dir / "CMakeLists.txt"
    content = cmake_file.read_text()
    content = content.replace(
        "project(hello)",
        "project(hello)\n"
        "set(CMAKE_BUILD_TYPE Release)\n"
        "set(CMAKE_INTERPROCEDURAL_OPTIMIZATION_RELEASE TRUE)",
    )
    cmake_file.write_text(content)

    configure(source_dir, "build")

    build_ninja = source_dir / "build.ninja"
    content = build_ninja.read_text()
    assert "-flto" in content


def test_ipo_release_variable_not_applied_to_debug(tmp_path: Path) -> None:
    """Test CMAKE_INTERPROCEDURAL_OPTIMIZATION_RELEASE does not affect Debug."""
    source_dir = tmp_path / "hello"
    copy_unignored_tree(EXAMPLES_DIR / "hello", source_dir)

    cmake_file = source_dir / "CMakeLists.txt"
    content = cmake_file.read_text()
    content = content.replace(
        "project(hello)",
        "project(hello)\n"
        "set(CMAKE_BUILD_TYPE Debug)\n"
        "set(CMAKE_INTERPROCEDURAL_OPTIMIZATION_RELEASE TRUE)",
    )
    cmake_file.write_text(content)

    configure(source_dir, "build")

    build_ninja = source_dir / "build.ninja"
    content = build_ninja.read_text()
    assert "-flto" not in content


@pytest.mark.skipif(
    shutil.which("clang") is None or shutil.which("ninja") is None,
    reason="clang or ninja is not installed",
)
def test_ipo_uses_thin_lto_with_clang(tmp_path: Path) -> None:
    """Test IPO uses ThinLTO with Clang, like CMake, and the result links."""
    source_dir = tmp_path / "hello"
    copy_unignored_tree(EXAMPLES_DIR / "hello", source_dir)

    cmake_file = source_dir / "CMakeLists.txt"
    content = cmake_file.read_text()
    content = content.replace(
        "project(hello)",
        "project(hello)\n"
        "set(CMAKE_BUILD_TYPE Release)\n"
        "set(CMAKE_INTERPROCEDURAL_OPTIMIZATION_RELEASE TRUE)",
    )
    cmake_file.write_text(content)

    configure(
        source_dir,
        "build",
        variables={"CMAKE_C_COMPILER": "clang", "CMAKE_CXX_COMPILER": "clang++"},
    )

    content = (source_dir / "build.ninja").read_text()
    assert "-flto=thin" in content
    subprocess.run(["ninja", "-f", "build.ninja"], cwd=source_dir, check=True)


def test_ipo_uses_lld_link_on_windows(tmp_path: Path) -> None:
    """Test IPO links with lld-link on Windows, since link.exe can't do LTO."""
    source_dir = tmp_path / "hello"
    copy_unignored_tree(EXAMPLES_DIR / "hello", source_dir)

    cmake_file = source_dir / "CMakeLists.txt"
    content = cmake_file.read_text()
    content = content.replace(
        "project(hello)",
        "project(hello)\n"
        "set(CMAKE_BUILD_TYPE Release)\n"
        "set(CMAKE_INTERPROCEDURAL_OPTIMIZATION_RELEASE TRUE)",
    )
    cmake_file.write_text(content)

    configure(source_dir, "build")

    content = (source_dir / "build.ninja").read_text()
    if platform.system() == "Windows":
        assert "-fuse-ld=lld-link" in content
    else:
        assert "-fuse-ld=lld-link" not in content
