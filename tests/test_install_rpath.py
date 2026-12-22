"""Tests for BUILD_WITH_INSTALL_RPATH and the properties that it uses."""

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


def _flags(source_dir: Path, target: str = "app") -> tuple[list[str], list[str]]:
    """What a target of the project is linked with for -rpath and -rpath-link."""
    ctx = BuildContext(source_dir=source_dir, build_dir=source_dir / "build")
    process_commands(
        parse((source_dir / "CMakeLists.txt").read_text()), ctx, strict=True
    )
    ninja_file = source_dir / "build.ninja"
    generate_ninja(ctx, ninja_file, "build")
    content = re.sub(r" \$\n +", " ", ninja_file.read_text())
    edge = re.search(
        rf"^build \$builddir/(?:lib)?{target}(?:\.\w+)?: \w*link\w* .*\n((?:  .*\n)*)",
        content,
        re.MULTILINE,
    )
    assert edge is not None
    libs = re.search(r"^  libs = (.*)$", edge.group(1), re.MULTILINE)
    flags = shlex.split(libs.group(1).replace("$$", "$")) if libs else []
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


@pytest.mark.skipif(platform.system() == "Windows", reason="there is no RPATH")
@pytest.mark.skipif(shutil.which("ninja") is None, reason="ninja is not installed")
def test_installed_program_can_be_moved(tmp_path: Path) -> None:
    """With an INSTALL_RPATH relative to the program, it finds its libraries
    wherever they're installed, without the build tree."""
    origin = "@loader_path" if platform.system() == "Darwin" else "$ORIGIN"
    source_dir = tmp_path / "src"
    _write_project(
        source_dir,
        before="set(CMAKE_BUILD_WITH_INSTALL_RPATH ON)\n"
        f'set(CMAKE_INSTALL_RPATH "{origin}/../lib")\n',
        after="install(TARGETS app one two)\n",
    )

    configure(source_dir, "build", strict=True, quiet=True)
    subprocess.run(["ninja", "install"], cwd=source_dir, check=True)
    (source_dir / "build" / "install").rename(tmp_path / "moved")
    shutil.rmtree(source_dir)

    subprocess.run([str(tmp_path / "moved" / "bin" / "app")], check=True)
