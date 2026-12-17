"""Operations on the text of paths, as cmake_path() does them.

They have the semantics of C++'s std::filesystem::path, which CMake uses: the
file system isn't accessed, and unlike with pathlib, repeated and trailing
separators are kept, unless a path is normalized.

Paths are separated by forward slashes, see generic_path(). Only on Windows
they can have a root name, i.e. a drive (``C:``) or a host (``//host``).
"""

import platform
import re

_ROOT_NAME_RE = re.compile(r"[A-Za-z]:|//[^/]+")


def _is_windows() -> bool:
    return platform.system() == "Windows"


def generic_path(path: str) -> str:
    """Turn backslashes into forward slashes if they're separators."""
    return path.replace("\\", "/") if _is_windows() else path


def from_native_path(path: str) -> str:
    """Like generic_path(), but also without the prefix of long paths."""
    path = generic_path(path)
    if _is_windows():
        path = path.removeprefix("//?/")
        if path.startswith("UNC/"):
            path = "/" + path.removeprefix("UNC")
    return path


def to_native_path(path: str) -> str:
    return path.replace("/", "\\") if _is_windows() else path


def split_root(path: str) -> tuple[str, str, str]:
    """Split a path into root name, root directory and relative part."""
    match = _ROOT_NAME_RE.match(path) if _is_windows() else None
    root_name = match.group() if match else ""
    rest = path[len(root_name) :]
    return root_name, "/" if rest.startswith("/") else "", rest.lstrip("/")


def is_absolute(path: str) -> bool:
    root_name, root_directory, _ = split_root(path)
    if _is_windows():
        # "C:foo" is relative to the current directory of the drive, and
        # "/foo" to the current drive.
        return root_name.startswith("//") or bool(root_name and root_directory)
    return bool(root_directory)


def path_components(path: str) -> list[str]:
    """The root name, the root directory and the names of a path.

    A trailing separator is followed by an empty name. Paths are equal if their
    components are.
    """
    root_name, root_directory, relative = split_root(path)
    names = re.split("/+", relative) if relative else []
    return [root for root in (root_name, root_directory) if root] + names


def filename(path: str) -> str:
    """The last name of a path, which is empty after a trailing separator."""
    return split_root(path)[2].rpartition("/")[2]


def parent_path(path: str) -> str:
    """The path without its last name. The parent of a root is itself."""
    relative = split_root(path)[2]
    root = path[: len(path) - len(relative)]
    return root + relative.rpartition("/")[0].rstrip("/")


def _name_extension(name: str, last_only: bool) -> str:
    # A leading dot doesn't start an extension.
    dot = name.rfind(".", 1) if last_only else name.find(".", 1)
    return "" if dot == -1 or name == ".." else name[dot:]


def extension(path: str, last_only: bool = False) -> str:
    """What follows the first dot of the filename, or the last one."""
    return _name_extension(filename(path), last_only)


def stem(path: str, last_only: bool = False) -> str:
    """The filename without its extension."""
    name = filename(path)
    name = name.removesuffix(_name_extension(name, last_only=True))
    if last_only:
        return name
    return name.removesuffix(_name_extension(name, last_only=False))


def append_path(path: str, other: str) -> str:
    """Join two paths. Like with os.path.join(), an absolute one replaces path."""
    root_name, root_directory, _ = split_root(path)
    other_root_name, other_root_directory, _ = split_root(other)
    if is_absolute(other) or other_root_name not in ("", root_name):
        return other
    rest = other[len(other_root_name) :]
    if other_root_directory:
        return root_name + rest
    if filename(path) or (is_absolute(path) and not root_directory):
        path += "/"
    return path + rest


def remove_filename(path: str) -> str:
    """The path up to its filename, including the separator."""
    return path.removesuffix(filename(path))


def replace_filename(path: str, name: str) -> str:
    """Replace the filename, if there's one."""
    return append_path(remove_filename(path), name) if filename(path) else path


def replace_extension(path: str, new: str, last_only: bool = False) -> str:
    """Replace the extension, or add one. An empty one removes it."""
    if new and not new.startswith("."):
        new = "." + new
    return path.removesuffix(extension(path, last_only)) + new


def normalize_path(path: str) -> str:
    """Collapse ``.``, ``..`` and repeated separators.

    A trailing separator is kept, and added for a trailing ``.`` or ``..`` that
    was collapsed.
    """
    if not path:
        return ""
    root_name, root_directory, relative = split_root(path)
    result: list[str] = []
    name = ""
    for name in relative.split("/"):
        if name == ".." and result and result[-1] != "..":
            result.pop()
        elif name == "..":
            # There's nothing above the root directory.
            if not root_directory:
                result.append(name)
        elif name not in ("", "."):
            result.append(name)
    if result and result[-1] != ".." and name in ("", ".", ".."):
        result.append("")
    return root_name + root_directory + "/".join(result) or "."


def relative_path(path: str, base: str) -> str:
    """The path relative to base, or an empty one if there's none."""
    root_name, root_directory, _ = split_root(path)
    base_root_name, base_root_directory, _ = split_root(base)
    if (
        root_name != base_root_name
        or is_absolute(path) != is_absolute(base)
        or (base_root_directory and not root_directory)
    ):
        return ""
    parts = path_components(path)
    base_parts = path_components(base)
    common = 0
    while (
        common < min(len(parts), len(base_parts)) and parts[common] == base_parts[common]
    ):
        common += 1
    parts, base_parts = parts[common:], base_parts[common:]
    if not parts and not base_parts:
        return "."
    depth = sum(
        -1 if part == ".." else 1 for part in base_parts if part not in ("", ".")
    )
    if depth < 0:
        return ""
    if depth == 0 and parts in ([], [""]):
        return "."
    result = ""
    for part in [".."] * depth + parts:
        result = append_path(result, part)
    return result


def absolute_path(path: str, base: str) -> str:
    """The path, relative to base if it isn't absolute."""
    return path if is_absolute(path) else append_path(base, path)


def is_path_prefix(prefix: str, path: str) -> bool:
    """Whether path starts with the components of prefix."""
    parts = path_components(path)
    prefix_parts = path_components(prefix)
    if prefix_parts[-1:] == [""] and len(prefix_parts) <= len(parts):
        # The trailing separator of a directory that path is in
        prefix_parts.pop()
    return parts[: len(prefix_parts)] == prefix_parts
