"""Tests for add_library(<name> <type> IMPORTED [GLOBAL])."""

import platform
import re
from pathlib import Path

import pytest

from cja.generator import BuildContext, configure, generate_ninja, process_commands
from cja.parser import Command
from cja.targets import ImportedTarget

EXE_EXT = ".exe" if platform.system() == "Windows" else ""
LIB_EXT = ".lib" if platform.system() == "Windows" else ".a"


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A project directory with prebuilt libraries in lib/."""
    (tmp_path / "lib").mkdir()
    for name in ("libfoo.a", "libfoo_d.a", "libbar.a", "a.o"):
        (tmp_path / "lib" / name).write_text("")
    (tmp_path / "main.c").write_text("int main(void) { return 0; }\n")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _configure(
    project: Path,
    cmake: str,
    *,
    strict: bool = True,
    variables: dict[str, str] | None = None,
    quiet: bool = True,
) -> str:
    """Configure the project and return the build.ninja content with unwrapped
    lines, and without the flags that the toolchain adds on Windows: the MSVC
    runtime library and the subsystem. Warnings are only printed without
    ``quiet``."""
    (project / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\nproject(demo C)\n" + cmake
    )
    configure(project, "build", variables=variables, strict=strict, quiet=quiet)
    ninja = re.sub(r" *\$\n *", " ", (project / "build.ninja").read_text())
    ninja = re.sub(
        r" (?:-fms-runtime-lib=\w+|-Wl,/SUBSYSTEM:\w+|-nostartfiles)(?= |$)",
        "",
        ninja,
        flags=re.MULTILINE,
    )
    return re.sub(r"^  (?:cflags|libs) =\n", "", ninja, flags=re.MULTILINE)


def _edge(ninja: str, output: str) -> str:
    """The build line of an output and the variables following it."""
    lines = ninja.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(f"build {output}:"))
    end = start + 1
    while end < len(lines) and lines[end].startswith(" "):
        end += 1
    return "\n".join(lines[start:end])


def _node(path: Path) -> str:
    """A path as it is in a build line, where Ninja needs the colon of a
    Windows drive escaped."""
    return path.as_posix().replace(":", "$:")


FOO = (
    "add_library(foo STATIC IMPORTED GLOBAL)\n"
    "set_target_properties(foo PROPERTIES"
    " IMPORTED_LOCATION ${CMAKE_SOURCE_DIR}/lib/libfoo.a)\n"
)
APP = "add_executable(app main.c)\ntarget_link_libraries(app PRIVATE foo)\n"
# The file of its executable, as it is in build.ninja
APP_FILE = f"$builddir/app{EXE_EXT}"


def test_imported_library_properties(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _configure(
        project,
        FOO + "add_library(local UNKNOWN IMPORTED)\n"
        "foreach(prop TYPE IMPORTED IMPORTED_GLOBAL SYSTEM LOCATION)\n"
        "  get_target_property(value foo ${prop})\n"
        '  message("${prop}=${value}")\n'
        "endforeach()\n"
        "foreach(prop TYPE IMPORTED_GLOBAL C_STANDARD)\n"
        "  get_target_property(value local ${prop})\n"
        '  message("local ${prop}=${value}")\n'
        "endforeach()\n"
        "if(TARGET foo)\n"
        '  message("is a target")\n'
        "endif()\n",
        variables={"CMAKE_C_STANDARD": "11"},
    )

    assert capsys.readouterr().out.splitlines() == [
        "TYPE=STATIC_LIBRARY",
        "IMPORTED=TRUE",
        "IMPORTED_GLOBAL=TRUE",
        "SYSTEM=ON",
        f"LOCATION={(project / 'lib/libfoo.a').as_posix()}",
        "local TYPE=UNKNOWN_LIBRARY",
        "local IMPORTED_GLOBAL=FALSE",
        # Not initialized from CMAKE_C_STANDARD
        "local C_STANDARD=value-NOTFOUND",
        "is a target",
    ]


def test_imported_library_is_linked_by_its_file(project: Path) -> None:
    """It isn't built: what links it gets the file and depends on it."""
    (project / "sub").mkdir()
    (project / "sub" / "CMakeLists.txt").write_text(FOO)
    ninja = _configure(project, "add_subdirectory(sub)\n" + APP)

    library = project / "lib/libfoo.a"
    assert _edge(ninja, APP_FILE) == (
        f"build {APP_FILE}: link $builddir/app_main.o | {_node(library)}\n"
        f"  libs = {library.as_posix()}"
    )
    assert " ar " not in ninja
    assert "-lfoo" not in ninja


def test_imported_library_usage_requirements(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The target_*() commands set its INTERFACE properties like those of
    other libraries, which what links it gets."""
    ninja = _configure(
        project,
        FOO + "add_library(bar STATIC IMPORTED GLOBAL)\n"
        "set_target_properties(bar PROPERTIES"
        " IMPORTED_LOCATION ${CMAKE_SOURCE_DIR}/lib/libbar.a)\n"
        "target_include_directories(foo INTERFACE ${CMAKE_SOURCE_DIR}/include)\n"
        "target_compile_definitions(foo INTERFACE FOO_DEF=1)\n"
        "target_compile_options(foo INTERFACE -Wall)\n"
        "target_link_options(foo INTERFACE -Wl,-x)\n"
        "target_link_libraries(foo INTERFACE bar)\n"
        "foreach(prop COMPILE_DEFINITIONS COMPILE_OPTIONS LINK_OPTIONS LINK_LIBRARIES)\n"
        "  get_target_property(value foo INTERFACE_${prop})\n"
        '  message("${prop}=${value}")\n'
        "endforeach()\n"
        # Through a library that's built here, too
        "add_library(mylib STATIC main.c)\n"
        "target_link_libraries(mylib PRIVATE foo)\n"
        "add_executable(app main.c)\n"
        "target_link_libraries(app PRIVATE mylib)\n",
    )

    assert capsys.readouterr().out.splitlines() == [
        "COMPILE_DEFINITIONS=FOO_DEF=1",
        "COMPILE_OPTIONS=-Wall",
        "LINK_OPTIONS=-Wl,-x",
        "LINK_LIBRARIES=bar",
    ]
    cflags = _edge(ninja, "$builddir/mylib_main.o").splitlines()[1]
    assert cflags == "  cflags = -DFOO_DEF=1 -Wall -isystem include"
    # The library is private to mylib, so app doesn't get its requirements
    # for compiling, but links it.
    assert "cflags" not in _edge(ninja, "$builddir/app_main.o")
    foo, bar = (project / "lib/libfoo.a", project / "lib/libbar.a")
    assert _edge(ninja, APP_FILE) == (
        f"build {APP_FILE}: link $builddir/app_main.o $builddir/libmylib{LIB_EXT}"
        f" | {_node(foo)} {_node(bar)}\n"
        f"  libs = -Wl,-x {foo.as_posix()} {bar.as_posix()}"
    )


@pytest.mark.parametrize(
    ("build_type", "linked"),
    [
        ("Debug", "libfoo_d.a"),
        ("Release", "libfoo.a"),
        # Neither: the first of IMPORTED_CONFIGURATIONS
        ("MinSizeRel", "libfoo.a"),
    ],
)
def test_imported_library_location_of_configuration(
    project: Path, build_type: str, linked: str
) -> None:
    """Like in CMake, only the location of the build type is linked."""
    ninja = _configure(
        project,
        "add_library(foo STATIC IMPORTED GLOBAL)\n"
        "set_target_properties(foo PROPERTIES\n"
        '  IMPORTED_CONFIGURATIONS "RELEASE;DEBUG"\n'
        "  IMPORTED_LOCATION_RELEASE ${CMAKE_SOURCE_DIR}/lib/libfoo.a\n"
        "  IMPORTED_LOCATION_DEBUG ${CMAKE_SOURCE_DIR}/lib/libfoo_d.a)\n" + APP,
        variables={"CMAKE_BUILD_TYPE": build_type},
    )

    assert f"  libs = {(project / 'lib' / linked).as_posix()}\n" in ninja


def test_imported_library_location_of_other_configuration(project: Path) -> None:
    """Unlike in CMake, a location that's only set for another configuration
    is used without IMPORTED_CONFIGURATIONS as well."""
    ninja = _configure(
        project,
        "add_library(foo STATIC IMPORTED)\n"
        "set_target_properties(foo PROPERTIES"
        " IMPORTED_LOCATION_RELEASE ${CMAKE_SOURCE_DIR}/lib/libfoo.a)\n" + APP,
    )

    assert f"  libs = {(project / 'lib/libfoo.a').as_posix()}\n" in ninja


def test_imported_library_location_is_replaced(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ninja = _configure(
        project,
        "add_library(foo STATIC IMPORTED GLOBAL)\n"
        "set_target_properties(foo PROPERTIES IMPORTED_LOCATION /old/libfoo.a)\n"
        "set_target_properties(foo PROPERTIES"
        " IMPORTED_LOCATION ${CMAKE_SOURCE_DIR}/lib/libfoo.a)\n"
        "get_target_property(value foo IMPORTED_LOCATION)\n"
        'message("${value}")\n' + APP,
    )

    library = (project / "lib/libfoo.a").as_posix()
    assert capsys.readouterr().out.splitlines() == [library]
    assert f"  libs = {library}\n" in ninja
    assert "/old/libfoo.a" not in ninja


def test_imported_library_alias(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ninja = _configure(
        project,
        FOO + "add_library(Ext::foo ALIAS foo)\n"
        "get_target_property(value Ext::foo ALIASED_TARGET)\n"
        'message("${value}")\n'
        "add_executable(app main.c)\n"
        "target_link_libraries(app PRIVATE Ext::foo)\n",
    )

    assert capsys.readouterr().out.splitlines() == ["foo"]
    assert f"  libs = {(project / 'lib/libfoo.a').as_posix()}\n" in ninja


def test_imported_library_built_by_custom_command(project: Path) -> None:
    """What links it waits for the command that makes its file, and for the
    targets it depends on."""
    ninja = _configure(
        project,
        "set(lib ${CMAKE_CURRENT_BINARY_DIR}/ext/libgen.a)\n"
        "add_custom_command(OUTPUT ${lib} COMMAND ${CMAKE_COMMAND} -E touch ${lib})\n"
        "add_custom_target(build_gen DEPENDS ${lib})\n"
        "add_library(gen STATIC IMPORTED GLOBAL)\n"
        "set_target_properties(gen PROPERTIES IMPORTED_LOCATION ${lib})\n"
        "add_dependencies(gen build_gen)\n"
        "add_executable(app main.c)\n"
        "target_link_libraries(app PRIVATE gen)\n"
        # Like in CMake, depending on it is depending on what it depends on.
        "add_custom_target(other COMMAND ${CMAKE_COMMAND} -E true)\n"
        "add_dependencies(other gen)\n",
    )

    assert (
        "build $builddir/CMakeFiles/gen.order: phony || build_gen\n" in ninja
    )
    assert (
        "build $builddir/CMakeFiles/app.order: phony || $builddir/CMakeFiles/gen.order\n"
        in ninja
    )
    assert _edge(ninja, APP_FILE) == (
        f"build {APP_FILE}: link $builddir/app_main.o | $builddir/ext/libgen.a"
        " || $builddir/CMakeFiles/app.order\n"
        f"  libs = {(project / 'build/ext/libgen.a').as_posix()}"
    )
    assert _edge(ninja, "$builddir/CMakeFiles/other").splitlines()[0] == (
        "build $builddir/CMakeFiles/other: custom_command || build_gen"
    )


def test_imported_library_file_that_is_missing(project: Path) -> None:
    """A file that isn't there and that nothing makes is linked, but isn't a
    dependency: Ninja wouldn't build without it, while the linker may find
    it, e.g. in the SDK on macOS."""
    ninja = _configure(
        project,
        "add_library(foo SHARED IMPORTED)\n"
        "set_target_properties(foo PROPERTIES IMPORTED_LOCATION /usr/lib/libmissing.so)\n"
        + APP,
    )

    assert _edge(ninja, APP_FILE) == (
        f"build {APP_FILE}: link $builddir/app_main.o\n"
        "  libs = /usr/lib/libmissing.so"
    )


def test_imported_library_import_library(project: Path) -> None:
    """Like in CMake, the import library of a shared library is what's linked."""
    ninja = _configure(
        project,
        "add_library(foo SHARED IMPORTED)\n"
        "set_target_properties(foo PROPERTIES"
        " IMPORTED_LOCATION /opt/bin/foo.dll IMPORTED_IMPLIB /opt/lib/foo.lib)\n" + APP,
    )

    assert "  libs = /opt/lib/foo.lib\n" in ninja
    assert "foo.dll" not in ninja
    assert "-rpath" not in ninja


@pytest.mark.skipif(platform.system() != "Darwin", reason="frameworks are of macOS")
def test_imported_library_framework(project: Path) -> None:
    ninja = _configure(
        project,
        "add_library(foo SHARED IMPORTED)\n"
        "set_target_properties(foo PROPERTIES"
        " IMPORTED_LOCATION /opt/Frameworks/Foo.framework/Foo)\n" + APP,
    )

    assert "  libs = -F/opt/Frameworks -framework Foo\n" in ninja


def test_imported_library_generator_expressions(project: Path) -> None:
    ninja = _configure(
        project,
        FOO + "add_custom_target(show COMMAND ${CMAKE_COMMAND} -E echo"
        " $<TARGET_FILE:foo> $<TARGET_LINKER_FILE:foo> $<TARGET_FILE_DIR:foo>"
        " $<TARGET_FILE_NAME:foo> $<TARGET_FILE_BASE_NAME:foo>"
        " $<TARGET_PROPERTY:foo,TYPE>)\n",
    )

    directory = (project / "lib").as_posix()
    assert (
        f" -E echo {directory}/libfoo.a {directory}/libfoo.a {directory}"
        " libfoo.a foo STATIC_LIBRARY"
        # Like the other commands, it runs in the binary directory: on Windows,
        # cmd.exe /C "..." runs the cd and it together.
        + ('"' if platform.system() == "Windows" else "")
        + "\n"
    ) in _edge(ninja, "$builddir/CMakeFiles/show")


def test_imported_library_link_language(project: Path) -> None:
    """Like in CMake, IMPORTED_LINK_INTERFACE_LANGUAGES names the languages
    that it needs the runtime of."""
    ninja = _configure(
        project,
        FOO + "set_target_properties(foo PROPERTIES"
        " IMPORTED_LINK_INTERFACE_LANGUAGES_RELEASE CXX)\n" + APP,
        variables={"CMAKE_BUILD_TYPE": "Release"},
    )

    assert _edge(ninja, APP_FILE).startswith(f"build {APP_FILE}: link_cxx ")


def test_imported_object_library(project: Path) -> None:
    """The objects of an imported object library are its IMPORTED_OBJECTS."""
    ninja = _configure(
        project,
        "add_library(objects OBJECT IMPORTED)\n"
        "set_property(TARGET objects PROPERTY"
        " IMPORTED_OBJECTS ${CMAKE_SOURCE_DIR}/lib/a.o)\n"
        "add_executable(linked main.c)\n"
        "target_link_libraries(linked PRIVATE objects)\n"
        "add_executable(sources main.c $<TARGET_OBJECTS:objects>)\n",
    )

    obj = _node(project / "lib/a.o")
    for name in ("linked", "sources"):
        assert _edge(ninja, f"$builddir/{name}{EXE_EXT}") == (
            f"build $builddir/{name}{EXE_EXT}: link $builddir/{name}_main.o {obj}"
        )


def test_imported_interface_library_libname(project: Path) -> None:
    """Like in CMake, the IMPORTED_LIBNAME of an imported interface library
    is linked by its name: a library of the platform, like the opengl32 of
    FindOpenGL's OpenGL::GL on Windows. It can be set per configuration."""
    ninja = _configure(
        project,
        "add_library(GL INTERFACE IMPORTED)\n"
        "set_target_properties(GL PROPERTIES IMPORTED_LIBNAME opengl32)\n"
        "add_library(GLU INTERFACE IMPORTED)\n"
        "set_target_properties(GLU PROPERTIES IMPORTED_LIBNAME glu32"
        " IMPORTED_LIBNAME_DEBUG glu32d INTERFACE_LINK_LIBRARIES GL)\n"
        "add_library(none INTERFACE IMPORTED)\n"
        "add_executable(app main.c)\n"
        "target_link_libraries(app PRIVATE GLU none)\n"
        "add_library(mid STATIC main.c)\n"
        "target_link_libraries(mid PUBLIC GL)\n"
        "add_executable(indirect main.c)\n"
        "target_link_libraries(indirect PRIVATE mid)\n",
        variables={"CMAKE_BUILD_TYPE": "Debug"},
    )

    assert "  libs = -lglu32d -lopengl32\n" in _edge(ninja, APP_FILE) + "\n"
    assert "  libs = -lopengl32\n" in (
        _edge(ninja, f"$builddir/indirect{EXE_EXT}") + "\n"
    )


def test_imported_library_without_location(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """CMake doesn't generate when a library that's linked has no location."""
    cmake = (
        "add_library(foo STATIC IMPORTED GLOBAL)\n"
        + APP
        + "add_executable(other main.c)\n"
        "target_link_libraries(other PRIVATE foo)\n"
        "add_custom_target(show COMMAND ${CMAKE_COMMAND} -E echo $<TARGET_FILE:foo>)\n"
    )
    message = 'IMPORTED_LOCATION not set for imported target "foo".'

    ninja = _configure(project, cmake, strict=False, quiet=False)
    # Once for the library, although two targets link it
    assert capsys.readouterr().err.splitlines() == [
        f"CMakeLists.txt:8: warning: generator expression $<TARGET_FILE:foo>: {message}",
        f"CMakeLists.txt:3: warning: {message}",
    ]
    assert _edge(ninja, APP_FILE) == f"build {APP_FILE}: link $builddir/app_main.o"

    with pytest.raises(SystemExit):
        _configure(project, cmake)
    assert (
        f"CMakeLists.txt:8: error: generator expression $<TARGET_FILE:foo>: {message}\n"
        == capsys.readouterr().err
    )
    # Not only for the generator expression
    with pytest.raises(SystemExit):
        _configure(project, cmake.rpartition("add_custom_target")[0])
    assert capsys.readouterr().err == f"CMakeLists.txt:3: error: {message}\n"


def test_imported_library_that_is_never_linked_needs_no_location(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _configure(project, "add_library(foo STATIC IMPORTED GLOBAL)\n", quiet=False)

    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "existing",
    [
        "add_library(foo STATIC IMPORTED GLOBAL)",
        "add_library(foo STATIC main.c)",
        "add_executable(foo main.c)",
        "add_custom_target(foo)",
    ],
)
def test_imported_library_name_is_taken(
    project: Path, capsys: pytest.CaptureFixture[str], existing: str
) -> None:
    """Like in CMake, the name of a target that's known everywhere can't be
    the one of an imported library as well."""
    cmake = f"{existing}\nadd_library(foo SHARED IMPORTED)\n"
    message = (
        'add_library cannot create imported target "foo" because another'
        " target with the same name already exists."
    )

    _configure(project, cmake, strict=False, quiet=False)
    assert capsys.readouterr().err == f"CMakeLists.txt:4: warning: {message}\n"

    with pytest.raises(SystemExit):
        _configure(project, cmake)
    assert capsys.readouterr().err == f"CMakeLists.txt:4: error: {message}\n"


def test_imported_library_created_again(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """One that isn't GLOBAL is only visible in its directory in CMake, so
    another directory may create it again, e.g. with find_package(). In cja
    it's the same library everywhere."""
    for directory in ("a", "b"):
        (project / directory).mkdir()
        (project / directory / "CMakeLists.txt").write_text(
            "add_library(foo STATIC IMPORTED)\n"
            "set_target_properties(foo PROPERTIES"
            " IMPORTED_LOCATION ${CMAKE_SOURCE_DIR}/lib/libfoo.a)\n"
        )
    ninja = _configure(
        project, "add_subdirectory(a)\nadd_subdirectory(b)\n" + APP, quiet=False
    )

    assert capsys.readouterr().err == ""
    assert f"  libs = {(project / 'lib/libfoo.a').as_posix()}\n" in ninja


def test_imported_library_linked_by_imported_target_of_flags(project: Path) -> None:
    """An imported target that only carries flags, e.g. of pkg-config, links
    an imported library as a target, not with -l."""
    ctx = BuildContext(source_dir=project, build_dir=project / "build")
    ctx.imported_targets["PkgConfig::pkg"] = ImportedTarget(libs="-lpkg")
    library = (project / "lib/libfoo.a").as_posix()
    commands = [
        Command("add_library", ["foo", "STATIC", "IMPORTED", "GLOBAL"]),
        Command("set_target_properties", ["foo", "PROPERTIES", "IMPORTED_LOCATION", library]),
        Command("target_link_libraries", ["PkgConfig::pkg", "INTERFACE", "foo"]),
        Command("add_executable", ["app", "main.c"]),
        Command("target_link_libraries", ["app", "PRIVATE", "PkgConfig::pkg"]),
    ]
    process_commands(commands, ctx, strict=True)
    generate_ninja(ctx, project / "build.ninja", "build", strict=True)

    ninja = re.sub(r" *\$\n *", " ", (project / "build.ninja").read_text())
    assert f"  libs = -lpkg {library}\n" in ninja
