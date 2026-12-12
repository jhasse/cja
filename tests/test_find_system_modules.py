"""Tests for the bundled find modules of libraries that systems come with:
find_package(CURL), (SQLite3), (OpenGL) etc., which are the ones of CMake."""

import platform
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from cja.build_context import BUILTIN_MODULES_DIR
from cja.generator import configure
from cja.utils import is_truthy

PACKAGES = [
    "BZip2",
    "CURL",
    "Curses",
    "EXPAT",
    "Iconv",
    "Intl",
    "LibLZMA",
    "LibXml2",
    "LibXslt",
    "OpenGL",
    "SQLite3",
]


def _project(root: Path, cmake: str, main: str = "int main(void) { return 0; }\n") -> Path:
    source = root / "proj"
    source.mkdir()
    (source / "main.c").write_text(main)
    (source / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\nproject(system C)\n" + cmake
    )
    return source


def _no_pkg_config_modules(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The modules pass what pkg-config knows as hints, so keep it from
    pointing to the libraries that are installed."""
    empty = root / "empty pkgconfig"
    empty.mkdir()
    monkeypatch.setenv("PKG_CONFIG_LIBDIR", str(empty))
    monkeypatch.delenv("PKG_CONFIG_PATH", raising=False)


@pytest.mark.parametrize("package", PACKAGES)
def test_module_is_bundled(package: str) -> None:
    assert (BUILTIN_MODULES_DIR / f"Find{package}.cmake").is_file()


@pytest.mark.parametrize("package", PACKAGES)
def test_find_package_in_strict_mode(package: str, tmp_path: Path) -> None:
    """Whether a package is installed or not, its module only uses what cja
    supports, and says if it was found."""
    source = _project(tmp_path, f"find_package({package})\n")

    ctx = configure(source, "build", strict=True, quiet=True)

    assert ctx.variables[f"{package}_FOUND"] in ("TRUE", "FALSE")


@dataclass
class Fake:
    """A package in a prefix made for a test, and what its module finds."""

    package: str
    # The files in include/ and their content
    headers: dict[str, str]
    # The libraries in lib/
    libraries: list[str]
    targets: list[str]
    # The result variables, where {prefix} stands for the prefix
    results: dict[str, str]
    variables: dict[str, str] = field(default_factory=dict[str, str])


FAKES = [
    Fake(
        "SQLite3",
        {"sqlite3.h": '#define SQLITE_VERSION        "3.45.1"\n'},
        ["sqlite3"],
        ["SQLite::SQLite3"],
        {
            "SQLite3_VERSION": "3.45.1",
            "SQLite3_INCLUDE_DIRS": "{prefix}/include",
            "SQLite3_LIBRARIES": "{prefix}/lib/libsqlite3.a",
        },
    ),
    Fake(
        "EXPAT",
        {
            "expat.h": "#define XML_MAJOR_VERSION 2\n"
            "#define XML_MINOR_VERSION 6\n"
            "#define XML_MICRO_VERSION 1\n"
        },
        ["expat"],
        ["EXPAT::EXPAT"],
        {
            "EXPAT_VERSION": "2.6.1",
            "EXPAT_VERSION_STRING": "2.6.1",
            "EXPAT_INCLUDE_DIRS": "{prefix}/include",
            "EXPAT_LIBRARIES": "{prefix}/lib/libexpat.a",
        },
    ),
    Fake(
        "BZip2",
        {
            "bzlib.h": "/* This file is part of bzip2/libbzip2, a program and library:\n"
            "   bzip2/libbzip2 version 1.0.8 of 13 July 2019 */\n"
        },
        ["bz2"],
        ["BZip2::BZip2"],
        {
            "BZip2_VERSION": "1.0.8",
            "BZIP2_VERSION": "1.0.8",
            "BZIP2_INCLUDE_DIRS": "{prefix}/include",
            "BZIP2_LIBRARIES": "{prefix}/lib/libbz2.a",
        },
    ),
    Fake(
        "LibXml2",
        {
            "libxml2/libxml/xpath.h": "",
            "libxml2/libxml/xmlversion.h": '#define LIBXML_DOTTED_VERSION "2.12.5"\n',
        },
        ["xml2"],
        ["LibXml2::LibXml2"],
        {
            "LibXml2_VERSION": "2.12.5",
            "LIBXML2_VERSION_STRING": "2.12.5",
            "LIBXML2_INCLUDE_DIR": "{prefix}/include/libxml2",
            "LIBXML2_LIBRARIES": "{prefix}/lib/libxml2.a",
        },
    ),
    Fake(
        "LibXslt",
        {
            "libxslt/xslt.h": "",
            "libxslt/xsltconfig.h": '#define LIBXSLT_DOTTED_VERSION "1.1.39"\n',
            "libexslt/exslt.h": "",
        },
        ["xslt", "exslt"],
        ["LibXslt::LibXslt", "LibXslt::LibExslt"],
        {
            "LibXslt_VERSION": "1.1.39",
            "LIBXSLT_VERSION_STRING": "1.1.39",
            "LIBXSLT_INCLUDE_DIR": "{prefix}/include",
            "LIBXSLT_LIBRARIES": "{prefix}/lib/libxslt.a",
            "LIBXSLT_EXSLT_LIBRARIES": "{prefix}/lib/libexslt.a",
        },
    ),
    Fake(
        "CURL",
        {
            "curl/curl.h": "",
            "curl/curlver.h": '#define LIBCURL_VERSION "8.5.0"\n',
        },
        ["curl"],
        ["CURL::libcurl"],
        {
            "CURL_VERSION": "8.5.0",
            "CURL_VERSION_STRING": "8.5.0",
            "CURL_INCLUDE_DIRS": "{prefix}/include",
            "CURL_LIBRARIES": "{prefix}/lib/libcurl.a",
        },
        # Not the package configuration file of a curl that is installed
        {"CURL_NO_CURL_CMAKE": "ON"},
    ),
]


def _make_prefix(root: Path, fake: Fake) -> Path:
    prefix = root / "prefix"
    for header, content in fake.headers.items():
        path = prefix / "include" / header
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    (prefix / "lib").mkdir()
    for library in fake.libraries:
        (prefix / "lib" / f"lib{library}.a").write_bytes(b"!<arch>\n")
    return prefix


@pytest.mark.parametrize("fake", FAKES, ids=[fake.package for fake in FAKES])
def test_find_package_in_a_prefix(
    fake: Fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The headers and libraries of a package are found in CMAKE_PREFIX_PATH,
    with the version of its header, and the imported targets link them."""
    _no_pkg_config_modules(tmp_path, monkeypatch)
    prefix = _make_prefix(tmp_path, fake)
    source = _project(
        tmp_path,
        f"find_package({fake.package} REQUIRED)\n"
        "add_executable(app main.c)\n"
        f"target_link_libraries(app PRIVATE {' '.join(fake.targets)})\n",
    )

    ctx = configure(
        source,
        "build",
        variables={"CMAKE_PREFIX_PATH": prefix.as_posix(), **fake.variables},
        strict=True,
        quiet=True,
    )

    assert ctx.variables[f"{fake.package}_FOUND"] == "TRUE"
    for name, value in fake.results.items():
        assert ctx.variables[name] == value.format(prefix=prefix.as_posix()), name
    ninja = (source / "build.ninja").read_text().replace(" $\n      ", " ")
    libs = next(line for line in ninja.splitlines() if line.startswith("  libs = "))
    for library in fake.libraries:
        assert f"{prefix.as_posix()}/lib/lib{library}.a" in libs
    for target in fake.targets:
        assert ctx.target_exists(target)


WINDOWS_ONLY = pytest.mark.skipif(
    platform.system() != "Windows", reason="needs the platform to be Windows"
)
LINUX_ONLY = pytest.mark.skipif(
    platform.system() != "Linux", reason="needs the platform to be Linux"
)
DARWIN_ONLY = pytest.mark.skipif(
    platform.system() != "Darwin", reason="needs the platform to be macOS"
)


@WINDOWS_ONLY
def test_opengl_is_a_library_of_windows(tmp_path: Path) -> None:
    """On Windows, OpenGL is opengl32 and glu32 of the platform, which the
    imported targets link by their names."""
    source = _project(
        tmp_path,
        "find_package(OpenGL REQUIRED)\n"
        "add_executable(app main.c)\n"
        "target_link_libraries(app PRIVATE OpenGL::GLU)\n",
    )

    ctx = configure(source, "build", strict=True, quiet=True)

    assert ctx.variables["OPENGL_LIBRARIES"] == "opengl32;glu32"
    ninja = (source / "build.ninja").read_text().replace(" $\n      ", " ")
    assert "-lglu32 -lopengl32" in ninja


@LINUX_ONLY
def test_opengl_in_a_prefix(tmp_path: Path) -> None:
    """On Linux, OpenGL is the libraries of GLVND if they are there."""
    prefix = tmp_path / "prefix"
    (prefix / "include/GL").mkdir(parents=True)
    for header in ("gl.h", "glu.h", "glx.h"):
        (prefix / "include/GL" / header).touch()
    (prefix / "lib").mkdir()
    for library in ("OpenGL", "GLX", "GLU"):
        (prefix / "lib" / f"lib{library}.so").touch()
    source = _project(
        tmp_path,
        "find_package(OpenGL REQUIRED)\n"
        "add_executable(app main.c)\n"
        "target_link_libraries(app PRIVATE OpenGL::GL OpenGL::GLU)\n",
    )

    ctx = configure(
        source,
        "build",
        variables={"CMAKE_PREFIX_PATH": prefix.as_posix()},
        strict=True,
        quiet=True,
    )

    lib = f"{prefix.as_posix()}/lib"
    assert ctx.variables["OPENGL_INCLUDE_DIR"] == f"{prefix.as_posix()}/include"
    assert ctx.variables["OPENGL_opengl_LIBRARY"] == f"{lib}/libOpenGL.so"
    assert ctx.variables["OPENGL_glx_LIBRARY"] == f"{lib}/libGLX.so"
    assert ctx.variables["OPENGL_glu_LIBRARY"] == f"{lib}/libGLU.so"
    assert ctx.variables["OPENGL_GLU_FOUND"] == "YES"
    for target in ("OpenGL::OpenGL", "OpenGL::GLX", "OpenGL::GL", "OpenGL::GLU"):
        assert ctx.target_exists(target)
    ninja = (source / "build.ninja").read_text().replace(" $\n      ", " ")
    libs = next(line for line in ninja.splitlines() if line.startswith("  libs = "))
    for library in ("OpenGL", "GLX", "GLU"):
        assert f"{lib}/lib{library}.so" in libs


@LINUX_ONLY
@pytest.mark.parametrize("package", ["Iconv", "Intl"])
def test_part_of_the_c_library(package: str, tmp_path: Path) -> None:
    """On Linux, iconv and gettext are part of the C library, which a check
    with the compiler finds out. Then there's nothing to link."""
    target = f"{package}::{package}"
    source = _project(
        tmp_path,
        f"find_package({package})\n"
        "add_executable(app main.c)\n"
        f"if(TARGET {target})\n"
        f"  target_link_libraries(app PRIVATE {target})\n"
        "endif()\n",
    )

    ctx = configure(source, "build", strict=True, quiet=True)

    if not is_truthy(ctx.variables[f"{package}_IS_BUILT_IN"]):
        pytest.skip(f"the C library has no {package}, or there's no C compiler")
    assert ctx.variables[f"{package}_FOUND"] == "TRUE"
    assert ctx.variables[f"{package}_LIBRARIES"] == ""
    assert ctx.target_exists(target)
    ninja = (source / "build.ninja").read_text()
    assert "libs =" not in ninja.replace("libs = \n", "")


# What comes with macOS, and so is found without anything being installed
OF_MACOS = {
    "BZip2": ("BZIP2_LIBRARIES", "usr/lib/libbz2.tbd"),
    "CURL": ("CURL_LIBRARIES", "usr/lib/libcurl.tbd"),
    "Curses": ("CURSES_CURSES_LIBRARY", "usr/lib/libcurses.tbd"),
    "EXPAT": ("EXPAT_LIBRARIES", "usr/lib/libexpat.tbd"),
    "Iconv": ("Iconv_LIBRARIES", "usr/lib/libiconv.tbd"),
    "LibXml2": ("LIBXML2_LIBRARIES", "usr/lib/libxml2.tbd"),
    "LibXslt": ("LIBXSLT_LIBRARIES", "usr/lib/libxslt.tbd"),
    "OpenGL": ("OPENGL_gl_LIBRARY", "System/Library/Frameworks/OpenGL.framework"),
    "SQLite3": ("SQLite3_LIBRARIES", "usr/lib/libsqlite3.tbd"),
}

USES_ALL_OF_MACOS = """\
#include <OpenGL/gl.h>
#include <OpenGL/glu.h>
#include <bzlib.h>
#include <curl/curl.h>
#include <curses.h>
#include <expat.h>
#include <iconv.h>
#include <libxml/xmlversion.h>
#include <libxslt/xslt.h>
#include <sqlite3.h>
#include <stdio.h>
int main(void) {
    void (*volatile flush)(void) = glFlush;
    const GLubyte *(*volatile error)(GLenum) = gluErrorString;
    iconv_t converter = iconv_open("UTF-8", "ASCII");
    xsltInit();
    printf("%s %s %s %s %s %s\\n", BZ2_bzlibVersion(), curl_version(), curses_version(),
           XML_ExpatVersion(), LIBXML_DOTTED_VERSION, sqlite3_libversion());
    return flush == 0 || error == 0 || converter == (iconv_t)-1;
}
"""


@DARWIN_ONLY
@pytest.mark.macos_sdk
@pytest.mark.skipif(shutil.which("ninja") is None, reason="ninja is not installed")
def test_libraries_of_macos_are_found_in_the_sdk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A program that uses what comes with macOS builds and runs: OpenGL is a
    framework, whose headers are found in it, and the rest is in usr/ of the
    SDK."""
    _no_pkg_config_modules(tmp_path, monkeypatch)
    source = _project(
        tmp_path,
        "".join(f"find_package({package} REQUIRED)\n" for package in OF_MACOS)
        + "add_executable(app main.c)\n"
        "target_link_libraries(app PRIVATE BZip2::BZip2 CURL::libcurl EXPAT::EXPAT\n"
        "  Iconv::Iconv LibXml2::LibXml2 LibXslt::LibXslt OpenGL::GL OpenGL::GLU\n"
        "  SQLite::SQLite3 ${CURSES_LIBRARIES})\n"
        "target_include_directories(app PRIVATE ${CURSES_INCLUDE_DIRS})\n",
        USES_ALL_OF_MACOS,
    )

    ctx = configure(source, "build", strict=True, quiet=True)

    sdk = ctx.variables["_CMAKE_OSX_SYSROOT_PATH"]
    assert sdk
    for package, (variable, path) in OF_MACOS.items():
        assert ctx.variables[variable] == f"{sdk}/{path}", package
    assert ctx.variables["OPENGL_INCLUDE_DIR"] == (
        f"{sdk}/System/Library/Frameworks/OpenGL.framework"
    )
    assert ctx.variables["OPENGL_GLU_FOUND"] == "YES"
    assert not ctx.variables["Iconv_IS_BUILT_IN"]
    subprocess.run(
        ["ninja", "-f", "build.ninja"], cwd=source, check=True, capture_output=True
    )
    subprocess.run([source / "build/app"], check=True, capture_output=True)
