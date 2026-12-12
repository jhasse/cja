"""Tests for searching the macOS SDK, where the libraries and headers of macOS are."""

import os
import platform
import subprocess
from pathlib import Path

import pytest

from cja import find_commands, generator
from cja.find_commands import system_framework_dirs, system_prefixes
from cja.generator import BuildContext, configure, process_commands
from cja.parser import Command
from tests.helpers import include_flags

pytestmark = pytest.mark.skipif(
    platform.system() == "Windows", reason="an SDK is only searched on Unix-like hosts"
)

DARWIN_ONLY = pytest.mark.skipif(
    platform.system() != "Darwin", reason="needs the platform to be macOS"
)


@pytest.fixture
def sdk(tmp_path: Path) -> Path:
    """An SDK with a header, a library, a program and a framework, where Xcode
    has the one of macOS."""
    sdk = (
        tmp_path
        / "Xcode.app/Contents/Developer/Platforms/MacOSX.platform/Developer/SDKs/MacOSX.sdk"
    )
    (sdk / "usr/include").mkdir(parents=True)
    (sdk / "usr/include/cja_sdk.h").touch()
    (sdk / "usr/lib").mkdir()
    (sdk / "usr/lib/libcja_sdk.tbd").touch()
    (sdk / "usr/bin").mkdir()
    program = sdk / "usr/bin/cja-sdk-config"
    program.write_text("#!/bin/sh\n")
    program.chmod(0o755)
    (sdk / "System/Library/Frameworks/CjaSdk.framework").mkdir(parents=True)
    return sdk


def _context(tmp_path: Path, sdk: Path | None) -> BuildContext:
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    ctx.variables["CMAKE_FIND_LIBRARY_SUFFIXES"] = ".tbd;.dylib;.so;.a"
    if sdk is not None:
        ctx.variables["_CMAKE_OSX_SYSROOT_PATH"] = sdk.as_posix()
    return ctx


def _find(ctx: BuildContext, command: str, *args: str) -> str:
    ctx.variables.pop("RESULT", None)
    process_commands(
        [Command(name=command, args=["RESULT", *args, "NO_CACHE"], line=1)], ctx
    )
    return ctx.variables["RESULT"]


def _project(tmp_path: Path, cmake: str) -> Path:
    source = tmp_path / "src"
    source.mkdir()
    (source / "main.c").write_text("int main(void) { return 0; }\n")
    (source / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\nproject(sdk C)\n" + cmake
    )
    return source


def _ninja(source: Path) -> str:
    return (source / "build.ninja").read_text().replace(" $\n      ", " ")


def test_find_library_searches_the_sdk(tmp_path: Path, sdk: Path) -> None:
    """Like in CMake, a library of macOS is found in the SDK: only that has
    one to link, a text-based stub, and /usr/lib doesn't."""
    found = _find(_context(tmp_path, sdk), "find_library", "cja_sdk")
    assert found == (sdk / "usr/lib/libcja_sdk.tbd").as_posix()

    without_sdk = _context(tmp_path, None)
    assert _find(without_sdk, "find_library", "cja_sdk") == "RESULT-NOTFOUND"


def test_find_path_and_find_file_search_the_sdk(tmp_path: Path, sdk: Path) -> None:
    ctx = _context(tmp_path, sdk)

    assert _find(ctx, "find_path", "cja_sdk.h") == (sdk / "usr/include").as_posix()
    assert (
        _find(ctx, "find_file", "cja_sdk.h") == (sdk / "usr/include/cja_sdk.h").as_posix()
    )


def test_find_program_searches_the_sdk(tmp_path: Path, sdk: Path) -> None:
    found = _find(_context(tmp_path, sdk), "find_program", "cja-sdk-config")

    assert found == (sdk / "usr/bin/cja-sdk-config").as_posix()


@pytest.mark.parametrize(
    ("command", "name"),
    [
        ("find_library", "cja_sdk"),
        ("find_path", "cja_sdk.h"),
        ("find_file", "cja_sdk.h"),
        ("find_program", "cja-sdk-config"),
    ],
)
def test_sdk_is_a_default_path(
    tmp_path: Path, sdk: Path, command: str, name: str
) -> None:
    ctx = _context(tmp_path, sdk)

    assert _find(ctx, command, name, "NO_DEFAULT_PATH") == "RESULT-NOTFOUND"


def test_prefix_path_is_searched_before_the_sdk(tmp_path: Path, sdk: Path) -> None:
    prefix = tmp_path / "prefix"
    (prefix / "lib").mkdir(parents=True)
    (prefix / "lib/libcja_sdk.a").touch()
    ctx = _context(tmp_path, sdk)
    ctx.variables["CMAKE_PREFIX_PATH"] = prefix.as_posix()

    found = _find(ctx, "find_library", "cja_sdk")

    assert found == (prefix / "lib/libcja_sdk.a").as_posix()


def test_system_prefixes(tmp_path: Path, sdk: Path) -> None:
    """Like in CMAKE_SYSTEM_PREFIX_PATH, the prefixes of the SDK that have
    headers come before all others, e.g. the one of Homebrew."""
    others = system_prefixes(_context(tmp_path, None))
    assert others[-2:] == ["/usr/local", "/usr"]

    root = sdk.as_posix()
    assert system_prefixes(_context(tmp_path, sdk)) == [f"{root}/usr", *others]

    (sdk / "usr/local/include").mkdir(parents=True)
    assert system_prefixes(_context(tmp_path, sdk)) == [
        f"{root}/usr/local",
        f"{root}/usr",
        *others,
    ]

    assert system_prefixes(_context(tmp_path, tmp_path / "missing")) == others


def test_system_framework_dirs(tmp_path: Path, sdk: Path) -> None:
    """Like in CMAKE_SYSTEM_FRAMEWORK_PATH, the frameworks of the SDK and of
    its platform come before the ones that are installed."""
    installed = [
        "/Library/Frameworks",
        "/Network/Library/Frameworks",
        "/System/Library/Frameworks",
    ]
    of_user = os.path.expanduser("~/Library/Frameworks")
    assert system_framework_dirs(_context(tmp_path, None)) == [of_user, *installed]

    root = sdk.as_posix()
    of_sdk = [
        of_user,
        f"{root}/Library/Frameworks",
        f"{root}/Network/Library/Frameworks",
        f"{root}/System/Library/Frameworks",
    ]
    assert system_framework_dirs(_context(tmp_path, sdk)) == [*of_sdk, *installed]

    of_platform = sdk.parent.parent / "Library/Frameworks"
    of_platform.mkdir(parents=True)
    assert system_framework_dirs(_context(tmp_path, sdk)) == [
        *of_sdk,
        of_platform.as_posix(),
        *installed,
    ]


def test_find_library_finds_the_frameworks_of_the_sdk(
    tmp_path: Path, sdk: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    of_platform = sdk.parent.parent / "Library/Frameworks/CjaTesting.framework"
    of_platform.mkdir(parents=True)
    ctx = _context(tmp_path, sdk)

    assert _find(ctx, "find_library", "CjaSdk") == (
        sdk / "System/Library/Frameworks/CjaSdk.framework"
    ).as_posix()
    assert _find(ctx, "find_library", "CjaTesting") == of_platform.as_posix()
    assert (
        _find(ctx, "find_library", "CjaSdk", "NO_DEFAULT_PATH") == "RESULT-NOTFOUND"
    )


def test_find_package_searches_the_sdk_for_configs(tmp_path: Path, sdk: Path) -> None:
    config = sdk / "usr/lib/cmake/CjaSdkPkg/CjaSdkPkgConfig.cmake"
    config.parent.mkdir(parents=True)
    config.write_text("set(CJA_SDK_PKG_LOADED TRUE)\n")
    source = _project(tmp_path, "find_package(CjaSdkPkg CONFIG REQUIRED)\n")

    ctx = configure(
        source,
        "build",
        variables={"_CMAKE_OSX_SYSROOT_PATH": sdk.as_posix()},
        strict=True,
        quiet=True,
    )

    assert ctx.variables["CJA_SDK_PKG_LOADED"] == "TRUE"
    assert ctx.variables["CjaSdkPkg_DIR"] == config.parent.as_posix()


def test_what_is_found_in_the_sdk_is_built_with(tmp_path: Path, sdk: Path) -> None:
    """The library is linked by its path. Like in CMake, the headers aren't
    passed with -I: the compiler searches the SDK anyway, after the headers
    of the C++ standard library, which include the ones of the SDK."""
    source = _project(
        tmp_path,
        "find_path(SDK_INCLUDE_DIR cja_sdk.h)\n"
        "find_library(SDK_LIBRARY cja_sdk)\n"
        "include_directories(${SDK_INCLUDE_DIR} include)\n"
        "add_executable(app main.c)\n"
        "target_link_libraries(app PRIVATE ${SDK_LIBRARY})\n",
    )
    library = (sdk / "usr/lib/libcja_sdk.tbd").as_posix()

    ctx = configure(
        source,
        "build",
        variables={
            "_CMAKE_OSX_SYSROOT_PATH": sdk.as_posix(),
            "CMAKE_C_IMPLICIT_INCLUDE_DIRECTORIES": (sdk / "usr/include").as_posix(),
            "CMAKE_FIND_LIBRARY_SUFFIXES": ".tbd;.dylib;.so;.a",
        },
        strict=True,
        quiet=True,
    )

    assert ctx.variables["SDK_INCLUDE_DIR"] == (sdk / "usr/include").as_posix()
    assert ctx.variables["SDK_LIBRARY"] == library
    ninja = _ninja(source)
    assert include_flags(ninja, "app_main.o") == ["-Iinclude"]
    assert f"  libs = {library}\n" in ninja


@DARWIN_ONLY
def test_configure_searches_the_default_sdk(
    tmp_path: Path, sdk: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(generator, "default_osx_sysroot", lambda: sdk.as_posix())
    source = _project(tmp_path, "find_library(SDK_LIBRARY cja_sdk)\n")

    ctx = configure(source, "build", strict=True, quiet=True)

    assert ctx.variables["_CMAKE_OSX_SYSROOT_PATH"] == sdk.as_posix()
    assert ctx.variables["SDK_LIBRARY"] == (sdk / "usr/lib/libcja_sdk.tbd").as_posix()


@DARWIN_ONLY
@pytest.mark.macos_sdk
def test_zlib_is_found_in_the_sdk_of_this_mac(tmp_path: Path) -> None:
    """zlib is part of macOS, so find_package(ZLIB) needs nothing installed."""
    source = _project(
        tmp_path,
        "find_package(ZLIB REQUIRED)\n"
        "add_executable(app main.c)\n"
        "target_link_libraries(app PRIVATE ZLIB::ZLIB)\n",
    )

    ctx = configure(source, "build", strict=True, quiet=True)

    sdk = ctx.variables["_CMAKE_OSX_SYSROOT_PATH"]
    assert Path(sdk, "usr/include/zlib.h").is_file()
    assert ctx.variables["ZLIB_INCLUDE_DIRS"] == f"{sdk}/usr/include"
    assert ctx.variables["ZLIB_LIBRARIES"] == f"{sdk}/usr/lib/libz.tbd"
    ninja = _ninja(source)
    assert f"  libs = {sdk}/usr/lib/libz.tbd\n" in ninja
    assert f"{sdk}/usr/include" not in ninja


@DARWIN_ONLY
@pytest.mark.parametrize("has_sdk", [True, False])
def test_frameworks_the_linker_finds_are_linked_without_their_directory(
    tmp_path: Path, sdk: Path, has_sdk: bool
) -> None:
    """Like in CMake, -F isn't passed for the framework directories of the SDK.
    /System/Library/Frameworks stands for the one of the SDK, and without an
    SDK the linker searches /Library/Frameworks, too."""
    source = _project(
        tmp_path,
        "add_executable(app main.c)\n"
        "target_link_libraries(app PRIVATE\n"
        f"  {sdk.as_posix()}/System/Library/Frameworks/CjaSdk.framework\n"
        "  /System/Library/Frameworks/CjaSystem.framework\n"
        "  /Library/Frameworks/CjaInstalled.framework\n"
        "  /opt/Frameworks/CjaOther.framework)\n",
    )

    configure(
        source,
        "build",
        variables={"_CMAKE_OSX_SYSROOT_PATH": sdk.as_posix() if has_sdk else ""},
        strict=True,
        quiet=True,
    )

    of_sdk = "" if has_sdk else f"-F{sdk.as_posix()}/System/Library/Frameworks "
    installed = "-F/Library/Frameworks " if has_sdk else ""
    assert (
        f"  libs = {of_sdk}-framework CjaSdk -framework CjaSystem"
        f" {installed}-framework CjaInstalled -F/opt/Frameworks -framework CjaOther\n"
    ) in _ninja(source)


def _fake_xcrun(
    monkeypatch: pytest.MonkeyPatch, output: str | Exception
) -> list[list[str]]:
    """Make xcrun print ``output`` or fail to run, and return its calls."""
    calls: list[list[str]] = []

    def run(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        if isinstance(output, Exception):
            raise output
        return subprocess.CompletedProcess(command, 0, stdout=output, stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    return calls


def test_default_sdk_is_the_one_of_xcrun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Like CMake without CMAKE_OSX_SYSROOT, cja asks xcrun for the SDK that
    the compilers use, which is the one of SDKROOT if that's set."""
    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    default_osx_sysroot = find_commands.default_osx_sysroot.__wrapped__

    calls = _fake_xcrun(monkeypatch, f"{tmp_path}\n")
    assert default_osx_sysroot() == str(tmp_path)
    assert calls == [["xcrun", "--show-sdk-path"]]

    _fake_xcrun(monkeypatch, f"{tmp_path}/missing\n")
    assert default_osx_sysroot() == ""

    _fake_xcrun(monkeypatch, subprocess.CalledProcessError(1, "xcrun"))
    assert default_osx_sysroot() == ""

    _fake_xcrun(monkeypatch, FileNotFoundError("xcrun"))
    assert default_osx_sysroot() == ""


def test_no_default_sdk_on_other_platforms(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    calls = _fake_xcrun(monkeypatch, "/\n")

    assert find_commands.default_osx_sysroot.__wrapped__() == ""
    assert calls == []
