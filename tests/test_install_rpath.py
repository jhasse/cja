"""Tests for INSTALL_RPATH, BUILD_WITH_INSTALL_RPATH and what they use."""

import os
import platform
import re
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

from cja import generator
from cja.generator import BuildContext, configure, generate_ninja, process_commands
from cja.parser import parse
from cja.rpath import change_rpath

# The program links one, which is linked with two, in another directory
_PROJECT = """\
project(rpath C)
{before}
add_subdirectory(sub)
add_library(one SHARED one.c)
target_link_libraries(one PRIVATE two)
add_executable(app main.c)
target_link_libraries(app PRIVATE one)
{after}
"""


def _write_project(source_dir: Path, before: str = "", after: str = "") -> None:
    (source_dir / "sub").mkdir(parents=True, exist_ok=True)
    (source_dir / "CMakeLists.txt").write_text(
        _PROJECT.format(before=before, after=after)
    )
    (source_dir / "sub" / "CMakeLists.txt").write_text(
        "add_library(two SHARED two.c)\n"
    )
    (source_dir / "sub" / "two.c").write_text("int two(void) { return 2; }\n")
    (source_dir / "one.c").write_text(
        "int two(void);\nint one(void) { return two() - 1; }\n"
    )
    (source_dir / "main.c").write_text(
        "int one(void);\nint main(void) { return one() - 1; }\n"
    )


def _generate(source_dir: Path) -> str:
    """The build.ninja of the project, without line continuations."""
    ctx = BuildContext(source_dir=source_dir, build_dir=source_dir / "build")
    process_commands(
        parse((source_dir / "CMakeLists.txt").read_text()), ctx, strict=True
    )
    ninja_file = source_dir / "build.ninja"
    generate_ninja(ctx, ninja_file, "build")
    return re.sub(r" \$\n +", " ", ninja_file.read_text())


def _link_flags(source_dir: Path, target: str) -> list[str]:
    edge = re.search(
        rf"^build \$builddir/(?:lib)?{target}(?:\.\w+)?: \w*link\w* .*\n((?:  .*\n)*)",
        _generate(source_dir),
        re.MULTILINE,
    )
    assert edge is not None
    libs = re.search(r"^  libs = (.*)$", edge.group(1), re.MULTILINE)
    return shlex.split(libs.group(1).replace("$$", "$")) if libs else []


def _flags(source_dir: Path, target: str = "app") -> tuple[list[str], list[str]]:
    """What a target of the project is linked with for -rpath and -rpath-link."""
    flags = _link_flags(source_dir, target)
    rpath, rpath_link = (
        [flag.removeprefix(option) for flag in flags if flag.startswith(option)]
        for option in ("-Wl,-rpath,", "-Wl,-rpath-link,")
    )
    return rpath, rpath_link


@pytest.fixture
def _linux(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(generator.platform, "system", lambda: "Linux")


@pytest.mark.parametrize("system", ["Linux", "Darwin", "Windows"])
def test_build_with_install_rpath(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, system: str
) -> None:
    """The INSTALL_RPATH replaces the RPATH with the directories of the build
    tree, for which GNU ld gets the ones of indirect libraries separately."""
    monkeypatch.setattr(generator.platform, "system", lambda: system)
    _write_project(
        tmp_path,
        after="set_target_properties(app PROPERTIES\n"
        "  BUILD_WITH_INSTALL_RPATH ON\n"
        '  INSTALL_RPATH "\\$ORIGIN/../lib;/opt/with space;/opt/x;/opt/x")\n',
    )

    sub = (tmp_path / "build" / "sub").as_posix()
    assert _flags(tmp_path) == {
        "Linux": (["$ORIGIN/../lib:/opt/with space:/opt/x"], [sub]),
        "Darwin": (["$ORIGIN/../lib", "/opt/with space", "/opt/x"], []),
        "Windows": ([], []),
    }[system]


@pytest.mark.usefixtures("_linux")
def test_install_rpath_is_not_used_by_default(tmp_path: Path) -> None:
    _write_project(tmp_path, before="set(CMAKE_INSTALL_RPATH /opt/lib)")

    build = (tmp_path / "build").as_posix()
    assert _flags(tmp_path) == ([build], [f"{build}/sub"])


@pytest.mark.usefixtures("_linux")
def test_build_with_install_rpath_variables(tmp_path: Path) -> None:
    """The variables initialize the properties, also of shared libraries."""
    _write_project(
        tmp_path,
        before="set(CMAKE_BUILD_WITH_INSTALL_RPATH ON)\n"
        'set(CMAKE_INSTALL_RPATH "$ORIGIN")\n',
        after="add_executable(off main.c)\n"
        "target_link_libraries(off PRIVATE one)\n"
        "set_target_properties(off PROPERTIES BUILD_WITH_INSTALL_RPATH OFF)\n",
    )

    build = (tmp_path / "build").as_posix()
    assert _flags(tmp_path)[0] == ["$ORIGIN"]
    assert _flags(tmp_path, "one") == (["$ORIGIN"], [])
    assert _flags(tmp_path, "off")[0] == [build]


@pytest.mark.usefixtures("_linux")
@pytest.mark.parametrize(
    ("before", "with_build_rpath"),
    [
        ("set(CMAKE_BUILD_WITH_INSTALL_RPATH ON)", True),
        (
            """set(CMAKE_BUILD_WITH_INSTALL_RPATH ON)
               set(CMAKE_INSTALL_RPATH /opt/lib)
               set(CMAKE_SKIP_INSTALL_RPATH ON)""",
            True,
        ),
        ("set(CMAKE_SKIP_RPATH ON)", False),
    ],
)
def test_without_rpath(tmp_path: Path, before: str, with_build_rpath: bool) -> None:
    """There's none if INSTALL_RPATH is empty or skipped. CMAKE_SKIP_RPATH is
    also about the one of the build tree."""
    _write_project(
        tmp_path,
        before=before,
        after="set_target_properties(one PROPERTIES BUILD_WITH_INSTALL_RPATH OFF)",
    )

    build = (tmp_path / "build").as_posix()
    assert _flags(tmp_path) == ([], [f"{build}/sub"])
    assert _flags(tmp_path, "one")[0] == ([f"{build}/sub"] if with_build_rpath else [])


@pytest.mark.usefixtures("_linux")
def test_install_rpath_generator_expressions(tmp_path: Path) -> None:
    _write_project(
        tmp_path,
        before="set(CMAKE_BUILD_TYPE Release)\n"
        "set(CMAKE_BUILD_WITH_INSTALL_RPATH ON)\n"
        'set(CMAKE_INSTALL_RPATH "$<$<CONFIG:Debug>:/debug>;$<$<CONFIG:Release>:/a;/b>;/c")\n',
    )

    assert _flags(tmp_path)[0] == ["/a:/b:/c"]


@pytest.mark.skipif(platform.system() == "Windows", reason="there is no RPATH")
@pytest.mark.usefixtures("_linux")
def test_install_rpath_use_link_path(tmp_path: Path) -> None:
    """The directories that libraries are linked from are appended, except for
    the ones of the project and of the system."""
    source_dir = tmp_path / "src"
    _write_project(
        source_dir,
        before="set(CMAKE_BUILD_WITH_INSTALL_RPATH ON)\n"
        "set(CMAKE_INSTALL_RPATH /first)\n"
        "set(CMAKE_INSTALL_RPATH_USE_LINK_PATH ON)\n",
        after="add_library(imported SHARED IMPORTED)\n"
        "set_target_properties(imported PROPERTIES"
        " IMPORTED_LOCATION /opt/imported/libimported.so)\n"
        f"target_link_directories(app PRIVATE /opt/dir {source_dir.as_posix()}/dir"
        " /usr/lib64)\n"
        "target_link_libraries(app PRIVATE imported /opt/file/libfile.so.1.2 /first/libf.so"
        " /opt/static/libstatic.a /usr/lib/x86_64-linux-gnu/libz.so m"
        f" {source_dir.as_posix()}/prebuilt/libprebuilt.so)\n",
    )

    assert _flags(source_dir)[0] == ["/first:/opt/dir:/opt/imported:/opt/file"]


@pytest.mark.usefixtures("_linux")
def test_rpath_link_of_imported_library(tmp_path: Path) -> None:
    _write_project(
        tmp_path,
        after="add_library(imported SHARED IMPORTED)\n"
        "set_target_properties(imported PROPERTIES"
        " IMPORTED_LOCATION /opt/imported/libimported.so)\n"
        "target_link_libraries(one PRIVATE imported)\n",
    )

    sub = (tmp_path / "build" / "sub").as_posix()
    assert _flags(tmp_path)[1] == [f"{sub}:/opt/imported"]


def _rpath_change(source_dir: Path, installed: str) -> list[str] | None:
    """The arguments that change the RPATH of an installed file."""
    content = _generate(source_dir)
    edge = re.search(
        rf"^build \$builddir/install/{installed}: (\w+) .*\n((?:  .*\n)*)",
        content,
        re.MULTILINE,
    )
    assert edge is not None
    change = re.search(r"^  rpath_change = (.*)$", edge.group(2), re.MULTILINE)
    assert edge.group(1) == ("install_target" if change else "install_file")
    return shlex.split(change.group(1).replace("$$", "$")) if change else None


@pytest.mark.usefixtures("_linux")
def test_rpath_is_changed_when_installing(tmp_path: Path) -> None:
    """There has to be room for the INSTALL_RPATH in the RPATH that's linked,
    which has at least one slash more so that no other string is in it."""
    long = f"/{'x' * 500}"
    _write_project(
        tmp_path,
        after='set_target_properties(one PROPERTIES INSTALL_RPATH "\\$ORIGIN;/a b")\n'
        "add_executable(long main.c)\n"
        "target_link_libraries(long PRIVATE one)\n"
        f"set_target_properties(long PROPERTIES INSTALL_RPATH {long})\n"
        "install(TARGETS app one two long)\n",
    )

    build = (tmp_path / "build").as_posix()
    assert _flags(tmp_path)[0] == [f"{build}/"]
    assert _rpath_change(tmp_path, "bin/app") == [f"{build}/", ""]
    assert _flags(tmp_path, "one")[0] == [f"{build}/sub/"]
    assert _rpath_change(tmp_path, r"lib/libone\.so") == [f"{build}/sub/", "$ORIGIN:/a b"]
    padded = build.ljust(len(long), "/")
    assert _flags(tmp_path, "long")[0] == [padded]
    assert _rpath_change(tmp_path, "bin/long") == [padded, long]
    # It isn't linked with a library of the project
    assert _rpath_change(tmp_path, r"lib/libtwo\.so") is None


def test_rpath_is_changed_when_installing_on_macos(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the directories that differ are deleted or added."""
    monkeypatch.setattr(generator.platform, "system", lambda: "Darwin")
    build = (tmp_path / "build").as_posix()
    _write_project(
        tmp_path,
        after="target_link_libraries(app PRIVATE two)\n"
        "set_target_properties(app PROPERTIES INSTALL_RPATH"
        f' "@loader_path/../lib;{build}/sub;/opt/x")\n'
        "install(TARGETS app)\n",
    )

    flags = _link_flags(tmp_path, "app")
    assert flags[-3:] == [
        f"-Wl,-rpath,{build}",
        f"-Wl,-rpath,{build}/sub",
        "-Wl,-headerpad_max_install_names",
    ]
    assert _rpath_change(tmp_path, "bin/app") == [
        "-delete_rpath",
        build,
        "-add_rpath",
        "@loader_path/../lib",
        "-add_rpath",
        "/opt/x",
    ]
    assert "&& install_name_tool $rpath_change $out\n" in _generate(tmp_path)


@pytest.mark.usefixtures("_linux")
def test_rpath_that_does_not_change_when_installing(tmp_path: Path) -> None:
    """It's linked with the INSTALL_RPATH if BUILD_WITH_INSTALL_RPATH is set or
    if there's nothing to find in the build tree."""
    _write_project(
        tmp_path,
        before="set(CMAKE_INSTALL_RPATH /opt/lib)",
        after="set_target_properties(app PROPERTIES BUILD_WITH_INSTALL_RPATH ON)\n"
        "install(TARGETS app two)\n",
    )

    assert _flags(tmp_path)[0] == ["/opt/lib"]
    assert _rpath_change(tmp_path, "bin/app") is None
    assert _flags(tmp_path, "sub/libtwo")[0] == ["/opt/lib"]
    assert _rpath_change(tmp_path, r"lib/libtwo\.so") is None


@pytest.mark.skipif(platform.system() == "Windows", reason="there is no RPATH")
@pytest.mark.skipif(shutil.which("ninja") is None, reason="ninja is not installed")
@pytest.mark.parametrize("build_with_install_rpath", ["ON", "OFF"])
def test_installed_program_can_be_moved(
    tmp_path: Path, build_with_install_rpath: str
) -> None:
    """With an INSTALL_RPATH relative to the program, it finds its libraries
    wherever they're installed, without the build tree."""
    origin = "@loader_path" if platform.system() == "Darwin" else "$ORIGIN"
    source_dir = tmp_path / "src"
    _write_project(
        source_dir,
        before=f"set(CMAKE_BUILD_WITH_INSTALL_RPATH {build_with_install_rpath})\n"
        f'set(CMAKE_INSTALL_RPATH "{origin}/../lib")\n',
        after="install(TARGETS app one two)\n",
    )

    configure(source_dir, "build", strict=True, quiet=True)
    subprocess.run(["ninja", "install"], cwd=source_dir, check=True)
    if build_with_install_rpath == "OFF":
        subprocess.run([str(source_dir / "build" / "app")], check=True)
    (source_dir / "build" / "install").rename(tmp_path / "moved")
    shutil.rmtree(source_dir)

    subprocess.run([str(tmp_path / "moved" / "bin" / "app")], check=True)


@pytest.mark.skipif(platform.system() != "Linux", reason="the RPATH of ELF files")
@pytest.mark.skipif(shutil.which("ninja") is None, reason="ninja is not installed")
def test_installed_files_have_no_rpath_by_default(tmp_path: Path) -> None:
    """Like in CMake. The library has a function that's called like the end of
    its RPATH, build/sub, which GNU ld would store as the same string."""
    _write_project(tmp_path, after="install(TARGETS app one two)\n")
    for name in ("one.c", "main.c"):
        path = tmp_path / name
        path.write_text(path.read_text().replace("one(", "sub("))

    configure(tmp_path, "build", strict=True, quiet=True)
    subprocess.run(["ninja", "install"], cwd=tmp_path, check=True)

    install_dir = tmp_path / "build" / "install"
    for installed in ("bin/app", "lib/libone.so", "lib/libtwo.so"):
        # Raises an error if there's an RPATH, as it doesn't have this one
        change_rpath(install_dir / installed, "/missing", "")
    subprocess.run(
        [str(install_dir / "bin" / "app")],
        env={**os.environ, "LD_LIBRARY_PATH": str(install_dir / "lib")},
        check=True,
    )
