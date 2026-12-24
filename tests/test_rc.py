"""Tests for the dependencies of Windows resource scripts (.rc)."""

import platform
import struct
import subprocess
from pathlib import Path

import pytest

from cja.build_context import BuildContext
from cja.generator import _rc_file_deps, configure


def _deps(root: Path, rc: str, *generated: str, path: str = "res/app.rc") -> list[str]:
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_text(rc)
    ctx = BuildContext(source_dir=root, build_dir=root / "build")
    return _rc_file_deps(ctx, path, generated)


@pytest.mark.parametrize(
    "statement",
    [
        '1 ICON "a.bin"',
        '  IDI_APP icon "a.bin"',
        "1 ICON a.bin",
        '1 ICON L"a.bin"',
        '1 BITMAP DISCARDABLE "a.bin"',
        '1 CURSOR LOADONCALL MOVEABLE "a.bin"',
        "1 RCDATA PRELOAD a.bin",
        'IDR_SHADER SHADER "a.bin"',
        '1 24 "a.bin"',
        'CREATEPROCESS_MANIFEST_RESOURCE_ID RT_MANIFEST "a.bin"',
        r'1 ICON "..\\res\\a.bin"',
        r'1 ICON "..\res\a.bin"',
    ],
)
def test_rc_file_statement(tmp_path: Path, statement: str) -> None:
    """The file is found next to the .rc file, whatever the type is."""
    (tmp_path / "res").mkdir()
    (tmp_path / "res" / "a.bin").touch()
    assert _deps(tmp_path, f"// comment\n{statement}\n") == ["res/a.bin"]


def test_rc_file_only_dependencies(tmp_path: Path) -> None:
    """Strings that aren't the file of a resource aren't dependencies, above
    all not the executable, which would be a cycle."""
    (tmp_path / "res").mkdir()
    for name in ("app.exe", "old.ico"):
        (tmp_path / "res" / name).touch()
    rc = (
        '#define APP_NAME "app.exe"\n'
        '// 2 ICON "old.ico"\n'
        '1 ICON "missing.ico"\n'
        "1 VERSIONINFO\n"
        "FILEVERSION 1,0,0,0\n"
        "BEGIN\n"
        '  BLOCK "StringFileInfo"\n'
        "  BEGIN\n"
        '    BLOCK "040904b0"\n'
        "    BEGIN\n"
        '      VALUE "OriginalFilename", "app.exe"\n'
        "    END\n"
        "  END\n"
        "END\n"
        "STRINGTABLE\n"
        "BEGIN\n"
        '  1 "app.exe"\n'
        '  2, "app.exe"\n'
        "END\n"
    )
    assert _deps(tmp_path, rc) == []


def test_rc_file_directories(tmp_path: Path) -> None:
    """Like for llvm-rc, the working directory comes first."""
    (tmp_path / "res").mkdir()
    for name in ("a.ico", "res/a.ico", "res/b.ico"):
        (tmp_path / name).touch()
    rc = '1 ICON "a.ico"\n2 ICON "b.ico"\n3 ICON "b.ico"\n'
    assert _deps(tmp_path, rc) == ["a.ico", "res/b.ico"]


def test_rc_file_generated(tmp_path: Path) -> None:
    """The output of a custom command doesn't have to exist yet."""
    rc = '1 ICON "gen/a.ico"\n2 ICON "gen/b.ico"\n'
    assert _deps(tmp_path, rc, "gen/a.ico", path="build/app.rc") == [
        "$builddir/gen/a.ico"
    ]


def _icon(image: bytes) -> bytes:
    """An .ico file with a single 1x1 image."""
    header = struct.pack("<HHH", 0, 1, 1)
    entry = struct.pack("<BBBBHHII", 1, 1, 0, 0, 1, 32, len(image), 22)
    return header + entry + image


@pytest.mark.skipif(platform.system() != "Windows", reason="Windows only")
def test_rebuild_after_icon_changed(tmp_path: Path) -> None:
    """Changing only the icon links the executable with the new one."""
    (tmp_path / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\n"
        "project(Icon C)\n"
        "add_executable(app main.c windows/app.rc)\n"
    )
    (tmp_path / "main.c").write_text("int main(void) { return 0; }\n")
    (tmp_path / "windows").mkdir()
    (tmp_path / "windows" / "app.rc").write_text('1 ICON "app.ico"\n')
    icon = tmp_path / "windows" / "app.ico"
    old = b"the old image".ljust(64, b"\0")
    new = b"the new image".ljust(64, b"\0")

    def build() -> str:
        result = subprocess.run(
            ["ninja"], cwd=tmp_path, capture_output=True, text=True, check=False
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout

    icon.write_bytes(_icon(old))
    configure(tmp_path, "build")
    build()
    exe = tmp_path / "build" / "app.exe"
    assert old in exe.read_bytes()
    assert "no work to do" in build()

    icon.write_bytes(_icon(new))
    build()
    assert new in exe.read_bytes()
    assert old not in exe.read_bytes()
