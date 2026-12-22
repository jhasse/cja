import os
import platform
import re
import shlex
import shutil
import sys
import tarfile
import time
import zipfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePath
from urllib.parse import unquote, urlparse

_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]")
_UNC_PATH_RE = re.compile(r"^[\\/]{2}[^\\/]+[\\/][^\\/]+")
UNDEFINED_VAR_SENTINEL = "__CJA_UNDEFINED_VAR__"

# Longest suffixes first so ".tar.gz" wins over ".gz".
_ARCHIVE_SUFFIXES = (
    ".tar.gz",
    ".tar.xz",
    ".tar.bz2",
    ".tgz",
    ".zip",
)


def archive_filename_from_url(url: str) -> str | None:
    """Return an archive basename embedded in *url*, if recognizable.

    Walks path segments from the end so mirrors that append a meaningless
    segment (e.g. SourceForge's ``…/foo.tar.xz/download``) still resolve.
    """
    path = unquote(urlparse(url).path)
    for part in reversed(path.strip("/").split("/")):
        lower = part.lower()
        if any(lower.endswith(suffix) for suffix in _ARCHIVE_SUFFIXES):
            return part
    return None


def extract_archive(
    archive: Path, destination: Path, *, preserve_timestamps: bool = False
) -> None:
    """Extract a zip or tar archive into *destination*.

    Format is taken from the filename when possible; otherwise zip/tar are
    probed from the file contents so URLs without a normal extension still work.
    Unless *preserve_timestamps* is set, the extracted files get the time of the
    extraction (like CMake's CMP0135 NEW), so that what is built from them is
    rebuilt when they're replaced by older ones.
    """
    _unpack_archive(archive, destination, preserve_timestamps)
    if not preserve_timestamps:
        for root, _, files in os.walk(destination):
            for name in files:
                path = Path(root) / name
                if not path.is_symlink():
                    os.utime(path, None)
            os.utime(root, None)


def _extract_zip(archive: Path, destination: Path, preserve_timestamps: bool) -> None:
    with zipfile.ZipFile(archive, "r") as zip_ref:
        if not preserve_timestamps:
            zip_ref.extractall(destination)
            return
        # extractall() would give them the time of the extraction. Children
        # first, as adding to a directory changes its timestamp.
        extracted = [
            (Path(zip_ref.extract(info, destination)), info) for info in zip_ref.infolist()
        ]
        for path, info in reversed(extracted):
            timestamp = time.mktime((*info.date_time, 0, 0, -1))
            os.utime(path, (timestamp, timestamp))


def _unpack_archive(archive: Path, destination: Path, preserve_timestamps: bool) -> None:
    name = archive.name.lower()
    if name.endswith(".zip"):
        _extract_zip(archive, destination, preserve_timestamps)
        return
    if name.endswith((".tar.gz", ".tgz", ".tar.xz", ".tar.bz2", ".tar")):
        with tarfile.open(archive, "r:*") as tar_ref:
            tar_ref.extractall(destination)
        return

    if zipfile.is_zipfile(archive):
        _extract_zip(archive, destination, preserve_timestamps)
        return
    try:
        with tarfile.open(archive, "r:*") as tar_ref:
            tar_ref.extractall(destination)
        return
    except tarfile.TarError as exc:
        raise RuntimeError(
            f"Could not extract archive {archive}: unrecognized format"
        ) from exc


def flatten_single_extracted_subdir(directory: Path) -> None:
    """Hoist a lone top-level directory after archive extraction.

    Many upstream tarballs ship as ``name-version/…``; CMake and CPM expect
    ``SOURCE_DIR`` to contain the project root directly so cache hits work.
    """
    if (directory / "CMakeLists.txt").exists():
        return
    contents = [p for p in directory.iterdir() if not p.name.startswith(".")]
    if len(contents) != 1 or not contents[0].is_dir():
        return
    nested = contents[0]
    for item in nested.iterdir():
        dest = directory / item.name
        if dest.exists():
            if dest.is_dir():
                shutil.rmtree(dest)
            else:
                dest.unlink()
        shutil.move(str(item), str(dest))
    nested.rmdir()


def status_marker(success: bool | None) -> str:
    """Return a terminal-safe status marker.

    Uses Unicode symbols when supported by stdout encoding and falls back
    to ASCII on narrow encodings like cp1252.
    """
    marker = "?" if success is None else ("✓" if success else "✗")
    encoding = sys.stdout.encoding or "utf-8"
    try:
        marker.encode(encoding)
    except UnicodeEncodeError:
        if success is None:
            return "?"
        return "+" if success else "x"
    return marker


def cmake_regex_to_python(pattern: str) -> str:
    """Convert a CMake regex pattern to a Python-compatible one.

    CMake uses POSIX-like regex where backslash has no special meaning inside
    character classes, while Python treats it as an escape character.  Double
    any backslash found inside ``[...]`` so Python's ``re`` interprets it as a
    literal backslash.
    """
    result: list[str] = []
    i = 0
    in_bracket = False
    while i < len(pattern):
        c = pattern[i]
        if in_bracket:
            if c == "\\":
                result.append("\\\\")
                i += 1
            elif c == "]":
                result.append(c)
                in_bracket = False
                i += 1
            else:
                result.append(c)
                i += 1
        else:
            if c == "[":
                result.append(c)
                i += 1
                in_bracket = True
                # Handle negation
                if i < len(pattern) and pattern[i] == "^":
                    result.append("^")
                    i += 1
                # First char after [ or [^ can be ] without closing the class
                if i < len(pattern) and pattern[i] == "]":
                    result.append("]")
                    i += 1
            elif c == "\\":
                result.append(c)
                i += 1
                if i < len(pattern):
                    result.append(pattern[i])
                    i += 1
            else:
                result.append(c)
                i += 1
    return "".join(result)


def store_regex_match(variables: dict[str, str], match: re.Match[str] | None) -> None:
    """Set CMAKE_MATCH_<n> and CMAKE_MATCH_COUNT like CMake, for a regular
    expression that was matched or, with None, that didn't match.

    The groups of the previous match are emptied first. Only the groups that
    matched something are set, and the count is the number of the last one.
    """
    previous = variables.get("CMAKE_MATCH_COUNT")
    if previous is not None and previous != UNDEFINED_VAR_SENTINEL:
        for idx in range(int(previous) + 1 if previous.isdigit() else 1):
            name = f"CMAKE_MATCH_{idx}"
            if variables.get(name, "") not in ("", UNDEFINED_VAR_SENTINEL):
                variables[name] = ""
        variables["CMAKE_MATCH_COUNT"] = "0"
    if match is None:
        return
    count = 0
    for idx in range(len(match.groups()) + 1):
        if match.group(idx):
            variables[f"CMAKE_MATCH_{idx}"] = match.group(idx)
            count = idx
    variables["CMAKE_MATCH_COUNT"] = str(count)


def write_if_changed(path: Path, content: str | bytes) -> None:
    """Write ``content`` to ``path`` unless the file already holds it.

    Like CMake's copy-if-different: an unchanged generated file keeps its
    mtime, so regenerating doesn't force everything that depends on it to
    rebuild. Bytes are written as they are, text with the platform's newlines.
    """
    if isinstance(content, bytes):
        try:
            if path.read_bytes() == content:
                return
        except OSError:
            pass
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return
    # Compare against what write_text() would put on disk (text mode turns
    # "\n" into os.linesep); read without newline translation so CRLF content
    # compares correctly.
    expected = content if os.linesep == "\n" else content.replace("\n", os.linesep)
    try:
        with path.open(newline="") as f:
            if f.read() == expected:
                return
    except (OSError, UnicodeDecodeError):
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


def to_posix_path(path: str | Path) -> str:
    """Normalize path separators to forward slashes."""
    return str(path).replace("\\", "/")


def default_archiver(c_compiler: str) -> str:
    """The archiver for static libraries: $AR, or else like CMake the gcc-ar
    next to a GCC (e.g. gcc-ar-14 for gcc-14), as the LTO objects of a GCC
    other than the system's default one need its plugin to be indexed."""
    env_ar = os.getenv("AR")
    if env_ar:
        return env_ar
    if platform.system() == "Windows":
        return "llvm-ar"
    compiler = PurePath(c_compiler)
    match = re.fullmatch(r"(.*-)?gcc(-[0-9.]+)?", compiler.name)
    if match:
        gcc_ar = f"{match.group(1) or ''}gcc-ar{match.group(2) or ''}"
        candidate = str(compiler.with_name(gcc_ar))
        if shutil.which(candidate):
            return candidate
    return "ar"


def find_linker(c_compiler: str, compiler_id: str) -> str:
    """CMAKE_LINKER, searched for like CMake does.

    It's for reference only: like CMake with GCC and Clang, cja links through
    the compiler driver.
    """
    parts = shlex.split(c_compiler) if c_compiler else []
    if parts and Path(parts[0]).name.lower() in ("ccache", "sccache"):
        parts = parts[1:]
    compiler = shutil.which(parts[0]) if parts else None
    names = ["ld"]
    if compiler_id == "Clang":
        if platform.system() == "Windows":
            names.insert(0, "lld-link")
        elif platform.system() != "Darwin":
            names.insert(0, "ld.lld")
    prefix = suffix = ""
    hint = None
    if compiler:
        hint = str(Path(compiler).parent)
        # The toolchain prefix and version suffix, e.g. of x86_64-linux-gnu-gcc-13
        match = re.fullmatch(
            r"(.+-)?(clang|g?cc)(-cl)?(-?[0-9]+(\.[0-9]+)*)?(-[^.]+)?(\.exe)?",
            Path(compiler).name,
        )
        if match:
            prefix = match.group(1) or ""
            suffix = match.group(4) or ""
    candidates = [
        candidate
        for name in names
        for candidate in (prefix + name + suffix, prefix + name, name + suffix, name)
    ]
    for candidate in dict.fromkeys(candidates):
        found = (hint and shutil.which(candidate, path=hint)) or shutil.which(candidate)
        if found:
            return to_posix_path(found)
    return "CMAKE_LINKER-NOTFOUND"


def split_flags(value: str) -> list[str]:
    """Split a stored flag string (e.g. ``ImportedTarget.libs``) into tokens.

    The format is shell-like: tokens are separated by whitespace and may be
    single- or double-quoted.  On Windows a backslash is an ordinary path
    character, so (unlike ``shlex.split``) it only escapes a double quote
    there, like on the command line of a Windows program: 2n backslashes
    before a ``"`` are n backslashes and the ``"`` quotes, 2n+1 are n
    backslashes and a literal ``"``.  Within single quotes it's always
    ordinary.
    """
    if sys.platform != "win32":
        try:
            return shlex.split(value)
        except ValueError:
            return value.split()
    tokens: list[str] = []
    current: list[str] = []
    quote = ""
    has_token = False
    backslashes = 0
    for ch in value:
        if quote != "'":
            if ch == "\\":
                backslashes += 1
                continue
            if backslashes:
                current.append("\\" * (backslashes // 2 if ch == '"' else backslashes))
                escaped = ch == '"' and backslashes % 2 == 1
                backslashes = 0
                if escaped:
                    current.append(ch)
                    continue
        if quote:
            if ch == quote:
                quote = ""
            else:
                current.append(ch)
        elif ch in "'\"":
            quote = ch
            has_token = True
        elif ch.isspace():
            if current or has_token:
                tokens.append("".join(current))
                current = []
                has_token = False
        else:
            current.append(ch)
    if backslashes:
        current.append("\\" * backslashes)
    if current or has_token:
        tokens.append("".join(current))
    return tokens


def join_flags(tokens: Iterable[str]) -> str:
    """Join flag tokens into a stored flag string, dropping duplicates.

    Tokens that contain whitespace (e.g. ``C:/Program Files/...``) are quoted
    so :func:`split_flags` round-trips them.  On Windows, tokens without
    whitespace or quote characters are kept verbatim so backslashes in paths
    survive.
    """

    def quote(token: str) -> str:
        if sys.platform == "win32" and token and not re.search(r"""[\s'"]""", token):
            return token
        return shlex.quote(token)

    return " ".join(dict.fromkeys(quote(t) for t in tokens))


def is_cmake_absolute_path(path_str: str) -> bool:
    """Return True for CMake-style absolute paths across platforms."""
    if not path_str:
        return False
    if path_str.startswith("/"):
        return True
    return bool(_DRIVE_PATH_RE.match(path_str) or _UNC_PATH_RE.match(path_str))


def resolve_cmake_path(path_str: str, base_dir: Path) -> str:
    """Resolve a CMake path while preserving native absolute path formatting."""
    if is_cmake_absolute_path(path_str):
        if path_str.startswith("/"):
            return path_str.replace("\\", "/")
        return str(Path(path_str))
    resolved = base_dir / path_str
    base_str = str(base_dir)
    if base_str.startswith("\\") and not _DRIVE_PATH_RE.match(base_str):
        return to_posix_path(resolved)
    return str(resolved)


def make_relative(path_str: str, root: Path) -> str:
    """Convert an absolute path to a relative path if it's under the root directory."""
    try:
        path = Path(path_str)
        path_abs = path.resolve() if path.is_absolute() else path
        root_abs = root.resolve()
        if path_abs.is_absolute() and path_abs.is_relative_to(root_abs):
            return to_posix_path(path_abs.relative_to(root_abs))
    except ValueError:
        pass
    except OSError:
        pass
    if not Path(path_str).is_absolute():
        return to_posix_path(path_str)
    return path_str


def is_verbatim_include(header: str) -> bool:
    """Check if a precompile header entry is an include spec like <x> or "x"."""
    return (header.startswith("<") and header.endswith(">")) or (
        len(header) >= 2 and header.startswith('"') and header.endswith('"')
    )


def is_truthy(value: str) -> bool:
    """Check if a CMake value is considered true."""
    if not value:
        return False
    # CMake considers these values false
    false_values = ("0", "OFF", "NO", "FALSE", "N", "IGNORE", "NOTFOUND", "")
    upper = value.upper()
    if upper in false_values or upper.endswith("-NOTFOUND"):
        return False
    # Numbers other than 0 are true
    try:
        return float(value) != 0
    except ValueError:
        pass
    # These are explicitly true
    if upper in ("1", "ON", "YES", "TRUE", "Y"):
        return True
    # For anything else, it's true if it's not a false constant
    # (This is used for variable values)
    return True


def ipo_flag(variables: dict[str, str]) -> str:
    """Return the compiler flag that enables interprocedural optimization."""
    compiler_ids = (
        variables.get("CMAKE_C_COMPILER_ID", ""),
        variables.get("CMAKE_CXX_COMPILER_ID", ""),
    )
    # Like CMake, use ThinLTO with Clang: it links much faster than full LTO.
    if "Clang" in compiler_ids or "AppleClang" in compiler_ids:
        return "-flto=thin"
    # GCC supports parallel LTO partitioning with -flto=auto.
    return "-flto=auto"


def position_independent_flags(
    variables: dict[str, str], value: str, executable: bool
) -> list[str]:
    """What the sources of a target whose POSITION_INDEPENDENT_CODE is
    ``value`` are compiled with. On Windows, there's no flag for it."""
    if not is_on(value) or is_truthy(variables.get("WIN32", "")):
        return []
    return ["-fPIE" if executable else "-fPIC"]


def pie_link_options(
    variables: dict[str, str], language: str, pie: bool
) -> list[str]:
    """The options for linking an executable that is position-independent, or
    one that isn't. There are none on Windows.

    Like CMAKE_<LANG>_LINK_OPTIONS_PIE and CMAKE_<LANG>_LINK_OPTIONS_NO_PIE of
    CMake.
    """
    if is_truthy(variables.get("WIN32", "")):
        return []
    compiler_id = variables.get(f"CMAKE_{language}_COMPILER_ID", "")
    if is_truthy(variables.get("APPLE", "")) and "Clang" in compiler_id:
        return ["-fPIE", "-Xlinker", "-pie"] if pie else ["-Xlinker", "-no_pie"]
    return ["-fPIE", "-pie"] if pie else ["-no-pie"]


def pie_link_flags(
    variables: dict[str, str], language: str, value: str | None
) -> list[str]:
    """What an executable whose POSITION_INDEPENDENT_CODE is ``value``, which
    is None if it isn't set, is linked with.

    Like in CMake, that's nothing unless check_pie_supported() has found out
    that the linker supports it.
    """
    if value is None or value == UNDEFINED_VAR_SENTINEL:
        return []
    pie = is_on(value)
    supported = f"CMAKE_{language}_LINK_{'PIE' if pie else 'NO_PIE'}_SUPPORTED"
    if not is_truthy(variables.get(supported, "")):
        return []
    return pie_link_options(variables, language, pie)


def is_on(value: str) -> bool:
    """Check if a value is one of CMake's true constants (not numbers)."""
    return value.upper() in ("1", "ON", "YES", "TRUE", "Y")


def is_off(value: str) -> bool:
    """Check if a value is one of CMake's false constants (not numbers)."""
    return (
        value.upper() in ("", "0", "OFF", "NO", "FALSE", "N", "IGNORE")
        or value == "NOTFOUND"
        or value.endswith("-NOTFOUND")
    )


def is_constant_truthy(value: str) -> bool:
    """Check if a literal constant is truthy."""
    upper = value.upper()
    if upper in ("1", "ON", "YES", "TRUE", "Y"):
        return True
    try:
        return float(value) != 0
    except ValueError:
        pass
    return False


_VERSION_COMPONENT_RE = re.compile(r"([0-9]*)\.?")


def compare_versions(left: str, right: str) -> int:
    """Compare versions like CMake's VERSION_* operators, returning -1, 0 or 1.

    Like CMake, components are compared as integers for as long as either side
    continues with a digit, so "1.0" equals "1" and "1.2-rc1" equals "1.2".
    """
    i = j = 0
    while True:
        left_match = _VERSION_COMPONENT_RE.match(left, i)
        right_match = _VERSION_COMPONENT_RE.match(right, j)
        assert left_match and right_match  # The pattern also matches nothing
        if not left_match.group(1) and not right_match.group(1):
            return 0
        left_num = int(left_match.group(1) or 0)
        right_num = int(right_match.group(1) or 0)
        if left_num != right_num:
            return -1 if left_num < right_num else 1
        i, j = left_match.end(), right_match.end()


_GENEX_INTEGER_RE = re.compile(
    r"[ \t\n\v\f\r]*([+-]?)(?:(0[xX])([0-9a-fA-F]+)|(0)([0-7]*)|([1-9][0-9]*))"
)


def _parse_genex_integer(text: str) -> int | None:
    """An integer of $<EQUAL:...> like CMake reads it, or None if it isn't one.

    Like C's strtol() with base 0, after leading whitespace and a sign 0x
    starts a hexadecimal number and 0 an octal one. CMake adds 0b for a
    binary one.
    """
    negative = text.startswith("-")
    for prefix in ("0b", "0B", "-0b", "-0B", "+0b", "+0B"):
        if text.startswith(prefix):
            digits = text[len(prefix) :]
            if not re.fullmatch(r"[01]+", digits):
                return None
            value = int(digits, 2)
            return -value if negative else value
    match = _GENEX_INTEGER_RE.fullmatch(text)
    if match is None:
        return None
    sign, hex_prefix, hex_digits, _, octal_digits, decimal = match.groups()
    if hex_prefix:
        value = int(hex_digits, 16)
    elif decimal:
        value = int(decimal)
    else:
        value = int(octal_digits or "0", 8)
    value = -value if sign == "-" else value
    # Like a C long
    if not -(2**63) <= value < 2**63:
        return None
    return value


# How $<LINK_LIBRARY:feature,...> links each of its libraries
_LINK_LIBRARY_FEATURES = {
    "DEFAULT": "{}",
    "FRAMEWORK": "-framework {}",
    "WEAK_FRAMEWORK": "-Wl,-weak_framework,{}",
    "NEEDED_FRAMEWORK": "-Wl,-needed_framework,{}",
    "REEXPORT_FRAMEWORK": "-Wl,-reexport_framework,{}",
}

# The generator expressions of CMake 4.3, for telling the ones that cja
# doesn't support from those that don't exist
_CMAKE_GENEX_NAMES = frozenset(
    {
        "AND", "ANGLE-R", "BOOL", "BUILD_INTERFACE", "BUILD_LOCAL_INTERFACE",
        "C_COMPILER_FRONTEND_VARIANT", "C_COMPILER_ID",
        "C_COMPILER_LINKER_FRONTEND_VARIANT", "C_COMPILER_LINKER_ID",
        "C_COMPILER_VERSION", "COMMA", "COMMAND_CONFIG", "COMPILE_FEATURES",
        "COMPILE_LANG_AND_ID", "COMPILE_LANGUAGE", "COMPILE_ONLY", "CONFIG",
        "CONFIGURATION", "CUDA_COMPILER_FRONTEND_VARIANT", "CUDA_COMPILER_ID",
        "CUDA_COMPILER_LINKER_FRONTEND_VARIANT", "CUDA_COMPILER_LINKER_ID",
        "CUDA_COMPILER_VERSION", "CXX_COMPILER_FRONTEND_VARIANT", "CXX_COMPILER_ID",
        "CXX_COMPILER_LINKER_FRONTEND_VARIANT", "CXX_COMPILER_LINKER_ID",
        "CXX_COMPILER_VERSION", "DEVICE_LINK", "EQUAL", "FILE_SET_EXISTS",
        "FILE_SET_PROPERTY", "FILTER", "GENEX_EVAL", "HIP_COMPILER_FRONTEND_VARIANT",
        "HIP_COMPILER_ID", "HIP_COMPILER_LINKER_FRONTEND_VARIANT",
        "HIP_COMPILER_LINKER_ID", "HIP_COMPILER_VERSION", "HOST_LINK", "IF", "IN_LIST",
        "INSTALL_INTERFACE", "INSTALL_PREFIX", "ISPC_COMPILER_FRONTEND_VARIANT",
        "ISPC_COMPILER_ID", "ISPC_COMPILER_VERSION", "JOIN", "LINK_GROUP",
        "LINK_LANG_AND_ID", "LINK_LANGUAGE", "LINK_LIBRARY", "LINK_ONLY", "LIST",
        "LOWER_CASE", "MAKE_C_IDENTIFIER", "NOT", "OBJC_COMPILER_FRONTEND_VARIANT",
        "OBJC_COMPILER_ID", "OBJC_COMPILER_LINKER_FRONTEND_VARIANT",
        "OBJC_COMPILER_LINKER_ID", "OBJC_COMPILER_VERSION",
        "OBJCXX_COMPILER_FRONTEND_VARIANT", "OBJCXX_COMPILER_ID",
        "OBJCXX_COMPILER_LINKER_FRONTEND_VARIANT", "OBJCXX_COMPILER_LINKER_ID",
        "OBJCXX_COMPILER_VERSION", "OR", "OUTPUT_CONFIG", "PATH", "PATH_EQUAL",
        "PLATFORM_ID", "QUOTE", "REMOVE_DUPLICATES", "SEMICOLON", "SHELL_PATH",
        "SOURCE_EXISTS", "SOURCE_PROPERTY", "STREQUAL", "STRGREATER",
        "STRGREATER_EQUAL", "STRING", "STRLESS", "STRLESS_EQUAL",
        "TARGET_BUNDLE_CONTENT_DIR", "TARGET_BUNDLE_DIR", "TARGET_BUNDLE_DIR_NAME",
        "TARGET_EXISTS", "TARGET_FILE", "TARGET_FILE_BASE_NAME", "TARGET_FILE_DIR",
        "TARGET_FILE_NAME", "TARGET_FILE_PREFIX", "TARGET_FILE_SUFFIX",
        "TARGET_GENEX_EVAL", "TARGET_IMPORT_FILE", "TARGET_IMPORT_FILE_BASE_NAME",
        "TARGET_IMPORT_FILE_DIR", "TARGET_IMPORT_FILE_NAME",
        "TARGET_IMPORT_FILE_PREFIX", "TARGET_IMPORT_FILE_SUFFIX",
        "TARGET_INTERMEDIATE_DIR", "TARGET_LINKER_FILE", "TARGET_LINKER_FILE_BASE_NAME",
        "TARGET_LINKER_FILE_DIR", "TARGET_LINKER_FILE_NAME",
        "TARGET_LINKER_FILE_PREFIX", "TARGET_LINKER_FILE_SUFFIX",
        "TARGET_LINKER_IMPORT_FILE", "TARGET_LINKER_IMPORT_FILE_BASE_NAME",
        "TARGET_LINKER_IMPORT_FILE_DIR", "TARGET_LINKER_IMPORT_FILE_NAME",
        "TARGET_LINKER_IMPORT_FILE_PREFIX", "TARGET_LINKER_IMPORT_FILE_SUFFIX",
        "TARGET_LINKER_LIBRARY_FILE", "TARGET_LINKER_LIBRARY_FILE_BASE_NAME",
        "TARGET_LINKER_LIBRARY_FILE_DIR", "TARGET_LINKER_LIBRARY_FILE_NAME",
        "TARGET_LINKER_LIBRARY_FILE_PREFIX", "TARGET_LINKER_LIBRARY_FILE_SUFFIX",
        "TARGET_NAME", "TARGET_NAME_IF_EXISTS", "TARGET_OBJECTS", "TARGET_PDB_FILE",
        "TARGET_PDB_FILE_BASE_NAME", "TARGET_PDB_FILE_DIR", "TARGET_PDB_FILE_NAME",
        "TARGET_POLICY", "TARGET_PROPERTY", "TARGET_RUNTIME_DLL_DIRS",
        "TARGET_RUNTIME_DLLS", "TARGET_SONAME_FILE", "TARGET_SONAME_FILE_DIR",
        "TARGET_SONAME_FILE_NAME", "TARGET_SONAME_IMPORT_FILE",
        "TARGET_SONAME_IMPORT_FILE_DIR", "TARGET_SONAME_IMPORT_FILE_NAME", "UPPER_CASE",
        "VERSION_EQUAL", "VERSION_GREATER", "VERSION_GREATER_EQUAL", "VERSION_LESS",
        "VERSION_LESS_EQUAL",
    }
)

# Expressions that CMake requires exactly one parameter of: those that take
# it with its commas aren't among them.
_ONE_PARAMETER_GENEX = frozenset(
    {"BOOL", "NOT", "REMOVE_DUPLICATES", "TARGET_EXISTS", "TARGET_NAME_IF_EXISTS"}
)
# The same, but a comma is part of the parameter.
_CONTENT_PARAMETER_GENEX = frozenset({"LOWER_CASE", "UPPER_CASE", "MAKE_C_IDENTIFIER"})

# $<TARGET_<kind>FILE<part>:...>, except $<TARGET_FILE:...> and
# $<TARGET_FILE_DIR:...>: the kind of file and the part of its path
_TARGET_ARTIFACT_RE = re.compile(
    r"TARGET_(LINKER_LIBRARY_|LINKER_IMPORT_|LINKER_|SONAME_IMPORT_|SONAME_|IMPORT_|)"
    r"FILE(_NAME|_DIR|_BASE_NAME|_PREFIX|_SUFFIX|)"
)

# The comparisons of two values: what's compared and the orders (-1 for less,
# 0 for equal, 1 for greater) for which they are true
_GENEX_COMPARISONS: dict[str, tuple[str, tuple[int, ...]]] = {
    "EQUAL": ("INTEGER", (0,)),
    "VERSION_LESS": ("VERSION", (-1,)),
    "VERSION_LESS_EQUAL": ("VERSION", (-1, 0)),
    "VERSION_EQUAL": ("VERSION", (0,)),
    "VERSION_GREATER_EQUAL": ("VERSION", (0, 1)),
    "VERSION_GREATER": ("VERSION", (1,)),
    "STRLESS": ("STR", (-1,)),
    "STRLESS_EQUAL": ("STR", (-1, 0)),
    "STRGREATER_EQUAL": ("STR", (0, 1)),
    "STRGREATER": ("STR", (1,)),
}

_TARGET_OBJECTS = re.compile(r"\$<TARGET_OBJECTS:([^<>;]+)>")


def target_objects_genex(target: str) -> str:
    """``$<TARGET_OBJECTS:target>``, as it's kept among a target's sources."""
    return f"$<TARGET_OBJECTS:{target}>"


def target_objects_target(source: str) -> str | None:
    """The target whose objects a source stands for, if it's
    ``$<TARGET_OBJECTS:tgt>``, else None."""
    match = _TARGET_OBJECTS.fullmatch(source)
    return match.group(1) if match else None


class HeadTargetNeeded(Exception):
    """A generator expression is about the target being built, which isn't known."""


class CompileLanguageNeeded(Exception):
    """A generator expression is about the language being compiled, which isn't known."""


class GeneratorExpressionError(Exception):
    """A generator expression is invalid, or cja doesn't support it."""


class LinkLanguageNeeded(Exception):
    """A generator expression is about the language that a target is linked
    as, which isn't known yet: like in CMake, it's evaluated when linking."""


class TargetsNeeded(Exception):
    """A generator expression is about a target, e.g. its file or whether it
    exists, which isn't known yet: like in CMake, it's evaluated once all
    targets are."""


@dataclass(frozen=True)
class TargetInfo:
    """What generator expressions about a target need to know of it."""

    # Like the TYPE property, e.g. STATIC_LIBRARY, or UNKNOWN for an imported
    # target that only carries flags
    type: str
    # Its file, if it has one: the absolute path of its directory and the
    # parts of its name
    directory: str = ""
    prefix: str = ""
    base_name: str = ""
    postfix: str = ""
    suffix: str = ""
    # Whether it's an imported library of add_library(), whose file is the
    # one that its IMPORTED_LOCATION is set to
    imported: bool = False

    @property
    def file_name(self) -> str:
        return f"{self.prefix}{self.base_name}{self.postfix}{self.suffix}"

    def has_file(self, kind: str) -> bool:
        """Whether there's a file of a kind of $<TARGET_<kind>FILE:...>, e.g.
        "LINKER_". On Windows, cja doesn't know import libraries."""
        if not self.directory:
            return False
        dll_platform = platform.system() == "Windows"
        if kind == "":
            return True
        if kind in ("LINKER_", "LINKER_LIBRARY_"):
            return self.type in ("STATIC_LIBRARY", "UNKNOWN_LIBRARY") or (
                self.type in ("SHARED_LIBRARY", "MODULE_LIBRARY") and not dll_platform
            )
        if kind == "SONAME_":
            return self.type == "SHARED_LIBRARY" and not dll_platform
        # Import files only exist on Windows, and on macOS with ENABLE_EXPORTS.
        return False


def strip_generator_expressions(
    value: str,
    variables: dict[str, str] | None = None,
    target_file_dirs: dict[str, str] | None = None,
    target_files: dict[str, str] | None = None,
    compile_language: str | None = None,
    target_property: Callable[[str, str], str | None] | None = None,
    target_objects: Callable[[str], str] | None = None,
    current_target: str | None = None,
    require_current_target: bool = False,
    require_compile_language: bool = False,
    target_file_uses: list[str] | None = None,
    require_targets: bool = False,
    targets: Mapping[str, TargetInfo] | None = None,
    link_language: str | None = None,
    require_link_language: bool = False,
    on_error: Callable[[str], None] | None = None,
) -> str:
    """Strip or evaluate common CMake generator expressions.

    ``target_property`` looks up ``$<TARGET_PROPERTY:tgt,prop>``; without it
    that is empty.

    ``current_target`` is the target being built, which ``$<TARGET_PROPERTY:prop>``
    is about. Without one that is empty too, or with ``require_current_target``
    it raises HeadTargetNeeded, for evaluating the expression once it's known.

    ``target_objects`` gives what ``$<TARGET_OBJECTS:tgt>`` becomes; without
    it that is empty too.

    ``target_file_uses`` gets the names of the targets that a
    ``$<TARGET_FILE:tgt>`` is evaluated for: like in CMake, what uses the file
    of a target depends on that target.

    ``targets`` are all targets, aliases included, for the other generator
    expressions about targets, like ``$<TARGET_EXISTS:tgt>``.

    Without ``target_files``, ``target_file_dirs`` and ``targets``, what
    needs them is empty, or with ``require_targets`` it raises TargetsNeeded.

    ``link_language`` is the language that the target is linked as, for
    ``$<LINK_LANGUAGE:...>``. Without one, that and the like are false, or
    with ``require_link_language`` they raise LinkLanguageNeeded.

    ``on_error`` is told about an expression that's invalid, like CMake
    rejects it, or that cja doesn't support, with a message about it. Like
    what CMake rejects, that's empty.

    ``compile_language`` is the language being compiled (e.g. ``"C"``,
    ``"CXX"``, ``"ASM"``).  When provided, ``$<COMPILE_LANGUAGE:LANG[,...]>``
    is evaluated against it.  When ``None`` (target-level evaluation without
    a specific source), language-gated expressions evaluate to false so they
    do not leak into all sources. With ``require_compile_language`` they raise
    CompileLanguageNeeded instead, for evaluating the expression per language.
    """
    variables = variables or {}
    # How many expressions were reported, so that a condition that is empty
    # because of one isn't reported as well
    errors = 0

    def fail(message: str) -> str:
        nonlocal errors
        errors += 1
        if on_error is not None:
            on_error(message)
        return ""

    def invalid(content: str, message: str) -> str:
        return fail(f"generator expression $<{content}>: {message}")

    def unsupported(content: str) -> str:
        return fail(f"generator expression $<{content}> isn't supported")

    def parameters(content: str, count: int) -> list[str] | None:
        """The parameters of an expression with a number of them, or None
        after reporting that it has another one."""
        name, colon, rest = content.partition(":")
        args = split_top_level(rest, ",") if colon else []
        if len(args) == count:
            return args
        invalid(
            content,
            f"$<{name}> expression requires {count} comma separated parameters,"
            f" but got {len(args)} instead.",
        )
        return None

    def zero_or_one(text: str) -> str | None:
        """What evaluates to 0 or 1, or None if it doesn't (it's reported by
        the caller unless something in it already was)."""
        value = expand_text(text)
        return value if value in ("0", "1") else None

    def split_top_level(text: str, sep: str, maxsplit: int = -1) -> list[str]:
        parts: list[str] = []
        depth = 0
        i = 0
        start = 0
        splits = 0
        while i < len(text):
            if text.startswith("$<", i):
                depth += 1
                i += 2
                continue
            if text[i] == ">" and depth > 0:
                depth -= 1
                i += 1
                continue
            if text[i] == sep and depth == 0 and (maxsplit < 0 or splits < maxsplit):
                parts.append(text[start:i])
                start = i + 1
                splits += 1
            i += 1
        parts.append(text[start:])
        return parts

    def find_genex_end(text: str, start: int) -> int:
        depth = 1
        i = start + 2
        while i < len(text):
            if text.startswith("$<", i):
                depth += 1
                i += 2
                continue
            if text[i] == ">":
                depth -= 1
                if depth == 0:
                    return i
            i += 1
        return -1

    def target_without_file(content: str, target_name: str) -> str:
        """What $<TARGET_FILE:...> and the like are of a target without a
        file: nothing, after reporting why if all targets are known."""
        if targets is None:
            return ""
        info = targets.get(target_name)
        if info is None:
            return invalid(content, f'No target "{target_name}"')
        if info.type == "UNKNOWN":
            # The file of an imported target that only carries flags, which
            # cja doesn't know
            return unsupported(content)
        if info.imported and info.type not in ("INTERFACE_LIBRARY", "OBJECT_LIBRARY"):
            return invalid(
                content, f'IMPORTED_LOCATION not set for imported target "{target_name}".'
            )
        return invalid(content, f'Target "{target_name}" is not an executable or library.')

    def eval_genex_content(content: str) -> str:
        # The name of the expression, and what follows it
        name, colon, rest = content.partition(":")
        if (name in _ONE_PARAMETER_GENEX or name in _CONTENT_PARAMETER_GENEX) and (
            not colon
            or (name in _ONE_PARAMETER_GENEX and len(split_top_level(rest, ",")) > 1)
        ):
            return invalid(content, f"$<{name}> expression requires exactly one parameter.")
        if content.startswith("BUILD_INTERFACE:"):
            return expand_text(content[len("BUILD_INTERFACE:") :])
        if content.startswith("INSTALL_INTERFACE:"):
            return ""
        if content == "SEMICOLON":
            return ";"
        if content == "COMMA":
            return ","
        if content == "ANGLE-R":
            return ">"
        if content == "QUOTE":
            return '"'
        if content.startswith("MAKE_C_IDENTIFIER:"):
            # Like CMake, each byte of the UTF-8 text that can't be in an
            # identifier is replaced.
            text = expand_text(content[len("MAKE_C_IDENTIFIER:") :])
            identifier = "".join(
                chr(byte) if chr(byte).isascii() and (chr(byte).isalnum() or byte == 95)
                else "_"
                for byte in text.encode()
            )
            return f"_{identifier}" if identifier[:1].isdigit() else identifier
        if content.startswith("REMOVE_DUPLICATES:"):
            items = expand_text(content[len("REMOVE_DUPLICATES:") :]).split(";")
            return ";".join(dict.fromkeys(items))
        if name == "FILTER":
            args = parameters(content, 3)
            if args is None:
                return ""
            items_text, mode, regex = (expand_text(arg) for arg in args)
            if mode not in ("INCLUDE", "EXCLUDE"):
                return invalid(
                    content,
                    "$<FILTER:...> second parameter must be either INCLUDE or EXCLUDE",
                )
            if not items_text:
                return ""
            pattern = re.compile(cmake_regex_to_python(regex))
            return ";".join(
                item
                for item in items_text.split(";")
                if (pattern.search(item) is not None) == (mode == "INCLUDE")
            )
        if content.startswith("SHELL_PATH:"):
            # Each of the paths of a list, joined like in PATH
            paths = expand_text(content[len("SHELL_PATH:") :]).split(";")
            for path in paths:
                if not is_cmake_absolute_path(path):
                    return invalid(content, f'"{path}" is not an absolute path.')
            if platform.system() == "Windows":
                return ";".join(path.replace("/", "\\") for path in paths)
            return ":".join(paths)
        if name == "JOIN":
            # $<JOIN:list,glue>: everything after the first comma is the glue
            args = split_top_level(rest, ",", maxsplit=1) if colon else []
            if len(args) != 2:
                return invalid(
                    content,
                    "$<JOIN> expression requires 2 comma separated parameters,"
                    f" but got {len(args)} instead.",
                )
            items = [item for item in expand_text(args[0]).split(";") if item]
            return expand_text(args[1]).join(items)
        if content.startswith("BOOL:"):
            arg = expand_text(content[len("BOOL:") :])
            return "1" if is_truthy(arg) else "0"
        if name == "NOT":
            before = errors
            value = zero_or_one(rest)
            if value is None:
                if errors == before:
                    invalid(
                        content,
                        "$<NOT> parameter must resolve to exactly one '0' or '1' value.",
                    )
                return ""
            return "0" if value == "1" else "1"
        if name in ("AND", "OR") and colon:
            # Like in CMake, the first parameter that decides is the last one
            # that's evaluated.
            decisive = "0" if name == "AND" else "1"
            for arg in split_top_level(rest, ","):
                before = errors
                value = zero_or_one(arg)
                if value is None:
                    if errors == before:
                        invalid(
                            content,
                            f"Parameters to $<{name}> must resolve to either '0' or '1'.",
                        )
                    return ""
                if value == decisive:
                    return decisive
            return "1" if name == "AND" else "0"
        if name == "STREQUAL":
            args = parameters(content, 2)
            if args is None:
                return ""
            return "1" if expand_text(args[0]) == expand_text(args[1]) else "0"
        if name in _GENEX_COMPARISONS:
            args = parameters(content, 2)
            if args is None:
                return ""
            left, right = (expand_text(arg) for arg in args)
            kind, accepts = _GENEX_COMPARISONS[name]
            if kind == "VERSION":
                order = compare_versions(left, right)
            elif kind == "STR":
                order = (left > right) - (left < right)
            else:
                numbers = _parse_genex_integer(left), _parse_genex_integer(right)
                for number, text in zip(numbers, (left, right), strict=True):
                    if number is None:
                        return invalid(
                            content, f"$<EQUAL> parameter {text} is not a valid integer."
                        )
                assert numbers[0] is not None and numbers[1] is not None
                order = (numbers[0] > numbers[1]) - (numbers[0] < numbers[1])
            return "1" if order in accepts else "0"
        if name == "IN_LIST":
            args = parameters(content, 2)
            if args is None:
                return ""
            # Like in CMake, the list may have empty elements, but a list
            # isn't an element of another one.
            item = expand_text(args[0])
            return "1" if item in expand_text(args[1]).split(";") else "0"
        if content == "CXX_COMPILER_ID":
            return variables.get("CMAKE_CXX_COMPILER_ID", "")
        if content == "C_COMPILER_ID":
            return variables.get("CMAKE_C_COMPILER_ID", "")
        if content == "CXX_COMPILER_VERSION":
            return variables.get("CMAKE_CXX_COMPILER_VERSION", "")
        if content == "C_COMPILER_VERSION":
            return variables.get("CMAKE_C_COMPILER_VERSION", "")
        if content.startswith("CXX_COMPILER_ID:"):
            args = [
                a for a in split_top_level(content[len("CXX_COMPILER_ID:") :], ",") if a
            ]
            current = variables.get("CMAKE_CXX_COMPILER_ID", "")
            return "1" if current and current in args else "0"
        if name in ("C_COMPILER_FRONTEND_VARIANT", "CXX_COMPILER_FRONTEND_VARIANT"):
            current = variables.get(f"CMAKE_{name}", "")
            if not colon:
                return current
            variants = [expand_text(a) for a in split_top_level(rest, ",")]
            return "1" if current and current in variants else "0"
        if name == "COMPILE_LANG_AND_ID" and colon:
            # $<COMPILE_LANG_AND_ID:language,compiler_ids...>
            args = split_top_level(rest, ",")
            if len(args) < 2:
                return invalid(
                    content,
                    "$<COMPILE_LANG_AND_ID> expression requires at least two parameters.",
                )
            if compile_language is None:
                if require_compile_language:
                    raise CompileLanguageNeeded
                return "0"
            language, *ids = (expand_text(arg) for arg in args)
            current = variables.get(f"CMAKE_{language}_COMPILER_ID", "")
            return "1" if compile_language == language and current in ids else "0"
        if name in ("LINK_LANGUAGE", "LINK_LANG_AND_ID"):
            if link_language is None and require_link_language:
                raise LinkLanguageNeeded
            if not colon:
                return (link_language or "") if name == "LINK_LANGUAGE" else ""
            args = [expand_text(arg) for arg in split_top_level(rest, ",")]
            if link_language is None:
                return "0"
            if name == "LINK_LANGUAGE":
                return "1" if link_language in args else "0"
            language, *ids = args
            current = variables.get(f"CMAKE_{language}_COMPILER_ID", "")
            return "1" if link_language == language and current in ids else "0"
        if name in ("LINK_ONLY", "COMPILE_ONLY", "HOST_LINK", "BUILD_LOCAL_INTERFACE"):
            # cja takes the usage requirements of what's linked and links
            # what's used, also with $<LINK_ONLY:...> and $<COMPILE_ONLY:...>.
            return expand_text(rest)
        if name == "DEVICE_LINK" and colon:
            # Only for CUDA
            return ""
        if content.startswith("C_COMPILER_ID:"):
            args = [
                a for a in split_top_level(content[len("C_COMPILER_ID:") :], ",") if a
            ]
            current = variables.get("CMAKE_C_COMPILER_ID", "")
            return "1" if current and current in args else "0"
        if content == "PLATFORM_ID":
            return variables.get("CMAKE_SYSTEM_NAME", "")
        if content.startswith("PLATFORM_ID:"):
            platforms = [
                expand_text(a)
                for a in split_top_level(content[len("PLATFORM_ID:") :], ",")
            ]
            current = variables.get("CMAKE_SYSTEM_NAME", "")
            return "1" if current and current in platforms else "0"
        if content.startswith("TARGET_FILE_DIR:"):
            target_name = expand_text(content[len("TARGET_FILE_DIR:") :])
            if target_file_dirs is None and require_targets:
                raise TargetsNeeded
            if target_file_dirs and target_name in target_file_dirs:
                return target_file_dirs[target_name]
            return target_without_file(content, target_name)
        if content.startswith("TARGET_FILE:"):
            target_name = expand_text(content[len("TARGET_FILE:") :])
            if target_files is None and require_targets:
                raise TargetsNeeded
            if target_files and target_name in target_files:
                if target_file_uses is not None and target_name not in target_file_uses:
                    target_file_uses.append(target_name)
                return target_files[target_name]
            return target_without_file(content, target_name)
        if content.startswith("TARGET_PROPERTY:"):
            prop_args = split_top_level(content[len("TARGET_PROPERTY:") :], ",")
            if len(prop_args) > 2:
                return invalid(
                    content, "$<TARGET_PROPERTY:...> expression requires one or two parameters"
                )
            if len(prop_args) == 2 and targets is not None:
                target_name = expand_text(prop_args[0])
                if target_name not in targets:
                    return invalid(content, f'Target "{target_name}" not found.')
            if len(prop_args) == 1:
                if current_target is None:
                    if require_current_target:
                        raise HeadTargetNeeded
                    return ""
                prop_args.insert(0, current_target)
            if target_property is None or len(prop_args) != 2:
                return ""
            value = target_property(
                expand_text(prop_args[0]), expand_text(prop_args[1])
            )
            return value or ""
        if name in ("TARGET_EXISTS", "TARGET_NAME_IF_EXISTS") and colon:
            target_name = expand_text(rest)
            if not target_name:
                return invalid(
                    content,
                    f"$<{name}:tgt> expression requires a non-empty valid target name.",
                )
            if targets is None:
                if require_targets:
                    raise TargetsNeeded
                return ""
            exists = target_name in targets
            if name == "TARGET_EXISTS":
                return "1" if exists else "0"
            return target_name if exists else ""
        if name in ("TARGET_RUNTIME_DLLS", "TARGET_RUNTIME_DLL_DIRS") and colon:
            # Only DLL platforms have any. cja doesn't know them on Windows.
            return unsupported(content) if platform.system() == "Windows" else ""
        if name == "TARGET_NAME" and colon:
            return expand_text(rest)
        if name == "TARGET_POLICY" and colon:
            # cja has the NEW behavior of all policies.
            return "1"
        artifact = _TARGET_ARTIFACT_RE.fullmatch(name)
        if artifact and colon:
            kind, part = artifact.groups()
            args = split_top_level(rest, ",")
            target_name = expand_text(args[0])
            option = expand_text(args[1]) if part == "_BASE_NAME" and len(args) == 2 else ""
            if option not in ("", "POSTFIX:INCLUDE", "POSTFIX:EXCLUDE"):
                return invalid(
                    content,
                    'Wrong second parameter: "POSTFIX:INCLUDE" or "POSTFIX:EXCLUDE"'
                    " is expected",
                )
            with_postfix = option != "POSTFIX:EXCLUDE"
            if targets is None:
                if require_targets:
                    raise TargetsNeeded
                return ""
            info = targets.get(target_name)
            if info is None or not info.directory:
                return target_without_file(content, target_name)
            kind_name = f"TARGET_{kind}FILE"
            if kind == "LINKER_" and info.type == "EXECUTABLE":
                return invalid(
                    content,
                    f"{kind_name} is allowed only for libraries and executables with"
                    " ENABLE_EXPORTS.",
                )
            if kind == "LINKER_LIBRARY_" and info.type == "EXECUTABLE":
                return invalid(
                    content, f"{kind_name} is allowed only for libraries with ENABLE_EXPORTS."
                )
            if kind == "SONAME_" and info.type != "SHARED_LIBRARY":
                return invalid(content, f"{kind_name} is allowed only for SHARED libraries.")
            if not info.has_file(kind):
                # Like CMake, that's empty for an import file without DLLs.
                # cja doesn't know them on Windows.
                if platform.system() == "Windows" and info.type.endswith("_LIBRARY"):
                    return unsupported(content)
                return ""
            if part == "":
                if target_file_uses is not None and target_name not in target_file_uses:
                    target_file_uses.append(target_name)
                return f"{info.directory}/{info.file_name}"
            return {
                "_DIR": info.directory,
                "_NAME": info.file_name,
                "_BASE_NAME": info.base_name + (info.postfix if with_postfix else ""),
                "_PREFIX": info.prefix,
                "_SUFFIX": info.suffix,
            }[part]
        if content.startswith("GENEX_EVAL:"):
            # What the content evaluates to is evaluated once more, e.g. the
            # generator expressions in the value of a property.
            return expand_text(expand_text(content[len("GENEX_EVAL:") :]))
        if content.startswith("TARGET_GENEX_EVAL:"):
            # The same, about another target
            args = split_top_level(content[len("TARGET_GENEX_EVAL:") :], ",", maxsplit=1)
            if len(args) != 2:
                return invalid(
                    content, "$<TARGET_GENEX_EVAL> expression requires 2 parameters."
                )
            if targets is not None and expand_text(args[0]) not in targets:
                return invalid(
                    content,
                    f'$<TARGET_GENEX_EVAL:tgt, ...> target "{expand_text(args[0])}"'
                    " not found.",
                )
            return strip_generator_expressions(
                expand_text(args[1]),
                variables,
                target_file_dirs,
                target_files,
                compile_language,
                target_property,
                target_objects,
                current_target=expand_text(args[0]),
                require_compile_language=require_compile_language,
                target_file_uses=target_file_uses,
                require_targets=require_targets,
                targets=targets,
                link_language=link_language,
                require_link_language=require_link_language,
                on_error=on_error,
            )
        if content.startswith("TARGET_OBJECTS:"):
            if target_objects is None:
                return ""
            return target_objects(expand_text(content[len("TARGET_OBJECTS:") :]))
        if content.startswith("LINK_LIBRARY:"):
            feature, *libraries = split_top_level(
                content[len("LINK_LIBRARY:") :], ","
            )
            link_format = _LINK_LIBRARY_FEATURES.get(expand_text(feature))
            if link_format is None:
                return unsupported(content)
            return ";".join(
                link_format.format(library)
                for item in libraries
                for library in expand_text(item).split(";")
                if library
            )
        if name in ("OUTPUT_CONFIG", "COMMAND_CONFIG") and colon:
            # cja has one configuration.
            return expand_text(rest)
        if content in ("CONFIG", "CONFIGURATION"):
            return variables.get("CMAKE_BUILD_TYPE", "")
        if content.startswith("CONFIG:"):
            current = variables.get("CMAKE_BUILD_TYPE", "")
            cfgs = [
                expand_text(a) for a in split_top_level(content[len("CONFIG:") :], ",")
            ]
            return "1" if any(c and current.lower() == c.lower() for c in cfgs) else "0"
        if content.startswith("LOWER_CASE:"):
            return expand_text(content[len("LOWER_CASE:") :]).lower()
        if content.startswith("UPPER_CASE:"):
            return expand_text(content[len("UPPER_CASE:") :]).upper()
        if content == "COMPILE_LANGUAGE":
            if compile_language is None and require_compile_language:
                raise CompileLanguageNeeded
            return compile_language or ""
        if content.startswith("COMPILE_LANGUAGE:"):
            if compile_language is None:
                if require_compile_language:
                    raise CompileLanguageNeeded
                return "0"
            langs = [
                expand_text(a)
                for a in split_top_level(content[len("COMPILE_LANGUAGE:") :], ",")
            ]
            return "1" if compile_language in langs else "0"

        if name == "IF":
            # $<IF:condition,true_string,false_string>. Like in CMake, only
            # the string that's chosen is evaluated.
            args = parameters(content, 3)
            if args is None:
                return ""
            before = errors
            condition = zero_or_one(args[0])
            if condition is None:
                if errors == before:
                    invalid(
                        content,
                        "First parameter to $<IF> must resolve to exactly one '0' or"
                        " '1' value.",
                    )
                return ""
            return expand_text(args[1] if condition == "1" else args[2])

        # $<condition:string>, where the condition is 0 or 1, also as what an
        # expression evaluates to
        identifier, *string = split_top_level(content, ":", maxsplit=1)
        if "$<" in identifier or identifier in ("0", "1"):
            before = errors
            condition = zero_or_one(identifier)
            if condition is None:
                if errors == before:
                    invalid(content, "Expression did not evaluate to a known generator expression")
                return ""
            return expand_text(string[0]) if condition == "1" and string else ""
        if identifier in _CMAKE_GENEX_NAMES:
            return unsupported(content)
        return invalid(content, "Expression did not evaluate to a known generator expression")

    def expand_text(text: str) -> str:
        out: list[str] = []
        i = 0
        while i < len(text):
            start = text.find("$<", i)
            if start == -1:
                out.append(text[i:])
                break
            out.append(text[i:start])
            end = find_genex_end(text, start)
            if end == -1:
                out.append(text[start:])
                break
            out.append(eval_genex_content(text[start + 2 : end]))
            i = end + 1
        return "".join(out)

    return expand_text(value)


def link_option_args(
    options: list[str],
    variables: dict[str, str],
    target_property: Callable[[str, str], str | None] | None = None,
    current_target: str | None = None,
    target_file_dirs: dict[str, str] | None = None,
    target_files: dict[str, str] | None = None,
    targets: Mapping[str, TargetInfo] | None = None,
    link_language: str | None = None,
    on_error: Callable[[str], None] | None = None,
) -> list[str]:
    """Turn LINK_OPTIONS entries into link command arguments, like CMake.

    Lists are split, ``SHELL:`` groups are split shell-like, ``LINKER:`` items
    are passed to the linker with ``-Wl,`` and repeated options are dropped
    (except within ``SHELL:`` groups).

    ``target_property``, ``current_target``, ``target_file_dirs``,
    ``target_files``, ``targets``, ``link_language`` and ``on_error`` are for
    the generator expressions in them, like for strip_generator_expressions().
    """
    args: list[str] = []
    seen: set[str] = set()
    for option in options:
        evaluated = strip_generator_expressions(
            option,
            variables,
            target_file_dirs,
            target_files,
            target_property=target_property,
            current_target=current_target,
            targets=targets,
            link_language=link_language,
            on_error=on_error,
        )
        for item in evaluated.split(";"):
            linker = item.startswith("LINKER:")
            if linker:
                item = item.removeprefix("LINKER:")
            shell = item.startswith("SHELL:")
            if shell:
                parts = split_flags(item.removeprefix("SHELL:"))
            elif linker:
                parts = item.split(",")
            else:
                parts = [item]
            parts = [part for part in parts if part]
            if linker and parts:
                parts = ["-Wl," + ",".join(parts)]
            for part in parts:
                if shell or part not in seen:
                    seen.add(part)
                    args.append(part)
    return args


def _split_list(value: str, *, genex: bool) -> list[str]:
    """Split a list like CMake's cmExpandList(), keeping empty elements.

    A semicolon doesn't separate elements if it's escaped as ``\\;``, which
    becomes a plain one, or inside square brackets. With ``genex``, it doesn't
    either inside generator expressions.
    """
    if ";" not in value:
        return [value]
    result: list[str] = []
    current: list[str] = []
    genex_depth = 0
    square_nesting = 0
    i = 0
    while i < len(value):
        if genex and value.startswith("$<", i):
            genex_depth += 1
            current.append("$<")
            i += 2
            continue
        ch = value[i]
        if ch == ">" and genex_depth > 0:
            genex_depth -= 1
        elif ch == "\\" and value.startswith(";", i + 1):
            current.append(";")
            i += 2
            continue
        elif ch == "[":
            square_nesting += 1
        elif ch == "]":
            square_nesting -= 1
        elif ch == ";" and genex_depth == 0 and square_nesting == 0:
            result.append("".join(current))
            current = []
            i += 1
            continue
        current.append(ch)
        i += 1
    result.append("".join(current))
    return result


def split_unquoted_list_args(value: str) -> list[str]:
    """Split list arguments like CMake, but not on semicolons inside generator
    expressions, see _split_list()."""
    return _split_list(value, genex=True)


def expand_list(value: str) -> list[str]:
    """The elements of a list like the list() command sees them, including
    empty ones, see _split_list()."""
    return _split_list(value, genex=False) if value else []
