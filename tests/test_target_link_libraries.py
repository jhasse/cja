"""Tests for target_link_libraries edge cases."""

import platform
import re
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

from cja import generator
from cja.generator import BuildContext, configure, generate_ninja, process_commands
from cja.parser import Command, parse

EXE_EXT = ".exe" if platform.system() == "Windows" else ""
LIB_EXT = ".lib" if platform.system() == "Windows" else ".a"


def test_target_link_libraries_skips_empty_argument() -> None:
    """Empty library arguments should be ignored."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="add_executable", args=["myapp", "main.c"], line=1),
        Command(
            name="target_link_libraries", args=["myapp", "PRIVATE", "", "m"], line=2
        ),
    ]
    process_commands(commands, ctx, strict=True)

    exe = ctx.get_executable("myapp")
    assert exe is not None
    assert exe.link_libraries == ["m"]


def test_target_link_libraries_link_public_keyword() -> None:
    """Legacy LINK_PUBLIC should be treated like PUBLIC, not a library name."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="add_library", args=["mylib", "SHARED", "lib.c"], line=1),
        Command(
            name="target_link_libraries",
            args=["mylib", "LINK_PUBLIC", "m", "dl"],
            line=2,
        ),
    ]
    process_commands(commands, ctx, strict=True)

    lib = ctx.get_library("mylib")
    assert lib is not None
    assert lib.link_libraries == ["m", "dl"]
    assert "LINK_PUBLIC" not in lib.link_libraries


def test_add_library_empty_target_name_fails() -> None:
    """add_library() should fail for empty target names."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="add_library", args=["", "STATIC", "lib.c"], line=1),
    ]

    with pytest.raises(SystemExit) as exc_info:
        process_commands(commands, ctx, strict=True)
    assert exc_info.value.code == 1


def test_target_link_libraries_versioned_names_get_dash_l(tmp_path: Path) -> None:
    """Library names with version-style dots (e.g. from pkg-config) should get -l prefix."""
    src = tmp_path / "main.c"
    src.write_text("int main() { return 0; }\n")
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    commands = [
        Command(name="add_executable", args=["app", "main.c"], line=1),
        Command(
            name="target_link_libraries",
            args=["app", "PRIVATE", "webkit2gtk-4.1", "glib-2.0", "pangocairo-1.0"],
            line=2,
        ),
    ]
    process_commands(commands, ctx)

    ninja_file = tmp_path / "build.ninja"
    generate_ninja(ctx, ninja_file, "build")
    content = ninja_file.read_text()
    assert "-lwebkit2gtk-4.1" in content
    assert "-lglib-2.0" in content
    assert "-lpangocairo-1.0" in content


def test_target_link_libraries_flag_strings_not_quoted(tmp_path: Path) -> None:
    """pkg-config results like PNG_LIBRARIES ("-L<dir> -lpng16") hold several
    flags and must reach the linker as separate arguments, while a library path
    with spaces stays one quoted argument."""
    (tmp_path / "main.c").write_text("int main() { return 0; }\n")
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    commands = [
        Command(name="add_executable", args=["app", "main.c"], line=1),
        Command(
            name="target_link_libraries",
            args=[
                "app",
                "PRIVATE",
                "-L/opt/png/lib -lpng16",
                "/opt/my libs/libfoo.a",
            ],
            line=2,
        ),
    ]
    process_commands(commands, ctx)

    ninja_file = tmp_path / "build.ninja"
    generate_ninja(ctx, ninja_file, "build")
    content = re.sub(r"\$\n\s*", "", ninja_file.read_text())
    libs = next(line for line in content.splitlines() if line.strip().startswith("libs ="))
    assert " -L/opt/png/lib -lpng16" in libs
    quote = '"' if platform.system() == "Windows" else "'"
    assert f"{quote}/opt/my libs/libfoo.a{quote}" in libs


def test_target_link_libraries_genex_false_branch_omitted(tmp_path: Path) -> None:
    """False compiler/version genex branch should not add link libraries."""
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    ctx.variables["CMAKE_CXX_COMPILER_ID"] = "GNU"
    ctx.variables["CMAKE_CXX_COMPILER_VERSION"] = "11.2.0"
    genex = "$<$<AND:$<CXX_COMPILER_ID:GNU>,$<VERSION_LESS:$<CXX_COMPILER_VERSION>,9.0>>:stdc++fs>"
    commands = [
        Command(name="add_executable", args=["app", "main.cpp"], line=1),
        Command(name="target_link_libraries", args=["app", "PRIVATE", genex], line=2),
    ]
    process_commands(commands, ctx)

    ninja_file = tmp_path / "build.ninja"
    generate_ninja(ctx, ninja_file, "build")
    content = ninja_file.read_text()
    assert "stdc++fs" not in content


@pytest.mark.parametrize(
    ("system_name", "linked"), [("Darwin", True), ("iOS", True), ("Linux", False)]
)
def test_target_link_libraries_platform_id_genex(
    tmp_path: Path, system_name: str, linked: bool
) -> None:
    """What $<PLATFORM_ID:...> guards is only linked on these platforms."""
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    ctx.variables["CMAKE_SYSTEM_NAME"] = system_name
    genex = "$<$<PLATFORM_ID:Darwin,iOS>:-Wl,-framework,CoreFoundation>"
    commands = [
        Command(name="add_library", args=["mylib", "STATIC", "lib.c"], line=1),
        Command(name="target_link_libraries", args=["mylib", "PUBLIC", genex], line=2),
        Command(name="add_executable", args=["app", "main.c"], line=3),
        Command(name="target_link_libraries", args=["app", "PRIVATE", "mylib"], line=4),
    ]
    process_commands(commands, ctx, strict=True)

    ninja_file = tmp_path / "build.ninja"
    generate_ninja(ctx, ninja_file, "build")
    content = ninja_file.read_text()
    assert ("-Wl,-framework,CoreFoundation" in content) == linked


def test_alias_to_shared_library_is_linked_by_output(tmp_path: Path) -> None:
    """Alias to SHARED library should resolve to the generated library output."""
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    commands = [
        Command(name="add_library", args=["core", "SHARED", "core.cpp"], line=1),
        Command(name="add_library", args=["Pkg::core", "ALIAS", "core"], line=2),
        Command(name="add_executable", args=["app", "main.cpp"], line=3),
        Command(
            name="target_link_libraries", args=["app", "PRIVATE", "Pkg::core"], line=4
        ),
    ]
    process_commands(commands, ctx)

    ninja_file = tmp_path / "build.ninja"
    generate_ninja(ctx, ninja_file, "build")
    content = ninja_file.read_text()

    assert "-lPkg::core" not in content
    ext = (
        ".dll"
        if platform.system() == "Windows"
        else ".dylib"
        if platform.system() == "Darwin"
        else ".so"
    )
    assert f"$builddir/libcore{ext}" in content
    if platform.system() != "Windows":
        assert "-fPIC" in content


def test_shared_library_compiles_with_fpic(tmp_path: Path) -> None:
    """SHARED libraries should compile objects with -fPIC on non-Windows."""
    (tmp_path / "lib.cpp").write_text("int x() { return 1; }\n")
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    ctx.variables["WIN32"] = "FALSE"
    process_commands(
        [Command(name="add_library", args=["mylib", "SHARED", "lib.cpp"], line=1)],
        ctx,
    )
    ninja_file = tmp_path / "build.ninja"
    generate_ninja(ctx, ninja_file, "build")
    assert "-fPIC" in ninja_file.read_text()


def test_alias_propagates_public_include_directories(tmp_path: Path) -> None:
    """Public include dirs should propagate through an alias with a link chain.

    Mimics the Catch2 pattern: Base has PUBLIC includes, Wrapper links Base
    publicly, alias is created for Wrapper before the link, app links the alias.
    """
    inc = tmp_path / "include"
    inc.mkdir()
    (tmp_path / "base.cpp").write_text("int f() { return 0; }\n")
    (tmp_path / "wrapper.cpp").write_text("int g() { return 0; }\n")
    (tmp_path / "main.cpp").write_text("int main() { return 0; }\n")
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    commands = [
        Command(name="add_library", args=["Base", "STATIC", "base.cpp"], line=1),
        Command(
            name="target_include_directories",
            args=["Base", "PUBLIC", str(inc)],
            line=2,
        ),
        Command(name="add_library", args=["Wrapper", "STATIC", "wrapper.cpp"], line=3),
        # Alias created BEFORE target_link_libraries on the original.
        Command(name="add_library", args=["Pkg::Wrapper", "ALIAS", "Wrapper"], line=4),
        Command(
            name="target_link_libraries",
            args=["Wrapper", "PUBLIC", "Base"],
            line=5,
        ),
        Command(name="add_executable", args=["app", "main.cpp"], line=6),
        Command(
            name="target_link_libraries",
            args=["app", "PRIVATE", "Pkg::Wrapper"],
            line=7,
        ),
    ]
    process_commands(commands, ctx, strict=True)

    ninja_file = tmp_path / "build.ninja"
    generate_ninja(ctx, ninja_file, "build")
    content = ninja_file.read_text()
    # The include must appear on the app source, not just on Base's own source.
    app_line_idx = content.index("app_main.o: cxx main.cpp")
    rest = content[app_line_idx:]
    block = rest.split("\n\n")[0]
    assert "-Iinclude" in block


def _app_link_inputs(content: str) -> list[str]:
    statement = next(
        stmt
        for stmt in content.replace("$\n    ", "").split("\nbuild ")
        if stmt.startswith(f"$builddir/app{EXE_EXT}:")
    )
    return statement.splitlines()[0].split()[2:]


def test_static_library_linked_before_its_dependencies(tmp_path: Path) -> None:
    """A static library precedes the libraries it depends on, even via an INTERFACE group."""
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    commands = [
        Command(name="add_library", args=["core", "STATIC", "core.c"], line=1),
        Command(name="add_library", args=["debugger", "STATIC", "debugger.c"], line=2),
        Command(
            name="target_link_libraries", args=["debugger", "PUBLIC", "core"], line=3
        ),
        Command(name="add_library", args=["all", "INTERFACE"], line=4),
        Command(
            name="target_link_libraries",
            args=["all", "INTERFACE", "core", "debugger"],
            line=5,
        ),
        Command(name="add_library", args=["Proj::All", "ALIAS", "all"], line=6),
        Command(name="add_executable", args=["app", "main.c"], line=7),
        Command(
            name="target_link_libraries", args=["app", "PRIVATE", "Proj::All"], line=8
        ),
    ]
    process_commands(commands, ctx)
    generate_ninja(ctx, tmp_path / "build.ninja", "build")

    assert _app_link_inputs((tmp_path / "build.ninja").read_text()) == [
        "$builddir/app_main.o",
        f"$builddir/libdebugger{LIB_EXT}",
        f"$builddir/libcore{LIB_EXT}",
    ]


def test_circular_static_libraries_are_repeated(tmp_path: Path) -> None:
    """Static libraries that depend on each other are listed twice, like in CMake."""
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    commands = [
        Command(name="add_library", args=["a", "STATIC", "a.c"], line=1),
        Command(name="add_library", args=["b", "STATIC", "b.c"], line=2),
        Command(name="target_link_libraries", args=["a", "PRIVATE", "b"], line=3),
        Command(name="target_link_libraries", args=["b", "PRIVATE", "a"], line=4),
        Command(name="add_executable", args=["app", "main.c"], line=5),
        Command(name="target_link_libraries", args=["app", "PRIVATE", "a", "m"], line=6),
    ]
    process_commands(commands, ctx)
    generate_ninja(ctx, tmp_path / "build.ninja", "build")

    content = (tmp_path / "build.ninja").read_text()
    assert _app_link_inputs(content) == [
        "$builddir/app_main.o",
        f"$builddir/liba{LIB_EXT}",
        f"$builddir/libb{LIB_EXT}",
        f"$builddir/liba{LIB_EXT}",
        f"$builddir/libb{LIB_EXT}",
    ]
    assert "-lm" in content


def test_shared_library_links_its_libraries(tmp_path: Path) -> None:
    """A SHARED library links its own libraries, also ones defined after it."""
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    commands = [
        Command(name="add_library", args=["core", "SHARED", "core.cpp"], line=1),
        Command(
            name="target_link_libraries",
            args=["core", "PRIVATE", "m", "helper"],
            line=2,
        ),
        Command(name="add_library", args=["helper", "STATIC", "helper.cpp"], line=3),
    ]
    process_commands(commands, ctx)

    ninja_file = tmp_path / "build.ninja"
    generate_ninja(ctx, ninja_file, "build")
    content = re.sub(r" \$\n +", " ", ninja_file.read_text())

    edge = re.search(
        r"^build \$builddir/\w*core\.\w+: solink_cxx (.*)\n((?:  .*\n)*)",
        content,
        re.MULTILINE,
    )
    assert edge is not None
    assert f"$builddir/libhelper{LIB_EXT}" in edge.group(1).split()
    assert "-lm" in edge.group(2)


@pytest.mark.skipif(platform.system() != "Linux", reason="ELF soname and RPATH")
def test_shared_library_soname_and_rpath(tmp_path: Path) -> None:
    """Like CMake, shared libraries get a soname and their users an RPATH, so
    that executables linking them run from any working directory."""
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    commands = [
        Command(name="add_library", args=["core", "SHARED", "core.cpp"], line=1),
        Command(name="add_executable", args=["app", "main.cpp"], line=2),
        Command(name="target_link_libraries", args=["app", "PRIVATE", "core"], line=3),
    ]
    process_commands(commands, ctx)

    ninja_file = tmp_path / "build.ninja"
    generate_ninja(ctx, ninja_file, "build")
    content = re.sub(r" \$\n +", " ", ninja_file.read_text())

    assert "-Wl,-soname,libcore.so" in content
    assert f"-Wl,-rpath,{(tmp_path / 'build').as_posix()}" in content


def _write_libraries_in_two_directories(source_dir: Path) -> None:
    (source_dir / "sub").mkdir(parents=True)
    (source_dir / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.16)\n"
        "project(rpath C)\n"
        "add_library(one SHARED one.c)\n"
        "add_subdirectory(sub)\n"
        "add_library(three SHARED three.c)\n"
        "add_library(user SHARED user.c)\n"
        "target_link_libraries(user PRIVATE one two)\n"
        "add_executable(app main.c)\n"
        "target_link_libraries(app PRIVATE one two three user)\n"
    )
    (source_dir / "sub" / "CMakeLists.txt").write_text(
        "add_library(two SHARED two.c)\n"
    )
    (source_dir / "one.c").write_text("int one(void) { return 1; }\n")
    (source_dir / "sub" / "two.c").write_text("int two(void) { return 2; }\n")
    (source_dir / "three.c").write_text("int three(void) { return 3; }\n")
    (source_dir / "user.c").write_text(
        "int one(void);\nint two(void);\n"
        "int user(void) { return one() + two(); }\n"
    )
    (source_dir / "main.c").write_text(
        "int one(void);\nint two(void);\nint three(void);\nint user(void);\n"
        "int main(void) { return one() + two() + three() + user() - 9; }\n"
    )


def _rpath_flags(source_dir: Path, target: str) -> list[str]:
    """The -rpath flags a target of the project above is linked with."""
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
    flags = shlex.split(libs.group(1)) if libs else []
    return [flag for flag in flags if flag.startswith("-Wl,-rpath,")]


@pytest.mark.parametrize("system", ["Linux", "Darwin", "Windows"])
def test_rpath_of_shared_libraries_in_several_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, system: str
) -> None:
    """Like in CMake, each directory is an -rpath of its own on macOS, where a
    path with a colon is one directory, and they're one list for ELF."""
    monkeypatch.setattr(generator.platform, "system", lambda: system)
    _write_libraries_in_two_directories(tmp_path)

    build = (tmp_path / "build").as_posix()
    expected = {
        "Linux": [f"-Wl,-rpath,{build}:{build}/sub"],
        "Darwin": [f"-Wl,-rpath,{build}", f"-Wl,-rpath,{build}/sub"],
        "Windows": [],
    }[system]
    assert _rpath_flags(tmp_path, "app") == expected
    assert _rpath_flags(tmp_path, "user") == expected


def test_rpath_of_a_directory_with_a_space(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each of the flags is quoted."""
    monkeypatch.setattr(generator.platform, "system", lambda: "Darwin")
    source_dir = tmp_path / "with space"
    _write_libraries_in_two_directories(source_dir)

    build = (source_dir / "build").as_posix()
    assert _rpath_flags(source_dir, "app") == [
        f"-Wl,-rpath,{build}",
        f"-Wl,-rpath,{build}/sub",
    ]


@pytest.mark.skipif(platform.system() == "Windows", reason="there is no RPATH")
@pytest.mark.skipif(shutil.which("ninja") is None, reason="ninja is not installed")
def test_program_finds_shared_libraries_of_several_directories(
    tmp_path: Path,
) -> None:
    """The program runs from any working directory."""
    source_dir = tmp_path / "src"
    _write_libraries_in_two_directories(source_dir)

    configure(source_dir, "build", strict=True, quiet=True)
    subprocess.run(["ninja", "build/app"], cwd=source_dir, check=True)
    subprocess.run([str(source_dir / "build" / "app")], cwd=tmp_path, check=True)


def test_target_link_libraries_link_library_framework(tmp_path: Path) -> None:
    """$<LINK_LIBRARY:FRAMEWORK,...> is linked with -framework, not -l."""
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    commands = [
        Command(name="add_library", args=["mylib", "STATIC", "lib.c"], line=1),
        Command(
            name="target_link_libraries",
            args=[
                "mylib",
                "PRIVATE",
                "$<LINK_LIBRARY:FRAMEWORK,Cocoa>",
                "$<LINK_LIBRARY:WEAK_FRAMEWORK,CoreHaptics>",
            ],
            line=2,
        ),
        Command(name="add_executable", args=["app", "main.c"], line=3),
        Command(name="target_link_libraries", args=["app", "PRIVATE", "mylib"], line=4),
    ]
    process_commands(commands, ctx, strict=True)

    ninja_file = tmp_path / "build.ninja"
    generate_ninja(ctx, ninja_file, "build")
    content = re.sub(r"\$\n\s*", "", ninja_file.read_text())
    libs = next(line for line in content.splitlines() if line.strip().startswith("libs ="))
    assert libs.endswith(" -framework Cocoa -Wl,-weak_framework,CoreHaptics")
