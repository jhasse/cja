"""Tests for PkgConfig support."""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from cja.generator import BuildContext, process_commands
from cja.parser import Command


def test_find_package_pkgconfig() -> None:
    """Test find_package(PkgConfig)."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="find_package", args=["PkgConfig"], line=1),
    ]
    process_commands(commands, ctx)
    if shutil.which("pkg-config") is not None:
        assert ctx.variables["PkgConfig_FOUND"] == "TRUE"
        assert ctx.variables["PKG_CONFIG_FOUND"] == "TRUE"
        assert "PKG_CONFIG_EXECUTABLE" in ctx.variables
    else:
        assert ctx.variables["PkgConfig_FOUND"] == "FALSE"
        assert ctx.variables["PKG_CONFIG_FOUND"] == "FALSE"


def test_pkg_check_modules_zlib() -> None:
    """Test pkg_check_modules with zlib (assuming it's installed)."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="find_package", args=["PkgConfig"], line=1),
        Command(name="pkg_check_modules", args=["ZLIB", "zlib"], line=2),
    ]
    process_commands(commands, ctx)

    # On most systems zlib is found
    if ctx.variables.get("ZLIB_FOUND") == "1":
        assert "ZLIB_LIBRARIES" in ctx.variables
        assert "ZLIB_INCLUDE_DIRS" in ctx.variables
    else:
        # If not found, it shouldn't crash unless REQUIRED was specified
        assert ctx.variables.get("ZLIB_FOUND") == "0"


def test_pkg_check_modules_link_libraries() -> None:
    """Test that pkg_check_modules sets _LINK_LIBRARIES."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="find_package", args=["PkgConfig"], line=1),
        Command(name="pkg_check_modules", args=["ZLIB", "zlib"], line=2),
    ]
    process_commands(commands, ctx)

    if ctx.variables.get("ZLIB_FOUND") == "1":
        assert "ZLIB_LINK_LIBRARIES" in ctx.variables
        assert ctx.variables["ZLIB_LINK_LIBRARIES"] != ""


def test_pkg_check_modules_library_dirs() -> None:
    """Test that pkg_check_modules sets _LIBRARY_DIRS."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="find_package", args=["PkgConfig"], line=1),
        Command(name="pkg_check_modules", args=["ZLIB", "zlib"], line=2),
    ]
    process_commands(commands, ctx)

    if ctx.variables.get("ZLIB_FOUND") == "1":
        assert "ZLIB_LIBRARY_DIRS" in ctx.variables


def has_pkg_config_openssl() -> bool:
    """Check if pkg-config can find openssl."""
    try:
        result = subprocess.run(
            ["pkg-config", "--exists", "openssl"],
            capture_output=True,
            check=False,
        )
        return result.returncode == 0
    except FileNotFoundError:
        return False


@pytest.mark.skipif(
    not has_pkg_config_openssl(), reason="openssl not found via pkg-config"
)
def test_pkg_check_modules_library_dirs_openssl() -> None:
    """Test that pkg_check_modules sets _LIBRARY_DIRS with actual paths for openssl."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="find_package", args=["PkgConfig"], line=1),
        Command(name="pkg_check_modules", args=["OPENSSL", "openssl"], line=2),
    ]
    process_commands(commands, ctx)

    assert ctx.variables["OPENSSL_FOUND"] == "1"
    # Openssl usually has a library dir on macOS (Homebrew) or some Linux distros
    # We at least check if it's set.
    assert "OPENSSL_LIBRARY_DIRS" in ctx.variables
    # On this machine we saw it had a path, let's verify if it's not empty if found
    lib_dirs = ctx.variables["OPENSSL_LIBRARY_DIRS"]
    if lib_dirs:
        assert Path(lib_dirs.split(";")[0]).exists()


def has_pkg_config_vorbisfile() -> bool:
    """Check if pkg-config can find vorbisfile."""
    try:
        result = subprocess.run(
            ["pkg-config", "--exists", "vorbisfile"],
            capture_output=True,
            check=False,
        )
        return result.returncode == 0
    except FileNotFoundError:
        return False


@pytest.mark.skipif(
    not has_pkg_config_vorbisfile(), reason="vorbisfile not found via pkg-config"
)
def test_pkg_check_modules_vorbisfile_library_dirs() -> None:
    """Test that pkg_check_modules sets _LIBRARY_DIRS for vorbisfile."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="find_package", args=["PkgConfig"], line=1),
        Command(
            name="pkg_check_modules",
            args=["VorbisFile", "REQUIRED", "vorbisfile"],
            line=2,
        ),
    ]
    process_commands(commands, ctx)

    assert ctx.variables["VorbisFile_FOUND"] == "1"
    assert "VorbisFile_LIBRARY_DIRS" in ctx.variables
    # Ensure it's a semicolon separated list and doesn't contain -L
    lib_dirs = ctx.variables["VorbisFile_LIBRARY_DIRS"]
    if lib_dirs:
        assert "-L" not in lib_dirs
        for d in lib_dirs.split(";"):
            assert Path(d).is_absolute()


@pytest.mark.skipif(
    not has_pkg_config_vorbisfile(), reason="vorbisfile not found via pkg-config"
)
def test_pkg_check_modules_vorbisfile_includedir() -> None:
    """Test that pkg_check_modules sets _INCLUDEDIR for vorbisfile."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="find_package", args=["PkgConfig"], line=1),
        Command(
            name="pkg_check_modules",
            args=["VorbisFile", "REQUIRED", "vorbisfile"],
            line=2,
        ),
    ]
    process_commands(commands, ctx)

    assert ctx.variables["VorbisFile_FOUND"] == "1"
    assert "VorbisFile_INCLUDEDIR" in ctx.variables
    # Most systems have an includedir for vorbisfile
    assert ctx.variables["VorbisFile_INCLUDEDIR"] != ""


def test_pkg_check_modules_imported_target() -> None:
    """Test pkg_check_modules with IMPORTED_TARGET."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="find_package", args=["PkgConfig"], line=1),
        Command(
            name="pkg_check_modules", args=["ZLIB", "IMPORTED_TARGET", "zlib"], line=2
        ),
    ]
    process_commands(commands, ctx)

    if ctx.variables.get("ZLIB_FOUND") == "1":
        assert "PkgConfig::ZLIB" in ctx.imported_targets
        target = ctx.imported_targets["PkgConfig::ZLIB"]
        assert target.libs is not None


@pytest.mark.skipif(
    sys.platform == "win32", reason="pkg-config not typically available on Windows"
)
def test_pkg_check_modules_output(capsys, tmp_path):
    """Test the output of pkg_check_modules."""
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path)
    commands = [
        Command(name="find_package", args=["PkgConfig"], line=1),
        Command(name="pkg_check_modules", args=["ZLIB", "zlib"], line=2),
        Command(
            name="pkg_check_modules",
            args=["NONEXISTENT", "nonexistent_package_123"],
            line=3,
        ),
    ]
    process_commands(commands, ctx)
    captured = capsys.readouterr()
    assert "✓ PkgConfig" in captured.out
    assert "✓ zlib" in captured.out
    assert "✗ nonexistent_package_123" in captured.out


def test_pkg_check_modules_quiet_output(capsys, tmp_path):
    """Test that QUIET suppresses the output of pkg_check_modules."""
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path)
    commands = [
        Command(name="find_package", args=["PkgConfig"], line=1),
        Command(name="pkg_check_modules", args=["ZLIB", "QUIET", "zlib"], line=2),
        Command(
            name="pkg_check_modules",
            args=["NONEXISTENT", "QUIET", "nonexistent_package_123"],
            line=3,
        ),
    ]
    process_commands(commands, ctx)
    captured = capsys.readouterr()
    assert "✓ zlib" not in captured.out
    assert "✗ nonexistent_package_123" not in captured.out


def _has_pkg_config_packages(*packages: str) -> bool:
    """Check if pkg-config can find all given packages."""
    try:
        result = subprocess.run(
            ["pkg-config", "--exists"] + list(packages),
            capture_output=True,
            check=False,
        )
        return result.returncode == 0
    except FileNotFoundError:
        return False


@pytest.mark.skipif(
    not _has_pkg_config_packages("zlib"),
    reason="zlib not found via pkg-config",
)
def test_pkg_check_modules_version_constraints() -> None:
    """Test pkg_check_modules with version constraints like >=0.2.7."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="find_package", args=["PkgConfig", "REQUIRED"], line=1),
        Command(
            name="pkg_check_modules",
            args=["ZLIB_VER", "REQUIRED", "zlib>=1.0"],
            line=2,
        ),
    ]
    process_commands(commands, ctx)

    assert ctx.variables["ZLIB_VER_FOUND"] == "1"
    assert ctx.variables.get("ZLIB_VER_LIBRARIES", "") != ""


@pytest.mark.skipif(
    not _has_pkg_config_packages(
        "wayland-client", "wayland-cursor", "wayland-egl", "xkbcommon"
    ),
    reason="wayland/xkbcommon not found via pkg-config",
)
def test_pkg_check_modules_multiple_modules_with_versions() -> None:
    """Test pkg_check_modules with multiple modules and version constraints."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="find_package", args=["PkgConfig", "REQUIRED"], line=1),
        Command(
            name="pkg_check_modules",
            args=[
                "WAYLAND",
                "REQUIRED",
                "wayland-client>=0.2.7",
                "wayland-cursor>=0.2.7",
                "wayland-egl>=0.2.7",
                "xkbcommon>=0.5.0",
            ],
            line=2,
        ),
    ]
    process_commands(commands, ctx)

    assert ctx.variables["WAYLAND_FOUND"] == "1"
    libs = ctx.variables.get("WAYLAND_LIBRARIES", "")
    assert "wayland-client" in libs
    assert "xkbcommon" in libs


def _fake_pc_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if sys.platform == "win32":
        pytest.skip("pkg-config not typically available on Windows")
    if shutil.which("pkg-config") is None:
        pytest.skip("pkg-config not installed")
    for name, version in (("cjafoo", "1.2.3"), ("cjabar", "4.5")):
        (tmp_path / f"{name}.pc").write_text(
            f"prefix=/opt/{name}\n"
            "includedir=${prefix}/include\n"
            "libdir=${prefix}/lib\n"
            f"Name: {name}\nDescription: {name}\nVersion: {version}\n"
            f"Cflags: -I${{includedir}}\nLibs: -L${{libdir}} -l{name}\n"
        )
    monkeypatch.setenv("PKG_CONFIG_PATH", str(tmp_path))


def test_pkg_check_modules_versions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With one module its version is <prefix>_VERSION, with several each one's
    is <prefix>_<module>_VERSION (SDL reads PC_WAYLAND_xkbcommon_VERSION)."""
    _fake_pc_files(tmp_path, monkeypatch)
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="pkg_check_modules", args=["ONE", "cjafoo>=1.0"], line=1),
        Command(name="pkg_check_modules", args=["TWO", "cjafoo", "cjabar"], line=2),
    ]
    process_commands(commands, ctx)

    assert ctx.variables["ONE_VERSION"] == "1.2.3"
    assert ctx.variables["ONE_LIBDIR"] == "/opt/cjafoo/lib"
    assert ctx.variables["TWO_cjafoo_VERSION"] == "1.2.3"
    assert ctx.variables["TWO_cjabar_VERSION"] == "4.5"
    assert ctx.variables["TWO_cjabar_PREFIX"] == "/opt/cjabar"


def test_pkg_check_modules_other_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """<prefix>_CFLAGS_OTHER and <prefix>_LDFLAGS_OTHER are the flags that
    aren't -I, or -l and -L (FindCurses takes CURSES_CFLAGS from them), of all
    the modules, and empty without any."""
    _fake_pc_files(tmp_path, monkeypatch)
    for name, cflags, libs in (
        ("cjacurses", "-D_DEFAULT_SOURCE -D_XOPEN_SOURCE=600", "-pthread"),
        ("cjastatic", "-DCJA_STATICLIB", "-Wl,--as-needed"),
    ):
        (tmp_path / f"{name}.pc").write_text(
            f"Name: {name}\nDescription: {name}\nVersion: 1\n"
            f"Cflags: -I/opt/{name}/include {cflags}\n"
            f"Libs: -L/opt/{name}/lib -l{name} {libs}\n"
        )
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="pkg_check_modules", args=["ONE", "cjacurses"], line=1),
        Command(
            name="pkg_check_modules", args=["TWO", "cjacurses", "cjastatic"], line=2
        ),
        Command(name="pkg_check_modules", args=["NONE", "cjafoo"], line=3),
    ]
    process_commands(commands, ctx)

    assert ctx.variables["ONE_CFLAGS_OTHER"] == "-D_DEFAULT_SOURCE;-D_XOPEN_SOURCE=600"
    assert ctx.variables["ONE_LDFLAGS_OTHER"] == "-pthread"
    assert ctx.variables["ONE_INCLUDE_DIRS"] == "/opt/cjacurses/include"
    assert ctx.variables["TWO_CFLAGS_OTHER"] == (
        "-D_DEFAULT_SOURCE;-D_XOPEN_SOURCE=600;-DCJA_STATICLIB"
    )
    assert ctx.variables["TWO_LDFLAGS_OTHER"] == "-pthread;-Wl,--as-needed"
    assert ctx.variables["NONE_CFLAGS_OTHER"] == ""
    assert ctx.variables["NONE_LDFLAGS_OTHER"] == ""


def test_pkg_search_module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """pkg_search_module() uses the first module that exists, like SDL's
    pkg_search_module(DBUS dbus-1 dbus)."""
    _fake_pc_files(tmp_path, monkeypatch)
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(
            name="pkg_search_module",
            args=["FOUND_ONE", "IMPORTED_TARGET", "cjamissing", "cjabar", "cjafoo"],
            line=1,
        ),
        Command(name="pkg_search_module", args=["NONE", "cjamissing"], line=2),
    ]
    process_commands(commands, ctx)

    assert ctx.variables["FOUND_ONE_FOUND"] == "1"
    assert ctx.variables["FOUND_ONE_MODULE_NAME"] == "cjabar"
    assert ctx.variables["FOUND_ONE_VERSION"] == "4.5"
    assert ctx.variables["FOUND_ONE_LIBRARIES"] == "cjabar"
    assert "PkgConfig::FOUND_ONE" in ctx.imported_targets
    assert ctx.variables["NONE_FOUND"] == "0"


def test_pkg_check_modules_imported_target_properties(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The PkgConfig:: target's properties are there for get_target_property()
    and $<TARGET_PROPERTY:...>, which SDL uses for libdecor's include dir."""
    from cja.generator import configure

    pc_dir = tmp_path / "pc"
    pc_dir.mkdir()
    _fake_pc_files(pc_dir, monkeypatch)
    source = tmp_path / "proj"
    source.mkdir()
    (source / "x.c").write_text("int x;\n")
    (source / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.16)\n"
        "project(p C)\n"
        "find_package(PkgConfig)\n"
        "pkg_check_modules(PCF IMPORTED_TARGET cjafoo)\n"
        "add_library(x STATIC x.c)\n"
        "target_include_directories(x PRIVATE"
        " $<TARGET_PROPERTY:PkgConfig::PCF,INTERFACE_INCLUDE_DIRECTORIES>)\n"
        "get_target_property(INC PkgConfig::PCF INTERFACE_INCLUDE_DIRECTORIES)\n"
        "get_target_property(MISSING PkgConfig::PCF SOME_PROPERTY)\n"
    )
    monkeypatch.chdir(source)

    ctx = configure(source, "build", quiet=True)

    assert ctx.variables["INC"] == "/opt/cjafoo/include"
    assert ctx.variables["MISSING"] == "MISSING-NOTFOUND"
    assert "-I/opt/cjafoo/include" in (source / "build.ninja").read_text()


def test_pkg_get_variable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Like in FindPkgConfig, the result is the value as a list of its words,
    and empty if there's no such variable or module. FindCURL reads the
    protocols that libcurl supports like that."""
    _fake_pc_files(tmp_path, monkeypatch)
    (tmp_path / "cjacurl.pc").write_text(
        "supported_protocols=DICT FILE  HTTP\n"
        "Name: cjacurl\nDescription: cjacurl\nVersion: 8.7.1\n"
    )
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    ctx.variables["NO_VARIABLE"] = "before"
    ctx.variables["NO_MODULE"] = "before"
    commands = [
        Command(name="pkg_get_variable", args=["PREFIX", "cjafoo", "prefix"], line=1),
        Command(
            name="pkg_get_variable",
            args=["PROTOCOLS", "cjacurl", "supported_protocols"],
            line=2,
        ),
        Command(name="pkg_get_variable", args=["NO_VARIABLE", "cjafoo", "missing"], line=3),
        Command(name="pkg_get_variable", args=["NO_MODULE", "cjamissing", "prefix"], line=4),
        # Like in CMake, what else follows the variable is ignored.
        Command(
            name="pkg_get_variable", args=["IGNORED", "cjabar", "prefix", "other"], line=5
        ),
    ]
    process_commands(commands, ctx, strict=True)

    assert ctx.variables["PREFIX"] == "/opt/cjafoo"
    assert ctx.variables["PROTOCOLS"] == "DICT;FILE;HTTP"
    assert ctx.variables["NO_VARIABLE"] == ""
    assert ctx.variables["NO_MODULE"] == ""
    assert ctx.variables["IGNORED"] == "/opt/cjabar"


def test_pkg_get_variable_define_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DEFINE_VARIABLES redefine variables of the module that the value is
    made of, like pkg-config --define-variable."""
    _fake_pc_files(tmp_path, monkeypatch)
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(
            name="pkg_get_variable",
            args=["ONE", "cjafoo", "includedir", "DEFINE_VARIABLES", "prefix=/other"],
            line=1,
        ),
        Command(
            name="pkg_get_variable",
            args=[
                "TWO",
                "cjafoo",
                "includedir",
                "DEFINE_VARIABLES",
                "prefix=/other",
                "includedir=/inc",
            ],
            line=2,
        ),
        Command(
            name="pkg_get_variable",
            args=["EMPTY", "cjafoo", "includedir", "DEFINE_VARIABLES", "prefix="],
            line=3,
        ),
    ]
    process_commands(commands, ctx, strict=True)

    assert ctx.variables["ONE"] == "/other/include"
    assert ctx.variables["TWO"] == "/inc"
    assert ctx.variables["EMPTY"] == "/include"


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (
            ["RESULT", "cjafoo"],
            "pkg_get_variable() needs a result variable, a module and a variable",
        ),
        (
            ["RESULT", "cjafoo", "prefix", "DEFINE_VARIABLES", "prefix"],
            "DEFINE_VARIABLES should contain arguments in the form of key=value",
        ),
        (
            ["RESULT", "cjafoo", "prefix", "DEFINE_VARIABLES", "=value"],
            "DEFINE_VARIABLES should contain arguments in the form of key=value",
        ),
    ],
)
def test_pkg_get_variable_wrong_arguments(
    args: list[str], message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Like in CMake, they are errors, also without --strict."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))

    with pytest.raises(SystemExit):
        process_commands([Command(name="pkg_get_variable", args=args, line=7)], ctx)

    assert message in capsys.readouterr().err
    assert "RESULT" not in ctx.variables


@pytest.mark.skipif(sys.platform == "win32", reason="needs a shell script")
def test_pkg_get_variable_runs_pkg_config_executable(tmp_path: Path) -> None:
    """Like FindPkgConfig, cja runs PKG_CONFIG_EXECUTABLE with the arguments
    of PKG_CONFIG_ARGN. Without a pkg-config to run, the result is empty."""
    pkg_config = tmp_path / "my-pkg-config"
    pkg_config.write_text('#!/bin/sh\necho "$@"\n')
    pkg_config.chmod(0o755)
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    ctx.variables["PKG_CONFIG_EXECUTABLE"] = str(pkg_config)
    ctx.variables["PKG_CONFIG_ARGN"] = "--static;--debug"
    command = Command(
        name="pkg_get_variable",
        args=["RESULT", "cjafoo", "libdir", "DEFINE_VARIABLES", "prefix=/a", "x=y"],
        line=1,
    )

    process_commands([command], ctx, strict=True)

    assert ctx.variables["RESULT"] == (
        "--static;--debug;--variable=libdir;"
        "--define-variable=prefix=/a;--define-variable=x=y;cjafoo"
    )

    ctx.variables["PKG_CONFIG_EXECUTABLE"] = str(tmp_path / "missing")
    process_commands([command], ctx, strict=True)

    assert ctx.variables["RESULT"] == ""


def test_pkg_get_variable_in_a_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The result is a variable of the scope that calls pkg_get_variable(),
    which a module like FindCURL does after find_package(PkgConfig)."""
    from cja.generator import configure

    pc_dir = tmp_path / "pc"
    pc_dir.mkdir()
    _fake_pc_files(pc_dir, monkeypatch)
    source = tmp_path / "proj"
    source.mkdir()
    (source / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.28)\n"
        "project(p NONE)\n"
        "find_package(PkgConfig REQUIRED)\n"
        "pkg_check_modules(PC_FOO REQUIRED cjafoo)\n"
        "pkg_get_variable(FOO_LIBDIR cjafoo libdir)\n"
        "function(in_function)\n"
        "  pkg_get_variable(FOO_PREFIX cjafoo prefix)\n"
        '  set(INSIDE "${FOO_PREFIX}" PARENT_SCOPE)\n'
        "endfunction()\n"
        "in_function()\n"
    )
    monkeypatch.chdir(source)

    ctx = configure(source, "build", strict=True, quiet=True)

    assert ctx.variables["FOO_LIBDIR"] == "/opt/cjafoo/lib"
    assert ctx.variables["INSIDE"] == "/opt/cjafoo"
    assert "FOO_PREFIX" not in ctx.variables
    assert "FOO_LIBDIR" not in ctx.cache_values
