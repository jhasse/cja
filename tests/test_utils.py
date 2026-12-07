"""Tests for utility helpers."""

import os
import tarfile
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from cja.utils import (
    CompileLanguageNeeded,
    TargetInfo,
    TargetsNeeded,
    archive_filename_from_url,
    extract_archive,
    ipo_flag,
    make_relative,
    status_marker,
    strip_generator_expressions,
)


def test_archive_filename_from_url_sourceforge_download() -> None:
    """SourceForge …/archive.tar.xz/download URLs still yield the archive name."""
    url = (
        "https://sourceforge.net/projects/freetype/files/freetype2/2.14.1/"
        "freetype-2.14.1.tar.xz/download"
    )
    assert archive_filename_from_url(url) == "freetype-2.14.1.tar.xz"


def test_archive_filename_from_url_plain() -> None:
    """Normal archive URLs use the final path segment."""
    assert (
        archive_filename_from_url("https://example.com/releases/lib-1.0.tar.gz")
        == "lib-1.0.tar.gz"
    )
    assert archive_filename_from_url("https://example.com/pkg.zip") == "pkg.zip"


def test_archive_filename_from_url_unknown() -> None:
    """URLs without a known archive suffix return None."""
    assert archive_filename_from_url("https://example.com/download") is None


def test_extract_archive_tar_xz(tmp_path: Path) -> None:
    """extract_archive unpacks tar.xz by filename."""
    payload = tmp_path / "payload"
    payload.mkdir()
    (payload / "hello.txt").write_text("hi\n")
    archive = tmp_path / "payload.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(payload / "hello.txt", arcname="hello.txt")

    dest = tmp_path / "out"
    dest.mkdir()
    extract_archive(archive, dest)
    assert (dest / "hello.txt").read_text() == "hi\n"


def test_extract_archive_content_probe(tmp_path: Path) -> None:
    """extract_archive probes contents when the filename has no archive suffix."""
    payload = tmp_path / "payload"
    payload.mkdir()
    (payload / "hello.txt").write_text("hi\n")
    archive = tmp_path / "download"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(payload / "hello.txt", arcname="hello.txt")

    dest = tmp_path / "out"
    dest.mkdir()
    extract_archive(archive, dest)
    assert (dest / "hello.txt").read_text() == "hi\n"


@pytest.mark.parametrize("kind", ["tar", "zip"])
@pytest.mark.parametrize("preserve", [False, True])
def test_extract_archive_timestamps(tmp_path: Path, kind: str, preserve: bool) -> None:
    payload = tmp_path / "hello.txt"
    payload.write_text("hi\n")
    old_timestamp = 946684800
    os.utime(payload, (old_timestamp, old_timestamp))
    archive = tmp_path / ("payload.tar.gz" if kind == "tar" else "payload.zip")
    if kind == "tar":
        with tarfile.open(archive, "w:gz") as tar:
            tar.add(payload, arcname="nested/hello.txt")
    else:
        with zipfile.ZipFile(archive, "w") as zip_ref:
            zip_ref.write(payload, arcname="nested/hello.txt")

    dest = tmp_path / "out"
    dest.mkdir()
    extract_archive(archive, dest, preserve_timestamps=preserve)
    mtime = (dest / "nested" / "hello.txt").stat().st_mtime
    if preserve:
        assert abs(mtime - old_timestamp) <= 2
    else:
        assert mtime > old_timestamp


def test_make_relative_with_relative_root(tmp_path: Path, monkeypatch) -> None:
    """make_relative should work when root is a relative path."""
    project = tmp_path / "project"
    project.mkdir()
    child = project / "sub" / "file.hpp"
    child.parent.mkdir(parents=True)
    child.write_text("x\n")

    monkeypatch.chdir(project)
    result = make_relative(str(child), Path("."))
    assert result == "sub/file.hpp"


def test_make_relative_outside_root_stays_absolute(tmp_path: Path) -> None:
    """Absolute paths outside root should not be relativized."""
    root = tmp_path / "root"
    other = tmp_path / "other"
    root.mkdir()
    other.mkdir()
    header = other / "x.hpp"
    header.write_text("x\n")

    result = make_relative(str(header), root)
    assert result == str(header)


def test_strip_generator_expressions_conditional_bool() -> None:
    """Nested conditional genex should evaluate to the true branch."""
    value = "$<$<NOT:$<BOOL:ON>>:YAML_CPP_NO_CONTRIB>"
    assert strip_generator_expressions(value) == ""


def test_strip_generator_expressions_strequal_and_bool() -> None:
    """STREQUAL and BOOL expressions should collapse to 1/0 values."""
    value = "JSON_USE_IMPLICIT_CONVERSIONS=$<BOOL:ON> JSON_DIAGNOSTICS=$<BOOL:OFF>"
    assert (
        strip_generator_expressions(value)
        == "JSON_USE_IMPLICIT_CONVERSIONS=1 JSON_DIAGNOSTICS=0"
    )


def test_strip_generator_expressions_compiler_version_condition() -> None:
    """Compiler-id/version genex should resolve with provided CMake variables."""
    value = "$<$<AND:$<CXX_COMPILER_ID:GNU>,$<VERSION_LESS:$<CXX_COMPILER_VERSION>,9.0>>:stdc++fs>"
    variables = {
        "CMAKE_CXX_COMPILER_ID": "GNU",
        "CMAKE_CXX_COMPILER_VERSION": "8.4.0",
    }
    assert strip_generator_expressions(value, variables) == "stdc++fs"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("$<PLATFORM_ID>", "Linux"),
        ("$<PLATFORM_ID:Linux>", "1"),
        ("$<PLATFORM_ID:Darwin>", "0"),
        # Any of several platforms
        ("$<PLATFORM_ID:Darwin,iOS,Linux>", "1"),
        ("$<PLATFORM_ID:Darwin,iOS,tvOS>", "0"),
        # Like in CMake, the case matters
        ("$<PLATFORM_ID:linux>", "0"),
        ("$<PLATFORM_ID:$<PLATFORM_ID>>", "1"),
        ("$<$<PLATFORM_ID:Linux>:-pthread>", "-pthread"),
        ("$<$<PLATFORM_ID:Darwin>:-Wl,-framework,CoreFoundation>", ""),
        ("$<$<NOT:$<PLATFORM_ID:AIX>>:NO_AIX>", "NO_AIX"),
    ],
)
def test_strip_generator_expressions_platform_id(value: str, expected: str) -> None:
    """$<PLATFORM_ID> is CMAKE_SYSTEM_NAME, and $<PLATFORM_ID:...> whether
    it's one of the given platforms."""
    variables = {"CMAKE_SYSTEM_NAME": "Linux"}
    assert strip_generator_expressions(value, variables) == expected


def test_strip_generator_expressions_platform_id_unknown() -> None:
    """Without a CMAKE_SYSTEM_NAME no platform matches."""
    assert strip_generator_expressions("$<PLATFORM_ID>") == ""
    assert strip_generator_expressions("$<PLATFORM_ID:Linux>") == "0"
    assert strip_generator_expressions("$<$<PLATFORM_ID:Linux>:-pthread>") == ""


def test_strip_generator_expressions_require_compile_language() -> None:
    """With require_compile_language, what depends on the language being
    compiled raises CompileLanguageNeeded while that isn't known."""
    for value in (
        "$<COMPILE_LANGUAGE>",
        "$<$<COMPILE_LANGUAGE:CXX>:-fno-rtti>",
        "$<$<NOT:$<COMPILE_LANGUAGE:C,ASM>>:-fno-rtti>",
    ):
        with pytest.raises(CompileLanguageNeeded):
            strip_generator_expressions(value, require_compile_language=True)

    def evaluate(value: str, language: str | None = None) -> str:
        return strip_generator_expressions(
            value, compile_language=language, require_compile_language=True
        )

    assert evaluate("$<$<COMPILE_LANGUAGE:CXX>:-fno-rtti>", "CXX") == "-fno-rtti"
    assert evaluate("$<$<NOT:$<COMPILE_LANGUAGE:C,ASM>>:-fno-rtti>", "C") == ""
    # Not if it isn't evaluated, or if nothing depends on the language
    assert evaluate("$<$<BOOL:OFF>:$<COMPILE_LANGUAGE>>") == ""
    assert evaluate("$<$<BOOL:ON>:-Wall>") == "-Wall"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("$<IF:1,a,b>", "a"),
        ("$<IF:0,a,b>", "b"),
        ("$<IF:1,,b>", ""),
        ("$<IF:0,a,>", ""),
        ("$<IF:$<CONFIG:Debug>,debug,other>", "debug"),
        ("$<IF:$<CONFIG:Release>,release,other>", "other"),
        # Commas in the strings are $<COMMA>, and they may be lists.
        ("$<IF:$<BOOL:ON>,x$<COMMA>y,z>", "x,y"),
        ("$<IF:1,a;b,c>", "a;b"),
        ("$<IF:0,a,$<IF:1,nested,b>>", "nested"),
        ("-D$<IF:$<PLATFORM_ID:Linux>,LINUX,OTHER>=1", "-DLINUX=1"),
        # Not a condition named "IF"
        ("$<$<IF:1,0,1>:hidden>", ""),
    ],
)
def test_strip_generator_expressions_if(value: str, expected: str) -> None:
    variables = {"CMAKE_BUILD_TYPE": "Debug", "CMAKE_SYSTEM_NAME": "Linux"}
    assert strip_generator_expressions(value, variables) == expected


def test_strip_generator_expressions_if_only_evaluates_the_chosen_string() -> None:
    """Like in CMake 3.28 and later: what the other string would need or use
    doesn't matter."""
    assert (
        strip_generator_expressions(
            "$<IF:1,a,$<TARGET_FILE:app>>", require_targets=True
        )
        == "a"
    )
    assert (
        strip_generator_expressions(
            "$<IF:0,$<TARGET_PROPERTY:prop>,b>", require_current_target=True
        )
        == "b"
    )
    uses: list[str] = []
    strip_generator_expressions(
        "$<IF:0,$<TARGET_FILE:a>,$<TARGET_FILE:b>>",
        target_files={"a": "/a", "b": "/b"},
        target_file_uses=uses,
    )
    assert uses == ["b"]


def test_strip_generator_expressions_if_with_wrong_parameters() -> None:
    """CMake rejects them. cja doesn't report errors in generator expressions
    yet: they're empty instead of taking a string by mistake."""
    assert strip_generator_expressions("$<IF:1,a>") == ""
    assert strip_generator_expressions("$<IF:1,a,b,c>") == ""


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("$<EQUAL:1,1>", "1"),
        ("$<EQUAL:1,2>", "0"),
        ("$<EQUAL:-1,-1>", "1"),
        ("$<EQUAL:+1,1>", "1"),
        # Like C's strtol(): hexadecimal, octal and leading whitespace
        ("$<EQUAL:0x10,16>", "1"),
        ("$<EQUAL:0X10,16>", "1"),
        ("$<EQUAL:-0x10,-16>", "1"),
        ("$<EQUAL:010,8>", "1"),
        ("$<EQUAL:010,10>", "0"),
        ("$<EQUAL:007,7>", "1"),
        ("$<EQUAL: 1,1>", "1"),
        # And CMake's binary numbers
        ("$<EQUAL:0b11,3>", "1"),
        ("$<EQUAL:-0b11,-3>", "1"),
        ("$<VERSION_LESS:1.2,1.10>", "1"),
        ("$<VERSION_GREATER:1.10,1.2>", "1"),
        ("$<VERSION_GREATER:1.2,1.2>", "0"),
        ("$<VERSION_EQUAL:1.2,1.2.0>", "1"),
        ("$<VERSION_EQUAL:01.2,1.02>", "1"),
        ("$<VERSION_EQUAL:1.2,1.3>", "0"),
        ("$<VERSION_LESS_EQUAL:1.2,1.2>", "1"),
        ("$<VERSION_LESS_EQUAL:1.3,1.2>", "0"),
        ("$<VERSION_GREATER_EQUAL:2,10>", "0"),
        ("$<VERSION_GREATER_EQUAL:10,2>", "1"),
        ("$<VERSION_GREATER:1.2.3.4.5,1.2.3.4>", "1"),
        ("$<VERSION_LESS:1.2a,1.10>", "1"),
        ("$<VERSION_LESS:,1>", "1"),
        ("$<VERSION_GREATER_EQUAL:$<CXX_COMPILER_VERSION>,9>", "1"),
        ("$<$<VERSION_GREATER_EQUAL:$<CXX_COMPILER_VERSION>,99>:new>", ""),
        ("$<STRLESS:a,b>", "1"),
        ("$<STRLESS:a,a>", "0"),
        ("$<STRLESS:,a>", "1"),
        ("$<STRLESS_EQUAL:b,b>", "1"),
        ("$<STRGREATER:b,a>", "1"),
        ("$<STRGREATER:B,a>", "0"),
        ("$<STRGREATER_EQUAL:a,b>", "0"),
        ("$<IN_LIST:a,a;b>", "1"),
        ("$<IN_LIST:c,a;b>", "0"),
        ("$<IN_LIST:A,a;b>", "0"),
        # Empty elements count, but a list isn't an element.
        ("$<IN_LIST:,a;;b>", "1"),
        ("$<IN_LIST:,a;b>", "0"),
        ("$<IN_LIST:,>", "1"),
        ("$<IN_LIST:a;b,a;b>", "0"),
    ],
)
def test_strip_generator_expressions_comparisons(value: str, expected: str) -> None:
    """Like in CMake 4.3"""
    variables = {"CMAKE_CXX_COMPILER_VERSION": "22.1.8"}
    assert strip_generator_expressions(value, variables) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("$<ANGLE-R>", ">"),
        ("$<QUOTE>", '"'),
        ("$<MAKE_C_IDENTIFIER:abc>", "abc"),
        ("$<MAKE_C_IDENTIFIER:1a-b.c>", "_1a_b_c"),
        ("$<MAKE_C_IDENTIFIER:>", ""),
        # Each byte of a character that isn't ASCII
        ("$<MAKE_C_IDENTIFIER:\u00e4+x>", "___x"),
        # The first one is kept, also of empty elements.
        ("$<REMOVE_DUPLICATES:a;b;a;;c;b>", "a;b;;c"),
        ("$<REMOVE_DUPLICATES:>", ""),
        ("$<FILTER:a1;b2;a3,INCLUDE,^a>", "a1;a3"),
        ("$<FILTER:a1;b2;a3,EXCLUDE,^a>", "b2"),
        ("$<FILTER:a1;;b2,EXCLUDE,^a>", ";b2"),
        ("$<FILTER:,INCLUDE,a>", ""),
        ("$<CONFIGURATION>", "Debug"),
    ],
)
def test_strip_generator_expressions_strings_and_lists(value: str, expected: str) -> None:
    """Like in CMake 4.3"""
    assert strip_generator_expressions(value, {"CMAKE_BUILD_TYPE": "Debug"}) == expected


def test_strip_generator_expressions_shell_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """The paths of a list are joined like in PATH, and on Windows they have
    backslashes."""
    import platform

    monkeypatch.setattr(platform, "system", lambda: "Linux")
    assert strip_generator_expressions("$<SHELL_PATH:/a/b c>") == "/a/b c"
    assert strip_generator_expressions("$<SHELL_PATH:/a/b;/c/d>") == "/a/b:/c/d"
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    assert strip_generator_expressions("$<SHELL_PATH:C:/a/b;D:/c>") == "C:\\a\\b;D:\\c"


def test_strip_generator_expressions_genex_eval() -> None:
    """What $<GENEX_EVAL:...> and $<TARGET_GENEX_EVAL:...> have is evaluated
    once more: the second about another target."""
    properties = {
        ("app", "NAME"): "app",
        ("lib", "NAME"): "lib",
        ("app", "MYPROP"): "$<1:x>-$<TARGET_PROPERTY:NAME>",
        ("app", "NESTED"): "$<TARGET_PROPERTY:app,MYPROP>",
    }

    def evaluate(value: str) -> str:
        return strip_generator_expressions(
            value,
            target_property=lambda target, prop: properties.get((target, prop)),
            current_target="app",
        )

    assert evaluate("$<TARGET_PROPERTY:app,MYPROP>") == "$<1:x>-$<TARGET_PROPERTY:NAME>"
    assert evaluate("$<GENEX_EVAL:$<TARGET_PROPERTY:app,MYPROP>>") == "x-app"
    # Only once more
    assert (
        evaluate("$<GENEX_EVAL:$<TARGET_PROPERTY:app,NESTED>>")
        == "$<1:x>-$<TARGET_PROPERTY:NAME>"
    )
    assert evaluate("$<TARGET_GENEX_EVAL:app,$<TARGET_PROPERTY:app,MYPROP>>") == "x-app"
    assert evaluate("$<TARGET_GENEX_EVAL:lib,$<TARGET_PROPERTY:app,MYPROP>>") == "x-lib"
    # The expression may have commas.
    assert evaluate("$<TARGET_GENEX_EVAL:lib,a,b>") == "a,b"


_TARGETS = {
    "app": TargetInfo("EXECUTABLE", "/b", "", "app", "", ""),
    "slib": TargetInfo("STATIC_LIBRARY", "/b/archives", "lib", "slib", "", ".a"),
    "ns::slib": TargetInfo("STATIC_LIBRARY", "/b/archives", "lib", "slib", "", ".a"),
    "shlib": TargetInfo("SHARED_LIBRARY", "/b", "lib", "shlib", "_d", ".so"),
    "modlib": TargetInfo("MODULE_LIBRARY", "/b", "lib", "modlib", "", ".so"),
    "iface": TargetInfo("INTERFACE_LIBRARY"),
    "custom": TargetInfo("UTILITY"),
    "imp": TargetInfo("UNKNOWN"),
}


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("$<TARGET_EXISTS:slib>", "1"),
        ("$<TARGET_EXISTS:ns::slib>", "1"),
        ("$<TARGET_EXISTS:iface>", "1"),
        ("$<TARGET_EXISTS:custom>", "1"),
        ("$<TARGET_EXISTS:imp>", "1"),
        ("$<TARGET_EXISTS:nope>", "0"),
        ("$<TARGET_NAME_IF_EXISTS:ns::slib>", "ns::slib"),
        ("$<TARGET_NAME_IF_EXISTS:nope>", ""),
        ("$<TARGET_NAME:slib>", "slib"),
        ("$<TARGET_POLICY:CMP0069>", "1"),
        ("$<TARGET_FILE_NAME:slib>", "libslib.a"),
        ("$<TARGET_FILE_NAME:ns::slib>", "libslib.a"),
        ("$<TARGET_FILE_NAME:app>", "app"),
        ("$<TARGET_FILE_NAME:shlib>", "libshlib_d.so"),
        ("$<TARGET_FILE_BASE_NAME:shlib>", "shlib_d"),
        ("$<TARGET_FILE_BASE_NAME:shlib,POSTFIX:EXCLUDE>", "shlib"),
        ("$<TARGET_FILE_BASE_NAME:shlib,POSTFIX:INCLUDE>", "shlib_d"),
        ("$<TARGET_FILE_PREFIX:shlib>", "lib"),
        ("$<TARGET_FILE_PREFIX:app>", ""),
        ("$<TARGET_FILE_SUFFIX:slib>", ".a"),
        ("$<TARGET_LINKER_FILE:slib>", "/b/archives/libslib.a"),
        ("$<TARGET_LINKER_FILE_DIR:slib>", "/b/archives"),
        ("$<TARGET_LINKER_LIBRARY_FILE_NAME:slib>", "libslib.a"),
        ("$<TARGET_LINKER_IMPORT_FILE:slib>", ""),
        ("$<TARGET_IMPORT_FILE:shlib>", ""),
        ("$<TARGET_SONAME_IMPORT_FILE:shlib>", ""),
        # What doesn't have such a file
        ("$<TARGET_FILE_NAME:iface>", ""),
        ("$<TARGET_SONAME_FILE:slib>", ""),
        ("$<TARGET_FILE_NAME:nope>", ""),
    ],
)
def test_strip_generator_expressions_targets(value: str, expected: str) -> None:
    """Like in CMake 4.3"""
    assert strip_generator_expressions(value, targets=_TARGETS) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("$<TARGET_LINKER_FILE:shlib>", "/b/libshlib_d.so"),
        ("$<TARGET_LINKER_FILE_NAME:shlib>", "libshlib_d.so"),
        ("$<TARGET_LINKER_LIBRARY_FILE:shlib>", "/b/libshlib_d.so"),
        ("$<TARGET_SONAME_FILE:shlib>", "/b/libshlib_d.so"),
        ("$<TARGET_SONAME_FILE_DIR:shlib>", "/b"),
        ("$<TARGET_RUNTIME_DLLS:app>", ""),
        # Like CMake, a module is a library too.
        ("$<TARGET_LINKER_FILE:modlib>", "/b/libmodlib.so"),
        ("$<TARGET_LINKER_LIBRARY_FILE_NAME:modlib>", "libmodlib.so"),
        ("$<TARGET_SONAME_FILE:modlib>", ""),
    ],
)
def test_strip_generator_expressions_shared_library_files(
    monkeypatch: pytest.MonkeyPatch, value: str, expected: str
) -> None:
    """Without DLLs, a shared library is linked and loaded by its file."""
    import platform

    monkeypatch.setattr(platform, "system", lambda: "Linux")
    assert strip_generator_expressions(value, targets=_TARGETS) == expected


def test_strip_generator_expressions_targets_needed() -> None:
    """Whether a target exists and what its files are is only known once all
    targets are."""
    for value in ("$<TARGET_EXISTS:app>", "$<TARGET_FILE_NAME:app>"):
        assert strip_generator_expressions(value) == ""
        with pytest.raises(TargetsNeeded):
            strip_generator_expressions(value, require_targets=True)


@pytest.mark.parametrize(
    ("value", "language", "expected"),
    [
        ("$<COMPILE_LANG_AND_ID:C,Clang,GNU>", "C", "1"),
        ("$<COMPILE_LANG_AND_ID:C,GNU>", "C", "0"),
        ("$<COMPILE_LANG_AND_ID:CXX,Clang>", "C", "0"),
        ("$<COMPILE_LANG_AND_ID:CXX,Clang>", "CXX", "1"),
        ("$<$<COMPILE_LANG_AND_ID:CXX,MSVC>:/W4>", "CXX", ""),
        # Without the language being compiled, like $<COMPILE_LANGUAGE:...>
        ("$<COMPILE_LANG_AND_ID:C,Clang>", None, "0"),
        ("$<C_COMPILER_FRONTEND_VARIANT>", None, "GNU"),
        ("$<CXX_COMPILER_FRONTEND_VARIANT:GNU>", None, "1"),
        ("$<CXX_COMPILER_FRONTEND_VARIANT:MSVC>", None, "0"),
        ("$<CXX_COMPILER_FRONTEND_VARIANT:MSVC,GNU>", None, "1"),
        # What cja links and uses either way
        ("$<LINK_ONLY:dep>", None, "dep"),
        ("$<COMPILE_ONLY:dep>", None, "dep"),
        ("$<HOST_LINK:-lfoo>", None, "-lfoo"),
        ("$<BUILD_LOCAL_INTERFACE:dir>", None, "dir"),
        ("$<DEVICE_LINK:-lcudart>", None, ""),
    ],
)
def test_strip_generator_expressions_compilers(
    value: str, language: str | None, expected: str
) -> None:
    """Like in CMake 4.3"""
    variables = {
        "CMAKE_C_COMPILER_ID": "Clang",
        "CMAKE_CXX_COMPILER_ID": "Clang",
        "CMAKE_C_COMPILER_FRONTEND_VARIANT": "GNU",
        "CMAKE_CXX_COMPILER_FRONTEND_VARIANT": "GNU",
    }
    assert (
        strip_generator_expressions(value, variables, compile_language=language)
        == expected
    )


def test_strip_generator_expressions_compile_lang_and_id_needs_language() -> None:
    with pytest.raises(CompileLanguageNeeded):
        strip_generator_expressions(
            "$<COMPILE_LANG_AND_ID:C,Clang>", require_compile_language=True
        )


@pytest.mark.parametrize(
    ("value", "language", "expected"),
    [
        ("$<LINK_LANGUAGE>", "CXX", "CXX"),
        ("$<LINK_LANGUAGE:CXX>", "CXX", "1"),
        ("$<LINK_LANGUAGE:C,CXX>", "CXX", "1"),
        ("$<LINK_LANGUAGE:C>", "CXX", "0"),
        ("$<LINK_LANG_AND_ID:CXX,GNU,Clang>", "CXX", "1"),
        ("$<LINK_LANG_AND_ID:C,Clang>", "CXX", "0"),
        ("$<LINK_LANG_AND_ID:CXX,MSVC>", "CXX", "0"),
        # Without one, e.g. while the language is being found
        ("$<LINK_LANGUAGE:CXX>", None, "0"),
        ("$<LINK_LANGUAGE>", None, ""),
    ],
)
def test_strip_generator_expressions_link_language(
    value: str, language: str | None, expected: str
) -> None:
    variables = {"CMAKE_C_COMPILER_ID": "Clang", "CMAKE_CXX_COMPILER_ID": "Clang"}
    assert (
        strip_generator_expressions(value, variables, link_language=language) == expected
    )


def test_strip_generator_expressions_link_language_needed() -> None:
    from cja.utils import LinkLanguageNeeded

    with pytest.raises(LinkLanguageNeeded):
        strip_generator_expressions("$<LINK_LANGUAGE:CXX>", require_link_language=True)


def _errors(value: str) -> tuple[str, list[str]]:
    """What a value evaluates to and the errors reported about it."""
    messages: list[str] = []
    result = strip_generator_expressions(
        value,
        {"CMAKE_C_COMPILER_ID": "Clang"},
        targets=_TARGETS,
        on_error=messages.append,
    )
    return result, messages


@pytest.mark.parametrize(
    ("value", "message"),
    [
        # Like CMake 4.3 reports them
        ("$<2:a>", "Expression did not evaluate to a known generator expression"),
        ("$<ON:a>", "Expression did not evaluate to a known generator expression"),
        ("$<:a>", "Expression did not evaluate to a known generator expression"),
        ("$<FOO:a>", "Expression did not evaluate to a known generator expression"),
        ("$<FOO>", "Expression did not evaluate to a known generator expression"),
        (
            "$<IF:2,a,b>",
            "First parameter to $<IF> must resolve to exactly one '0' or '1' value.",
        ),
        (
            "$<IF:1,a>",
            "$<IF> expression requires 3 comma separated parameters, but got 2 instead.",
        ),
        ("$<IF>", "$<IF> expression requires 3 comma separated parameters, but got 0 instead."),
        ("$<NOT:2>", "$<NOT> parameter must resolve to exactly one '0' or '1' value."),
        ("$<NOT:1,0>", "$<NOT> expression requires exactly one parameter."),
        ("$<NOT>", "$<NOT> expression requires exactly one parameter."),
        ("$<AND:1,2>", "Parameters to $<AND> must resolve to either '0' or '1'."),
        ("$<OR:0,x>", "Parameters to $<OR> must resolve to either '0' or '1'."),
        ("$<BOOL:a,b>", "$<BOOL> expression requires exactly one parameter."),
        ("$<EQUAL:1,x>", "$<EQUAL> parameter x is not a valid integer."),
        (
            "$<EQUAL:1>",
            "$<EQUAL> expression requires 2 comma separated parameters, but got 1 instead.",
        ),
        (
            "$<STREQUAL:a,b,c>",
            "$<STREQUAL> expression requires 2 comma separated parameters, but got 3"
            + " instead.",
        ),
        (
            "$<FILTER:a;b,KEEP,a>",
            "$<FILTER:...> second parameter must be either INCLUDE or EXCLUDE",
        ),
        (
            "$<JOIN:a>",
            "$<JOIN> expression requires 2 comma separated parameters, but got 1 instead.",
        ),
        ("$<REMOVE_DUPLICATES:a,b>", "$<REMOVE_DUPLICATES> expression requires exactly one parameter."),
        ("$<LOWER_CASE>", "$<LOWER_CASE> expression requires exactly one parameter."),
        ("$<SHELL_PATH:rel/path>", '"rel/path" is not an absolute path.'),
        (
            "$<COMPILE_LANG_AND_ID:C>",
            "$<COMPILE_LANG_AND_ID> expression requires at least two parameters.",
        ),
        (
            "$<TARGET_EXISTS:>",
            "$<TARGET_EXISTS:tgt> expression requires a non-empty valid target name.",
        ),
        ("$<TARGET_EXISTS:a,b>", "$<TARGET_EXISTS> expression requires exactly one parameter."),
        ("$<TARGET_FILE_NAME:nope>", 'No target "nope"'),
        ("$<TARGET_FILE_NAME:iface>", 'Target "iface" is not an executable or library.'),
        (
            "$<TARGET_LINKER_FILE:app>",
            "TARGET_LINKER_FILE is allowed only for libraries and executables with"
            + " ENABLE_EXPORTS.",
        ),
        ("$<TARGET_SONAME_FILE:slib>", "TARGET_SONAME_FILE is allowed only for SHARED libraries."),
        (
            "$<TARGET_FILE_BASE_NAME:shlib,POSTFIX:FOO>",
            'Wrong second parameter: "POSTFIX:INCLUDE" or "POSTFIX:EXCLUDE" is expected',
        ),
        ("$<TARGET_PROPERTY:nope,NAME>", 'Target "nope" not found.'),
        (
            "$<TARGET_PROPERTY:a,b,c>",
            "$<TARGET_PROPERTY:...> expression requires one or two parameters",
        ),
        ("$<TARGET_GENEX_EVAL:nope,x>", '$<TARGET_GENEX_EVAL:tgt, ...> target "nope" not found.'),
    ],
)
def test_strip_generator_expressions_errors(value: str, message: str) -> None:
    """What CMake rejects is reported, and empty."""
    result, messages = _errors(value)
    assert messages == [f"generator expression {value}: {message}"]
    assert result == ""


@pytest.mark.parametrize(
    "value",
    [
        "$<TARGET_PDB_FILE:app>",
        "$<COMPILE_FEATURES:cxx_std_17>",
        "$<LIST:LENGTH,a;b>",
        "$<TARGET_FILE_NAME:imp>",
        "$<LINK_LIBRARY:WHOLE_ARCHIVE,lib>",
    ],
)
def test_strip_generator_expressions_unsupported(value: str) -> None:
    """What CMake has but cja doesn't support is reported, and empty."""
    result, messages = _errors(value)
    assert messages == [f"generator expression {value} isn't supported"]
    assert result == ""


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        # A condition that's invalid because of what it has is reported once.
        ("$<$<FOO:x>:y>", "generator expression $<FOO:x>: "),
        ("$<NOT:$<TARGET_PDB_FILE:app>>", "generator expression $<TARGET_PDB_FILE:app> "),
        ("$<IF:$<NOT:2>,a,b>", "generator expression $<NOT:2>: "),
        ("$<AND:1,$<OR:x>>", "generator expression $<OR:x>: "),
    ],
)
def test_strip_generator_expressions_errors_are_reported_once(
    value: str, expected: str
) -> None:
    result, messages = _errors(value)
    assert len(messages) == 1
    assert messages[0].startswith(expected)
    assert result == ""


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        # Commas of what takes them as content
        ("$<1:a,b>", "a,b"),
        ("$<LOWER_CASE:A,B>", "a,b"),
        ("$<MAKE_C_IDENTIFIER:a,b>", "a_b"),
        ("$<GENEX_EVAL:a,b>", "a,b"),
        ("$<BUILD_INTERFACE:a,b>", "a,b"),
        ("$<JOIN:a;b,x,y>", "ax,yb"),
        # cja has one configuration.
        ("$<OUTPUT_CONFIG:x>", "x"),
        ("$<COMMAND_CONFIG:x>", "x"),
        # What decides AND and OR is the last parameter that's evaluated.
        ("$<AND:0,$<FOO>>", "0"),
        ("$<OR:1,$<FOO>>", "1"),
    ],
)
def test_strip_generator_expressions_without_errors(value: str, expected: str) -> None:
    result, messages = _errors(value)
    assert messages == []
    assert result == expected


def test_strip_generator_expressions_link_library() -> None:
    """$<LINK_LIBRARY:feature,...> links each library the way the feature says."""
    assert (
        strip_generator_expressions("$<LINK_LIBRARY:FRAMEWORK,Cocoa,IOKit;Metal>")
        == "-framework Cocoa;-framework IOKit;-framework Metal"
    )
    assert (
        strip_generator_expressions("$<LINK_LIBRARY:WEAK_FRAMEWORK,CoreHaptics>")
        == "-Wl,-weak_framework,CoreHaptics"
    )
    assert strip_generator_expressions("$<LINK_LIBRARY:DEFAULT,m,dl>") == "m;dl"


def test_strip_generator_expressions_target_objects() -> None:
    """$<TARGET_OBJECTS:tgt> is what it's told that target's objects are,
    and nothing if it isn't told."""
    value = "main.c;$<TARGET_OBJECTS:objs>"
    assert strip_generator_expressions(value) == "main.c;"
    assert (
        strip_generator_expressions(value, target_objects=lambda target: f"{target}.o")
        == "main.c;objs.o"
    )


def test_strip_generator_expressions_target_file() -> None:
    """$<TARGET_FILE:name> should resolve to the target's output file path."""
    target_files = {"myapp": "$builddir/myapp", "mylib": "$builddir/libmylib.a"}
    assert (
        strip_generator_expressions(
            "$<TARGET_FILE:myapp>", target_files=target_files
        )
        == "$builddir/myapp"
    )
    assert (
        strip_generator_expressions(
            "$<TARGET_FILE:mylib>", target_files=target_files
        )
        == "$builddir/libmylib.a"
    )
    assert strip_generator_expressions("$<TARGET_FILE:unknown>") == ""


def test_strip_generator_expressions_require_targets() -> None:
    """With require_targets, the file or directory of a target raises
    TargetsNeeded while they aren't known, instead of being empty."""
    for value in ("$<TARGET_FILE:app>", "-I$<TARGET_FILE_DIR:app>/include"):
        assert strip_generator_expressions(value) in ("", "-I/include")
        with pytest.raises(TargetsNeeded):
            strip_generator_expressions(value, require_targets=True)
    assert (
        strip_generator_expressions(
            "$<TARGET_FILE:app>",
            target_files={"app": "/b/app"},
            target_file_dirs={"app": "/b"},
            require_targets=True,
        )
        == "/b/app"
    )
    # Not if it isn't evaluated
    assert (
        strip_generator_expressions(
            "$<$<BOOL:OFF>:$<TARGET_FILE:app>>", require_targets=True
        )
        == ""
    )


def test_strip_generator_expressions_target_file_uses() -> None:
    """The targets that $<TARGET_FILE:...> is evaluated for are recorded."""
    target_files = {"app": "$builddir/app", "lib": "$builddir/liblib.a"}
    target_file_dirs = {"app": "$builddir", "other": "$builddir/sub"}
    uses: list[str] = []
    value = (
        "$<TARGET_FILE:lib> $<TARGET_FILE:app> $<TARGET_FILE:lib> $<TARGET_FILE:unknown>"
        " $<TARGET_FILE_DIR:other> $<$<BOOL:OFF>:$<TARGET_FILE:other>>"
    )
    assert (
        strip_generator_expressions(
            value,
            target_file_dirs=target_file_dirs,
            target_files=target_files,
            target_file_uses=uses,
        )
        == "$builddir/liblib.a $builddir/app $builddir/liblib.a  $builddir/sub "
    )
    assert uses == ["lib", "app"]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("$<JOIN:a;b;c,+>", "a+b+c"),
        ("-I$<JOIN:inc;other, -I>", "-Iinc -Iother"),
        # The glue is everything after the first comma
        ("$<JOIN:a;b,,>", "a,b"),
        ("$<JOIN:a;b,$<COMMA>>", "a,b"),
        ("$<JOIN:a;b,>", "ab"),
        # Like in any list, empty elements are dropped
        ("$<JOIN:a;;c,->", "a-c"),
        ("$<JOIN:,->", ""),
        ("$<JOIN:$<TARGET_PROPERTY:tgt,FILES>,$<SEMICOLON>>", "a.md;b.md"),
    ],
)
def test_strip_generator_expressions_join(value: str, expected: str) -> None:
    def target_property(target: str, prop: str) -> str | None:
        return {("tgt", "FILES"): "a.md;b.md"}.get((target, prop))

    assert (
        strip_generator_expressions(value, target_property=target_property) == expected
    )


def test_status_marker_unicode_encoding() -> None:
    """Unicode-capable terminals should keep check/cross markers."""
    assert status_marker(True) == "✓"
    assert status_marker(False) == "✗"


def test_status_marker_cp1252_fallback(monkeypatch) -> None:
    """cp1252 terminals should get ASCII-safe fallback markers."""
    monkeypatch.setattr("cja.utils.sys.stdout", SimpleNamespace(encoding="cp1252"))
    assert status_marker(True) == "+"
    assert status_marker(False) == "x"


@pytest.mark.parametrize(
    "compiler_id, expected",
    [
        ("GNU", "-flto=auto"),
        ("Clang", "-flto=thin"),
        ("AppleClang", "-flto=thin"),
    ],
)
def test_ipo_flag(compiler_id: str, expected: str) -> None:
    """Clang and AppleClang use ThinLTO, GCC -flto=auto."""
    variables = {
        "CMAKE_C_COMPILER_ID": compiler_id,
        "CMAKE_CXX_COMPILER_ID": compiler_id,
    }
    assert ipo_flag(variables) == expected
