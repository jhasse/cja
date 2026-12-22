"""Tests for CMAKE_C_COMPILER and CMAKE_CXX_COMPILER."""

import platform
from pathlib import Path

import pytest

from cja.generator import BuildContext, configure


def test_cmake_c_compiler(tmp_path: Path) -> None:
    """Test that CMAKE_C_COMPILER can be set via -D flag."""
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "CMakeLists.txt").write_text(
        "project(test_compiler)\nadd_executable(main main.c)"
    )
    (source_dir / "main.c").write_text("int main() { return 0; }")

    configure(source_dir, "build", variables={"CMAKE_C_COMPILER": "gcc"})

    ninja_file = source_dir / "build.ninja"
    content = ninja_file.read_text()

    # Check that the compiler variable is set to gcc
    assert "cc = gcc" in content


def test_cmake_cxx_compiler(tmp_path: Path) -> None:
    """Test that CMAKE_CXX_COMPILER can be set via -D flag."""
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "CMakeLists.txt").write_text(
        "project(test_compiler)\nadd_executable(main main.cpp)"
    )
    (source_dir / "main.cpp").write_text("int main() { return 0; }")

    configure(source_dir, "build", variables={"CMAKE_CXX_COMPILER": "g++"})

    ninja_file = source_dir / "build.ninja"
    content = ninja_file.read_text()

    # Check that the compiler variable is set to g++
    assert "cxx = g++" in content


def test_both_compilers(tmp_path: Path) -> None:
    """Test that both CMAKE_C_COMPILER and CMAKE_CXX_COMPILER can be set."""
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "CMakeLists.txt").write_text(
        "project(test_compiler)\n"
        "add_executable(main_c main.c)\n"
        "add_executable(main_cpp main.cpp)"
    )
    (source_dir / "main.c").write_text("int main() { return 0; }")
    (source_dir / "main.cpp").write_text("int main() { return 0; }")

    configure(
        source_dir,
        "build",
        variables={
            "CMAKE_C_COMPILER": "clang",
            "CMAKE_CXX_COMPILER": "clang++",
        },
    )

    ninja_file = source_dir / "build.ninja"
    content = ninja_file.read_text()

    # Check that both compiler variables are set correctly
    assert "cc = clang" in content
    assert "cxx = clang++" in content


def test_default_compilers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that default compilers are used when not specified."""
    monkeypatch.delenv("CC", raising=False)
    monkeypatch.delenv("CXX", raising=False)
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "CMakeLists.txt").write_text(
        "project(test_compiler)\nadd_executable(main main.c)"
    )
    (source_dir / "main.c").write_text("int main() { return 0; }")

    ctx = configure(source_dir, "build")

    ninja_file = source_dir / "build.ninja"
    content = ninja_file.read_text()

    # Check that default compilers are used
    if platform.system() == "Windows":
        assert "cc = clang" in content
        assert "cxx = clang++" in content
        assert ctx.variables["CMAKE_C_COMPILER"] == "clang"
        assert ctx.variables["CMAKE_CXX_COMPILER"] == "clang++"
        assert ctx.variables["CMAKE_C_COMPILER_ID"] == "Clang"
        assert ctx.variables["CMAKE_CXX_COMPILER_ID"] == "Clang"
    else:
        assert "cc = cc" in content
        assert "cxx = c++" in content
        assert ctx.variables["CMAKE_C_COMPILER"] == "cc"
        assert ctx.variables["CMAKE_CXX_COMPILER"] == "c++"
        assert ctx.variables["CMAKE_C_COMPILER_ID"] != "Unknown"
        assert ctx.variables["CMAKE_CXX_COMPILER_ID"] != "Unknown"


def test_compiler_id_variables(tmp_path: Path) -> None:
    """Test that CMAKE_<LANG>_COMPILER_ID variables are populated."""
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "CMakeLists.txt").write_text("project(test_compiler_ids)")

    ctx = configure(
        source_dir,
        "build",
        variables={
            "CMAKE_C_COMPILER": "gcc",
            "CMAKE_CXX_COMPILER": "clang++",
        },
    )

    assert ctx.variables["CMAKE_C_COMPILER"] == "gcc"
    assert ctx.variables["CMAKE_CXX_COMPILER"] == "clang++"
    assert ctx.variables["CMAKE_C_COMPILER_ID"] == "GNU"
    assert ctx.variables["CMAKE_CXX_COMPILER_ID"] == "Clang"
    # Like CMake with GCC and Clang
    assert ctx.variables["CMAKE_C_COMPILER_FRONTEND_VARIANT"] == "GNU"
    assert ctx.variables["CMAKE_CXX_COMPILER_FRONTEND_VARIANT"] == "GNU"


def test_compiler_loaded_variables(tmp_path: Path) -> None:
    """Modules like FindIconv only check what's part of the C library if
    CMAKE_<LANG>_COMPILER_LOADED says that the language is enabled, which
    C and C++ always are."""
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "CMakeLists.txt").write_text(
        "project(test_compiler_loaded C)\n"
        "if(CMAKE_C_COMPILER_LOADED AND CMAKE_CXX_COMPILER_LOADED)\n"
        "  set(LOADED yes)\n"
        "endif()\n"
    )

    ctx = configure(source_dir, "build", strict=True, quiet=True)

    assert ctx.variables["LOADED"] == "yes"
    assert ctx.variables["CMAKE_C_COMPILER_LOADED"] == "1"
    assert ctx.variables["CMAKE_CXX_COMPILER_LOADED"] == "1"


def test_compile_features_variables(tmp_path: Path) -> None:
    """Projects like SDL check CMAKE_<LANG>_COMPILE_FEATURES before using them."""
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "CMakeLists.txt").write_text(
        "project(test_compile_features C CXX)\n"
        'if("c_std_99" IN_LIST CMAKE_C_COMPILE_FEATURES)\n'
        "  set(HAS_C99 yes)\n"
        "endif()\n"
    )

    ctx = configure(source_dir, "build")

    c_features = ctx.variables["CMAKE_C_COMPILE_FEATURES"].split(";")
    cxx_features = ctx.variables["CMAKE_CXX_COMPILE_FEATURES"].split(";")
    assert c_features[0] == "c_std_90"
    assert "c_static_assert" in c_features
    assert "cxx_constexpr" in cxx_features
    assert cxx_features[-1] == "cxx_std_26"
    assert ctx.variables["HAS_C99"] == "yes"


def _configure(
    source_dir: Path, cmakelists: str, variables: dict[str, str] | None = None
) -> tuple[BuildContext, str]:
    """The context and the build.ninja of a project."""
    (source_dir / "CMakeLists.txt").write_text(cmakelists)
    ctx = configure(source_dir, "build", variables=variables, strict=True, quiet=True)
    return ctx, (source_dir / "build.ninja").read_text()


@pytest.fixture
def _gcc_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CC", "gcc")
    monkeypatch.setenv("CXX", "g++")


@pytest.mark.usefixtures("_gcc_by_default")
@pytest.mark.parametrize("cache", ["", ' CACHE STRING ""'])
def test_set_compiler_before_project(tmp_path: Path, cache: str) -> None:
    """The project can choose the compilers before project(), which detects
    what the other variables say about them."""
    ctx, ninja = _configure(
        tmp_path,
        f"set(CMAKE_C_COMPILER clang{cache})\n"
        f"set(CMAKE_CXX_COMPILER clang++{cache})\n"
        "project(test_compiler)\n"
        'set(ID_AFTER_PROJECT "${CMAKE_CXX_COMPILER_ID}")\n',
    )

    assert "cc = clang\n" in ninja
    assert "cxx = clang++\n" in ninja
    assert ctx.variables["CMAKE_C_COMPILER"] == "clang"
    assert ctx.variables["CMAKE_CXX_COMPILER"] == "clang++"
    assert ctx.variables["CMAKE_C_COMPILER_ID"] == "Clang"
    assert ctx.variables["ID_AFTER_PROJECT"] == "Clang"


@pytest.mark.usefixtures("_gcc_by_default")
def test_set_compiler_before_project_and_on_command_line(tmp_path: Path) -> None:
    """Like for other variables, -D takes precedence over a cache entry of the
    project, but not over a normal variable."""
    ctx, ninja = _configure(
        tmp_path,
        "set(CMAKE_C_COMPILER clang)\n"
        'set(CMAKE_CXX_COMPILER clang++ CACHE STRING "")\n'
        "project(test_compiler)\n",
        variables={"CMAKE_C_COMPILER": "gcc", "CMAKE_CXX_COMPILER": "g++"},
    )

    assert "cc = clang\n" in ninja
    assert "cxx = g++\n" in ninja
    assert ctx.variables["CMAKE_C_COMPILER_ID"] == "Clang"
    assert ctx.variables["CMAKE_CXX_COMPILER_ID"] == "GNU"


@pytest.mark.usefixtures("_gcc_by_default")
def test_compiler_is_not_defined_before_project(tmp_path: Path) -> None:
    """So a project can have a default for it, which -D overrides."""
    cmakelists = (
        "if(NOT DEFINED CMAKE_CXX_COMPILER)\n"
        "  set(CMAKE_CXX_COMPILER clang++)\n"
        "endif()\n"
        "if(DEFINED CMAKE_CXX_COMPILER_ID)\n"
        "  set(ID_BEFORE_PROJECT yes)\n"
        "endif()\n"
        "project(test_compiler)\n"
    )

    ctx, ninja = _configure(tmp_path, cmakelists)
    assert "cxx = clang++\n" in ninja
    assert "ID_BEFORE_PROJECT" not in ctx.variables

    _, ninja = _configure(tmp_path, cmakelists, {"CMAKE_CXX_COMPILER": "c++"})
    assert "cxx = c++\n" in ninja


@pytest.mark.usefixtures("_gcc_by_default")
def test_set_compiler_environment_before_project(tmp_path: Path) -> None:
    """CC and CXX are read by project(), unless CMAKE_<LANG>_COMPILER is set."""
    ctx, ninja = _configure(
        tmp_path,
        "set(ENV{CC} clang)\n"
        "set(ENV{CXX} clang++)\n"
        "set(CMAKE_C_COMPILER gcc)\n"
        "project(test_compiler)\n",
    )

    assert "cc = gcc\n" in ninja
    assert "cxx = clang++\n" in ninja
    assert ctx.variables["CMAKE_CXX_COMPILER"] == "clang++"


@pytest.mark.usefixtures("_gcc_by_default")
def test_compiler_not_found_before_project(tmp_path: Path) -> None:
    """The default is used if e.g. a find_program() for it found nothing."""
    ctx, ninja = _configure(
        tmp_path,
        "find_program(CMAKE_CXX_COMPILER NAMES cja-no-such-compiler)\n"
        "project(test_compiler)\n",
    )

    assert "cxx = g++\n" in ninja
    assert ctx.variables["CMAKE_CXX_COMPILER"] == "g++"


@pytest.mark.usefixtures("_gcc_by_default")
def test_set_compiler_after_project(tmp_path: Path) -> None:
    """That's too late, also for the project() of a subdirectory."""
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "CMakeLists.txt").write_text("project(sub)\n")
    _, ninja = _configure(
        tmp_path,
        "project(test_compiler)\n"
        "set(CMAKE_CXX_COMPILER clang++)\n"
        "add_subdirectory(sub)\n",
    )

    assert "cxx = g++\n" in ninja


@pytest.mark.usefixtures("_gcc_by_default")
def test_first_project_in_subdirectory_chooses_compiler(tmp_path: Path) -> None:
    """The compilers are the same for all directories, so the top-level
    project() can't change them after the one of a subdirectory."""
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "CMakeLists.txt").write_text(
        "set(CMAKE_CXX_COMPILER clang++)\nproject(sub)\n"
    )
    ctx, ninja = _configure(
        tmp_path,
        "add_subdirectory(sub)\nset(CMAKE_CXX_COMPILER g++)\nproject(test_compiler)\n",
    )

    assert "cxx = clang++\n" in ninja
    assert ctx.variables["CMAKE_CXX_COMPILER"] == "clang++"
    assert ctx.variables["CMAKE_CXX_COMPILER_ID"] == "Clang"


@pytest.mark.usefixtures("_gcc_by_default")
def test_compiler_without_project(tmp_path: Path) -> None:
    """Like in CMake, that's as if there was a project() at the beginning."""
    ctx, ninja = _configure(
        tmp_path,
        'set(ID_AT_START "${CMAKE_CXX_COMPILER_ID}")\nset(CMAKE_CXX_COMPILER clang++)\n',
    )

    assert "cxx = g++\n" in ninja
    assert ctx.variables["ID_AT_START"] == "GNU"


@pytest.mark.usefixtures("_gcc_by_default")
def test_compiler_if_project_is_not_reached(tmp_path: Path) -> None:
    ctx, ninja = _configure(
        tmp_path,
        "if(FALSE)\n  project(test_compiler)\nendif()\n",
        variables={"CMAKE_CXX_COMPILER": "clang++"},
    )

    assert "cxx = clang++\n" in ninja
    assert ctx.variables["CMAKE_CXX_COMPILER_ID"] == "Clang"
