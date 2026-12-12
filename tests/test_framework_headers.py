"""Tests for the headers of frameworks: finding them, and compiling with the
framework as an include directory."""

import platform
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from cja.generator import BuildContext, configure, process_commands
from cja.parser import Command

DARWIN_ONLY = pytest.mark.skipif(
    platform.system() != "Darwin", reason="needs the platform to be macOS"
)


@pytest.fixture
def frameworks(tmp_path: Path) -> Path:
    """A directory with the framework Foo, which has the header foo.h."""
    frameworks = tmp_path / "Frameworks"
    (frameworks / "Foo.framework/Headers").mkdir(parents=True)
    (frameworks / "Foo.framework/Headers/foo.h").touch()
    return frameworks


@pytest.fixture
def prefix(tmp_path: Path) -> Path:
    """A prefix where Foo/foo.h is a normal header."""
    prefix = tmp_path / "prefix"
    (prefix / "include/Foo").mkdir(parents=True)
    (prefix / "include/Foo/foo.h").touch()
    return prefix


def _find(
    tmp_path: Path,
    command: str,
    *args: str,
    variables: dict[str, str] | None = None,
) -> str:
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    ctx.variables.update(variables or {})
    process_commands(
        [Command(name=command, args=["RESULT", *args, "NO_CACHE"], line=1)], ctx
    )
    return ctx.variables["RESULT"]


def test_header_of_a_framework(
    tmp_path: Path, frameworks: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Like in CMake, <framework>/<header> is also Headers/<header> of the
    framework, which is the directory that find_path() returns."""
    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    where = ("PATHS", frameworks.as_posix(), "NO_DEFAULT_PATH")

    assert _find(tmp_path, "find_path", "Foo/foo.h", *where) == (
        frameworks / "Foo.framework"
    ).as_posix()
    assert _find(tmp_path, "find_file", "Foo/foo.h", *where) == (
        frameworks / "Foo.framework/Headers/foo.h"
    ).as_posix()
    assert _find(tmp_path, "find_path", "NAMES", "Bar/bar.h", "Foo/foo.h", *where) == (
        frameworks / "Foo.framework"
    ).as_posix()
    for missing in ("Foo/bar.h", "Bar/foo.h", "foo.h", "Headers/foo.h"):
        assert _find(tmp_path, "find_path", missing, *where) == "RESULT-NOTFOUND"
        assert _find(tmp_path, "find_file", missing, *where) == "RESULT-NOTFOUND"


def test_header_of_a_framework_with_path_suffixes(
    tmp_path: Path, frameworks: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(platform, "system", lambda: "Darwin")

    found = _find(
        tmp_path,
        "find_path",
        "Foo/foo.h",
        "PATHS",
        tmp_path.as_posix(),
        "PATH_SUFFIXES",
        "Other",
        "Frameworks",
        "NO_DEFAULT_PATH",
    )

    assert found == (frameworks / "Foo.framework").as_posix()


def test_header_of_a_framework_of_the_sdk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The frameworks of the SDK are searched by default, e.g. for the
    OpenGL/gl.h of FindOpenGL."""
    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    sdk = tmp_path / "MacOSX.sdk"
    framework = sdk / "System/Library/Frameworks/CjaSdk.framework"
    (framework / "Headers").mkdir(parents=True)
    (framework / "Headers/sdk.h").touch()
    variables = {"_CMAKE_OSX_SYSROOT_PATH": sdk.as_posix()}

    assert (
        _find(tmp_path, "find_path", "CjaSdk/sdk.h", variables=variables)
        == framework.as_posix()
    )
    assert (
        _find(
            tmp_path, "find_path", "CjaSdk/sdk.h", "NO_DEFAULT_PATH", variables=variables
        )
        == "RESULT-NOTFOUND"
    )


@pytest.mark.parametrize(
    ("mode", "finds_framework"),
    [(None, True), ("FIRST", True), ("LAST", False), ("ONLY", True), ("NEVER", False)],
)
def test_find_framework_order(
    mode: str | None,
    finds_framework: bool,
    tmp_path: Path,
    frameworks: Path,
    prefix: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Like in CMake, frameworks are searched first unless CMAKE_FIND_FRAMEWORK
    is set to something else, even those of a later directory."""
    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    variables = {"CMAKE_FIND_FRAMEWORK": mode} if mode else {}

    found = _find(
        tmp_path,
        "find_path",
        "Foo/foo.h",
        "PATHS",
        (prefix / "include").as_posix(),
        frameworks.as_posix(),
        "NO_DEFAULT_PATH",
        variables=variables,
    )

    assert found == (
        (frameworks / "Foo.framework").as_posix()
        if finds_framework
        else (prefix / "include").as_posix()
    )


@pytest.mark.parametrize(
    ("mode", "of_framework", "found"),
    [
        ("LAST", True, True),
        ("NEVER", True, False),
        ("ONLY", False, False),
        ("FIRST", False, True),
    ],
)
def test_find_framework_with_one_kind_of_header(
    mode: str,
    of_framework: bool,
    found: bool,
    tmp_path: Path,
    frameworks: Path,
    prefix: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """LAST still finds the header of a framework and FIRST a normal one, while
    NEVER and ONLY leave out one kind."""
    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    directory = frameworks if of_framework else prefix / "include"

    result = _find(
        tmp_path,
        "find_path",
        "Foo/foo.h",
        "PATHS",
        directory.as_posix(),
        "NO_DEFAULT_PATH",
        variables={"CMAKE_FIND_FRAMEWORK": mode},
    )

    expected = frameworks / "Foo.framework" if of_framework else directory
    assert result == (expected.as_posix() if found else "RESULT-NOTFOUND")


def test_no_headers_of_frameworks_on_other_platforms(
    tmp_path: Path, frameworks: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(platform, "system", lambda: "Linux")

    found = _find(
        tmp_path,
        "find_path",
        "Foo/foo.h",
        "PATHS",
        frameworks.as_posix(),
        "NO_DEFAULT_PATH",
    )

    assert found == "RESULT-NOTFOUND"


def _cflags(source: Path, cmake: str) -> dict[str, str]:
    """Configure a project and return the include flags of each of its
    targets, which all compile main.c."""
    (source / "main.c").write_text("int main(void) { return 0; }\n")
    (source / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\nproject(frameworks C)\n" + cmake
    )
    configure(source, "build", strict=True, quiet=True)
    ninja = re.sub(r" *\$\n *", " ", (source / "build.ninja").read_text())
    return {
        target: " ".join(re.findall(r"(?:-I|-F|-isystem |-iframework )\S+", cflags))
        for target, cflags in re.findall(
            r"^build \$builddir/(\w+)_main\.o: .*\n  cflags = (.*)$", ninja, re.MULTILINE
        )
    }


@DARWIN_ONLY
def test_framework_as_include_directory(tmp_path: Path, frameworks: Path) -> None:
    """Like in CMake, an include directory that is a framework makes the
    compiler search the directory it's in for frameworks: only then it finds
    <Foo/foo.h>. For the system include directories that's -iframework."""
    other = tmp_path / "Other"
    (other / "Bar.framework").mkdir(parents=True)
    source = tmp_path / "src"
    source.mkdir()

    cflags = _cflags(
        source,
        f"find_path(FOO_INCLUDE_DIR Foo/foo.h PATHS {frameworks.as_posix()}"
        " NO_DEFAULT_PATH)\n"
        "add_executable(normal main.c)\n"
        "target_include_directories(normal PRIVATE ${FOO_INCLUDE_DIR} include"
        f" {other.as_posix()}/Bar.framework)\n"
        "add_executable(system main.c)\n"
        "target_include_directories(system SYSTEM PRIVATE ${FOO_INCLUDE_DIR})\n"
        "add_library(Foo::Foo INTERFACE IMPORTED)\n"
        "target_include_directories(Foo::Foo INTERFACE ${FOO_INCLUDE_DIR})\n"
        "add_executable(imported main.c)\n"
        "target_link_libraries(imported PRIVATE Foo::Foo)\n",
    )

    assert cflags == {
        "normal": f"-F{frameworks.as_posix()} -Iinclude -F{other.as_posix()}",
        "system": f"-iframework {frameworks.as_posix()}",
        "imported": f"-iframework {frameworks.as_posix()}",
    }


@pytest.mark.skipif(
    platform.system() == "Darwin", reason="frameworks are only searched on macOS"
)
def test_framework_is_a_normal_include_directory_on_other_platforms(
    tmp_path: Path,
) -> None:
    cflags = _cflags(
        tmp_path,
        "add_executable(app main.c)\n"
        "target_include_directories(app PRIVATE Frameworks/Foo.framework)\n",
    )

    assert cflags == {"app": "-IFrameworks/Foo.framework"}


@DARWIN_ONLY
@pytest.mark.macos_sdk
@pytest.mark.skipif(shutil.which("ninja") is None, reason="ninja is not installed")
def test_program_with_a_framework_as_include_directory_builds(
    tmp_path: Path, frameworks: Path
) -> None:
    """The header of a framework outside of the SDK is found when compiling."""
    (frameworks / "Foo.framework/Headers/foo.h").write_text("#define FOO 0\n")
    (tmp_path / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\n"
        "project(frameworks C)\n"
        "find_path(FOO_INCLUDE_DIR Foo/foo.h PATHS"
        f" {frameworks.as_posix()} NO_DEFAULT_PATH REQUIRED)\n"
        "add_executable(app main.c)\n"
        "target_include_directories(app PRIVATE ${FOO_INCLUDE_DIR})\n"
    )
    (tmp_path / "main.c").write_text(
        "#include <Foo/foo.h>\nint main(void) { return FOO; }\n"
    )

    configure(tmp_path, "build", strict=True, quiet=True)

    subprocess.run(
        ["ninja", "-f", "build.ninja"], cwd=tmp_path, check=True, capture_output=True
    )
    subprocess.run([tmp_path / "build/app"], check=True)
