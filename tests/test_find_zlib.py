"""Tests for find_package(ZLIB) using the bundled FindZLIB.cmake."""

from pathlib import Path

import pytest

from cja.generator import configure


def _make_prefix(root: Path, version: str = "1.3.1") -> Path:
    prefix = root / "zlib"
    (prefix / "include").mkdir(parents=True)
    (prefix / "include" / "zlib.h").write_text(
        f'#ifndef ZLIB_H\n#define ZLIB_H\n#define ZLIB_VERSION "{version}"\n#endif\n'
    )
    (prefix / "lib").mkdir()
    (prefix / "lib" / "libz.a").write_bytes(b"!<arch>\n")
    return prefix


def _make_project(root: Path, find_args: str = "REQUIRED") -> Path:
    source = root / "proj"
    source.mkdir()
    (source / "main.c").write_text("int main(void) { return 0; }\n")
    (source / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.10)\n"
        "project(zlib C)\n"
        f"find_package(ZLIB {find_args})\n"
        "add_executable(app main.c)\n"
        "if(TARGET ZLIB::ZLIB)\n"
        "  target_link_libraries(app PRIVATE ZLIB::ZLIB)\n"
        "endif()\n"
    )
    return source


def test_find_zlib(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prefix = _make_prefix(tmp_path)
    source = _make_project(tmp_path)
    monkeypatch.chdir(source)

    ctx = configure(
        source,
        "build",
        variables={"ZLIB_ROOT": prefix.as_posix()},
        strict=True,
        quiet=True,
    )

    assert ctx.variables["ZLIB_FOUND"] == "TRUE"
    assert ctx.variables["ZLIB_VERSION"] == "1.3.1"
    assert Path(ctx.variables["ZLIB_INCLUDE_DIRS"]) == prefix / "include"
    assert Path(ctx.variables["ZLIB_LIBRARIES"]) == prefix / "lib" / "libz.a"
    assert "ZLIB::ZLIB" in ctx.imported_targets
    assert f"{prefix.as_posix()}/lib/libz.a" in (source / "build.ninja").read_text()


@pytest.mark.parametrize(
    ("header_version", "version", "major", "minor", "patch", "tweak"),
    [
        ("1.3.1", "1.3.1", "1", "3", "1", ""),
        ("1.2.11.1", "1.2.11.1", "1", "2", "11", "1"),
        ("1.3", "1.3", "1", "3", "", ""),
        # zlib-ng's compatibility header
        ("1.3.1.zlib-ng", "1.3.1", "1", "3", "1", ""),
    ],
)
def test_find_zlib_version(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    header_version: str,
    version: str,
    major: str,
    minor: str,
    patch: str,
    tweak: str,
) -> None:
    """The version is read from zlib.h, with as many parts as it has."""
    prefix = _make_prefix(tmp_path, header_version)
    source = _make_project(tmp_path)
    monkeypatch.chdir(source)

    ctx = configure(
        source,
        "build",
        variables={"ZLIB_ROOT": prefix.as_posix()},
        strict=True,
        quiet=True,
    )

    assert ctx.variables["ZLIB_VERSION"] == version
    assert ctx.variables["ZLIB_VERSION_STRING"] == version
    assert ctx.variables["ZLIB_VERSION_MAJOR"] == major
    assert ctx.variables["ZLIB_VERSION_MINOR"] == minor
    assert ctx.variables["ZLIB_VERSION_PATCH"] == patch
    assert ctx.variables["ZLIB_VERSION_TWEAK"] == tweak


def test_find_zlib_version_too_old(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prefix = _make_prefix(tmp_path)
    source = _make_project(tmp_path, "1.4")
    monkeypatch.chdir(source)

    ctx = configure(
        source,
        "build",
        variables={"ZLIB_ROOT": prefix.as_posix()},
        strict=True,
        quiet=True,
    )

    assert ctx.variables["ZLIB_FOUND"] == "FALSE"
    assert "ZLIB::ZLIB" not in ctx.imported_targets


def test_find_zlib_required_version_too_old(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prefix = _make_prefix(tmp_path)
    source = _make_project(tmp_path, "1.4 REQUIRED")
    monkeypatch.chdir(source)

    with pytest.raises(SystemExit):
        configure(
            source,
            "build",
            variables={"ZLIB_ROOT": prefix.as_posix()},
            strict=True,
            quiet=True,
        )

    assert "could not find package: ZLIB" in capsys.readouterr().err


def test_find_zlib_static_libs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """ZLIB_USE_STATIC_LIBS picks the static library over a shared one."""
    prefix = _make_prefix(tmp_path)
    # The shared library, or what is linked for it, on each platform
    for name in ("libz.so", "libz.dylib", "libz.tbd", "libz.dll.a"):
        (prefix / "lib" / name).write_bytes(b"")
    variables = {"ZLIB_ROOT": prefix.as_posix()}

    source = _make_project(tmp_path)
    monkeypatch.chdir(source)
    ctx = configure(source, "build", variables=variables, strict=True, quiet=True)
    assert Path(ctx.variables["ZLIB_LIBRARY"]).name != "libz.a"

    variables["ZLIB_USE_STATIC_LIBS"] = "ON"
    ctx = configure(source, "build-static", variables=variables, strict=True, quiet=True)
    assert Path(ctx.variables["ZLIB_LIBRARY"]) == prefix / "lib" / "libz.a"


def test_find_zlib_prefers_module_over_config_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Like CMake, find_package(ZLIB) uses the find module even if there's a
    package configuration file, e.g. the one of zlib-ng on Fedora that fails
    without the static library."""
    prefix = _make_prefix(tmp_path)
    config_dir = tmp_path / "other" / "lib" / "cmake" / "ZLIB"
    config_dir.mkdir(parents=True)
    (config_dir / "ZLIBConfig.cmake").write_text(
        'message(FATAL_ERROR "The package configuration file is used")\n'
    )
    source = _make_project(tmp_path)
    monkeypatch.chdir(source)

    ctx = configure(
        source,
        "build",
        variables={
            "CMAKE_PREFIX_PATH": (tmp_path / "other").as_posix(),
            "ZLIB_ROOT": prefix.as_posix(),
        },
        strict=True,
        quiet=True,
    )

    assert ctx.variables["ZLIB_FOUND"] == "TRUE"
    assert Path(ctx.variables["ZLIB_LIBRARY"]) == prefix / "lib" / "libz.a"
