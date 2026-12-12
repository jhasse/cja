"""Built-in find_package() handlers."""

import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from termcolor import colored

from .build_context import BuildContext
from .find_commands import system_prefixes
from .parser import Command
from .targets import ImportedTarget
from .utils import (
    UNDEFINED_VAR_SENTINEL,
    compare_versions,
    is_truthy,
    split_unquoted_list_args,
    status_marker,
)


def _unique_existing_dirs(candidates: list[Path]) -> list[Path]:
    """Return candidate directories that exist, preserving order."""
    result: list[Path] = []
    seen: set[str] = set()
    for candidate in candidates:
        normalized = str(candidate)
        if normalized in seen:
            continue
        seen.add(normalized)
        if candidate.exists() and candidate.is_dir():
            result.append(candidate)
    return result


def _find_first_library(lib_dirs: list[Path], names: list[str]) -> str:
    """Find the first library file matching any provided name."""
    for lib_dir in lib_dirs:
        for name in names:
            candidate = lib_dir / name
            if candidate.exists() and candidate.is_file():
                return str(candidate)
    return ""


def _var_or_env(ctx: BuildContext, *names: str) -> str:
    """Return the first non-empty value from CMake variables or the environment."""
    for name in names:
        value = ctx.variables.get(name, "")
        if value:
            return value
        env_value = os.environ.get(name, "")
        if env_value:
            return env_value
    return ""


def _prefix_path_entries(ctx: BuildContext) -> list[str]:
    """Collect CMAKE_PREFIX_PATH entries from variables and the environment."""
    entries: list[str] = []
    seen: set[str] = set()

    def add(entry: str) -> None:
        path = os.path.expanduser(entry.strip())
        if not path or path in seen:
            return
        seen.add(path)
        entries.append(path)

    cmake_prefix_path = ctx.variables.get("CMAKE_PREFIX_PATH", "")
    for prefix in (
        split_unquoted_list_args(cmake_prefix_path) if cmake_prefix_path else []
    ):
        add(prefix)

    env_prefix_path = os.environ.get("CMAKE_PREFIX_PATH", "")
    for prefix in env_prefix_path.split(os.pathsep) if env_prefix_path else []:
        add(prefix)

    return entries


_WINDOWS_BOOST_ROOT_GLOB = "boost_*"

# Where "b2 install" places Boost on Windows when no prefix is given.
_WINDOWS_BOOST_FIXED_ROOTS = (Path("C:/Boost"),)

# Prebuilt Windows Boost binaries ship their libraries in toolset- and
# architecture-specific directories such as ``lib64-msvc-14.3``.
_WINDOWS_BOOST_LIBRARY_GLOBS = (
    "lib64-msvc-*",
    "lib64-clang-*",
    "lib32-msvc-*",
    "lib32-clang-*",
)


def _version_sort_key(name: str) -> tuple[int, ...]:
    """Return a numeric sort key from a versioned directory name."""
    return tuple(int(part) for part in re.findall(r"\d+", name))


def _sorted_versioned_dirs(parent: Path, pattern: str) -> list[Path]:
    """Return directories in ``parent`` matching ``pattern``, newest first."""
    try:
        matches = [entry for entry in parent.glob(pattern) if entry.is_dir()]
    except OSError:
        return []
    return sorted(
        matches,
        key=lambda entry: (_version_sort_key(entry.name), entry.name),
        reverse=True,
    )


def _windows_boost_root_parents() -> list[Path]:
    """Return directories that hold version-suffixed Boost installs on Windows."""
    parents: list[Path] = []
    seen: set[str] = set()
    candidates = [Path("C:/local")]
    for var in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)"):
        value = os.environ.get(var, "")
        if value:
            candidates.append(Path(value) / "boost")

    for candidate in candidates:
        # ProgramW6432 and ProgramFiles usually name the same directory.
        normalized = str(candidate).casefold()
        if normalized in seen:
            continue
        seen.add(normalized)
        parents.append(candidate)

    return parents


def _windows_boost_root_dirs() -> list[Path]:
    """Return the default Boost install prefixes on Windows, newest version first.

    The Windows installers unpack into a version-suffixed directory such as
    ``C:/local/boost_1_85_0``, so those are globbed rather than hardcoded.
    ``C:/Boost`` covers Boost built from source and installed with b2.
    """
    roots: list[Path] = []
    seen: set[str] = set()

    def add(root: Path) -> None:
        normalized = str(root)
        if normalized in seen:
            return
        seen.add(normalized)
        roots.append(root)

    for parent in _windows_boost_root_parents():
        for root in _sorted_versioned_dirs(parent, _WINDOWS_BOOST_ROOT_GLOB):
            add(root)
    for root in _WINDOWS_BOOST_FIXED_ROOTS:
        add(root)
    return roots


def _boost_root_include_dirs(root: Path) -> list[Path]:
    """Return the header roots to search under a Boost install prefix."""
    # A versioned suffix (include/boost-1_85) wins over a plain include/, and
    # the Windows installers keep headers in the prefix itself.
    dirs = _sorted_versioned_dirs(root / "include", "boost-*")
    dirs.append(root / "include")
    dirs.append(root)
    return dirs


def _boost_root_library_dirs(root: Path) -> list[Path]:
    """Return the library dirs to search under a Boost install prefix."""
    dirs: list[Path] = []
    if platform.system() == "Windows":
        for pattern in _WINDOWS_BOOST_LIBRARY_GLOBS:
            dirs.extend(_sorted_versioned_dirs(root, pattern))
    dirs.append(root / "lib")
    dirs.append(root / "lib64")
    dirs.append(root / "stage" / "lib")
    return dirs


def _boost_hint_include_dirs(ctx: BuildContext) -> list[Path]:
    """Build Boost header search dirs from CMake/env hints (FindBoost-compatible)."""
    dirs: list[Path] = []
    seen: set[str] = set()

    def add(candidate: str) -> None:
        if not candidate:
            return
        path = os.path.expanduser(candidate.strip())
        normalized = str(Path(path))
        if normalized in seen:
            return
        seen.add(normalized)
        dirs.append(Path(path))

    for var in ("BOOST_INCLUDEDIR", "Boost_INCLUDEDIR", "BOOST_INCLUDE_DIR", "Boost_INCLUDE_DIR"):
        add(_var_or_env(ctx, var))

    root = _var_or_env(ctx, "BOOST_ROOT", "BOOSTROOT", "Boost_ROOT")
    if root:
        for include_dir in _boost_root_include_dirs(Path(root)):
            add(str(include_dir))

    for prefix in _prefix_path_entries(ctx):
        for include_dir in _boost_root_include_dirs(Path(prefix)):
            add(str(include_dir))

    return dirs


def _boost_hint_library_dirs(
    ctx: BuildContext, include_dirs: list[str]
) -> list[Path]:
    """Build Boost library search dirs from CMake/env hints (FindBoost-compatible)."""
    dirs: list[Path] = []
    seen: set[str] = set()

    def add(candidate: str) -> None:
        if not candidate:
            return
        path = os.path.expanduser(candidate.strip())
        normalized = str(Path(path))
        if normalized in seen:
            return
        seen.add(normalized)
        dirs.append(Path(path))

    for var in ("BOOST_LIBRARYDIR", "Boost_LIBRARYDIR", "BOOST_LIBRARY_DIR", "Boost_LIBRARY_DIR"):
        add(_var_or_env(ctx, var))

    root = _var_or_env(ctx, "BOOST_ROOT", "BOOSTROOT", "Boost_ROOT")
    if root:
        for lib_dir in _boost_root_library_dirs(Path(root)):
            add(str(lib_dir))

    for include_dir in include_dirs:
        include_path = Path(include_dir)
        # Headers usually live in <prefix>/include, but the Windows installers
        # put them in the prefix itself, so treat both as install prefixes.
        for prefix_path in (include_path.parent, include_path):
            for lib_dir in _boost_root_library_dirs(prefix_path):
                add(str(lib_dir))

    for prefix in _prefix_path_entries(ctx):
        for lib_dir in _boost_root_library_dirs(Path(prefix)):
            add(str(lib_dir))
        add(prefix)

    return dirs


def _default_boost_include_dirs() -> list[Path]:
    """Return the default system include directories searched for Boost headers."""
    if platform.system() == "Windows":
        dirs: list[Path] = []
        for root in _windows_boost_root_dirs():
            dirs.extend(_boost_root_include_dirs(root))
        return dirs
    return [
        Path("/usr/include"),
        Path("/usr/local/include"),
        Path("/opt/homebrew/include"),
    ]


def _default_boost_library_dirs() -> list[Path]:
    """Return the default system library directories searched for Boost libraries."""
    if platform.system() == "Windows":
        dirs: list[Path] = []
        for root in _windows_boost_root_dirs():
            dirs.extend(_boost_root_library_dirs(root))
        return dirs
    return [
        Path("/usr/lib"),
        Path("/usr/lib64"),
        Path("/usr/local/lib"),
        Path("/opt/homebrew/lib"),
    ]


def _default_boost_include_patterns() -> list[str]:
    """Return the glob patterns searched for version-suffixed Boost installs."""
    if platform.system() != "Windows":
        return []
    return [
        str(parent / _WINDOWS_BOOST_ROOT_GLOB)
        for parent in _windows_boost_root_parents()
    ]


def _find_windows_boost_component_library(
    lib_dirs: list[Path], component: str
) -> str:
    """Find a Boost component library using the MSVC naming scheme.

    Prebuilt Windows binaries carry toolset, architecture and version suffixes
    (e.g. ``boost_thread-vc143-mt-x64-1_85.lib``), so the base name has to be
    matched as a prefix. Debug variants (``-gd``) are a last resort.
    """
    base = f"boost_{component.lower()}"
    patterns = (
        f"{base}.lib",
        f"{base}-*.lib",
        f"lib{base}.lib",
        f"lib{base}-*.lib",
    )
    for lib_dir in lib_dirs:
        matches: list[Path] = []
        for pattern in patterns:
            try:
                matches.extend(
                    entry for entry in lib_dir.glob(pattern) if entry.is_file()
                )
            except OSError:
                continue
        if not matches:
            continue
        release = [match for match in matches if "-gd" not in match.stem]
        return str(min(release or matches))
    return ""


def _print_boost_not_found_diagnostics(
    *,
    include_search_dirs: list[Path],
    include_search_patterns: list[str],
    lib_search_candidates: list[Path],
    headers_found: bool,
    missing_components: list[str],
    pkg_config_checked: bool,
    components_requested: bool,
) -> None:
    """Print Boost search locations when find_package(Boost) fails."""
    print("Boost not found. Checked the following locations:", file=sys.stderr)

    if pkg_config_checked:
        print("  pkg-config: boost, boost_headers", file=sys.stderr)

    if not headers_found:
        print("  Headers (boost/version.hpp):", file=sys.stderr)
        for pattern in include_search_patterns:
            print(f"    {Path(pattern) / 'boost' / 'version.hpp'}", file=sys.stderr)
        for include_root in include_search_dirs:
            print(f"    {include_root / 'boost' / 'version.hpp'}", file=sys.stderr)

    if missing_components:
        print(f"  Missing components: {', '.join(missing_components)}", file=sys.stderr)

    if missing_components or (not headers_found and components_requested):
        print("  Libraries:", file=sys.stderr)
        seen: set[str] = set()
        for lib_dir in lib_search_candidates:
            normalized = str(lib_dir)
            if normalized in seen:
                continue
            seen.add(normalized)
            print(f"    {lib_dir}", file=sys.stderr)


def _pkg_config_info(pkg_name: str) -> tuple[bool, str, str, str]:
    """Query pkg-config for a package.

    Returns ``(found, cflags, libs, version)``. ``found`` is False when the
    package is unknown to pkg-config or pkg-config is unavailable.
    """
    try:
        result = subprocess.run(
            ["pkg-config", "--exists", pkg_name],
            capture_output=True,
            check=False,
        )
    except FileNotFoundError:
        return False, "", "", ""
    if result.returncode != 0:
        return False, "", "", ""

    cflags = subprocess.run(
        ["pkg-config", "--cflags", pkg_name],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    libs = subprocess.run(
        ["pkg-config", "--libs", pkg_name],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    version = subprocess.run(
        ["pkg-config", "--modversion", pkg_name],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    return True, cflags, libs, version


def _pkg_config_command(ctx: BuildContext) -> list[str]:
    """How FindPkgConfig runs pkg-config: PKG_CONFIG_EXECUTABLE, which
    find_package(PkgConfig) sets, with the arguments of PKG_CONFIG_ARGN."""

    def variable(name: str) -> str:
        value = ctx.variables.get(name, "")
        return "" if value == UNDEFINED_VAR_SENTINEL else value

    executable = variable("PKG_CONFIG_EXECUTABLE")
    if not executable or executable.endswith("NOTFOUND"):
        executable = "pkg-config"
    arguments = variable("PKG_CONFIG_ARGN")
    return [executable, *(split_unquoted_list_args(arguments) if arguments else [])]


def handle_pkg_get_variable(ctx: BuildContext, cmd: Command, args: list[str]) -> None:
    """Handle pkg_get_variable(<resultVar> <moduleName> <varName>
    [DEFINE_VARIABLES <key>=<value>...]).

    Like in FindPkgConfig, the result is what ``pkg-config --variable`` prints
    as a list of its words, and empty if there's no such module or variable.
    """
    if len(args) < 3:
        ctx.print_error(
            "pkg_get_variable() needs a result variable, a module and a variable",
            cmd.line,
        )
        raise SystemExit(1)
    result_var, module, variable = args[:3]
    # Like in CMake, other arguments after the variable are ignored.
    options = args[3:]
    definitions: list[str] = []
    if "DEFINE_VARIABLES" in options:
        definitions = [
            option
            for option in options[options.index("DEFINE_VARIABLES") + 1 :]
            if option != "DEFINE_VARIABLES"
        ]
    for definition in definitions:
        if not re.fullmatch(r".+=.*", definition, re.DOTALL):
            ctx.print_error(
                "pkg_get_variable(): DEFINE_VARIABLES should contain arguments"
                " in the form of key=value",
                cmd.line,
            )
            raise SystemExit(1)

    command = [
        *_pkg_config_command(ctx),
        f"--variable={variable}",
        *(f"--define-variable={definition}" for definition in definitions),
        module,
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False)
        output = result.stdout if result.returncode == 0 else ""
    except OSError:
        output = ""
    words = re.split(r"[ \r\n;]", output.rstrip())
    ctx.variables[result_var] = ";".join(word for word in words if word)


def _requested_version(args: list[str]) -> tuple[str, bool]:
    """Return the version requested by find_package(<name> [version] [EXACT] ...)."""
    if len(args) > 1 and re.fullmatch(r"\d+(\.\d+)*", args[1]):
        return args[1], "EXACT" in args[2:]
    return "", False


def _version_tuple(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", version))


def _same_major_version_compatible(found: str, requested: str, exact: bool) -> bool:
    """Version check of a SameMajorVersion package config version file."""
    if not requested:
        return True
    if exact:
        # write_basic_package_version_file() compares with STREQUAL, so "3.4"
        # doesn't exactly match "3.4.0".
        return found == requested
    found_parts = _version_tuple(found)
    requested_parts = _version_tuple(requested)
    if not found_parts:
        return False
    return found_parts[0] == requested_parts[0] and found_parts >= requested_parts


_VERSION_REQUEST_RE = re.compile(
    r"(?P<min>\d+(?:\.\d+){0,3})(?:\.\.\.(?P<excl><)?(?P<max>\d+(?:\.\d+){0,3}))?"
)

# find_package() keywords that don't take component names.
_FIND_FLAG_KEYWORDS = {
    "EXACT",
    "QUIET",
    "MODULE",
    "CONFIG",
    "NO_MODULE",
    "NO_POLICY_SCOPE",
    "GLOBAL",
    "NO_DEFAULT_PATH",
    "BYPASS_PROVIDER",
}
# find_package() keywords followed by values that are not components.
_FIND_VALUE_KEYWORDS = {
    "NAMES",
    "CONFIGS",
    "HINTS",
    "PATHS",
    "PATH_SUFFIXES",
    "REGISTRY_VIEW",
}


# find_package() flags that exclude locations cja's config search looks in.
_UNSUPPORTED_FIND_FLAGS = {
    "NO_DEFAULT_PATH",
    "NO_PACKAGE_ROOT_PATH",
    "NO_CMAKE_PATH",
    "NO_CMAKE_ENVIRONMENT_PATH",
    "NO_CMAKE_SYSTEM_PATH",
}


def unsupported_find_package_args(args: list[str]) -> list[str]:
    """Return the find_package() options that cja's search ignores."""
    unsupported: list[str] = []
    keyword = ""
    for arg in args[1:]:
        upper = arg.upper()
        if upper in _FIND_VALUE_KEYWORDS:
            keyword = upper
        elif (
            upper in _FIND_FLAG_KEYWORDS
            or upper.startswith("NO_")
            or upper in ("REQUIRED", "COMPONENTS", "OPTIONAL_COMPONENTS")
        ):
            keyword = ""
            if upper in _UNSUPPORTED_FIND_FLAGS:
                unsupported.append(upper)
        elif keyword and keyword != "REGISTRY_VIEW" and arg:
            unsupported.append(keyword)
    return unsupported


_PACKAGE_VERSION_RE = re.compile(r'set\(\s*PACKAGE_VERSION\s+"?(\d[^")\s]*)"?\s*\)')


def _config_file_in(directory: Path, package_name: str) -> Path | None:
    for filename in (
        f"{package_name}Config.cmake",
        f"{package_name.lower()}-config.cmake",
    ):
        candidate = directory / filename
        if candidate.is_file():
            return candidate
    return None


def _name_dirs(parent: Path, package_name: str) -> list[Path]:
    """Subdirectories matching CMake's case-insensitive ``<name>*`` pattern."""
    try:
        return sorted(
            p
            for p in parent.iterdir()
            if p.is_dir() and p.name.lower().startswith(package_name.lower())
        )
    except OSError:
        return []


def _config_search_prefixes(ctx: BuildContext, package_name: str) -> list[Path]:
    prefixes: list[str] = []
    root = _var_or_env(ctx, f"{package_name}_ROOT", f"{package_name.upper()}_ROOT")
    if root:
        prefixes.extend(split_unquoted_list_args(root))
    prefixes.extend(_prefix_path_entries(ctx))
    prefixes.extend(system_prefixes(ctx))
    return [Path(p) for p in dict.fromkeys(prefixes) if p]


def _config_version_compatible(
    config_file: Path, package_name: str, requested: str, exact: bool
) -> tuple[bool, str]:
    """Read PACKAGE_VERSION from the config's version file, if there is one.

    The version file isn't evaluated; a found version satisfies a request when
    it's at least as new (or equal, for EXACT), like AnyNewerVersion.
    """
    for filename in (
        f"{package_name}ConfigVersion.cmake",
        f"{package_name.lower()}-config-version.cmake",
    ):
        version_file = config_file.parent / filename
        if version_file.is_file():
            match = _PACKAGE_VERSION_RE.search(version_file.read_text(errors="replace"))
            if match:
                found = match.group(1)
                if not requested:
                    return True, found
                cmp = compare_versions(found, requested)
                return (cmp == 0 if exact else cmp >= 0), found
    return True, ""


def find_package_config_file(
    ctx: BuildContext, package_name: str, args: list[str]
) -> tuple[Path, str] | None:
    """Locate ``<Pkg>Config.cmake``/``<pkg>-config.cmake`` for config mode.

    Searches ``<Pkg>_DIR``, then ``<Pkg>_ROOT``, ``CMAKE_PREFIX_PATH`` and the
    system prefixes using CMake's (Unix and Windows) directory layouts.
    Returns the file and the version read from its version file, if any.
    """
    requested, exact = _requested_version(args)
    candidates: list[Path] = []
    package_dir = ctx.variables.get(f"{package_name}_DIR", "")
    if package_dir and not package_dir.endswith("NOTFOUND"):
        candidates.append(Path(package_dir))
    for prefix in _config_search_prefixes(ctx, package_name):
        candidates.extend([prefix, prefix / "cmake", prefix / "CMake"])
        if platform.system() == "Windows":
            for d in _name_dirs(prefix, package_name):
                candidates.extend([d, d / "cmake", d / "CMake"])
        lib_dirs = sorted(p for p in prefix.glob("lib*") if p.is_dir())
        lib_dirs += sorted((prefix / "lib").glob("*-linux-*"))
        lib_dirs.append(prefix / "share")
        for lib_dir in lib_dirs:
            candidates.extend(_name_dirs(lib_dir / "cmake", package_name))
            for d in _name_dirs(lib_dir, package_name):
                candidates.extend([d, d / "cmake", d / "CMake"])

    for directory in candidates:
        config_file = _config_file_in(directory, package_name)
        if config_file is None:
            continue
        compatible, version = _config_version_compatible(
            config_file, package_name, requested, exact
        )
        if compatible:
            return config_file, version
    return None


def record_find_package_result(
    ctx: BuildContext, package_name: str, args: list[str]
) -> None:
    """Record the outcome of ``find_package()`` in global properties.

    Like CMake, ``PACKAGES_FOUND`` and ``PACKAGES_NOT_FOUND`` list the
    packages, and ``_CMAKE_<Pkg>_*`` properties tell whether the call was QUIET
    or REQUIRED and which version it asked for. FeatureSummary.cmake reads them.
    """
    props = ctx.global_properties
    props[f"_CMAKE_{package_name}_TRANSITIVE_DEPENDENCY"] = "False"

    found = is_truthy(ctx.variables.get(f"{package_name}_FOUND", "")) or is_truthy(
        ctx.variables.get(f"{package_name.upper()}_FOUND", "")
    )
    found_prop = "PACKAGES_FOUND" if found else "PACKAGES_NOT_FOUND"
    for prop in ("PACKAGES_FOUND", "PACKAGES_NOT_FOUND"):
        packages = [
            name for name in props.get(prop, "").split(";") if name and name != package_name
        ]
        if prop == found_prop:
            packages.append(package_name)
        if packages:
            props[prop] = ";".join(packages)
        else:
            props.pop(prop, None)

    keywords = {arg.upper() for arg in args[1:]}
    props[f"_CMAKE_{package_name}_QUIET"] = "TRUE" if "QUIET" in keywords else "FALSE"

    version_info = ""
    if len(args) > 1 and (match := _VERSION_REQUEST_RE.fullmatch(args[1])):
        if match.group("max"):
            version_info = args[1]
        else:
            version_info = f"{'==' if 'EXACT' in keywords else '>='} {args[1]}"
    props[f"_CMAKE_{package_name}_REQUIRED_VERSION"] = version_info

    if "REQUIRED" in keywords:
        props[f"_CMAKE_{package_name}_TYPE"] = "REQUIRED"


def save_find_request(ctx: BuildContext, package_name: str) -> dict[str, str]:
    """Return the ``<Pkg>_FIND_*`` variables, to restore after ``find_package()``."""
    prefix = f"{package_name}_FIND_"
    return {
        key: value for key, value in ctx.variables.items() if key.startswith(prefix)
    }


def restore_find_request(
    ctx: BuildContext, package_name: str, saved: dict[str, str]
) -> None:
    """Restore the ``<Pkg>_FIND_*`` variables at the end of ``find_package()``.

    Like in CMake, the request only exists during the call, so that e.g.
    ``<Pkg>_FIND_REQUIRED`` of one call doesn't apply to the next one. They're
    restored instead of removed for the calls nested into a find module.
    """
    prefix = f"{package_name}_FIND_"
    for key in [key for key in ctx.variables if key.startswith(prefix)]:
        ctx.variables.pop(key, None)
    for key, value in saved.items():
        ctx.variables[key] = value


def setup_find_module_request(
    ctx: BuildContext, package_name: str, args: list[str]
) -> None:
    """Expose a ``find_package()`` request to a ``Find<Pkg>.cmake`` module.

    Defines the ``<Pkg>_FIND_VERSION*``, ``<Pkg>_FIND_COMPONENTS``,
    ``<Pkg>_FIND_REQUIRED_<comp>`` and ``<Pkg>_FIND_QUIETLY`` variables, the same
    way CMake does before it includes a find module.
    """
    prefix = f"{package_name}_FIND_"
    required_var = f"{prefix}REQUIRED"
    for key in [k for k in list(ctx.variables) if k.startswith(prefix)]:
        if key != required_var:
            ctx.variables.pop(key, None)

    version = ""
    exact = False
    quiet = False
    components: list[tuple[str, bool]] = []

    rest = args[1:]
    index = 0
    if rest and _VERSION_REQUEST_RE.fullmatch(rest[0]):
        version = rest[0]
        index = 1

    mode = ""
    while index < len(rest):
        token = rest[index]
        index += 1
        upper = token.upper()
        if upper == "REQUIRED" or upper == "COMPONENTS":
            mode = "required"
        elif upper == "OPTIONAL_COMPONENTS":
            mode = "optional"
        elif upper in _FIND_FLAG_KEYWORDS or upper.startswith("NO_"):
            mode = ""
            exact = exact or upper == "EXACT"
            quiet = quiet or upper == "QUIET"
        elif upper in _FIND_VALUE_KEYWORDS:
            mode = "skip"
        elif mode in ("required", "optional"):
            components.append((token, mode == "required"))

    if quiet or ctx.quiet:
        ctx.variables[f"{prefix}QUIETLY"] = "TRUE"

    if version:
        match = _VERSION_REQUEST_RE.fullmatch(version)
        assert match is not None
        minimum = match.group("min")
        parts = minimum.split(".")
        ctx.variables[f"{prefix}VERSION"] = minimum
        ctx.variables[f"{prefix}VERSION_COMPLETE"] = version
        ctx.variables[f"{prefix}VERSION_COUNT"] = str(len(parts))
        ctx.variables[f"{prefix}VERSION_EXACT"] = "TRUE" if exact else "FALSE"
        for name, part in zip(("MAJOR", "MINOR", "PATCH", "TWEAK"), parts):
            ctx.variables[f"{prefix}VERSION_{name}"] = part
        if match.group("max"):
            ctx.variables[f"{prefix}VERSION_RANGE"] = version
            ctx.variables[f"{prefix}VERSION_MIN"] = minimum
            ctx.variables[f"{prefix}VERSION_MAX"] = match.group("max")
            ctx.variables[f"{prefix}VERSION_RANGE_MIN"] = "INCLUDE"
            ctx.variables[f"{prefix}VERSION_RANGE_MAX"] = (
                "EXCLUDE" if match.group("excl") else "INCLUDE"
            )

    if components:
        ctx.variables[f"{prefix}COMPONENTS"] = ";".join(name for name, _ in components)
        for name, comp_required in components:
            ctx.variables[f"{prefix}REQUIRED_{name}"] = (
                "TRUE" if comp_required else "FALSE"
            )

_FPHSA_KEYWORDS = {
    "REQUIRED_VARS",
    "FOUND_VAR",
    "HANDLE_COMPONENTS",
    "HANDLE_VERSION_RANGE",
    "CONFIG_MODE",
    "FAIL_MESSAGE",
    "REQUIRED_VERSIONS",
    "NAME_MISMATCHED",
    "REASON_FAILURE_MESSAGE",
    "VERSION_VAR",
}


def _fphsa_var_is_set(ctx: BuildContext, name: str) -> bool:
    value = ctx.variables.get(name, "")
    return value != UNDEFINED_VAR_SENTINEL and is_truthy(value)


def _fphsa_version_failure(
    ctx: BuildContext, package_name: str, version_var: str, handle_range: bool
) -> str:
    """Return a failure reason if the found version is unsuitable, else ""."""
    prefix = f"{package_name}_FIND_"
    requested = ctx.variables.get(f"{prefix}VERSION", "")
    if not requested or requested == UNDEFINED_VAR_SENTINEL:
        return ""

    found = ctx.variables.get(version_var, "")
    if found == UNDEFINED_VAR_SENTINEL:
        found = ""
    if not found:
        return f'Found unsuitable version "", but required is version {requested}'

    range_text = ctx.variables.get(f"{prefix}VERSION_RANGE", "")
    if handle_range and range_text and range_text != UNDEFINED_VAR_SENTINEL:
        maximum = ctx.variables.get(f"{prefix}VERSION_MAX", "")
        exclusive = ctx.variables.get(f"{prefix}VERSION_RANGE_MAX") == "EXCLUDE"
        too_new = compare_versions(found, maximum) >= (0 if exclusive else 1)
        if compare_versions(found, requested) < 0 or too_new:
            return (
                f'Found unsuitable version "{found}", '
                f"but required is in range [{range_text}]"
            )
        return ""

    if ctx.variables.get(f"{prefix}VERSION_EXACT") == "TRUE":
        count = len(requested.split("."))
        head = ".".join(found.split(".")[:count])
        if compare_versions(head, requested) != 0:
            return (
                f'Found unsuitable version "{found}", '
                f'but required is exact version "{requested}"'
            )
        return ""

    if compare_versions(found, requested) < 0:
        return (
            f'Found unsuitable version "{found}", '
            f'but required is at least "{requested}"'
        )
    return ""


def handle_find_package_handle_standard_args(
    ctx: BuildContext, cmd: Command, args: list[str]
) -> None:
    """Handle ``find_package_handle_standard_args()``.

    Supports both signatures: ``(<Pkg> <msg> <var>...)`` and the keyword form
    with ``REQUIRED_VARS``, ``VERSION_VAR``, ``FOUND_VAR``, ``FAIL_MESSAGE``,
    ``HANDLE_COMPONENTS``, ``HANDLE_VERSION_RANGE`` and ``CONFIG_MODE``.
    """
    if not args:
        return

    package_name = args[0]
    required_vars: list[str] = []
    version_var = ""
    found_var = ""
    fail_message = ""
    handle_components = False
    handle_range = False

    if len(args) >= 3 and args[1] not in _FPHSA_KEYWORDS:
        # Basic signature: <Pkg> <FAIL_MSG> <var>...
        required_vars = args[2:]
    else:
        index = 1
        while index < len(args):
            token = args[index]
            index += 1
            if token == "REQUIRED_VARS":
                while index < len(args) and args[index] not in _FPHSA_KEYWORDS:
                    required_vars.append(args[index])
                    index += 1
            elif token == "VERSION_VAR" and index < len(args):
                version_var = args[index]
                index += 1
            elif token == "FOUND_VAR" and index < len(args):
                found_var = args[index]
                index += 1
            elif token == "FAIL_MESSAGE" and index < len(args):
                fail_message = args[index]
                index += 1
            elif token == "REASON_FAILURE_MESSAGE" and index < len(args):
                index += 1
            elif token == "HANDLE_COMPONENTS":
                handle_components = True
            elif token == "HANDLE_VERSION_RANGE":
                handle_range = True

    failure = ""
    if required_vars:
        for var in required_vars:
            if not _fphsa_var_is_set(ctx, var):
                failure = fail_message or f"missing: {var}"
                break
        found = not failure
    else:
        # Nothing to check (e.g. CONFIG_MODE): trust what the module/config set.
        found = _fphsa_var_is_set(ctx, f"{package_name}_FOUND")

    if found and version_var:
        failure = _fphsa_version_failure(ctx, package_name, version_var, handle_range)
        found = not failure

    if found and handle_components:
        components = ctx.variables.get(f"{package_name}_FIND_COMPONENTS", "")
        if components and components != UNDEFINED_VAR_SENTINEL:
            for component in split_unquoted_list_args(components):
                if _fphsa_var_is_set(ctx, f"{package_name}_{component}_FOUND"):
                    continue
                if _fphsa_var_is_set(
                    ctx, f"{package_name}_FIND_REQUIRED_{component}"
                ):
                    failure = f"missing components: {component}"
                    found = False
                    break

    value = "TRUE" if found else "FALSE"
    ctx.variables[f"{package_name}_FOUND"] = value
    ctx.variables[f"{package_name.upper()}_FOUND"] = value
    if found_var:
        ctx.variables[found_var] = value

    if not found and ctx.variables.get(f"{package_name}_FIND_REQUIRED") == "TRUE":
        message = f"could not find package: {package_name}"
        if failure:
            message = f"{message} ({failure})"
        ctx.print_error(message, cmd.line)
        raise SystemExit(1)


def _glfw_header_version(header: Path) -> str:
    """Read GLFW_VERSION_MAJOR/MINOR/REVISION from glfw3.h."""
    try:
        text = header.read_text(errors="replace")
    except OSError:
        return ""
    parts: list[str] = []
    for name in ("MAJOR", "MINOR", "REVISION"):
        match = re.search(rf"#define\s+GLFW_VERSION_{name}\s+(\d+)", text)
        if not match:
            return ""
        parts.append(match.group(1))
    return ".".join(parts)


def handle_builtin_find_package(
    ctx: BuildContext,
    cmd: Command,
    args: list[str],
    package_name: str,
    required: bool,
    quiet: bool,
) -> bool:
    """Handle built-in find_package implementations.

    Returns True if package_name is handled here, False to fall back
    to Find<Package>.cmake module discovery.
    """
    if package_name == "Threads":
        ctx.variables["Threads_FOUND"] = "TRUE"
        if platform.system() == "Windows":
            # Match CMake FindThreads: Win32 threads need no extra link flag.
            # Emitting -pthread here makes clang (windows-msvc) warn LNK/unused.
            ctx.variables["CMAKE_THREAD_LIBS_INIT"] = ""
            ctx.variables["CMAKE_USE_WIN32_THREADS_INIT"] = "TRUE"
            ctx.variables["CMAKE_USE_PTHREADS_INIT"] = "FALSE"
            ctx.imported_targets["Threads::Threads"] = ImportedTarget()
        else:
            ctx.variables["CMAKE_THREAD_LIBS_INIT"] = "-pthread"
            ctx.variables["CMAKE_USE_PTHREADS_INIT"] = "TRUE"
            ctx.variables["CMAKE_USE_WIN32_THREADS_INIT"] = "FALSE"
            ctx.imported_targets["Threads::Threads"] = ImportedTarget(libs="-pthread")
        if not quiet:
            print(f"{colored(status_marker(True), 'green')} {package_name}")
        return True

    if package_name in ("Python", "Python3"):
        components: list[str] = []
        i = 1
        while i < len(args):
            token = args[i]
            if token in ("COMPONENTS", "OPTIONAL_COMPONENTS"):
                i += 1
                while i < len(args) and args[i] not in (
                    "REQUIRED",
                    "QUIET",
                    "COMPONENTS",
                    "OPTIONAL_COMPONENTS",
                    "EXACT",
                    "MODULE",
                    "CONFIG",
                    "NO_MODULE",
                ):
                    components.append(args[i])
                    i += 1
                continue
            i += 1

        requested_components = set(components)
        needs_interpreter = (
            not requested_components or "Interpreter" in requested_components
        )
        interpreter_path = sys.executable if needs_interpreter else ""
        interpreter_found = bool(interpreter_path)
        unsupported_components = requested_components - {"Interpreter"}
        found = interpreter_found and not unsupported_components

        ctx.variables[f"{package_name}_FOUND"] = "TRUE" if found else "FALSE"
        if needs_interpreter:
            ctx.variables[f"{package_name}_Interpreter_FOUND"] = (
                "TRUE" if interpreter_found else "FALSE"
            )
            if interpreter_found:
                ctx.variables[f"{package_name}_EXECUTABLE"] = interpreter_path
                ctx.imported_targets[f"{package_name}::Interpreter"] = ImportedTarget()

        if required and not found:
            ctx.print_error(f"could not find package: {package_name}", cmd.line)
            raise SystemExit(1)
        if not quiet:
            if found:
                print(f"{colored('?', 'green')} {package_name}")
            else:
                print(f"{colored('?', 'red')} {package_name}")
        return True

    if package_name == "PkgConfig":
        pkg_config_executable = shutil.which("pkg-config")
        if pkg_config_executable is None:
            pkg_config_executable = shutil.which("pkgconf")

        if pkg_config_executable is not None:
            found = True
            ctx.variables["PkgConfig_FOUND"] = "TRUE"
            # FindPkgConfig sets the upper-case form too, which e.g. SDL checks
            ctx.variables["PKG_CONFIG_FOUND"] = "TRUE"
            ctx.variables["PKG_CONFIG_EXECUTABLE"] = pkg_config_executable
        else:
            found = False
            ctx.variables["PkgConfig_FOUND"] = "FALSE"
            ctx.variables["PKG_CONFIG_FOUND"] = "FALSE"

        if required and not found:
            ctx.print_error("could not find package: PkgConfig", cmd.line)
            raise SystemExit(1)

        if not quiet:
            if found:
                print(f"{colored(status_marker(True), 'green')} {package_name}")
            else:
                print(f"{colored(status_marker(False), 'red')} {package_name}")
        return True

    if package_name == "Fontconfig":
        found = False
        try:
            result = subprocess.run(
                ["pkg-config", "--exists", "fontconfig"],
                capture_output=True,
                check=False,
            )
            if result.returncode == 0:
                found = True
                cflags_result = subprocess.run(
                    ["pkg-config", "--cflags", "fontconfig"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                libs_result = subprocess.run(
                    ["pkg-config", "--libs", "fontconfig"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                version_result = subprocess.run(
                    ["pkg-config", "--modversion", "fontconfig"],
                    capture_output=True,
                    text=True,
                    check=False,
                )

                fc_cflags = cflags_result.stdout.strip()
                fc_libs = libs_result.stdout.strip()
                fc_version = version_result.stdout.strip()

                include_dirs = []
                for entry in shlex.split(fc_cflags):
                    if entry.startswith("-I"):
                        include_dirs.append(entry[2:])

                ctx.variables["Fontconfig_FOUND"] = "TRUE"
                ctx.variables["FONTCONFIG_FOUND"] = "TRUE"
                if include_dirs:
                    ctx.variables["Fontconfig_INCLUDE_DIR"] = include_dirs[0]
                    ctx.variables["Fontconfig_INCLUDE_DIRS"] = ";".join(include_dirs)
                ctx.variables["Fontconfig_LIBRARIES"] = fc_libs
                if fc_version:
                    ctx.variables["Fontconfig_VERSION"] = fc_version
                ctx.variables["Fontconfig_COMPILE_OPTIONS"] = fc_cflags

                ctx.imported_targets["Fontconfig::Fontconfig"] = ImportedTarget(
                    cflags=fc_cflags,
                    libs=fc_libs,
                )
        except FileNotFoundError:
            pass

        if found:
            if not quiet:
                print(f"{colored(status_marker(True), 'green')} {package_name}")
        else:
            ctx.variables["Fontconfig_FOUND"] = "FALSE"
            ctx.variables["FONTCONFIG_FOUND"] = "FALSE"
            if required:
                ctx.print_error("could not find package: Fontconfig", cmd.line)
                raise SystemExit(1)
            if not quiet:
                print(f"{colored(status_marker(False), 'red')} {package_name}")
        return True

    if package_name == "WebP":
        found = False
        pkg_name = None
        try:
            for candidate in ("libwebp", "webp"):
                result = subprocess.run(
                    ["pkg-config", "--exists", candidate],
                    capture_output=True,
                    check=False,
                )
                if result.returncode == 0:
                    found = True
                    pkg_name = candidate
                    break
        except FileNotFoundError:
            found = False

        if found and pkg_name:
            cflags_result = subprocess.run(
                ["pkg-config", "--cflags", pkg_name],
                capture_output=True,
                text=True,
                check=False,
            )
            libs_result = subprocess.run(
                ["pkg-config", "--libs", pkg_name],
                capture_output=True,
                text=True,
                check=False,
            )
            version_result = subprocess.run(
                ["pkg-config", "--modversion", pkg_name],
                capture_output=True,
                text=True,
                check=False,
            )

            webp_cflags = cflags_result.stdout.strip()
            webp_libs = libs_result.stdout.strip()
            webp_version = version_result.stdout.strip()

            include_dirs = []
            for entry in shlex.split(webp_cflags):
                if entry.startswith("-I"):
                    include_dirs.append(entry[2:])

            ctx.variables["WebP_FOUND"] = "TRUE"
            ctx.variables["WEBP_FOUND"] = "TRUE"
            ctx.variables["WEBP_INCLUDE_DIRS"] = ";".join(include_dirs)
            if include_dirs:
                ctx.variables["WEBP_INCLUDE_DIR"] = include_dirs[0]
            ctx.variables["WEBP_LIBRARIES"] = webp_libs
            if webp_version:
                ctx.variables["WEBP_VERSION"] = webp_version

            ctx.imported_targets["WebP::webp"] = ImportedTarget(
                cflags=webp_cflags,
                libs=webp_libs,
            )
            if not quiet:
                print(f"{colored(status_marker(True), 'green')} {package_name}")
        else:
            ctx.variables["WebP_FOUND"] = "FALSE"
            ctx.variables["WEBP_FOUND"] = "FALSE"
            if required:
                ctx.print_error("could not find package: WebP", cmd.line)
                raise SystemExit(1)
            if not quiet:
                print(f"{colored(status_marker(False), 'red')} {package_name}")
        return True

    if package_name == "Boost":
        keywords = {
            "REQUIRED",
            "QUIET",
            "COMPONENTS",
            "OPTIONAL_COMPONENTS",
            "EXACT",
            "MODULE",
            "CONFIG",
            "NO_MODULE",
        }
        required_components: list[str] = []
        optional_components: list[str] = []
        i = 1
        while i < len(args):
            token = args[i]
            if token == "COMPONENTS":
                i += 1
                while i < len(args) and args[i] not in keywords:
                    required_components.append(args[i])
                    i += 1
                continue
            if token == "OPTIONAL_COMPONENTS":
                i += 1
                while i < len(args) and args[i] not in keywords:
                    optional_components.append(args[i])
                    i += 1
                continue
            i += 1

        found = False
        boost_cflags = ""
        boost_libs = ""
        boost_version = ""
        include_dirs: list[str] = []
        missing_required_components: list[str] = []
        include_search_dirs = _boost_hint_include_dirs(ctx) + _default_boost_include_dirs()
        pkg_config_checked = False

        pkg_base = None
        try:
            pkg_config_checked = True
            for candidate in ("boost", "boost_headers"):
                result = subprocess.run(
                    ["pkg-config", "--exists", candidate],
                    capture_output=True,
                    check=False,
                )
                if result.returncode == 0:
                    pkg_base = candidate
                    break
        except FileNotFoundError:
            # pkg-config is commonly absent on Windows; don't report it as a
            # location that was searched.
            pkg_config_checked = False
            pkg_base = None

        if pkg_base:
            cflags_result = subprocess.run(
                ["pkg-config", "--cflags", pkg_base],
                capture_output=True,
                text=True,
                check=False,
            )
            libs_result = subprocess.run(
                ["pkg-config", "--libs", pkg_base],
                capture_output=True,
                text=True,
                check=False,
            )
            version_result = subprocess.run(
                ["pkg-config", "--modversion", pkg_base],
                capture_output=True,
                text=True,
                check=False,
            )
            boost_cflags = cflags_result.stdout.strip()
            boost_libs = libs_result.stdout.strip()
            boost_version = version_result.stdout.strip()
            found = True
            for entry in shlex.split(boost_cflags):
                if entry.startswith("-I"):
                    include_dirs.append(entry[2:])

        if not found:
            for include_root in include_search_dirs:
                version_header = include_root / "boost" / "version.hpp"
                if version_header.exists():
                    include_dirs = [str(include_root)]
                    boost_cflags = f"-I{include_root}"
                    found = True
                    break

        headers_found = found

        if found and not boost_version and include_dirs:
            version_header = Path(include_dirs[0]) / "boost/version.hpp"
            if version_header.exists():
                try:
                    header_text = version_header.read_text(encoding="utf-8")
                except UnicodeDecodeError:
                    header_text = version_header.read_text(encoding="latin-1")
                version_match = re.search(
                    r'#define\s+BOOST_LIB_VERSION\s+"([^"]+)"',
                    header_text,
                )
                if version_match:
                    boost_version = version_match.group(1).replace("_", ".")

        lib_search_candidates = (
            _boost_hint_library_dirs(ctx, include_dirs) + _default_boost_library_dirs()
        )
        lib_search_dirs = _unique_existing_dirs(lib_search_candidates)
        component_libs: list[str] = []
        for component in required_components + optional_components:
            pkg_component = f"boost_{component.lower()}"
            component_found = False
            component_cflags = ""
            component_link_flags = ""
            try:
                result = subprocess.run(
                    ["pkg-config", "--exists", pkg_component],
                    capture_output=True,
                    check=False,
                )
                component_found = result.returncode == 0
            except FileNotFoundError:
                component_found = False

            if component_found:
                cflags_result = subprocess.run(
                    ["pkg-config", "--cflags", pkg_component],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                libs_result = subprocess.run(
                    ["pkg-config", "--libs", pkg_component],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                component_cflags = cflags_result.stdout.strip()
                component_link_flags = libs_result.stdout.strip()
            else:
                # Fallback: search for the library file directly
                if platform.system() == "Windows":
                    lib_path = _find_windows_boost_component_library(
                        lib_search_dirs, component
                    )
                    if lib_path:
                        component_found = True
                        component_cflags = boost_cflags
                        # MSVC-style names carry toolset/arch/version suffixes,
                        # so a -lboost_<component> flag would not resolve.
                        component_link_flags = lib_path
                else:
                    if platform.system() == "Darwin":
                        lib_names = [
                            f"libboost_{component.lower()}.dylib",
                            f"libboost_{component.lower()}.a",
                        ]
                    else:
                        lib_names = [
                            f"libboost_{component.lower()}.so",
                            f"libboost_{component.lower()}.a",
                        ]
                    for lib_dir in lib_search_dirs:
                        for lib_name in lib_names:
                            if (lib_dir / lib_name).exists():
                                component_found = True
                                component_cflags = boost_cflags
                                component_link_flags = f"-lboost_{component.lower()}"
                                break
                        if component_found:
                            break

                if not component_found and include_dirs:
                    # Header-only component (e.g. Boost.System since 1.69)
                    for inc_dir in include_dirs:
                        if (Path(inc_dir) / "boost" / component.lower()).is_dir():
                            component_found = True
                            component_cflags = boost_cflags
                            component_link_flags = ""
                            break

            var_name = f"Boost_{component}_FOUND"
            upper_var_name = f"Boost_{component.upper()}_FOUND"
            if component_found:
                if component_link_flags:
                    component_libs.append(component_link_flags)
                ctx.imported_targets[f"Boost::{component}"] = ImportedTarget(
                    cflags=component_cflags,
                    libs=component_link_flags,
                )
                ctx.variables[var_name] = "TRUE"
                ctx.variables[upper_var_name] = "TRUE"
                # CMake's FindBoost exposes the per-component library via
                # Boost_<UPPERCASE_COMPONENT>_LIBRARY (e.g.
                # Boost_UNIT_TEST_FRAMEWORK_LIBRARY). Header-only components
                # leave it empty, matching CMake.
                lib_var = f"Boost_{component.upper()}_LIBRARY"
                ctx.variables[lib_var] = component_link_flags
                ctx.variables[f"{lib_var}_RELEASE"] = component_link_flags
                ctx.variables[f"{lib_var}_DEBUG"] = component_link_flags
            else:
                ctx.variables[var_name] = "FALSE"
                ctx.variables[upper_var_name] = "FALSE"
                if component in required_components:
                    missing_required_components.append(component)

        found = found and not missing_required_components
        ctx.variables["Boost_FOUND"] = "TRUE" if found else "FALSE"
        ctx.variables["BOOST_FOUND"] = "TRUE" if found else "FALSE"

        if include_dirs:
            unique_include_dirs = list(dict.fromkeys(include_dirs))
            ctx.variables["Boost_INCLUDE_DIRS"] = ";".join(unique_include_dirs)
            ctx.variables["BOOST_INCLUDE_DIRS"] = ";".join(unique_include_dirs)
            ctx.variables["Boost_INCLUDE_DIR"] = unique_include_dirs[0]
            ctx.variables["BOOST_INCLUDE_DIR"] = unique_include_dirs[0]

        all_libs = " ".join(value for value in [boost_libs, *component_libs] if value)
        if all_libs:
            ctx.variables["Boost_LIBRARIES"] = all_libs
            ctx.variables["BOOST_LIBRARIES"] = all_libs
        if boost_version:
            ctx.variables["Boost_VERSION"] = boost_version
            ctx.variables["BOOST_VERSION"] = boost_version

        if include_dirs:
            ctx.imported_targets["Boost::headers"] = ImportedTarget(cflags=boost_cflags)
            ctx.imported_targets["Boost::boost"] = ImportedTarget(cflags=boost_cflags)

        if required and not found:
            ctx.print_error("could not find package: Boost", cmd.line)
            _print_boost_not_found_diagnostics(
                include_search_dirs=include_search_dirs,
                include_search_patterns=_default_boost_include_patterns(),
                lib_search_candidates=lib_search_candidates,
                headers_found=headers_found,
                missing_components=missing_required_components,
                pkg_config_checked=pkg_config_checked,
                components_requested=bool(required_components or optional_components),
            )
            raise SystemExit(1)
        if not quiet:
            if found:
                print(f"{colored(status_marker(True), 'green')} {package_name}")
            else:
                print(f"{colored(status_marker(False), 'red')} {package_name}")
                _print_boost_not_found_diagnostics(
                    include_search_dirs=include_search_dirs,
                    include_search_patterns=_default_boost_include_patterns(),
                    lib_search_candidates=lib_search_candidates,
                    headers_found=headers_found,
                    missing_components=missing_required_components,
                    pkg_config_checked=pkg_config_checked,
                    components_requested=bool(required_components or optional_components),
                )
        return True

    if package_name == "PNG":
        found = False
        pkg_name = None
        png_cflags = ""
        png_libs = ""
        png_version = ""
        include_dirs: list[str] = []

        try:
            for candidate in ("libpng", "png"):
                result = subprocess.run(
                    ["pkg-config", "--exists", candidate],
                    capture_output=True,
                    check=False,
                )
                if result.returncode == 0:
                    pkg_name = candidate
                    found = True
                    break
        except FileNotFoundError:
            found = False

        if found and pkg_name:
            cflags_result = subprocess.run(
                ["pkg-config", "--cflags", pkg_name],
                capture_output=True,
                text=True,
                check=False,
            )
            libs_result = subprocess.run(
                ["pkg-config", "--libs", pkg_name],
                capture_output=True,
                text=True,
                check=False,
            )
            version_result = subprocess.run(
                ["pkg-config", "--modversion", pkg_name],
                capture_output=True,
                text=True,
                check=False,
            )

            png_cflags = cflags_result.stdout.strip()
            png_libs = libs_result.stdout.strip()
            png_version = version_result.stdout.strip()

            for entry in shlex.split(png_cflags):
                if entry.startswith("-I"):
                    include_dirs.append(entry[2:])

            unique_include_dirs = list(dict.fromkeys(include_dirs))

            ctx.variables["PNG_FOUND"] = "TRUE"
            ctx.variables["PNG_LIBRARIES"] = png_libs
            ctx.variables["PNG_LIBRARY"] = png_libs
            ctx.variables["PNG_INCLUDE_DIRS"] = ";".join(unique_include_dirs)
            if unique_include_dirs:
                ctx.variables["PNG_INCLUDE_DIR"] = unique_include_dirs[0]
                ctx.variables["PNG_PNG_INCLUDE_DIR"] = unique_include_dirs[0]
            if png_version:
                ctx.variables["PNG_VERSION"] = png_version
                ctx.variables["PNG_VERSION_STRING"] = png_version

            ctx.imported_targets["PNG::PNG"] = ImportedTarget(
                cflags=png_cflags,
                libs=png_libs,
            )
            if not quiet:
                print(f"{colored(status_marker(True), 'green')} {package_name}")
        else:
            ctx.variables["PNG_FOUND"] = "FALSE"
            if required:
                ctx.print_error("could not find package: PNG", cmd.line)
                raise SystemExit(1)
            if not quiet:
                print(f"{colored(status_marker(False), 'red')} {package_name}")
        return True

    if package_name == "OpenAL":
        found = False
        pkg_name = None
        openal_cflags = ""
        openal_libs = ""
        openal_version = ""
        include_dirs: list[str] = []

        try:
            for candidate in ("openal", "openal-soft"):
                result = subprocess.run(
                    ["pkg-config", "--exists", candidate],
                    capture_output=True,
                    check=False,
                )
                if result.returncode == 0:
                    pkg_name = candidate
                    found = True
                    break
        except FileNotFoundError:
            found = False

        if found and pkg_name:
            cflags_result = subprocess.run(
                ["pkg-config", "--cflags", pkg_name],
                capture_output=True,
                text=True,
                check=False,
            )
            libs_result = subprocess.run(
                ["pkg-config", "--libs", pkg_name],
                capture_output=True,
                text=True,
                check=False,
            )
            version_result = subprocess.run(
                ["pkg-config", "--modversion", pkg_name],
                capture_output=True,
                text=True,
                check=False,
            )

            openal_cflags = cflags_result.stdout.strip()
            openal_libs = libs_result.stdout.strip()
            openal_version = version_result.stdout.strip()

            for entry in shlex.split(openal_cflags):
                if entry.startswith("-I"):
                    include_dirs.append(entry[2:])

        if not found:
            for include_root in (
                "/usr/include",
                "/usr/local/include",
                "/opt/homebrew/include",
            ):
                header = Path(include_root) / "AL/al.h"
                if header.exists():
                    include_dirs = [include_root]
                    openal_cflags = f"-I{include_root}"
                    lib_search_dirs = _unique_existing_dirs(
                        [
                            Path("/usr/lib"),
                            Path("/usr/lib64"),
                            Path("/usr/local/lib"),
                            Path("/opt/homebrew/lib"),
                        ]
                    )
                    if platform.system() == "Darwin":
                        lib_names = ["libopenal.dylib", "libopenal.a"]
                    else:
                        lib_names = ["libopenal.so", "libopenal.a"]
                    openal_libs = _find_first_library(lib_search_dirs, lib_names)
                    if openal_libs:
                        found = True
                    break

        unique_include_dirs = list(dict.fromkeys(include_dirs))

        if found:
            ctx.variables["OPENAL_FOUND"] = "TRUE"
            ctx.variables["OpenAL_FOUND"] = "TRUE"
            if unique_include_dirs:
                ctx.variables["OPENAL_INCLUDE_DIR"] = unique_include_dirs[0]
            ctx.variables["OPENAL_LIBRARY"] = openal_libs
            ctx.variables["OPENAL_LIBRARIES"] = openal_libs
            if openal_version:
                ctx.variables["OPENAL_VERSION_STRING"] = openal_version

            ctx.imported_targets["OpenAL::OpenAL"] = ImportedTarget(
                cflags=openal_cflags,
                libs=openal_libs,
            )
            if not quiet:
                print(f"{colored(status_marker(True), 'green')} {package_name}")
        else:
            ctx.variables["OPENAL_FOUND"] = "FALSE"
            ctx.variables["OpenAL_FOUND"] = "FALSE"
            if required:
                ctx.print_error("could not find package: OpenAL", cmd.line)
                raise SystemExit(1)
            if not quiet:
                print(f"{colored(status_marker(False), 'red')} {package_name}")
        return True

    if package_name == "Freetype":
        found = False
        pkg_name = None
        freetype_cflags = ""
        freetype_libs = ""
        freetype_version = ""
        include_dirs: list[str] = []

        try:
            for candidate in ("freetype2", "freetype"):
                result = subprocess.run(
                    ["pkg-config", "--exists", candidate],
                    capture_output=True,
                    check=False,
                )
                if result.returncode == 0:
                    pkg_name = candidate
                    found = True
                    break
        except FileNotFoundError:
            found = False

        if found and pkg_name:
            cflags_result = subprocess.run(
                ["pkg-config", "--cflags", pkg_name],
                capture_output=True,
                text=True,
                check=False,
            )
            libs_result = subprocess.run(
                ["pkg-config", "--libs", pkg_name],
                capture_output=True,
                text=True,
                check=False,
            )
            version_result = subprocess.run(
                ["pkg-config", "--modversion", pkg_name],
                capture_output=True,
                text=True,
                check=False,
            )

            freetype_cflags = cflags_result.stdout.strip()
            freetype_libs = libs_result.stdout.strip()
            freetype_version = version_result.stdout.strip()

            for entry in shlex.split(freetype_cflags):
                if entry.startswith("-I"):
                    include_dirs.append(entry[2:])

            unique_include_dirs = list(dict.fromkeys(include_dirs))

            ctx.variables["Freetype_FOUND"] = "TRUE"
            ctx.variables["FREETYPE_FOUND"] = "TRUE"
            ctx.variables["FREETYPE_LIBRARIES"] = freetype_libs
            ctx.variables["FREETYPE_LIBRARY"] = freetype_libs
            ctx.variables["FREETYPE_INCLUDE_DIRS"] = ";".join(unique_include_dirs)
            if unique_include_dirs:
                ctx.variables["FREETYPE_INCLUDE_DIR_ft2build"] = unique_include_dirs[0]
                ctx.variables["FREETYPE_INCLUDE_DIR_freetype2"] = unique_include_dirs[0]
            if freetype_version:
                ctx.variables["FREETYPE_VERSION_STRING"] = freetype_version

            ctx.imported_targets["Freetype::Freetype"] = ImportedTarget(
                cflags=freetype_cflags,
                libs=freetype_libs,
            )
            if not quiet:
                print(f"{colored(status_marker(True), 'green')} {package_name}")
        else:
            ctx.variables["Freetype_FOUND"] = "FALSE"
            ctx.variables["FREETYPE_FOUND"] = "FALSE"
            if required:
                ctx.print_error("could not find package: Freetype", cmd.line)
                raise SystemExit(1)
            if not quiet:
                print(f"{colored(status_marker(False), 'red')} {package_name}")
        return True

    if package_name == "Qt5":
        keywords = {
            "REQUIRED",
            "QUIET",
            "COMPONENTS",
            "OPTIONAL_COMPONENTS",
            "EXACT",
            "MODULE",
            "CONFIG",
            "NO_MODULE",
        }
        required_components: list[str] = []
        optional_components: list[str] = []
        i = 1
        while i < len(args):
            token = args[i]
            if token == "COMPONENTS":
                i += 1
                while i < len(args) and args[i] not in keywords:
                    required_components.append(args[i])
                    i += 1
                continue
            if token == "OPTIONAL_COMPONENTS":
                i += 1
                while i < len(args) and args[i] not in keywords:
                    optional_components.append(args[i])
                    i += 1
                continue
            i += 1

        all_components = required_components + optional_components
        if not all_components:
            all_components = ["Core"]

        found = False
        missing_required: list[str] = []

        for component in all_components:
            pkg_name = f"Qt5{component}"
            component_found = False
            try:
                result = subprocess.run(
                    ["pkg-config", "--exists", pkg_name],
                    capture_output=True,
                    check=False,
                )
                component_found = result.returncode == 0
            except FileNotFoundError:
                component_found = False

            if component_found:
                found = True
                cflags_result = subprocess.run(
                    ["pkg-config", "--cflags", pkg_name],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                libs_result = subprocess.run(
                    ["pkg-config", "--libs", pkg_name],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                version_result = subprocess.run(
                    ["pkg-config", "--modversion", pkg_name],
                    capture_output=True,
                    text=True,
                    check=False,
                )

                comp_cflags = cflags_result.stdout.strip()
                comp_libs = libs_result.stdout.strip()
                comp_version = version_result.stdout.strip()

                ctx.variables[f"Qt5{component}_FOUND"] = "TRUE"
                if comp_version:
                    ctx.variables[f"Qt5{component}_VERSION"] = comp_version
                    ctx.variables["Qt5_VERSION"] = comp_version

                ctx.imported_targets[f"Qt5::{component}"] = ImportedTarget(
                    cflags=comp_cflags,
                    libs=comp_libs,
                )
            else:
                ctx.variables[f"Qt5{component}_FOUND"] = "FALSE"
                if component in required_components:
                    missing_required.append(component)

        found = found and not missing_required
        ctx.variables["Qt5_FOUND"] = "TRUE" if found else "FALSE"

        if found:
            if not quiet:
                print(f"{colored(status_marker(True), 'green')} {package_name}")
        else:
            ctx.variables["Qt5_FOUND"] = "FALSE"
            if required:
                ctx.print_error("could not find package: Qt5", cmd.line)
                raise SystemExit(1)
            if not quiet:
                print(f"{colored(status_marker(False), 'red')} {package_name}")
        return True

    if package_name == "BISON":
        bison_executable = shutil.which("bison")
        bison_version = ""

        if bison_executable:
            try:
                version_result = subprocess.run(
                    [bison_executable, "--version"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                version_match = re.search(
                    r"(\d+\.\d+(?:\.\d+)?)", version_result.stdout
                )
                if version_match:
                    bison_version = version_match.group(1)
            except (OSError, subprocess.SubprocessError):
                pass

        found = bool(bison_executable)

        if found:
            ctx.variables["BISON_FOUND"] = "TRUE"
            ctx.variables["BISON_EXECUTABLE"] = bison_executable or ""
            if bison_version:
                ctx.variables["BISON_VERSION"] = bison_version
            if not quiet:
                print(f"{colored(status_marker(True), 'green')} {package_name}")
        else:
            ctx.variables["BISON_FOUND"] = "FALSE"
            if required:
                ctx.print_error("could not find package: BISON", cmd.line)
                raise SystemExit(1)
            if not quiet:
                print(f"{colored(status_marker(False), 'red')} {package_name}")
        return True

    if package_name == "FLEX":
        flex_executable = shutil.which("flex")
        flex_version = ""
        include_dir = ""
        flex_library = ""

        if flex_executable:
            try:
                version_result = subprocess.run(
                    [flex_executable, "--version"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                version_match = re.search(
                    r"(\d+\.\d+(?:\.\d+)?)", version_result.stdout
                )
                if version_match:
                    flex_version = version_match.group(1)
            except (OSError, subprocess.SubprocessError):
                pass

        header_search_dirs = _unique_existing_dirs(
            [
                Path("/usr/include"),
                Path("/usr/local/include"),
                Path("/opt/homebrew/include"),
            ]
        )
        for inc_dir in header_search_dirs:
            if (inc_dir / "FlexLexer.h").exists():
                include_dir = str(inc_dir)
                break

        lib_search_dirs = _unique_existing_dirs(
            [
                Path("/usr/lib"),
                Path("/usr/lib64"),
                Path("/usr/lib/x86_64-linux-gnu"),
                Path("/usr/lib/aarch64-linux-gnu"),
                Path("/usr/local/lib"),
                Path("/opt/homebrew/lib"),
            ]
        )
        if platform.system() == "Darwin":
            lib_names = ["libfl.dylib", "libfl.a"]
        elif platform.system() == "Windows":
            lib_names = ["fl.lib", "libfl.lib"]
        else:
            lib_names = ["libfl.so", "libfl.a"]
        flex_library = _find_first_library(lib_search_dirs, lib_names)

        found = bool(flex_executable)

        if found:
            ctx.variables["FLEX_FOUND"] = "TRUE"
            ctx.variables["FLEX_EXECUTABLE"] = flex_executable or ""
            if flex_version:
                ctx.variables["FLEX_VERSION"] = flex_version
            if include_dir:
                ctx.variables["FLEX_INCLUDE_DIRS"] = include_dir
            if flex_library:
                ctx.variables["FLEX_LIBRARIES"] = flex_library
            if not quiet:
                print(f"{colored(status_marker(True), 'green')} {package_name}")
        else:
            ctx.variables["FLEX_FOUND"] = "FALSE"
            if required:
                ctx.print_error("could not find package: FLEX", cmd.line)
                raise SystemExit(1)
            if not quiet:
                print(f"{colored(status_marker(False), 'red')} {package_name}")
        return True

    if package_name == "X11":
        # CMake's FindX11 finds the core X11 library plus a large set of
        # related libraries, exposing per-library X11_<lib>_FOUND /
        # X11_<lib>_LIB / X11_<lib>_INCLUDE_PATH variables and X11::<lib>
        # imported targets. Each entry is (target_suffix, pkg_config_name,
        # library_base_name).
        x11_libraries = [
            ("X11", "x11", "X11"),
            ("Xext", "xext", "Xext"),
            ("Xrandr", "xrandr", "Xrandr"),
            ("Xrender", "xrender", "Xrender"),
            ("Xfixes", "xfixes", "Xfixes"),
            ("Xcursor", "xcursor", "Xcursor"),
            ("Xinerama", "xinerama", "Xinerama"),
            ("Xi", "xi", "Xi"),
            ("Xtst", "xtst", "Xtst"),
            ("Xt", "xt", "Xt"),
            ("Xmu", "xmu", "Xmu"),
            ("Xpm", "xpm", "Xpm"),
            ("Xss", "xscrnsaver", "Xss"),
            ("Xxf86vm", "xxf86vm", "Xxf86vm"),
            ("Xft", "xft", "Xft"),
            ("xkbcommon", "xkbcommon", "xkbcommon"),
            ("ICE", "ice", "ICE"),
            ("SM", "sm", "SM"),
            ("Xau", "xau", "Xau"),
            ("Xdmcp", "xdmcp", "Xdmcp"),
            ("Xcomposite", "xcomposite", "Xcomposite"),
            ("Xdamage", "xdamage", "Xdamage"),
            ("Xaw", "xaw7", "Xaw"),
            ("xcb", "xcb", "xcb"),
            ("X11_xcb", "x11-xcb", "X11-xcb"),
        ]

        keywords = {
            "REQUIRED",
            "QUIET",
            "COMPONENTS",
            "OPTIONAL_COMPONENTS",
            "EXACT",
            "MODULE",
            "CONFIG",
            "NO_MODULE",
        }
        required_components: list[str] = []
        optional_components: list[str] = []
        i = 1
        while i < len(args):
            token = args[i]
            if token == "COMPONENTS":
                i += 1
                while i < len(args) and args[i] not in keywords:
                    required_components.append(args[i])
                    i += 1
                continue
            if token == "OPTIONAL_COMPONENTS":
                i += 1
                while i < len(args) and args[i] not in keywords:
                    optional_components.append(args[i])
                    i += 1
                continue
            i += 1

        lib_search_dirs = _unique_existing_dirs(
            [
                Path("/usr/lib"),
                Path("/usr/lib64"),
                Path("/usr/lib/x86_64-linux-gnu"),
                Path("/usr/lib/aarch64-linux-gnu"),
                Path("/usr/local/lib"),
                Path("/opt/X11/lib"),
                Path("/opt/homebrew/lib"),
            ]
        )
        include_search_dirs = _unique_existing_dirs(
            [
                Path("/usr/include"),
                Path("/usr/local/include"),
                Path("/opt/X11/include"),
            ]
        )

        if platform.system() == "Darwin":
            lib_suffixes = [".dylib", ".a"]
        else:
            lib_suffixes = [".so", ".a"]

        include_dirs: list[str] = []

        for target_suffix, pkg_name, lib_base in x11_libraries:
            comp_found, comp_cflags, comp_libs, _ = _pkg_config_info(pkg_name)
            comp_include_path = ""

            if comp_found:
                for entry in shlex.split(comp_cflags):
                    if entry.startswith("-I"):
                        comp_include_path = entry[2:]
                        if entry[2:] not in include_dirs:
                            include_dirs.append(entry[2:])
            else:
                # Fallback: search for the library file directly.
                lib_names = [f"lib{lib_base}{suffix}" for suffix in lib_suffixes]
                lib_path = _find_first_library(lib_search_dirs, lib_names)
                if lib_path:
                    comp_found = True
                    comp_libs = lib_path
                    for inc_dir in include_search_dirs:
                        if (inc_dir / "X11" / "Xlib.h").exists():
                            comp_include_path = str(inc_dir)
                            if str(inc_dir) not in include_dirs:
                                include_dirs.append(str(inc_dir))
                            break

            if comp_found:
                ctx.variables[f"X11_{target_suffix}_FOUND"] = "TRUE"
                ctx.variables[f"X11_{target_suffix}_LIB"] = comp_libs
                if comp_include_path:
                    ctx.variables[f"X11_{target_suffix}_INCLUDE_PATH"] = (
                        comp_include_path
                    )
                ctx.imported_targets[f"X11::{target_suffix}"] = ImportedTarget(
                    cflags=comp_cflags,
                    libs=comp_libs,
                )
            else:
                ctx.variables[f"X11_{target_suffix}_FOUND"] = "FALSE"

        found = ctx.variables.get("X11_X11_FOUND") == "TRUE"

        # Xkb is a header-based feature: its API lives inside libX11, so CMake
        # exposes X11_Xkb_FOUND / X11_Xkb_INCLUDE_PATH (without a separate
        # X11::Xkb target) when X11/XKBlib.h is present alongside libX11.
        xkb_header_dir = ""
        for inc_dir in [Path(d) for d in include_dirs] + include_search_dirs:
            if (inc_dir / "X11" / "XKBlib.h").exists():
                xkb_header_dir = str(inc_dir)
                break
        if found and xkb_header_dir:
            ctx.variables["X11_Xkb_FOUND"] = "TRUE"
            ctx.variables["X11_Xkb_INCLUDE_PATH"] = xkb_header_dir
        else:
            ctx.variables["X11_Xkb_FOUND"] = "FALSE"

        unique_include_dirs = list(dict.fromkeys(include_dirs))
        if found:
            ctx.variables["X11_INCLUDE_DIR"] = ";".join(unique_include_dirs)
            ctx.variables["X11_LIBRARIES"] = ctx.variables.get("X11_X11_LIB", "")

        missing_required = [
            component
            for component in required_components
            if ctx.variables.get(f"X11_{component}_FOUND") != "TRUE"
        ]
        ok = found and not missing_required
        ctx.variables["X11_FOUND"] = "TRUE" if ok else "FALSE"

        if required and not ok:
            ctx.print_error("could not find package: X11", cmd.line)
            raise SystemExit(1)
        if not quiet:
            if ok:
                print(f"{colored(status_marker(True), 'green')} {package_name}")
            else:
                print(f"{colored(status_marker(False), 'red')} {package_name}")
        return True

    if package_name == "glfw3":
        # GLFW only ships a package config file (no Find module in CMake). Mirror
        # what glfw3Config.cmake provides: the "glfw" target and glfw3_VERSION.
        found = False
        glfw_cflags = ""
        glfw_libs = ""
        glfw_version = ""

        # 1. Try pkg-config
        pkg_found, glfw_cflags, glfw_libs, glfw_version = _pkg_config_info("glfw3")
        if pkg_found:
            found = True

        # 2. Fall back to searching glfw3_ROOT, CMAKE_PREFIX_PATH and system prefixes
        if not found:
            prefixes = [
                *(p for p in [_var_or_env(ctx, "glfw3_ROOT", "GLFW3_ROOT")] if p),
                *_prefix_path_entries(ctx),
                "/usr",
                "/usr/local",
                "/opt/homebrew",
            ]
            if platform.system() == "Darwin":
                lib_names = ["libglfw.dylib", "libglfw3.a"]
            else:
                lib_names = ["libglfw.so", "libglfw3.a"]
            for prefix in prefixes:
                header = Path(prefix) / "include" / "GLFW" / "glfw3.h"
                if not header.exists():
                    continue
                lib_search_dirs = _unique_existing_dirs(
                    [
                        Path(prefix) / "lib",
                        Path(prefix) / "lib64",
                        Path(prefix) / "lib" / "x86_64-linux-gnu",
                        Path(prefix) / "lib" / "aarch64-linux-gnu",
                    ]
                )
                glfw_libs = _find_first_library(lib_search_dirs, lib_names)
                if glfw_libs:
                    found = True
                    glfw_cflags = f"-I{Path(prefix) / 'include'}"
                    glfw_version = _glfw_header_version(header)
                    break

        requested_version, exact = _requested_version(args)
        if found and not _same_major_version_compatible(
            glfw_version, requested_version, exact
        ):
            found = False
            if not quiet:
                ctx.print_warning(
                    f"glfw3 {glfw_version or '(unknown version)'} is not compatible "
                    f"with requested version {requested_version}",
                    cmd.line,
                )

        if found:
            # Config-mode packages report 1/0 rather than TRUE/FALSE
            ctx.variables["glfw3_FOUND"] = "1"
            if glfw_version:
                ctx.variables["glfw3_VERSION"] = glfw_version
                for suffix, part in zip(
                    ("MAJOR", "MINOR", "PATCH"), glfw_version.split("."), strict=False
                ):
                    ctx.variables[f"glfw3_VERSION_{suffix}"] = part
            ctx.imported_targets["glfw"] = ImportedTarget(
                cflags=glfw_cflags,
                libs=glfw_libs,
            )
            if not quiet:
                print(f"{colored(status_marker(True), 'green')} {package_name}")
        else:
            ctx.variables["glfw3_FOUND"] = "0"
            if required:
                ctx.print_error("could not find package: glfw3", cmd.line)
                raise SystemExit(1)
            if not quiet:
                print(f"{colored(status_marker(False), 'red')} {package_name}")
        return True

    if package_name == "Vulkan":
        found = False
        vulkan_cflags = ""
        vulkan_libs = ""
        vulkan_version = ""
        include_dirs: list[str] = []

        # 1. Try pkg-config
        pkg_found, vulkan_cflags, vulkan_libs, vulkan_version = _pkg_config_info("vulkan")
        if pkg_found:
            found = True
            for entry in shlex.split(vulkan_cflags):
                if entry.startswith("-I"):
                    include_dirs.append(entry[2:])

        # 2. Try VULKAN_SDK environment variable
        if not found:
            vulkan_sdk = os.environ.get("VULKAN_SDK")
            if vulkan_sdk:
                if platform.system() == "Windows":
                    sdk_inc = Path(vulkan_sdk) / "Include"
                    sdk_lib_dirs = _unique_existing_dirs([Path(vulkan_sdk) / "Lib"])
                else:
                    sdk_inc = Path(vulkan_sdk) / "include"
                    sdk_lib_dirs = _unique_existing_dirs(
                        [
                            Path(vulkan_sdk) / "lib",
                            Path(vulkan_sdk) / "lib64",
                        ]
                    )
                if (sdk_inc / "vulkan" / "vulkan.h").exists():
                    found = True
                    vulkan_cflags = f"-I{sdk_inc}"
                    include_dirs = [str(sdk_inc)]
                    if platform.system() == "Windows":
                        lib_names = ["vulkan-1.lib"]
                    elif platform.system() == "Darwin":
                        lib_names = ["libvulkan.dylib", "libvulkan.a"]
                    else:
                        lib_names = ["libvulkan.so", "libvulkan.a"]
                    vulkan_libs = _find_first_library(sdk_lib_dirs, lib_names)

        # 3. Fall back to searching common system paths
        if not found:
            for include_root in (
                "/usr/include",
                "/usr/local/include",
                "/opt/homebrew/include",
            ):
                if (Path(include_root) / "vulkan" / "vulkan.h").exists():
                    include_dirs = [include_root]
                    vulkan_cflags = f"-I{include_root}"
                    lib_search_dirs = _unique_existing_dirs(
                        [
                            Path("/usr/lib"),
                            Path("/usr/lib64"),
                            Path("/usr/lib/x86_64-linux-gnu"),
                            Path("/usr/lib/aarch64-linux-gnu"),
                            Path("/usr/local/lib"),
                            Path("/opt/homebrew/lib"),
                        ]
                    )
                    if platform.system() == "Darwin":
                        lib_names = ["libvulkan.dylib", "libvulkan.a"]
                    else:
                        lib_names = ["libvulkan.so", "libvulkan.a"]
                    vulkan_libs = _find_first_library(lib_search_dirs, lib_names)
                    if vulkan_libs:
                        found = True
                    break

        unique_include_dirs = list(dict.fromkeys(include_dirs))

        if found:
            ctx.variables["Vulkan_FOUND"] = "TRUE"
            ctx.variables["VULKAN_FOUND"] = "TRUE"
            ctx.variables["Vulkan_LIBRARIES"] = vulkan_libs
            ctx.variables["Vulkan_LIBRARY"] = vulkan_libs
            ctx.variables["Vulkan_INCLUDE_DIRS"] = ";".join(unique_include_dirs)
            if unique_include_dirs:
                ctx.variables["Vulkan_INCLUDE_DIR"] = unique_include_dirs[0]
            if vulkan_version:
                ctx.variables["Vulkan_VERSION"] = vulkan_version

            ctx.imported_targets["Vulkan::Vulkan"] = ImportedTarget(
                cflags=vulkan_cflags,
                libs=vulkan_libs,
            )
            if not quiet:
                print(f"{colored(status_marker(True), 'green')} {package_name}")
        else:
            ctx.variables["Vulkan_FOUND"] = "FALSE"
            ctx.variables["VULKAN_FOUND"] = "FALSE"
            if required:
                ctx.print_error("could not find package: Vulkan", cmd.line)
                raise SystemExit(1)
            if not quiet:
                print(f"{colored(status_marker(False), 'red')} {package_name}")
        return True

    return False
