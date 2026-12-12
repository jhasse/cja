"""Tests for target_compile_features command."""

from pathlib import Path

import pytest

from cja.generator import (
    BuildContext,
    compile_feature_to_flag,
    generate_ninja,
    process_commands,
    target_std_flags,
)
from cja.parser import Command


def test_compile_feature_to_flag_cxx_std() -> None:
    """Test translating cxx_std_XX to compiler flags."""
    assert compile_feature_to_flag("cxx_std_11") == "-std=c++11"
    assert compile_feature_to_flag("cxx_std_14") == "-std=c++14"
    assert compile_feature_to_flag("cxx_std_17") == "-std=c++17"
    assert compile_feature_to_flag("cxx_std_20") == "-std=c++20"
    assert compile_feature_to_flag("cxx_std_23") == "-std=c++23"


def test_compile_feature_to_flag_c_std() -> None:
    """Test translating c_std_XX to compiler flags."""
    assert compile_feature_to_flag("c_std_99") == "-std=gnu99"
    assert compile_feature_to_flag("c_std_11") == "-std=gnu11"
    assert compile_feature_to_flag("c_std_17") == "-std=gnu17"


def test_compile_feature_to_flag_c_extensions() -> None:
    """C_EXTENSIONS decides between -std=gnuXX and -std=cXX, like in CMake."""
    assert compile_feature_to_flag("c_std_17", {"C_EXTENSIONS": "ON"}) == "-std=gnu17"
    assert compile_feature_to_flag("c_std_17", {"C_EXTENSIONS": "OFF"}) == "-std=c17"


def test_compile_feature_to_flag_unknown() -> None:
    """Test unknown features return None."""
    assert compile_feature_to_flag("unknown_feature") is None


def test_compile_feature_doesnt_lower_default_standard() -> None:
    """Like in CMake, a feature below the compiler's default standard keeps it."""
    variables = {"CMAKE_C_STANDARD_DEFAULT": "17", "CMAKE_CXX_STANDARD_DEFAULT": "20"}
    assert compile_feature_to_flag("c_std_99", {}, variables) == "-std=gnu17"
    assert compile_feature_to_flag("c_std_23", {}, variables) == "-std=gnu23"
    assert compile_feature_to_flag("cxx_std_11", {}, variables) == "-std=c++20"
    assert compile_feature_to_flag("cxx_std_23", {}, variables) == "-std=c++23"
    # A <LANG>_STANDARD replaces the default as the starting point.
    assert (
        compile_feature_to_flag("c_std_11", {"C_STANDARD": "99"}, variables)
        == "-std=gnu11"
    )



def test_extensions_off_without_standard() -> None:
    """Like in CMake, <LANG>_EXTENSIONS OFF alone selects the default standard."""
    variables = {"CMAKE_C_STANDARD_DEFAULT": "17", "CMAKE_CXX_STANDARD_DEFAULT": "20"}
    assert target_std_flags({"C_EXTENSIONS": "OFF"}, variables) == ["-std=c17"]
    assert target_std_flags({"CXX_EXTENSIONS": "OFF"}, variables) == ["-std=c++20"]
    assert target_std_flags({"C_EXTENSIONS": "ON"}, variables) == []
    assert target_std_flags({}, variables) == []

@pytest.mark.compiler_standard_default
def test_compile_feature_at_default_standard_adds_no_flag(tmp_path: Path) -> None:
    """Like in CMake, no -std flag is passed for the compiler's default standard."""
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "main.c").write_text("int main(void) { return 0; }\n")
    (source_dir / "CMakeLists.txt").write_text(
        "project(cstd LANGUAGES C)\n"
        "add_executable(app main.c)\n"
        "target_compile_features(app PRIVATE c_std_99)\n"
    )

    from cja.generator import configure

    ctx = configure(source_dir, "build")
    assert ctx.variables["CMAKE_C_STANDARD_DEFAULT"] in ("11", "17", "23")
    main_block = _c_compile_line((source_dir / "build.ninja").read_text(), "main.c")
    assert "-std=" not in main_block


def test_target_compile_features_executable() -> None:
    """Test target_compile_features on executable."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="add_executable", args=["myapp", "main.cpp"], line=1),
        Command(name="target_compile_features", args=["myapp", "PUBLIC", "cxx_std_17"], line=2),
    ]
    process_commands(commands, ctx)

    exe = ctx.get_executable("myapp")
    assert exe is not None
    assert "cxx_std_17" in exe.compile_features


def test_target_compile_features_library() -> None:
    """Test target_compile_features on library."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="add_library", args=["mylib", "lib.cpp"], line=1),
        Command(name="target_compile_features", args=["mylib", "PRIVATE", "cxx_std_20"], line=2),
    ]
    process_commands(commands, ctx)

    lib = ctx.get_library("mylib")
    assert lib is not None
    assert "cxx_std_20" in lib.compile_features


def test_target_compile_features_multiple() -> None:
    """Test target_compile_features with multiple features."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="add_executable", args=["myapp", "main.cpp"], line=1),
        Command(name="target_compile_features", args=["myapp", "PUBLIC", "cxx_std_17", "cxx_constexpr"], line=2),
    ]
    process_commands(commands, ctx)

    exe = ctx.get_executable("myapp")
    assert exe is not None
    assert "cxx_std_17" in exe.compile_features
    assert "cxx_constexpr" in exe.compile_features


def test_target_compile_features_public_propagates() -> None:
    """Test PUBLIC compile features propagate to linking executable."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="add_library", args=["mylib", "lib.cpp"], line=1),
        Command(name="target_compile_features", args=["mylib", "PUBLIC", "cxx_std_17"], line=2),
        Command(name="add_executable", args=["myapp", "main.cpp"], line=3),
        Command(name="target_link_libraries", args=["myapp", "mylib"], line=4),
    ]
    process_commands(commands, ctx)

    lib = ctx.get_library("mylib")
    assert lib is not None
    assert "cxx_std_17" in lib.public_compile_features
    assert "cxx_std_17" in lib.compile_features  # Library also compiles with it


def test_target_compile_features_private_does_not_propagate() -> None:
    """Test PRIVATE compile features do not propagate to linking executable."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="add_library", args=["mylib", "lib.cpp"], line=1),
        Command(name="target_compile_features", args=["mylib", "PRIVATE", "cxx_std_20"], line=2),
        Command(name="add_executable", args=["myapp", "main.cpp"], line=3),
        Command(name="target_link_libraries", args=["myapp", "mylib"], line=4),
    ]
    process_commands(commands, ctx)

    lib = ctx.get_library("mylib")
    assert lib is not None
    assert "cxx_std_20" in lib.compile_features
    assert "cxx_std_20" not in lib.public_compile_features


def test_cxx_std_not_applied_to_c_sources(tmp_path: Path) -> None:
    """Test cxx_std flags only apply to C++ sources."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="add_executable", args=["myapp", "main.c", "main.cpp"], line=1),
        Command(name="target_compile_features", args=["myapp", "PUBLIC", "cxx_std_20"], line=2),
    ]
    process_commands(commands, ctx)

    ninja_path = tmp_path / "build.ninja"
    generate_ninja(ctx, ninja_path, "build")
    lines = ninja_path.read_text().splitlines()

    c_line_idx = next(i for i, line in enumerate(lines) if " main.c" in line)
    c_line_block = "\n".join(lines[c_line_idx : c_line_idx + 2])
    assert "-std=c++20" not in c_line_block

    cxx_line_idx = next(i for i, line in enumerate(lines) if " main.cpp" in line)
    cxx_line_block = "\n".join(lines[cxx_line_idx : cxx_line_idx + 2])
    assert "-std=c++20" in cxx_line_block


def test_highest_inherited_cxx_std_wins(tmp_path: Path) -> None:
    """If multiple cxx_std flags are present, keep only the highest."""
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "main.cpp").write_text(
        "#include <iostream>\n"
        'static_assert(__cplusplus >= 202002L, "need c++20");\n'
        "int main() { std::cout << 1; }\n"
    )
    (source_dir / "lib.cpp").write_text("int f() { return 1; }\n")
    (source_dir / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.10)\n"
        "project(stdwin LANGUAGES CXX)\n"
        "add_library(mylib STATIC lib.cpp)\n"
        "target_compile_features(mylib PUBLIC cxx_std_11)\n"
        "add_executable(app main.cpp)\n"
        "target_compile_features(app PRIVATE cxx_std_20)\n"
        "target_link_libraries(app PRIVATE mylib)\n"
    )

    from cja.generator import configure

    configure(source_dir, "build")
    content = (source_dir / "build.ninja").read_text()
    assert "-std=c++20" in content
    assert "-std=c++20 -std=c++11" not in content


def test_cmake_cxx_standard_applies_to_new_targets(tmp_path: Path) -> None:
    """CMAKE_CXX_STANDARD should set the default C++ standard for new targets."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="set", args=["CMAKE_CXX_STANDARD", "17"], line=1),
        Command(name="add_executable", args=["myapp", "main.cpp"], line=2),
    ]
    process_commands(commands, ctx)

    ninja_path = tmp_path / "build.ninja"
    generate_ninja(ctx, ninja_path, "build")
    lines = ninja_path.read_text().splitlines()

    cxx_line_idx = next(i for i, line in enumerate(lines) if " main.cpp" in line)
    cxx_line_block = "\n".join(lines[cxx_line_idx : cxx_line_idx + 2])
    assert "-std=c++17" in cxx_line_block


def _c_compile_line(content: str, source: str) -> str:
    lines = content.splitlines()
    idx = next(i for i, line in enumerate(lines) if f" {source}" in line)
    return "\n".join(lines[idx : idx + 2])


def test_c_standard_target_property(tmp_path: Path) -> None:
    """C_STANDARD target property should add -std=gnuXX to C sources."""
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "main.c").write_text("int main(void) { return 0; }\n")
    (source_dir / "lib.c").write_text("int f(void) { return 1; }\n")
    (source_dir / "CMakeLists.txt").write_text(
        "project(cstd LANGUAGES C)\n"
        "add_library(mylib STATIC lib.c)\n"
        "set_property(TARGET mylib PROPERTY C_STANDARD 11)\n"
        "add_executable(app main.c)\n"
        "set_target_properties(app PROPERTIES C_STANDARD 99)\n"
        "target_link_libraries(app PRIVATE mylib)\n"
    )

    from cja.generator import configure

    configure(source_dir, "build")
    content = (source_dir / "build.ninja").read_text()
    main_block = _c_compile_line(content, "main.c")
    assert "-std=gnu99" in main_block
    assert "-std=gnu11" not in main_block
    lib_block = _c_compile_line(content, "lib.c")
    assert "-std=gnu11" in lib_block
    assert "-std=gnu99" not in lib_block


def test_c_standard_overrides_cmake_c_standard(tmp_path: Path) -> None:
    """C_STANDARD on a target replaces the CMAKE_C_STANDARD default, even if lower."""
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "main.c").write_text("int main(void) { return 0; }\n")
    (source_dir / "other.c").write_text("int main(void) { return 0; }\n")
    (source_dir / "CMakeLists.txt").write_text(
        "project(cstd LANGUAGES C)\n"
        "set(CMAKE_C_STANDARD 11)\n"
        "add_executable(app main.c)\n"
        "set_target_properties(app PROPERTIES C_STANDARD 99)\n"
        "add_executable(other other.c)\n"
        "get_target_property(OTHER_STD other C_STANDARD)\n"
    )

    from cja.generator import configure

    ctx = configure(source_dir, "build")
    assert ctx.variables["OTHER_STD"] == "11"
    content = (source_dir / "build.ninja").read_text()
    main_block = _c_compile_line(content, "main.c")
    assert "-std=gnu99" in main_block
    assert "-std=gnu11" not in main_block
    assert "-std=gnu11" in _c_compile_line(content, "other.c")


def test_c_standard_raised_by_compile_features(tmp_path: Path) -> None:
    """A higher c_std_XX compile feature wins over a lower C_STANDARD."""
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "main.c").write_text("int main(void) { return 0; }\n")
    (source_dir / "CMakeLists.txt").write_text(
        "project(cstd LANGUAGES C)\n"
        "add_executable(app main.c)\n"
        "set_target_properties(app PROPERTIES C_STANDARD 99)\n"
        "target_compile_features(app PRIVATE c_std_11)\n"
    )

    from cja.generator import configure

    configure(source_dir, "build")
    main_block = _c_compile_line((source_dir / "build.ninja").read_text(), "main.c")
    assert "-std=gnu11" in main_block
    assert "-std=gnu99" not in main_block


def test_c_extensions_off(tmp_path: Path) -> None:
    """C_EXTENSIONS OFF (or CMAKE_C_EXTENSIONS OFF) selects -std=cXX."""
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "main.c").write_text("int main(void) { return 0; }\n")
    (source_dir / "other.c").write_text("int main(void) { return 0; }\n")
    (source_dir / "CMakeLists.txt").write_text(
        "project(cstd LANGUAGES C)\n"
        "set(CMAKE_C_STANDARD 11)\n"
        "add_executable(app main.c)\n"
        "set_target_properties(app PROPERTIES C_EXTENSIONS OFF)\n"
        "set(CMAKE_C_EXTENSIONS OFF)\n"
        "add_executable(other other.c)\n"
        "target_compile_features(other PRIVATE c_std_17)\n"
    )

    from cja.generator import configure

    configure(source_dir, "build")
    content = (source_dir / "build.ninja").read_text()
    main_block = _c_compile_line(content, "main.c")
    assert "-std=c11" in main_block
    assert "-std=gnu11" not in main_block
    other_block = _c_compile_line(content, "other.c")
    assert "-std=c17" in other_block
    assert "-std=c11" not in other_block


def _flags_for_source(content: str, source: str) -> str:
    """Return the build edge for ``source`` plus its indented variables."""
    lines = content.splitlines()
    idx = next(i for i, line in enumerate(lines) if line.endswith(f" {source}"))
    block = [lines[idx]]
    for line in lines[idx + 1 :]:
        if not line.startswith("  "):
            break
        block.append(line)
    return "\n".join(block)


def test_imported_target_interface_compile_features(tmp_path: Path) -> None:
    """INTERFACE_COMPILE_FEATURES of imported targets apply to consumers, also
    through INTERFACE_LINK_LIBRARIES (like GTest::gtest_main -> GTest::gtest)."""
    (tmp_path / "lib.cpp").write_text("int f() { return 1; }\n")
    (tmp_path / "main.cpp").write_text("int main() { return 0; }\n")
    (tmp_path / "other.cpp").write_text("int main() { return 0; }\n")
    (tmp_path / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.10)\n"
        "project(importedfeatures LANGUAGES CXX)\n"
        "add_library(Foo::base STATIC IMPORTED)\n"
        "set_target_properties(Foo::base PROPERTIES\n"
        "  IMPORTED_LOCATION /opt/foo/lib/libbase.a\n"
        "  INTERFACE_COMPILE_FEATURES cxx_std_17)\n"
        "add_library(Foo::main STATIC IMPORTED)\n"
        "set_target_properties(Foo::main PROPERTIES\n"
        "  IMPORTED_LOCATION /opt/foo/lib/libmain.a\n"
        "  INTERFACE_LINK_LIBRARIES Foo::base)\n"
        "add_library(Bar::bar INTERFACE IMPORTED)\n"
        "set_property(TARGET Bar::bar PROPERTY INTERFACE_COMPILE_FEATURES cxx_std_20)\n"
        "add_library(mylib STATIC lib.cpp)\n"
        "target_link_libraries(mylib PRIVATE Foo::main)\n"
        "add_executable(app main.cpp)\n"
        "target_link_libraries(app PRIVATE Foo::main)\n"
        "add_executable(other other.cpp)\n"
        "target_link_libraries(other PRIVATE Bar::bar)\n"
    )

    from cja.generator import configure

    configure(tmp_path, "build")
    content = (tmp_path / "build.ninja").read_text()
    assert "-std=c++17" in _flags_for_source(content, "lib.cpp")
    assert "-std=c++17" in _flags_for_source(content, "main.cpp")
    assert "-std=c++20" in _flags_for_source(content, "other.cpp")


def test_imported_target_compile_features_command() -> None:
    """target_compile_features on an imported target sets its interface."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="add_library", args=["Foo::foo", "UNKNOWN", "IMPORTED"], line=1),
        Command(
            name="target_compile_features",
            args=["Foo::foo", "INTERFACE", "cxx_std_17"],
            line=2,
        ),
    ]
    process_commands(commands, ctx)

    library = ctx.get_library("Foo::foo")
    assert library is not None
    assert library.public_compile_features == ["cxx_std_17"]
