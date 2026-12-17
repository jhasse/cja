"""Tests for the cmake_path command.

The expected values for Linux and macOS are those of CMake 4.4.
"""

import platform
from pathlib import Path

import pytest

from cja.generator import BuildContext, configure, process_commands
from cja.parser import parse
from cja.syntax import evaluate_condition


@pytest.fixture
def posix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platform, "system", lambda: "Linux")


@pytest.fixture
def windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platform, "system", lambda: "Windows")


def _run(code: str, strict: bool = True, **variables: str) -> BuildContext:
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    for name, value in variables.items():
        ctx.variables[name] = value
    process_commands(parse(code), ctx, strict=strict)
    return ctx


def _eval(call: str, path: str = "") -> str:
    """The variable "out" after a call, with the given path in "p"."""
    return _run(f"cmake_path({call})", p=path).variables["out"]


# ROOT_NAME, ROOT_DIRECTORY, FILENAME, EXTENSION, EXTENSION LAST_ONLY, STEM,
# STEM LAST_ONLY, RELATIVE_PART and PARENT_PATH
_PARTS = {
    "": ["", "", "", "", "", "", "", "", ""],
    "/": ["", "/", "", "", "", "", "", "", "/"],
    "/a/b.c.d": ["", "/", "b.c.d", ".c.d", ".d", "b", "b.c", "a/b.c.d", "/a"],
    "a//b/": ["", "", "", "", "", "", "", "a//b/", "a//b"],
    "a//b": ["", "", "b", "", "", "b", "b", "a//b", "a"],
    "a": ["", "", "a", "", "", "a", "a", "a", ""],
    "/a/.b.c": ["", "/", ".b.c", ".c", ".c", ".b", ".b", "a/.b.c", "/a"],
    "a/..": ["", "", "..", "", "", "..", "..", "a/..", "a"],
    ".a": ["", "", ".a", "", "", ".a", ".a", ".a", ""],
    "a.": ["", "", "a.", ".", ".", "a", "a", "a.", ""],
}
_WINDOWS_PARTS = {
    "c:/a": ["c:", "/", "a", "", "", "a", "a", "a", "c:/"],
    "c:\\a\\b.c": ["c:", "/", "b.c", ".c", ".c", "b", "b", "a/b.c", "c:/a"],
    "c:/": ["c:", "/", "", "", "", "", "", "", "c:/"],
    "c:a": ["c:", "", "a", "", "", "a", "a", "a", "c:"],
    "//host/a": ["//host", "/", "a", "", "", "a", "a", "a", "//host/"],
}


def _check_parts(path: str, expected: list[str]) -> None:
    parts = [
        *["ROOT_NAME", "ROOT_DIRECTORY", "FILENAME", "EXTENSION", "EXTENSION LAST_ONLY"],
        *["STEM", "STEM LAST_ONLY", "RELATIVE_PART", "PARENT_PATH"],
    ]
    assert [_eval(f"GET p {part} out", path) for part in parts] == expected
    assert _eval("GET p ROOT_PATH out", path) == expected[0] + expected[1]
    assert _eval("HAS_ROOT_PATH p out", path) == (
        "ON" if expected[0] + expected[1] else "OFF"
    )
    for part, value in zip(parts, expected):
        if "LAST_ONLY" not in part:
            assert _eval(f"HAS_{part} p out", path) == ("ON" if value else "OFF")


@pytest.mark.usefixtures("posix")
@pytest.mark.parametrize("path", _PARTS)
def test_parts(path: str) -> None:
    _check_parts(path, _PARTS[path])


@pytest.mark.usefixtures("windows")
@pytest.mark.parametrize("path", _WINDOWS_PARTS)
def test_parts_windows(path: str) -> None:
    _check_parts(path, _WINDOWS_PARTS[path])


@pytest.mark.usefixtures("posix")
def test_no_root_name_on_posix() -> None:
    assert _eval("GET p ROOT_NAME out", "c:/a") == ""
    assert _eval("GET p ROOT_NAME out", "//host/a") == ""
    assert _eval("GET p FILENAME out", "a\\b") == "a\\b"


@pytest.mark.parametrize(
    "path, on_posix, on_windows",
    [
        ("", False, False),
        ("a", False, False),
        ("/a", True, False),
        ("c:a", False, False),
        ("c:/a", False, True),
        ("//host/a", True, True),
    ],
)
def test_is_absolute(
    monkeypatch: pytest.MonkeyPatch, path: str, on_posix: bool, on_windows: bool
) -> None:
    for system, absolute in (("Darwin", on_posix), ("Windows", on_windows)):
        monkeypatch.setattr(platform, "system", lambda system=system: system)
        assert _eval("IS_ABSOLUTE p out", path) == ("ON" if absolute else "OFF")
        assert _eval("IS_RELATIVE p out", path) == ("OFF" if absolute else "ON")


@pytest.mark.usefixtures("posix")
@pytest.mark.parametrize(
    "prefix, path, expected, normalized",
    [
        ("/a/b/c", "/a/b/c/d", "ON", "ON"),
        ("/a/b/c", "/a/b", "OFF", "OFF"),
        ("/a/b", "/a/bc", "OFF", "OFF"),
        ("/a/b/", "/a//b/c", "ON", "ON"),
        ("/a/b/", "/a/b", "OFF", "OFF"),
        ("/a/b", "/a/c/../b", "OFF", "ON"),
        ("", "a", "ON", "ON"),
    ],
)
def test_is_prefix(prefix: str, path: str, expected: str, normalized: str) -> None:
    assert _eval(f'IS_PREFIX p "{path}" out', prefix) == expected
    assert _eval(f'IS_PREFIX p "{path}" NORMALIZE out', prefix) == normalized


@pytest.mark.parametrize(
    "left, right, on_posix, on_windows",
    [
        ("/a//b", "/a/b", True, True),
        ("a/b/", "a/b", False, False),
        ("a/./b", "a/b", False, False),
        ("//a/b", "/a/b", True, False),
        ("a\\\\b", "a/b", False, True),
        ("c:/a", "c:a", False, False),
    ],
)
def test_compare(
    monkeypatch: pytest.MonkeyPatch,
    left: str,
    right: str,
    on_posix: bool,
    on_windows: bool,
) -> None:
    for system, equal in (("Linux", on_posix), ("Windows", on_windows)):
        monkeypatch.setattr(platform, "system", lambda system=system: system)
        assert _eval(f'COMPARE "{left}" EQUAL "{right}" out') == ("ON" if equal else "OFF")
        assert _eval(f'COMPARE "{left}" NOT_EQUAL "{right}" out') == (
            "OFF" if equal else "ON"
        )
        condition = [left.replace("\\\\", "\\"), "PATH_EQUAL", right]
        assert evaluate_condition(condition, {}) is equal


@pytest.mark.parametrize(
    "path, expected",
    [
        ("", ""),
        ("./", "."),
        ("../", ".."),
        ("a/..", "."),
        ("a/../..", ".."),
        ("/a///b", "/a/b"),
        ("/a/./b/.", "/a/b/"),
        ("a/b/../c", "a/c"),
        ("a/b/..", "a/"),
        ("/../a", "/a"),
        ("/..", "/"),
        ("../../a/", "../../a/"),
    ],
)
def test_normalize(path: str, expected: str) -> None:
    assert _eval("NORMAL_PATH p OUTPUT_VARIABLE out", path) == expected
    assert _eval(f'SET out NORMALIZE "{path}"') == expected
    assert _eval(f'SET out "{path}"') == path


def test_set_windows(windows: None) -> None:
    assert _eval(r'SET out "c:\\a\\b/..\\c"') == "c:/a/b/../c"
    assert _eval(r'SET out NORMALIZE "c:\\a\\b/..\\c"') == "c:/a/c"
    assert _eval(r'SET out "\\\\?\\c:\\a"') == "c:/a"
    assert _eval(r'SET out "\\\\?\\UNC\\host\\a"') == "//host/a"


@pytest.mark.usefixtures("posix")
@pytest.mark.parametrize(
    "path, inputs, expected",
    [
        ("a", "b c", "a/b/c"),
        ("a/", "b", "a/b"),
        ("a", "/b c", "/b/c"),
        ("", "a", "a"),
        ("a", '""', "a/"),
        ("a", "", "a"),
    ],
)
def test_append(path: str, inputs: str, expected: str) -> None:
    assert _eval(f"APPEND p {inputs} OUTPUT_VARIABLE out", path) == expected


@pytest.mark.usefixtures("windows")
@pytest.mark.parametrize(
    "path, other, expected",
    [
        ("c:/a", "b", "c:/a/b"),
        ("c:/a", "/b", "c:/b"),
        ("c:/a", "c:b", "c:/a/b"),
        ("c:/a", "d:b", "d:b"),
        ("c:", "a", "c:a"),
        ("//host", "a", "//host/a"),
    ],
)
def test_append_windows(path: str, other: str, expected: str) -> None:
    assert _eval(f"APPEND p {other} OUTPUT_VARIABLE out", path) == expected


def test_append_undefined_variable() -> None:
    assert _eval("APPEND out a b") == "a/b"


@pytest.mark.parametrize(
    "call, path, expected",
    [
        ("APPEND_STRING p b .c", "a", "ab.c"),
        ("REMOVE_FILENAME p", "/a/b", "/a/"),
        ("REMOVE_FILENAME p", "/a/", "/a/"),
        ("REPLACE_FILENAME p c.d", "/a/b", "/a/c.d"),
        ("REPLACE_FILENAME p c.d", "/a/", "/a/"),
        ("REMOVE_EXTENSION p", "a.b/c.d.e", "a.b/c"),
        ("REMOVE_EXTENSION p LAST_ONLY", "a.b/c.d.e", "a.b/c.d"),
        ("REMOVE_EXTENSION p", "a/.b", "a/.b"),
        ("REPLACE_EXTENSION p o", "a/c.d.e", "a/c.o"),
        ("REPLACE_EXTENSION p LAST_ONLY .o", "a/c.d.e", "a/c.d.o"),
        ("REPLACE_EXTENSION p .o", "a/c", "a/c.o"),
    ],
)
def test_modification(call: str, path: str, expected: str) -> None:
    ctx = _run(f"cmake_path({call})", p=path)
    assert ctx.variables["p"] == expected
    ctx = _run(f"cmake_path({call} OUTPUT_VARIABLE out)", p=path)
    assert (ctx.variables["p"], ctx.variables["out"]) == (path, expected)


@pytest.mark.usefixtures("posix")
@pytest.mark.parametrize(
    "path, base, expected",
    [
        ("/a/b/c", "/a", "b/c"),
        ("/a", "/a/b/c", "../.."),
        ("/a/d", "/a/b/c", "../../d"),
        ("/a/b", "/a/b", "."),
        ("/a/b", "/a/b/", "."),
        ("a/b", "c", "../a/b"),
        ("a", "/a", ""),
        ("a", "..", ""),
    ],
)
def test_relative_path(path: str, base: str, expected: str) -> None:
    call = f'RELATIVE_PATH p BASE_DIRECTORY "{base}" OUTPUT_VARIABLE out'
    assert _eval(call, path) == expected


def test_relative_path_of_other_drive(windows: None) -> None:
    call = "RELATIVE_PATH p BASE_DIRECTORY c:/a OUTPUT_VARIABLE out"
    assert _eval(call, "c:/b") == "../b"
    assert _eval(call, "d:/b") == ""


def test_base_directory(tmp_path: Path) -> None:
    """The default one is the current source directory."""
    (tmp_path / "sub").mkdir()
    (tmp_path / "CMakeLists.txt").write_text("add_subdirectory(sub)\n")
    (tmp_path / "sub" / "CMakeLists.txt").write_text(
        "set(p ../a)\n"
        "cmake_path(ABSOLUTE_PATH p OUTPUT_VARIABLE abs)\n"
        "cmake_path(ABSOLUTE_PATH p NORMALIZE OUTPUT_VARIABLE norm)\n"
        "cmake_path(ABSOLUTE_PATH p BASE_DIRECTORY /x/y NORMALIZE OUTPUT_VARIABLE based)\n"
        "cmake_path(RELATIVE_PATH norm OUTPUT_VARIABLE rel)\n"
        'set(result "${abs}" "${norm}" "${based}" "${rel}" PARENT_SCOPE)\n'
    )
    ctx = configure(tmp_path, "build", strict=True, quiet=True)
    source_dir = ctx.variables["CMAKE_SOURCE_DIR"]
    assert ctx.variables["result"].split(";") == [
        f"{source_dir}/sub/../a",
        f"{source_dir}/a",
        "/x/a",
        "../a",
    ]


def test_native_conversion_posix(posix: None) -> None:
    assert _eval("NATIVE_PATH p out", "/a//b") == "/a//b"
    assert _eval("NATIVE_PATH p NORMALIZE out", "/a//b") == "/a/b"
    assert _eval('CONVERT "/a:b/../c:" TO_CMAKE_PATH_LIST out') == "/a;b/../c"
    assert _eval('CONVERT "/a:b/../c" TO_CMAKE_PATH_LIST out NORMALIZE') == "/a;c"
    assert _eval('CONVERT "/a;b//c" TO_NATIVE_PATH_LIST out') == "/a:b//c"
    assert _eval('CONVERT "/a;b//c" TO_NATIVE_PATH_LIST out NORMALIZE') == "/a:b/c"


def test_native_conversion_windows(windows: None) -> None:
    assert _eval("NATIVE_PATH p NORMALIZE out", "c:/a//b") == r"c:\a\b"
    assert _eval(r'CONVERT "c:\\a;d:\\b" TO_CMAKE_PATH_LIST out') == "c:/a;d:/b"
    call = r'CONVERT "c:\\a\\..\\b;d:\\" TO_CMAKE_PATH_LIST out NORMALIZE'
    assert _eval(call) == "c:/b;d:/"
    assert _eval('CONVERT "c:/a;d:/b" TO_NATIVE_PATH_LIST out') == r"c:\a;d:\b"


def test_hash() -> None:
    """Paths that are equal when normalized have the same hash."""
    assert _eval("HASH p out", "a//b") == _eval("HASH p out", "a/./b")
    assert _eval("HASH p out", "a/b") != _eval("HASH p out", "a/b/")


@pytest.mark.parametrize(
    "call, message",
    [
        ("FOO", "must be called with at least two arguments"),
        ("FOO p", "does not recognize sub-command FOO"),
        ("GET p FOO out", "GET called with an unknown action: FOO"),
        ("GET undefined STEM out", "undefined variable for input path: undefined"),
        ("GET p FILENAME LAST_ONLY out", "GET called with unexpected arguments"),
        ('GET p FILENAME ""', "Invalid name for output variable"),
        ("SET p", "SET must be called with two or three arguments"),
        ("APPEND_STRING undefined a", "undefined variable for input path: undefined"),
        ("REMOVE_FILENAME p a", "REMOVE_FILENAME called with unexpected arguments"),
        ("NORMAL_PATH p OUTPUT_VARIABLE", "OUTPUT_VARIABLE is missing a value"),
        (
            "RELATIVE_PATH p BASE_DIRECTORY OUTPUT_VARIABLE out",
            "BASE_DIRECTORY is missing a value",
        ),
        (
            "COMPARE a LESS b out",
            "COMPARE called with an unknown comparison operator: LESS",
        ),
        ("CONVERT a TO_FOO out", "CONVERT called with an unknown action: TO_FOO"),
        ("HASH p", "HASH must be called with two arguments"),
    ],
)
def test_invalid_call(call: str, message: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        _run(f"cmake_path({call})", p="a")
    assert f"error: cmake_path {message}" in capsys.readouterr().err

    ctx = _run(f"cmake_path({call})", strict=False, p="a")
    assert "out" not in ctx.variables
    assert f"warning: cmake_path {message}" in capsys.readouterr().err
