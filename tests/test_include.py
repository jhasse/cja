"""Tests for include command."""

import shutil
import subprocess
from pathlib import Path

import pytest

from cja.build_context import BUILTIN_MODULES_DIR
from cja.generator import BuildContext, configure, process_commands
from cja.parser import Command


def test_include_ctest() -> None:
    """Test include(CTest) sets BUILD_TESTING to ON."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [Command(name="include", args=["CTest"], line=1)]
    process_commands(commands, ctx)

    assert ctx.variables["BUILD_TESTING"] == "ON"


def test_include_ctest_respects_existing() -> None:
    """Test include(CTest) does not override existing BUILD_TESTING."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    ctx.variables["BUILD_TESTING"] = "OFF"
    commands = [Command(name="include", args=["CTest"], line=1)]
    process_commands(commands, ctx)

    assert ctx.variables["BUILD_TESTING"] == "OFF"


def test_include_unknown_module(capsys: pytest.CaptureFixture[str]) -> None:
    """Test include with unknown module (should be ignored with a warning)."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [Command(name="include", args=["UnknownModule"], line=1)]
    process_commands(commands, ctx)

    # Should not crash, just warn and ignore
    assert "BUILD_TESTING" not in ctx.variables
    assert "unknown module: UnknownModule" in capsys.readouterr().err


@pytest.mark.parametrize(
    "module",
    [
        "CheckCSourceCompiles",
        "CheckCXXSourceCompiles",
        "CheckCSourceRuns",
        "CheckCXXSourceRuns",
        "CheckLinkerFlag",
        "CheckStructHasMember",
        "CMakePushCheckState",
    ],
)
def test_include_check_module(module: str, capsys: pytest.CaptureFixture[str]) -> None:
    """Modules whose commands are built into cja are known."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    process_commands([Command(name="include", args=[module], line=1)], ctx)

    assert "unknown module" not in capsys.readouterr().err


def test_include_builtin_module_by_its_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The modules of CMake include each other by their path, e.g.
    ${CMAKE_CURRENT_LIST_DIR}/CheckSymbolExists.cmake. The ones that are built
    into cja have no file among its modules and are known anyway."""
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    modules = BUILTIN_MODULES_DIR.as_posix()
    assert not (BUILTIN_MODULES_DIR / "CheckSymbolExists.cmake").exists()
    commands = [
        Command(name="include", args=[f"{modules}/CheckSymbolExists.cmake"], line=1),
        Command(name="include", args=[f"{modules}/CTest.cmake"], line=2),
    ]
    process_commands(commands, ctx, strict=True)

    assert capsys.readouterr().err == ""
    assert ctx.variables["BUILD_TESTING"] == "ON"


@pytest.mark.parametrize("in_modules", [True, False])
def test_include_missing_file_named_like_a_module(
    in_modules: bool, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Only a module that's built into cja stands for a file that's missing,
    and only among the modules of cja."""
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    path = (
        f"{BUILTIN_MODULES_DIR.as_posix()}/NoSuchModule.cmake"
        if in_modules
        else f"{tmp_path.as_posix()}/CheckSymbolExists.cmake"
    )

    with pytest.raises(SystemExit):
        process_commands(
            [Command(name="include", args=[path], line=1)], ctx, strict=True
        )

    assert f"include() could not find file: {path}" in capsys.readouterr().err


def test_include_missing_file_warns(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Test that include() of a missing file warns without --strict."""
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    commands = [Command(name="include", args=["nope/path.cmake"], line=1)]
    process_commands(commands, ctx)

    err = capsys.readouterr().err
    assert "include() could not find file: nope/path.cmake" in err


def test_include_missing_optional_is_silent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Test that include(... OPTIONAL) of a missing file or module is silent."""
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    commands = [
        Command(name="include", args=["nope/path.cmake", "OPTIONAL"], line=1),
        Command(name="include", args=["UnknownModule", "OPTIONAL"], line=2),
    ]
    process_commands(commands, ctx)

    assert capsys.readouterr().err == ""


def test_include_txt_file(tmp_path: Path) -> None:
    """Test that include() works with .txt files, not just .cmake."""
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "Options.txt").write_text(
        'option(MY_OPTION "Enable my option" ON)\n'
    )
    (source_dir / "CMakeLists.txt").write_text(
        "project(test_include_txt)\n"
        "include(Options.txt)\n"
        "if(MY_OPTION)\n"
        "  add_executable(main main.c)\n"
        "endif()\n"
    )
    (source_dir / "main.c").write_text("int main() { return 0; }")

    configure(source_dir, "build")

    ninja_file = source_dir / "build.ninja"
    assert ninja_file.exists()
    content = ninja_file.read_text()
    assert "main" in content


def test_missing_generated_file_configures_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the build directory, the manifest can still be updated: what's
    included from there is generated again."""
    (tmp_path / "in.cmake").write_text("set(x 1)\n")
    (tmp_path / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\n"
        "project(generated NONE)\n"
        "configure_file(in.cmake ${CMAKE_BINARY_DIR}/out.cmake)\n"
        "include(${CMAKE_BINARY_DIR}/out.cmake)\n"
        "file(WRITE ${CMAKE_BINARY_DIR}/removed.cmake [[]])\n"
        "include(${CMAKE_BINARY_DIR}/removed.cmake)\n"
        "file(REMOVE ${CMAKE_BINARY_DIR}/removed.cmake)\n"
    )
    monkeypatch.chdir(tmp_path)
    configure(tmp_path, "build", strict=True)
    shutil.rmtree(tmp_path / "build")
    for expected in ("Re-running cja", "no work to do"):
        result = subprocess.run(
            ["ninja"], cwd=tmp_path, capture_output=True, text=True, check=False
        )
        assert result.returncode == 0, result.stdout
        assert expected in result.stdout
