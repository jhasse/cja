"""Tests for find_library command."""

import platform
from pathlib import Path

import pytest

from cja.generator import BuildContext, process_commands
from cja.parser import Command


def test_find_library_basic(tmp_path: Path) -> None:
    """Test find_library basic usage."""
    lib_dir = tmp_path / "lib"
    lib_dir.mkdir()

    if platform.system() == "Darwin":
        lib_name = "libtest.dylib"
    elif platform.system() == "Windows":
        lib_name = "libtest.lib"
    else:
        lib_name = "libtest.so"

    lib_file = lib_dir / lib_name
    lib_file.touch()

    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")

    commands = [
        Command(name="find_library", args=["MY_LIB", "test", str(lib_dir)], line=1),
    ]

    process_commands(commands, ctx)

    assert ctx.variables["MY_LIB"] == lib_file.absolute().as_posix()


def test_find_library_with_names(tmp_path: Path) -> None:
    """Test find_library with NAMES keyword."""
    lib_dir = tmp_path / "lib"
    lib_dir.mkdir()

    lib_file = lib_dir / "libother.a"
    lib_file.touch()

    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")

    commands = [
        Command(
            name="find_library",
            args=["MY_LIB", "NAMES", "test", "other", "PATHS", str(lib_dir)],
            line=1,
        ),
    ]

    process_commands(commands, ctx)

    assert ctx.variables["MY_LIB"] == lib_file.absolute().as_posix()


def test_find_library_with_suffixes(tmp_path: Path) -> None:
    """Test find_library with PATH_SUFFIXES."""
    base_dir = tmp_path / "base"
    base_dir.mkdir()
    lib_dir = base_dir / "lib" / "foo"
    lib_dir.mkdir(parents=True)

    lib_file = lib_dir / "libfoo.a"
    lib_file.touch()

    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")

    commands = [
        Command(
            name="find_library",
            args=["FOO_LIB", "foo", "PATHS", str(base_dir), "PATH_SUFFIXES", "lib/foo"],
            line=1,
        ),
    ]

    process_commands(commands, ctx)

    assert ctx.variables["FOO_LIB"] == lib_file.absolute().as_posix()


def test_find_library_not_found(tmp_path: Path) -> None:
    """Test find_library when library is not found."""
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")

    commands = [
        Command(
            name="find_library",
            args=["NOT_FOUND_VAR", "nonexistent", str(tmp_path)],
            line=1,
        ),
    ]

    process_commands(commands, ctx)

    assert ctx.variables["NOT_FOUND_VAR"] == "NOT_FOUND_VAR-NOTFOUND"


def test_find_library_required_fails(tmp_path: Path) -> None:
    """Test find_library with REQUIRED when library is not found."""
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")

    commands = [
        Command(
            name="find_library",
            args=["NOT_FOUND_VAR", "nonexistent", "REQUIRED"],
            line=1,
        ),
    ]

    with pytest.raises(FileNotFoundError, match="Could not find library: nonexistent"):
        process_commands(commands, ctx)


def test_find_library_uses_cmake_prefix_path(tmp_path: Path) -> None:
    """Test find_library fallback search in CMAKE_PREFIX_PATH lib directories."""
    prefix = tmp_path / "prefix"
    lib_dir = prefix / "lib"
    lib_dir.mkdir(parents=True)

    if platform.system() == "Darwin":
        lib_name = "libpref.dylib"
    elif platform.system() == "Windows":
        lib_name = "pref.lib"
    else:
        lib_name = "libpref.so"

    lib_file = lib_dir / lib_name
    lib_file.touch()

    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    ctx.variables["CMAKE_PREFIX_PATH"] = str(prefix)

    commands = [
        Command(name="find_library", args=["PREF_LIB", "pref"], line=1),
    ]

    process_commands(commands, ctx)

    assert ctx.variables["PREF_LIB"] == lib_file.absolute().as_posix()


def test_find_library_persists_from_function_scope(tmp_path: Path) -> None:
    """Test find_library result survives function scope via cache semantics."""
    lib_dir = tmp_path / "lib"
    lib_dir.mkdir()
    lib_file = lib_dir / "libinside.a"
    lib_file.touch()

    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    commands = [
        Command(name="function", args=["probe"], line=1),
        Command(
            name="find_library",
            args=["INNER_LIB", "NAMES", "inside", "PATHS", str(lib_dir)],
            line=2,
        ),
        Command(name="endfunction", args=[], line=3),
        Command(name="probe", args=[], line=4),
    ]

    process_commands(commands, ctx)

    assert ctx.variables["INNER_LIB"] == lib_file.absolute().as_posix()


def test_find_library_skips_when_already_set(tmp_path: Path) -> None:
    """Test find_library does not search when the variable already has a valid value."""
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    ctx.variables["MY_LIB"] = "/preset/lib/libtest.a"

    commands = [
        Command(
            name="find_library",
            args=["MY_LIB", "nonexistent", str(tmp_path)],
            line=1,
        ),
    ]

    process_commands(commands, ctx)

    assert ctx.variables["MY_LIB"] == "/preset/lib/libtest.a"


def _find(ctx: BuildContext, var: str, name: str, lib_dir: Path) -> str:
    args = [var, name, "PATHS", str(lib_dir), "NO_DEFAULT_PATH", "NO_CACHE"]
    process_commands([Command(name="find_library", args=args, line=1)], ctx)
    value = ctx.variables[var]
    return value if value.endswith("-NOTFOUND") else Path(value).name


def test_find_library_prefixes_and_suffixes(tmp_path: Path) -> None:
    """A library is called like one of CMAKE_FIND_LIBRARY_PREFIXES, its name
    and one of CMAKE_FIND_LIBRARY_SUFFIXES. Like in CMake, an earlier prefix
    is preferred over an earlier suffix."""
    lib_dir = tmp_path / "lib"
    lib_dir.mkdir()
    for name in ("libfoo.b", "foo.a", "libbar.b", "libbar.a", "baz.a"):
        (lib_dir / name).touch()

    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    ctx.variables["CMAKE_FIND_LIBRARY_SUFFIXES"] = ".a;.b"

    ctx.variables["CMAKE_FIND_LIBRARY_PREFIXES"] = "lib;"
    assert _find(ctx, "FOO", "foo", lib_dir) == "libfoo.b"
    assert _find(ctx, "BAR", "bar", lib_dir) == "libbar.a"
    assert _find(ctx, "BAZ", "baz", lib_dir) == "baz.a"

    ctx.variables["CMAKE_FIND_LIBRARY_PREFIXES"] = "lib"
    assert _find(ctx, "BAZ_LIB", "baz", lib_dir) == "BAZ_LIB-NOTFOUND"

    # No prefix at all
    ctx.variables["CMAKE_FIND_LIBRARY_PREFIXES"] = ""
    assert _find(ctx, "FOO_NONE", "foo", lib_dir) == "foo.a"
    assert _find(ctx, "BAR_NONE", "bar", lib_dir) == "BAR_NONE-NOTFOUND"

    # What a Find module adds to them is tried as well
    process_commands(
        [
            Command("list", ["APPEND", "CMAKE_FIND_LIBRARY_PREFIXES", "", "lib"], line=1),
            Command("list", ["APPEND", "CMAKE_FIND_LIBRARY_SUFFIXES", ".c"], line=2),
        ],
        ctx,
    )
    (lib_dir / "libqux.c").touch()
    assert _find(ctx, "BAR_ADDED", "bar", lib_dir) == "libbar.a"
    assert _find(ctx, "QUX", "qux", lib_dir) == "libqux.c"


def test_find_library_prefixes_and_suffixes_of_the_platform(tmp_path: Path) -> None:
    """Like CMake, cja defines the prefixes and suffixes of the platform's
    libraries, for Find modules that add to them or pick from them."""
    from cja.generator import configure

    (tmp_path / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.10)\nproject(affixes NONE)\n"
    )

    ctx = configure(tmp_path, "build", strict=True, quiet=True)

    expected = {
        "Darwin": ("lib", ".tbd;.dylib;.so;.a"),
        "Windows": ("lib;", ".dll.a;.a;.lib"),
    }.get(platform.system(), ("lib", ".so;.a"))
    assert ctx.variables["CMAKE_FIND_LIBRARY_PREFIXES"] == expected[0]
    assert ctx.variables["CMAKE_FIND_LIBRARY_SUFFIXES"] == expected[1]
