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
        rf"^build \$builddir/(?:lib)?{re.escape(target)}(?:\.\w+)?(?: \|[^:]*)?: \w+ (.*)$",
        ninja,
        re.MULTILINE,
    )
    assert edge, f"no edge for {target}"
    return [path.rpartition("/")[2] for path in edge.group(1).split(" |")[0].split()]


def _static(name: str) -> str:
    return f"lib{name}{'.lib' if platform.system() == 'Windows' else '.a'}"


def _definitions(ninja: str, obj: str) -> list[str]:
    """The definitions that an object is compiled with."""
    edge = re.search(
        rf"^build \$builddir/{re.escape(obj)}: .*\n  cflags = (.*)$", ninja, re.MULTILINE
    )
    flags = edge.group(1).split() if edge else []
    return [flag for flag in flags if flag.startswith("-D")]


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
    assert _definitions(ninja, "objects_objects.o") == [
        "-DPRIVATE_DEFINED",
        "-DPUBLIC_DEFINED",
    ]
    assert _definitions(ninja, "app_main.o") == ["-DPUBLIC_DEFINED"]


def test_objects_of_a_linked_object_library(tmp_path: Path) -> None:
    """Like in CMake, a target has the objects of the object libraries that it
    links itself. One that's linked by what it links is like an interface
    library: only what that needs is linked, too."""
    ninja = _configure(
        tmp_path,
        "add_library(needed STATIC needed.c)\n"
        "add_library(objects OBJECT objects.c)\n"
        "target_compile_definitions(objects PUBLIC OBJECTS)\n"
        "target_link_libraries(objects PUBLIC needed)\n"
        "add_library(more OBJECT more.c)\n"
        "target_link_libraries(more PUBLIC objects)\n"
        "add_library(interface INTERFACE)\n"
        "target_link_libraries(interface INTERFACE objects)\n"
        "add_library(static STATIC static.c)\n"
        "target_link_libraries(static PRIVATE objects)\n"
        "add_library(shared SHARED shared.c)\n"
        "target_link_libraries(shared PUBLIC objects)\n"
        "foreach(name objects more interface static shared)\n"
        "  add_executable(with_${name} main.c)\n"
        "  target_link_libraries(with_${name} PRIVATE ${name})\n"
        "endforeach()\n"
        "add_executable(with_both main.c)\n"
        "target_link_libraries(with_both PRIVATE static objects)\n",
    )
    needed = _static("needed")

    assert _inputs(ninja, "with_objects") == [
        "with_objects_main.o",
        "objects_objects.o",
        needed,
    ]
    assert _inputs(ninja, "with_more") == ["with_more_main.o", "more_more.o", needed]
    assert _inputs(ninja, "with_interface") == ["with_interface_main.o", needed]
    assert _definitions(ninja, "with_interface_main.o") == ["-DOBJECTS"]

    # They are in the library that links them.
    assert _inputs(ninja, "static") == ["static_static.o", "objects_objects.o"]
    assert _inputs(ninja, "with_static") == [
        "with_static_main.o",
        _static("static"),
        needed,
    ]
    assert _inputs(ninja, "shared") == ["shared_shared.o", "objects_objects.o", needed]
    with_shared = _inputs(ninja, "with_shared")
    assert "objects_objects.o" not in with_shared and needed in with_shared

    # Before the libraries
    assert _inputs(ninja, "with_both") == [
        "with_both_main.o",
        "objects_objects.o",
        _static("static"),
        needed,
    ]


def test_static_library_of_an_object_library_defined_later(tmp_path: Path) -> None:
    """A static library is archived with the objects of the object libraries
    that it links, but not with the ones of the libraries that it links."""
    ninja = _configure(
        tmp_path,
        "add_library(static STATIC static.c)\n"
        "target_link_libraries(static PRIVATE later)\n"
        "add_library(outer STATIC outer.c)\n"
        "target_link_libraries(outer PUBLIC static)\n"
        "add_library(later OBJECT later.c)\n",
    )

    assert _inputs(ninja, "static") == ["static_static.o", "later_later.o"]
    assert _inputs(ninja, "outer") == ["outer_outer.o"]
