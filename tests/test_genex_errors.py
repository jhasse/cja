"""Tests for reporting invalid and unsupported generator expressions."""

from pathlib import Path

import pytest

from cja.generator import configure


def _write(root: Path, body: str) -> None:
    (root / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\nproject(GenexErrors C)\n" + body
    )
    (root / "main.c").write_text("int main(void) { return 0; }\n")


def test_reported_where_the_target_is(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without --strict it's a warning, once, also if it's evaluated for each
    target using a library."""
    _write(
        tmp_path,
        "add_library(lib STATIC main.c)\n"
        "target_compile_definitions(lib PUBLIC $<$<STREQUAL:a>:X>)\n"
        "add_executable(app main.c)\n"
        "target_link_libraries(app PRIVATE lib)\n"
        "add_executable(other main.c)\n"
        "target_link_libraries(other PRIVATE lib)\n",
    )

    configure(tmp_path, "build", quiet=False)

    err = capsys.readouterr().err
    message = (
        "generator expression $<STREQUAL:a>: $<STREQUAL> expression requires 2 comma"
        " separated parameters, but got 1 instead."
    )
    assert f"CMakeLists.txt:3: warning: {message}" in err
    assert err.count(message) == 1


def test_error_with_strict(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write(
        tmp_path,
        "add_executable(app main.c)\n"
        "target_compile_options(app PRIVATE $<$<CONFIG:Debug,ON>:-O0> $<ON:-g>)\n",
    )

    with pytest.raises(SystemExit):
        configure(tmp_path, "build", strict=True)

    assert (
        "CMakeLists.txt:3: error: generator expression $<ON:-g>: Expression did not"
        " evaluate to a known generator expression"
    ) in capsys.readouterr().err


def test_unsupported_in_a_custom_command(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(
        tmp_path,
        "add_executable(app main.c)\n"
        "add_custom_command(OUTPUT out.txt\n"
        "    COMMAND ${CMAKE_COMMAND} -E echo $<TARGET_PDB_FILE:app> VERBATIM)\n"
        "add_custom_target(out ALL DEPENDS out.txt)\n",
    )

    configure(tmp_path, "build", quiet=False)

    assert (
        "CMakeLists.txt:4: warning: generator expression $<TARGET_PDB_FILE:app>"
        " isn't supported"
    ) in capsys.readouterr().err


def test_valid_expressions_are_not_reported(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(
        tmp_path,
        "add_executable(app main.c)\n"
        "target_compile_definitions(app PRIVATE\n"
        "    $<$<CONFIG:Debug>:DEBUG> $<IF:$<BOOL:ON>,A,B> $<$<NOT:0>:C>)\n"
        "target_compile_options(app PRIVATE $<$<COMPILE_LANGUAGE:C>:-Wall>)\n",
    )

    configure(tmp_path, "build", strict=True, quiet=False)

    assert "generator expression" not in capsys.readouterr().err
