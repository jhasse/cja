"""Tests for install command."""

import platform
import re
from pathlib import Path

import pytest

from cja.generator import BuildContext, configure, generate_ninja, process_commands
from cja.install import directory_files
from cja.parser import Command
from cja.targets import InstallDirectory

EXE_EXT = ".exe" if platform.system() == "Windows" else ""
LIB_EXT = ".lib" if platform.system() == "Windows" else ".a"
NOT_WINDOWS = pytest.mark.skipif(
    platform.system() == "Windows", reason="a DLL is installed next to the programs"
)


def _install_edges(
    ninja_file: Path, target: str = "install"
) -> dict[str, tuple[str, str, str]]:
    """What a target of a ninja file installs: by the installed file its rule,
    the file that's installed and the directory that's created for it."""
    content = re.sub(r" \$\n +", " ", ninja_file.read_text())
    # The colon of a drive letter is escaped in the paths of a build statement.
    content = content.replace("$:", ":")
    phony = re.search(rf"^build {re.escape(target)}: phony(.*)$", content, re.MULTILINE)
    installed = phony.group(1).split() if phony else []
    return {
        match.group(1): (match.group(2), match.group(3), match.group(4))
        for match in re.finditer(
            r"^build (\S+): (install_\w+) (\S+)\n  out_dir = (.*)$",
            content,
            re.MULTILINE,
        )
        if match.group(1) in installed
    }


def _write_project(source_dir: Path, cmake: str) -> None:
    source_dir.mkdir(parents=True, exist_ok=True)
    (source_dir / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.16)\nproject(demo C)\n" + cmake
    )
    (source_dir / "foo.c").write_text("int foo(void) { return 1; }\n")
    (source_dir / "main.c").write_text("int main(void) { return 0; }\n")


def test_install_targets(tmp_path: Path) -> None:
    """Test that install(TARGETS ...) correctly creates install targets in Ninja."""
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")

    # Mock HOME environment variable for the test to have a predictable path
    fake_home = tmp_path / "fake_home"
    fake_home.mkdir()

    # We need to monkeypatch Path.home() or just accept that it will use the real one.
    # Actually, our implementation uses Path.home() / ".local" / "bin" as default.
    # Let's test explicit DESTINATION first as it's easier.

    dest_path = tmp_path / "install_dir"

    commands = [
        Command(name="add_executable", args=["myapp", "main.cpp"], line=1),
        Command(
            name="install",
            args=["TARGETS", "myapp", "DESTINATION", str(dest_path)],
            line=2,
        ),
    ]
    process_commands(commands, ctx)

    assert len(ctx.install_targets) == 1
    assert ctx.install_targets[0].targets == ["myapp"]
    assert ctx.install_targets[0].destination == str(dest_path)

    # Test propagation to Ninja file
    ninja_path = tmp_path / "build.ninja"
    generate_ninja(ctx, ninja_path, "build")

    ninja_content = ninja_path.read_text()
    rel_dest = str(dest_path.relative_to(tmp_path))

    # Check for install_file rule
    assert "rule install_file" in ninja_content

    # Check for individual install build statement
    # src is $builddir/myapp
    expected_dest = f"{rel_dest}/myapp{EXE_EXT}"
    assert "install_file" in ninja_content
    assert str(expected_dest) in ninja_content
    assert f"$builddir/myapp{EXE_EXT}" in ninja_content
    # Check for out_dir variable (may be wrapped across lines due to long paths)
    assert "out_dir =" in ninja_content
    assert rel_dest in ninja_content

    # Check for phony install target
    assert "build install: phony" in ninja_content
    assert str(expected_dest) in ninja_content


def test_cmake_install_prefix_default(tmp_path: Path) -> None:
    """CMAKE_INSTALL_PREFIX should default to <builddir>/install."""
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "CMakeLists.txt").write_text("project(test_install_prefix)\n")

    ctx = configure(source_dir, "build")

    assert (
        ctx.variables["CMAKE_INSTALL_PREFIX"]
        == f"{source_dir.as_posix()}/build/install"
    )


def test_cmake_install_prefix_respects_override(tmp_path: Path) -> None:
    """-DCMAKE_INSTALL_PREFIX should override the default value."""
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "CMakeLists.txt").write_text("project(test_install_prefix)\n")

    ctx = configure(
        source_dir,
        "build",
        variables={"CMAKE_INSTALL_PREFIX": "/opt/custom-prefix"},
    )

    assert ctx.variables["CMAKE_INSTALL_PREFIX"] == "/opt/custom-prefix"


def test_install_targets_ignores_file_set_names(tmp_path: Path) -> None:
    """FILE_SET entries in install(TARGETS ...) must not be treated as targets."""
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    commands = [
        Command(name="add_library", args=["fmt", "STATIC", "fmt.cc"], line=1),
        Command(name="add_library", args=["fmt-header-only", "INTERFACE"], line=2),
        Command(
            name="install",
            args=[
                "TARGETS",
                "fmt",
                "fmt-header-only",
                "EXPORT",
                "fmt-targets",
                "LIBRARY",
                "DESTINATION",
                "lib",
                "ARCHIVE",
                "DESTINATION",
                "lib",
                "PUBLIC_HEADER",
                "DESTINATION",
                "include/fmt",
                "RUNTIME",
                "DESTINATION",
                "bin",
                "FILE_SET",
                "fmt",
                "DESTINATION",
                "include/fmt",
            ],
            line=3,
        ),
    ]
    process_commands(commands, ctx)

    ninja_path = tmp_path / "build.ninja"
    generate_ninja(ctx, ninja_path, "build")

    ninja_content = ninja_path.read_text()
    # Only one install edge should be emitted for libfmt (FILE_SET "fmt" must not be treated as a target).
    # ARCHIVE DESTINATION takes precedence over FILE_SET DESTINATION for static libraries.
    assert (
        ninja_content.count(
            f"build $builddir/install/lib/libfmt{LIB_EXT}: install_file"
        )
        == 1
    )


@pytest.mark.parametrize("alias", ["Demo::lib", "Demo::tool", "Demo::imported"])
def test_install_targets_rejects_alias(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], alias: str
) -> None:
    """Like CMake, installing an alias is an error.

    Without strict mode, the other targets are still installed.
    """
    commands = [
        Command("add_library", ["lib", "STATIC", "a.c"], line=1),
        Command("add_library", ["Demo::lib", "ALIAS", "lib"], line=1),
        Command("add_executable", ["tool", "a.c"], line=1),
        Command("add_executable", ["Demo::tool", "ALIAS", "tool"], line=1),
        Command("add_executable", ["imported", "IMPORTED"], line=1),
        Command("add_executable", ["Demo::imported", "ALIAS", "imported"], line=1),
        Command("install", ["TARGETS", "tool", alias, "lib", "DESTINATION", "x"], line=2),
    ]
    message = f'install TARGETS given target "{alias}" which is an alias.'

    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    process_commands(commands, ctx)
    assert f"CMakeLists.txt:2: warning: {message}\n" in capsys.readouterr().err
    assert [install.targets for install in ctx.install_targets] == [["tool", "lib"]]

    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    with pytest.raises(SystemExit):
        process_commands(commands, ctx, strict=True)
    assert f"CMakeLists.txt:2: error: {message}\n" in capsys.readouterr().err


def test_install_destination_is_in_the_prefix(tmp_path: Path) -> None:
    """Like in CMake, a relative DESTINATION is in CMAKE_INSTALL_PREFIX, which
    is the directory install of the build directory by default."""
    _write_project(
        tmp_path,
        "add_library(foo STATIC foo.c)\n"
        "add_executable(app main.c)\n"
        "install(TARGETS foo app DESTINATION some/dir)\n"
        "install(FILES foo.c DESTINATION share/demo)\n",
    )

    configure(tmp_path, "build", strict=True, quiet=True)
    assert _install_edges(tmp_path / "build.ninja") == {
        f"$builddir/install/some/dir/libfoo{LIB_EXT}": (
            "install_file",
            f"$builddir/libfoo{LIB_EXT}",
            "build/install/some/dir",
        ),
        f"$builddir/install/some/dir/app{EXE_EXT}": (
            "install_file",
            f"$builddir/app{EXE_EXT}",
            "build/install/some/dir",
        ),
        "$builddir/install/share/demo/foo.c": (
            "install_file",
            "foo.c",
            "build/install/share/demo",
        ),
    }

    prefix = (tmp_path.parent / "prefix").as_posix()
    configure(
        tmp_path,
        "build-prefix",
        variables={"CMAKE_INSTALL_PREFIX": prefix},
        strict=True,
        quiet=True,
    )
    assert _install_edges(tmp_path / "build-prefix.ninja") == {
        f"{prefix}/some/dir/libfoo{LIB_EXT}": (
            "install_file",
            f"$builddir/libfoo{LIB_EXT}",
            f"{prefix}/some/dir",
        ),
        f"{prefix}/some/dir/app{EXE_EXT}": (
            "install_file",
            f"$builddir/app{EXE_EXT}",
            f"{prefix}/some/dir",
        ),
        f"{prefix}/share/demo/foo.c": ("install_file", "foo.c", f"{prefix}/share/demo"),
    }


@NOT_WINDOWS
def test_install_targets_default_destinations(tmp_path: Path) -> None:
    """Like in CMake, programs are installed into bin and libraries into lib,
    or into the directories of GNUInstallDirs."""
    cmake = (
        "add_library(foo STATIC foo.c)\n"
        "add_library(bar SHARED foo.c)\n"
        "add_library(plugin MODULE foo.c)\n"
        "add_library(headers INTERFACE)\n"
        "add_library(objects OBJECT foo.c)\n"
        "add_executable(app main.c)\n"
        "install(TARGETS foo bar plugin headers objects app)\n"
    )
    _write_project(tmp_path / "a", cmake)
    configure(tmp_path / "a", "build", strict=True, quiet=True)
    assert sorted(_install_edges(tmp_path / "a" / "build.ninja")) == sorted(
        [
            "$builddir/install/lib/libfoo.a",
            f"$builddir/install/lib/{_shared('bar')}",
            f"$builddir/install/lib/{_module('plugin')}",
            "$builddir/install/bin/app",
        ]
    )

    _write_project(
        tmp_path / "b",
        "set(CMAKE_INSTALL_LIBDIR lib64)\nset(CMAKE_INSTALL_BINDIR tools)\n" + cmake,
    )
    configure(tmp_path / "b", "build", strict=True, quiet=True)
    assert sorted(_install_edges(tmp_path / "b" / "build.ninja")) == sorted(
        [
            "$builddir/install/lib64/libfoo.a",
            f"$builddir/install/lib64/{_shared('bar')}",
            f"$builddir/install/lib64/{_module('plugin')}",
            "$builddir/install/tools/app",
        ]
    )


def _shared(name: str) -> str:
    return f"lib{name}.dylib" if platform.system() == "Darwin" else f"lib{name}.so"


def _module(name: str) -> str:
    return f"lib{name}.so"


@NOT_WINDOWS
def test_install_targets_destination_of_a_kind(tmp_path: Path) -> None:
    """A destination for a kind of file is used instead of the one for all
    kinds, and a kind that's excluded isn't installed."""
    _write_project(
        tmp_path,
        "add_library(foo STATIC foo.c)\n"
        "add_library(bar SHARED foo.c)\n"
        "add_executable(app main.c)\n"
        "install(TARGETS foo bar app\n"
        "  DESTINATION other\n"
        "  RUNTIME DESTINATION programs COMPONENT tools\n"
        "  ARCHIVE DESTINATION archives)\n"
        "add_library(foo2 STATIC foo.c)\n"
        "add_library(bar2 SHARED foo.c)\n"
        "add_executable(app2 main.c)\n"
        "install(TARGETS foo2 bar2 app2\n"
        "  RUNTIME EXCLUDE_FROM_ALL\n"
        "  LIBRARY DESTINATION release CONFIGURATIONS Release\n"
        "  ARCHIVE DESTINATION debug CONFIGURATIONS Debug)\n",
    )

    configure(tmp_path, "build", strict=True, quiet=True)
    assert sorted(_install_edges(tmp_path / "build.ninja")) == sorted(
        [
            "$builddir/install/archives/libfoo.a",
            f"$builddir/install/other/{_shared('bar')}",
            "$builddir/install/programs/app",
            "$builddir/install/debug/libfoo2.a",
        ]
    )


def test_install_files(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "CMakeLists.txt").write_text(
        "install(FILES in_sub.h DESTINATION include)\n"
    )
    _write_project(
        tmp_path,
        "include(GNUInstallDirs)\n"
        "add_custom_command(OUTPUT generated.h COMMAND tool)\n"
        "install(FILES foo.c ${CMAKE_SOURCE_DIR}/main.c DESTINATION src)\n"
        "install(FILES foo.c DESTINATION src RENAME renamed.c)\n"
        "install(FILES ${CMAKE_CURRENT_BINARY_DIR}/generated.h TYPE INCLUDE)\n"
        "install(PROGRAMS script.sh DESTINATION ${CMAKE_INSTALL_BINDIR})\n"
        "install(FILES missing.txt DESTINATION share OPTIONAL)\n"
        "install(FILES needed.txt DESTINATION share)\n"
        "install(FILES excluded.txt DESTINATION share EXCLUDE_FROM_ALL)\n"
        "install(FILES release.txt DESTINATION share CONFIGURATIONS Release)\n"
        "install(FILES debug.txt DESTINATION share CONFIGURATIONS Debug Other)\n"
        "add_subdirectory(sub)\n",
    )

    configure(tmp_path, "build", strict=True, quiet=True)
    assert _install_edges(tmp_path / "build.ninja") == {
        "$builddir/install/src/foo.c": ("install_file", "foo.c", "build/install/src"),
        "$builddir/install/src/main.c": ("install_file", "main.c", "build/install/src"),
        "$builddir/install/src/renamed.c": (
            "install_file",
            "foo.c",
            "build/install/src",
        ),
        "$builddir/install/include/generated.h": (
            "install_file",
            "$builddir/generated.h",
            "build/install/include",
        ),
        "$builddir/install/bin/script.sh": (
            "install_program",
            "script.sh",
            "build/install/bin",
        ),
        "$builddir/install/share/needed.txt": (
            "install_file",
            "needed.txt",
            "build/install/share",
        ),
        "$builddir/install/share/debug.txt": (
            "install_file",
            "debug.txt",
            "build/install/share",
        ),
        "$builddir/install/include/in_sub.h": (
            "install_file",
            "sub/in_sub.h",
            "build/install/include",
        ),
    }


def test_install_components(tmp_path: Path) -> None:
    """Like in CMake, there's a component for everything that's installed, and
    only that one installs what's EXCLUDE_FROM_ALL."""
    _write_project(
        tmp_path,
        "add_library(foo STATIC foo.c)\n"
        "add_executable(app main.c)\n"
        "install(TARGETS foo app COMPONENT dev\n"
        "  RUNTIME COMPONENT tools\n"
        "  ARCHIVE EXCLUDE_FROM_ALL)\n"
        "install(FILES a.txt DESTINATION share)\n"
        "install(FILES b.txt DESTINATION share COMPONENT dev)\n"
        "install(PROGRAMS c.sh DESTINATION share COMPONENT extra EXCLUDE_FROM_ALL)\n"
        "install(DIRECTORY dir DESTINATION share COMPONENT dev EXCLUDE_FROM_ALL)\n"
        # The same file in another component
        "install(FILES b.txt DESTINATION share COMPONENT tools)\n"
        "set(CMAKE_INSTALL_DEFAULT_COMPONENT_NAME later)\n"
        "install(FILES d.txt DESTINATION share)\n"
        # Another file: the last one counts
        "install(FILES a.txt DESTINATION share RENAME d.txt COMPONENT last)\n",
    )
    (tmp_path / "dir").mkdir()
    (tmp_path / "dir" / "e.txt").touch()

    configure(tmp_path, "build", strict=True, quiet=True)

    def installed(target: str) -> list[str]:
        return sorted(
            path.removeprefix("$builddir/install/")
            for path in _install_edges(tmp_path / "build.ninja", target)
        )

    archive = f"lib/{'foo.lib' if platform.system() == 'Windows' else 'libfoo.a'}"
    app = f"bin/app{EXE_EXT}"
    assert installed("install") == [app, "share/a.txt", "share/b.txt", "share/d.txt"]
    assert installed("install/dev") == [archive, "share/b.txt", "share/dir/e.txt"]
    assert installed("install/tools") == [app, "share/b.txt"]
    assert installed("install/Unspecified") == ["share/a.txt"]
    assert installed("install/extra") == ["share/c.sh"]
    assert installed("install/later") == []
    assert installed("install/last") == ["share/d.txt"]


def test_install_the_last_file_of_a_name(tmp_path: Path) -> None:
    """Like in CMake, what's installed last is there."""
    _write_project(
        tmp_path,
        "install(FILES foo.c DESTINATION src RENAME source.c)\n"
        "install(FILES main.c DESTINATION src RENAME source.c)\n",
    )

    configure(tmp_path, "build", strict=True, quiet=True)
    assert _install_edges(tmp_path / "build.ninja") == {
        "$builddir/install/src/source.c": (
            "install_file",
            "main.c",
            "build/install/src",
        ),
    }


def _write_tree(root: Path) -> None:
    for name in (
        "include/a.h",
        "include/b.hpp",
        "include/notes.txt",
        "include/detail/c.h",
        "include/detail/impl/d.h",
        "include/tests/e.h",
        "include/tests/data/f.h",
    ):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("")


def test_install_directory(tmp_path: Path) -> None:
    """The directory is installed, or with a trailing slash what's in it."""
    _write_tree(tmp_path)
    _write_project(
        tmp_path,
        "install(DIRECTORY include DESTINATION with)\n"
        "install(DIRECTORY include/ DESTINATION without)\n"
        "install(DIRECTORY ${CMAKE_SOURCE_DIR}/include/detail no_such_directory"
        " TYPE DATA)\n",
    )

    configure(tmp_path, "build", strict=True, quiet=True)
    edges = _install_edges(tmp_path / "build.ninja")
    files = [
        "a.h",
        "b.hpp",
        "notes.txt",
        "detail/c.h",
        "detail/impl/d.h",
        "tests/e.h",
        "tests/data/f.h",
    ]
    assert sorted(edges) == sorted(
        [f"$builddir/install/with/include/{file}" for file in files]
        + [f"$builddir/install/without/{file}" for file in files]
        + [
            "$builddir/install/share/detail/c.h",
            "$builddir/install/share/detail/impl/d.h",
        ]
    )
    assert edges["$builddir/install/without/detail/impl/d.h"] == (
        "install_file",
        "include/detail/impl/d.h",
        "build/install/without/detail/impl",
    )


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        (
            [("*.h", False, False)],
            ["a.h", "b.hpp", "detail/c.h", "detail/impl/d.h", "notes.txt"]
            + ["tests/data/f.h", "tests/e.h"],
        ),
        (
            [("*.txt", False, True)],
            ["a.h", "b.hpp", "detail/c.h", "detail/impl/d.h"]
            + ["tests/data/f.h", "tests/e.h"],
        ),
        (
            [("tests", False, True), ("?.hpp", False, True)],
            ["a.h", "detail/c.h", "detail/impl/d.h", "notes.txt"],
        ),
        (
            [("/(impl|data)/", True, True)],
            ["a.h", "b.hpp", "detail/c.h", "notes.txt", "tests/e.h"],
        ),
        (
            [("detail/[a-c].h", False, True), (r"\.hpp$", True, True)],
            ["a.h", "detail/impl/d.h", "notes.txt", "tests/data/f.h", "tests/e.h"],
        ),
    ],
)
def test_install_directory_patterns(
    tmp_path: Path, options: list[tuple[str, bool, bool]], expected: list[str]
) -> None:
    """Like in CMake, a PATTERN matches the end of a path after a slash and a
    REGEX any part of it, and what an EXCLUDE matches isn't installed."""
    _write_tree(tmp_path)
    rule = InstallDirectory(
        directories=[f"{tmp_path.as_posix()}/include/"],
        destination="include",
        patterns=options,
    )
    assert sorted(relative for _, relative in directory_files(rule)) == expected


def test_install_directory_files_matching(tmp_path: Path) -> None:
    """With FILES_MATCHING only the files that a pattern matches are
    installed."""
    _write_tree(tmp_path)
    _write_project(
        tmp_path,
        "install(DIRECTORY include/ DESTINATION include FILES_MATCHING"
        ' PATTERN "*.h" PATTERN "*.hpp" PATTERN tests EXCLUDE)\n',
    )

    configure(tmp_path, "build", strict=True, quiet=True)
    assert sorted(_install_edges(tmp_path / "build.ninja")) == [
        "$builddir/install/include/a.h",
        "$builddir/install/include/b.hpp",
        "$builddir/install/include/detail/c.h",
        "$builddir/install/include/detail/impl/d.h",
    ]


def test_install_forms_that_are_ignored(tmp_path: Path) -> None:
    """The forms that aren't supported install nothing."""
    _write_project(
        tmp_path,
        'install(CODE "message(installing)")\n'
        "install(SCRIPT script.cmake)\n",
    )

    configure(tmp_path, "build", strict=True, quiet=True)
    assert "install" not in (tmp_path / "build.ninja").read_text()


def test_install_of_a_directory_excluded_from_all(tmp_path: Path) -> None:
    """Like in CMake, what a directory added with EXCLUDE_FROM_ALL installs
    isn't installed, e.g. the files of a dependency."""
    for name in ("excluded", "included"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "CMakeLists.txt").write_text(
            f"add_library({name} STATIC ../foo.c)\n"
            f"install(TARGETS {name} EXPORT {name}-targets)\n"
            f"install(FILES {name}.h DESTINATION include)\n"
            f"install(DIRECTORY . DESTINATION share/{name})\n"
            f"install(EXPORT {name}-targets DESTINATION lib/cmake/{name})\n"
        )
    _write_project(
        tmp_path,
        "add_subdirectory(excluded EXCLUDE_FROM_ALL)\n"
        "add_subdirectory(included)\n"
        "install(FILES foo.c DESTINATION src)\n",
    )

    configure(tmp_path, "build", strict=True, quiet=True)
    assert sorted(_install_edges(tmp_path / "build.ninja")) == sorted(
        [
            f"$builddir/install/lib/libincluded{LIB_EXT}",
            "$builddir/install/include/included.h",
            "$builddir/install/share/included/CMakeLists.txt",
            "$builddir/install/lib/cmake/included/included-targets.cmake",
            "$builddir/install/lib/cmake/included/included-targets-debug.cmake",
            "$builddir/install/src/foo.c",
        ]
    )


def test_install_shared_library_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Like in CMake, a DLL is a RUNTIME file: it's installed next to the
    programs."""
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    commands = [
        Command(name="add_library", args=["bar", "SHARED", "foo.c"], line=1),
        Command(name="add_library", args=["foo", "STATIC", "foo.c"], line=2),
        Command(
            name="install",
            args=["TARGETS", "bar", "foo", "RUNTIME", "DESTINATION", "programs"],
            line=3,
        ),
    ]
    process_commands(commands, ctx, strict=True)
    generate_ninja(ctx, tmp_path / "build.ninja", "build")

    edges = _install_edges(tmp_path / "build.ninja")
    assert sorted(Path(installed).parent.as_posix() for installed in edges) == [
        "$builddir/install/lib",
        "$builddir/install/programs",
    ]
    assert any(Path(file).parent.name == "programs" for file in edges)
