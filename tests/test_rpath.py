"""Tests for changing the RPATH of ELF files."""

import struct
import sys
from pathlib import Path

import pytest

from cja import cli
from cja.rpath import RpathError, change_rpath

_DT_NEEDED = 1
_DT_STRTAB = 5
_DT_RPATH = 15
_DT_RUNPATH = 29
_DT_FLAGS = 30

FORMATS = pytest.mark.parametrize(
    ("bits", "order"), [(64, "<"), (64, ">"), (32, "<"), (32, ">")]
)


class Elf:
    """A minimal ELF file: its headers, the dynamic section and its strings."""

    ADDRESS = 0x10000

    def __init__(self, path: Path, bits: int = 64, order: str = "<") -> None:
        self.path = path
        self.bits = bits
        self.order = order
        self.header_size = 64 if bits == 64 else 52
        self.entry = struct.Struct(f"{order}qQ" if bits == 64 else f"{order}iI")
        self.dynamic = self.header_size + 2 * (56 if bits == 64 else 32)

    def write(self, rpath: str | None, tag: int = _DT_RUNPATH) -> None:
        strings = b"\0libfoo.so\0" + (rpath or "").encode() + b"\0symbol\0"
        count = 4 if rpath is None else 5
        strings_offset = self.dynamic + count * self.entry.size
        entries = [
            (_DT_NEEDED, 1),
            *([] if rpath is None else [(tag, strings.index(b"\0", 1) + 1)]),
            (_DT_STRTAB, self.ADDRESS + strings_offset),
            (_DT_FLAGS, 8),
            (0, 0),
        ]
        size = strings_offset + len(strings)
        ident = b"\x7fELF" + bytes([self.bits // 32, 1 if self.order == "<" else 2, 1])
        ident = ident.ljust(16, b"\0")
        dynamic_size = count * self.entry.size
        segments = [(1, 0, size), (2, self.dynamic, dynamic_size)]
        if self.bits == 64:
            header = struct.pack(
                f"{self.order}HHIQQQIHHHHHH", 3, 62, 1, 0, 64, 0, 0, 64, 56, 2, 0, 0, 0
            )
            program_headers = [
                struct.pack(
                    f"{self.order}IIQQQQQQ",
                    *(kind, 4, offset, self.ADDRESS + offset, 0, length, length, 8),
                )
                for kind, offset, length in segments
            ]
        else:
            header = struct.pack(
                f"{self.order}HHIIIIIHHHHHH", 3, 3, 1, 0, 52, 0, 0, 52, 32, 2, 0, 0, 0
            )
            program_headers = [
                struct.pack(
                    f"{self.order}IIIIIIII",
                    *(kind, offset, self.ADDRESS + offset, 0, length, length, 4, 4),
                )
                for kind, offset, length in segments
            ]
        table = b"".join(self.entry.pack(*entry) for entry in entries)
        content = ident + header + b"".join(program_headers) + table + strings
        assert len(content) == size
        self.path.write_bytes(content)

    def read(self) -> list[tuple[int, str | int]]:
        """The dynamic entries, with the strings that they stand for."""
        data = self.path.read_bytes()
        entries: list[tuple[int, int]] = []
        while not entries or entries[-1][0] != 0:
            offset = self.dynamic + len(entries) * self.entry.size
            entries.append(self.entry.unpack_from(data, offset))
        strings = dict(entries)[_DT_STRTAB] - self.ADDRESS
        return [
            (tag, data[strings + value :].partition(b"\0")[0].decode())
            if tag in (_DT_NEEDED, _DT_RPATH, _DT_RUNPATH)
            else (tag, value)
            for tag, value in entries
            if tag not in (0, _DT_STRTAB)
        ]


@FORMATS
@pytest.mark.parametrize("tag", [_DT_RPATH, _DT_RUNPATH])
def test_change_rpath(tmp_path: Path, bits: int, order: str, tag: int) -> None:
    elf = Elf(tmp_path / "lib.so", bits, order)
    elf.write("/src/build/sub///", tag)
    size = elf.path.stat().st_size

    change_rpath(elf.path, "/src/build/sub///", "$ORIGIN/../lib")

    assert elf.read() == [
        (_DT_NEEDED, "libfoo.so"),
        (tag, "$ORIGIN/../lib"),
        (_DT_FLAGS, 8),
    ]
    assert elf.path.read_bytes().endswith(b"\0symbol\0")
    assert elf.path.stat().st_size == size


@FORMATS
def test_remove_rpath(tmp_path: Path, bits: int, order: str) -> None:
    """Without any directories, there's no RPATH, and nothing left of it."""
    elf = Elf(tmp_path / "lib.so", bits, order)
    elf.write("/src/build/")

    change_rpath(elf.path, "/src/build/", "")

    assert elf.read() == [(_DT_NEEDED, "libfoo.so"), (_DT_FLAGS, 8)]
    assert b"/src" not in elf.path.read_bytes()


@pytest.mark.parametrize(
    ("current", "new", "expected"),
    [
        ("/user:/a:/b/", "/new", "/user:/new"),
        ("/a:/b/:/user", "/new", "/new:/user"),
        ("/first:/a:/b/:/last", "", "/first:/last"),
        ("/x/a:/b/:/a:/b/", "", "/x/a:/b/"),
        # Already changed, e.g. by a POST_BUILD command
        ("/user:/new", "/new", "/user:/new"),
    ],
)
def test_change_rpath_keeps_other_directories(
    tmp_path: Path, current: str, new: str, expected: str
) -> None:
    """They can be from the linker flags of the project."""
    elf = Elf(tmp_path / "lib.so")
    elf.write(current)

    change_rpath(elf.path, "/a:/b/", new)

    assert (_DT_RUNPATH, expected) in elf.read()


@pytest.mark.parametrize(
    ("current", "new", "message"),
    [
        ("/other", "/new", 'its RPATH is "/other", without the expected "/a"'),
        ("/other", "", 'its RPATH is "/other", without the expected "/a"'),
        ("/a", "/longer", 'there is no room for the RPATH "/longer"'),
        (None, "/new", "it has no RPATH"),
    ],
)
def test_change_rpath_error(
    tmp_path: Path, current: str | None, new: str, message: str
) -> None:
    elf = Elf(tmp_path / "lib.so")
    elf.write(current)
    content = elf.path.read_bytes()

    with pytest.raises(RpathError) as error:
        change_rpath(elf.path, "/a", new)

    assert str(error.value) == message
    assert elf.path.read_bytes() == content


def test_change_rpath_without_any(tmp_path: Path) -> None:
    """There's nothing to remove then, or if it isn't an ELF file."""
    elf = Elf(tmp_path / "lib.so")
    elf.write(None)
    content = elf.path.read_bytes()
    change_rpath(elf.path, "/a", "")
    assert elf.path.read_bytes() == content

    for content in (b"", b"#!/bin/sh\n"):
        elf.path.write_bytes(content)
        change_rpath(elf.path, "/a", "/b")
        assert elf.path.read_bytes() == content


def test_change_rpath_option(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The install target runs cja --change-rpath."""
    elf = Elf(tmp_path / "lib.so")
    elf.write("/a/")
    argv = ["cja", "--change-rpath", str(elf.path), "/a/", ""]
    monkeypatch.setattr(sys, "argv", argv)
    assert cli.main() == 0
    assert _DT_RUNPATH not in dict(elf.read())

    monkeypatch.setattr(sys, "argv", [*argv[:-1], "/b"])
    assert cli.main() == 1
    assert (
        f"error: Can't change the RPATH of {elf.path}: it has no RPATH"
        in capsys.readouterr().err
    )
