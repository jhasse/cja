"""Tests for what's linked with object libraries."""

import platform
import re
from pathlib import Path

from cja import configure


def _configure(source_dir: Path, cmake: str) -> str:
    """The build.ninja of a project, with unwrapped lines."""
    (source_dir / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\nproject(demo C)\n" + cmake
    )
    configure(source_dir, "build", strict=True, quiet=True)
    return re.sub(r" \$\n +", " ", (source_dir / "build.ninja").read_text())


def _inputs(ninja: str, target: str) -> list[str]:
    """What a target is linked or archived from, without directories."""
    edge = re.search(
        rf"^build \$builddir/(?:lib)?{re.escape(target)}(?:\.\w+)?: \w+ (.*)$",
        ninja,
        re.MULTILINE,
    )
    assert edge, f"no edge for {target}"
    return [path.rpartition("/")[2] for path in edge.group(1).split(" |")[0].split()]


def _static(name: str) -> str:
    return f"{name}.lib" if platform.system() == "Windows" else f"lib{name}.a"


def _cflags(ninja: str, obj: str) -> str:
    """The flags that an object is compiled with."""
    edge = re.search(
        rf"^build \$builddir/{re.escape(obj)}: .*\n  cflags = (.*)$", ninja, re.MULTILINE
    )
    return edge.group(1) if edge else ""


def test_private_dependency_of_an_object_library(tmp_path: Path) -> None:
    """Like in CMake, what links an object library also links what that
    needs: its objects aren't linked with anything themselves."""
    ninja = _configure(
        tmp_path,
        "add_library(private STATIC private.c)\n"
        "target_compile_definitions(private PUBLIC PRIVATE_DEFINED)\n"
        "add_library(public STATIC public.c)\n"
        "target_compile_definitions(public PUBLIC PUBLIC_DEFINED)\n"
        "add_library(objects OBJECT objects.c)\n"
        "target_link_libraries(objects PRIVATE private PUBLIC public)\n"
        "add_executable(app main.c)\n"
        "target_link_libraries(app PRIVATE objects)\n",
    )

    assert _inputs(ninja, "app") == [
        "app_main.o",
        "objects_objects.o",
        _static("private"),
        _static("public"),
    ]
    # Only the PUBLIC one is used for compiling.
    assert _cflags(ninja, "objects_objects.o") == "-DPRIVATE_DEFINED -DPUBLIC_DEFINED"
    assert _cflags(ninja, "app_main.o") == "-DPUBLIC_DEFINED"
