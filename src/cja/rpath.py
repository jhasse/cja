"""Changing the RPATH of an ELF file, like CMake does when it installs one."""

import mmap
import os
import struct
from pathlib import Path

_PT_LOAD = 1
_PT_DYNAMIC = 2
_DT_NULL = 0
_DT_STRTAB = 5
_DT_RPATH = 15
_DT_RUNPATH = 29


class RpathError(Exception):
    """The RPATH of a file can't be changed."""


def _replace(current: bytes, old: bytes, new: bytes) -> bytes | None:
    """Replace the directories ``old`` among the ones of an RPATH, or None if
    it doesn't have them. The other ones are e.g. from the linker flags."""
    before, found, after = (b":%b:" % current).partition(b":%b:" % old)
    if not found:
        return None
    parts = (before.strip(b":"), new, after.strip(b":"))
    return b":".join(part for part in parts if part)


def _change(data: mmap.mmap, old: bytes, new: bytes) -> None:
    is_64_bit = data[4] == 2
    order = "<" if data[5] == 1 else ">"
    if is_64_bit:
        (program_headers,) = struct.unpack_from(f"{order}Q", data, 0x20)
        header_size, header_count = struct.unpack_from(f"{order}HH", data, 0x36)
        # Type, flags, offset, address, physical address, size in the file
        header = struct.Struct(f"{order}IIQQQQ")
        entry = struct.Struct(f"{order}qQ")
    else:
        (program_headers,) = struct.unpack_from(f"{order}I", data, 0x1C)
        header_size, header_count = struct.unpack_from(f"{order}HH", data, 0x2A)
        # Type, offset, address, physical address, size in the file
        header = struct.Struct(f"{order}IIIII")
        entry = struct.Struct(f"{order}iI")

    # The offset, the address and the size of the segments that are loaded
    segments: list[tuple[int, int, int]] = []
    dynamic = None
    for index in range(header_count):
        fields = header.unpack_from(data, program_headers + index * header_size)
        offset, address, _, size = fields[-4:]
        if fields[0] == _PT_LOAD:
            segments.append((offset, address, size))
        elif fields[0] == _PT_DYNAMIC:
            dynamic = (offset, size)

    entries: list[tuple[int, int]] = []
    if dynamic is not None:
        for tag, value in entry.iter_unpack(data[dynamic[0] : sum(dynamic)]):
            if tag == _DT_NULL:
                break
            entries.append((tag, value))
    rpaths = {value for tag, value in entries if tag in (_DT_RPATH, _DT_RUNPATH)}
    if not rpaths:
        if new:
            raise RpathError("it has no RPATH")
        return

    strings_address = next(value for tag, value in entries if tag == _DT_STRTAB)
    strings = next(
        strings_address - address + offset
        for offset, address, size in segments
        if address <= strings_address < address + size
    )
    removed: set[int] = set()
    for rpath in rpaths:
        start = strings + rpath
        current = data[start : data.find(b"\0", start)]
        changed = _replace(current, old, new)
        if changed is None:
            if new and _replace(current, new, new) is not None:
                continue
            raise RpathError(
                f'its RPATH is "{os.fsdecode(current)}", without the expected'
                f' "{os.fsdecode(old)}"'
            )
        if len(changed) > len(current):
            raise RpathError(f'there is no room for the RPATH "{os.fsdecode(changed)}"')
        data[start : start + len(current)] = changed.ljust(len(current), b"\0")
        if not changed:
            removed.add(rpath)

    if removed and dynamic is not None:
        kept = [
            (tag, value)
            for tag, value in entries
            if tag not in (_DT_RPATH, _DT_RUNPATH) or value not in removed
        ]
        # The table ends with the first of the null entries
        kept += [(_DT_NULL, 0)] * (len(entries) - len(kept))
        for index, (tag, value) in enumerate(kept):
            entry.pack_into(data, dynamic[0] + index * entry.size, tag, value)


def change_rpath(path: Path, old: str, new: str) -> None:
    """Replace the directories ``old`` in the RPATH of an ELF file with ``new``,
    which can't be longer. Without any left, the RPATH is removed.

    Both are separated by colons. Other files don't have an RPATH.
    """
    # Unbuffered, as mmap moves the position of the file to the start on Windows,
    # where closing a buffered one then fails to seek back over what it has read
    with path.open("r+b", buffering=0) as file:
        if file.read(4) != b"\x7fELF":
            return
        with mmap.mmap(file.fileno(), 0) as data:
            _change(data, os.fsencode(old), os.fsencode(new))
