"""install(): what it installs where, and the files of install(EXPORT)."""

import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .build_context import BuildContext
from .commands import alias_rejected
from .parser import Command
from .targets import (
    Executable,
    InstallDirectory,
    InstallExport,
    InstallFiles,
    InstallTarget,
    Library,
)
from .utils import (
    cmake_regex_to_python,
    is_cmake_absolute_path,
    split_unquoted_list_args,
    strip_generator_expressions,
    to_posix_path,
    write_if_changed,
)

# The kinds of files of install(TARGETS), each followed by options of its own
_TARGET_KINDS = frozenset(
    {
        "ARCHIVE",
        "LIBRARY",
        "RUNTIME",
        "OBJECTS",
        "FRAMEWORK",
        "BUNDLE",
        "PRIVATE_HEADER",
        "PUBLIC_HEADER",
        "RESOURCE",
        "FILE_SET",
        "CXX_MODULES_BMI",
        "INCLUDES",
    }
)

# The options of install(TARGETS) that end the list of targets
_TARGET_KEYWORDS = _TARGET_KINDS | {
    "DESTINATION",
    "PERMISSIONS",
    "CONFIGURATIONS",
    "COMPONENT",
    "NAMELINK_COMPONENT",
    "OPTIONAL",
    "EXCLUDE_FROM_ALL",
    "NAMELINK_ONLY",
    "NAMELINK_SKIP",
    "EXPORT",
    "RUNTIME_DEPENDENCIES",
    "RUNTIME_DEPENDENCY_SET",
}

# install(FILES ... TYPE <type>): the GNUInstallDirs variable and its default
_TYPE_DIRECTORIES = {
    "BIN": ("BINDIR", "bin"),
    "SBIN": ("SBINDIR", "sbin"),
    "LIB": ("LIBDIR", "lib"),
    "INCLUDE": ("INCLUDEDIR", "include"),
    "SYSCONF": ("SYSCONFDIR", "etc"),
    "SHAREDSTATE": ("SHAREDSTATEDIR", "com"),
    "LOCALSTATE": ("LOCALSTATEDIR", "var"),
    "RUNSTATE": ("RUNSTATEDIR", "var/run"),
    "DATA": ("DATADIR", "share"),
    "INFO": ("INFODIR", "share/info"),
    "LOCALE": ("LOCALEDIR", "share/locale"),
    "MAN": ("MANDIR", "share/man"),
    "DOC": ("DOCDIR", "share/doc"),
}

def _for_this_build(ctx: BuildContext, configurations: list[str]) -> bool:
    """Whether what's limited to CONFIGURATIONS is installed by this build."""
    if not configurations:
        return True
    build_type = ctx.variables.get("CMAKE_BUILD_TYPE", "").upper()
    return build_type in (configuration.upper() for configuration in configurations)


def _default_component(ctx: BuildContext) -> str:
    """Like in CMake, the component of what's installed without COMPONENT."""
    return (
        ctx.variables.get("CMAKE_INSTALL_DEFAULT_COMPONENT_NAME", "") or "Unspecified"
    )


def _type_directory(ctx: BuildContext, file_type: str) -> str:
    variable, default = _TYPE_DIRECTORIES.get(file_type, ("", ""))
    return ctx.variables.get(f"CMAKE_INSTALL_{variable}", "") or default


def parse_install(ctx: BuildContext, cmd: Command, args: list[str], strict: bool) -> None:
    """Handle install(): TARGETS, FILES, PROGRAMS, DIRECTORY and EXPORT.

    The other forms are still ignored, and so is what the supported ones
    don't install: file sets, headers and resources of targets, permissions
    and name links.
    """
    if len(args) < 2:
        return
    if args[0] == "TARGETS":
        _parse_targets(ctx, cmd, args, strict)
    elif args[0] in ("FILES", "PROGRAMS"):
        _parse_files(ctx, args)
    elif args[0] == "DIRECTORY":
        _parse_directory(ctx, args)
    elif args[0] == "EXPORT":
        _parse_export(ctx, args)


def _parse_targets(
    ctx: BuildContext, cmd: Command, args: list[str], strict: bool
) -> None:
    targets: list[str] = []
    i = 1
    while i < len(args) and args[i] not in _TARGET_KEYWORDS:
        # Like in CMake, only the target itself is installed.
        if not alias_rejected(
            ctx,
            cmd,
            args[i],
            strict,
            f'install TARGETS given target "{args[i]}" which is an alias.',
        ):
            targets.append(args[i])
        i += 1

    # The destination for all kinds of files, and the ones of a kind
    destinations: dict[str, str] = {}
    components: dict[str, str] = {}
    includes: list[str] = []
    # The kinds that this build doesn't install, and the ones of EXCLUDE_FROM_ALL
    excluded: set[str] = set()
    exclude_from_all: set[str] = set()
    export = ""
    kind = ""
    while i < len(args):
        token = args[i]
        i += 1
        if token in _TARGET_KINDS:
            kind = token
            # FILE_SET <set>
            if token == "FILE_SET" and i < len(args):
                i += 1
        elif token == "EXPORT" and i < len(args):
            export = args[i]
            i += 1
        elif token == "DESTINATION":
            if kind == "INCLUDES":
                while i < len(args) and args[i] not in _TARGET_KEYWORDS:
                    includes.extend(split_unquoted_list_args(args[i]))
                    i += 1
            elif i < len(args):
                destinations[kind] = args[i]
                i += 1
        elif token == "CONFIGURATIONS":
            configurations: list[str] = []
            while i < len(args) and args[i] not in _TARGET_KEYWORDS:
                configurations.append(args[i])
                i += 1
            if not _for_this_build(ctx, configurations):
                excluded.add(kind)
        elif token == "EXCLUDE_FROM_ALL":
            exclude_from_all.add(kind)
        elif token == "COMPONENT" and i < len(args):
            # Like in CMake, an empty one is none.
            if args[i]:
                components[kind] = args[i]
            i += 1
        elif token == "NAMELINK_COMPONENT" and i < len(args):
            i += 1

    if "" in excluded:
        return
    ctx.install_targets.append(
        InstallTarget(
            targets=targets,
            destination=destinations.get("", ""),
            destinations={
                # An empty one: this kind of file isn't installed.
                kind: "" if kind in excluded else destinations[kind]
                for kind in ("ARCHIVE", "LIBRARY", "RUNTIME")
                if kind in excluded or kind in destinations
            },
            includes=[directory for directory in includes if directory],
            export=export,
            directory=ctx.current_source_dir,
            component=components.pop("", "") or _default_component(ctx),
            components=components,
            exclude_from_all=(
                {"ARCHIVE", "LIBRARY", "RUNTIME"}
                if "" in exclude_from_all
                else exclude_from_all
            ),
        )
    )


def _parse_files(ctx: BuildContext, args: list[str]) -> None:
    files: list[str] = []
    i = 1
    keywords = {
        "TYPE",
        "DESTINATION",
        "PERMISSIONS",
        "CONFIGURATIONS",
        "COMPONENT",
        "RENAME",
        "OPTIONAL",
        "EXCLUDE_FROM_ALL",
    }
    while i < len(args) and args[i] not in keywords:
        files.extend(split_unquoted_list_args(args[i]))
        i += 1
    destination = ""
    rename = ""
    component = ""
    optional = False
    exclude_from_all = False
    installed = True
    while i < len(args):
        token = args[i]
        i += 1
        if token == "DESTINATION" and i < len(args):
            destination = args[i]
            i += 1
        elif token == "TYPE" and i < len(args):
            destination = _type_directory(ctx, args[i])
            i += 1
        elif token == "RENAME" and i < len(args):
            rename = args[i]
            i += 1
        elif token == "COMPONENT" and i < len(args):
            component = args[i]
            i += 1
        elif token == "OPTIONAL":
            optional = True
        elif token == "EXCLUDE_FROM_ALL":
            exclude_from_all = True
        elif token == "CONFIGURATIONS":
            configurations: list[str] = []
            while i < len(args) and args[i] not in keywords:
                configurations.append(args[i])
                i += 1
            installed = installed and _for_this_build(ctx, configurations)
    if not installed or not destination:
        return
    ctx.installs.append(
        InstallFiles(
            files=[
                # Like in CMake, relative to the current source directory
                file
                if file.startswith("$<") or is_cmake_absolute_path(file)
                else to_posix_path(ctx.current_source_dir / file)
                for file in files
                if file
            ],
            destination=destination,
            rename=rename,
            programs=args[0] == "PROGRAMS",
            optional=optional,
            directory=ctx.current_source_dir,
            component=component or _default_component(ctx),
            exclude_from_all=exclude_from_all,
        )
    )


def _parse_directory(ctx: BuildContext, args: list[str]) -> None:
    directories: list[str] = []
    i = 1
    keywords = {
        "TYPE",
        "DESTINATION",
        "FILE_PERMISSIONS",
        "DIRECTORY_PERMISSIONS",
        "USE_SOURCE_PERMISSIONS",
        "OPTIONAL",
        "MESSAGE_NEVER",
        "CONFIGURATIONS",
        "COMPONENT",
        "EXCLUDE_FROM_ALL",
        "FILES_MATCHING",
        "PATTERN",
        "REGEX",
        "EXCLUDE",
        "PERMISSIONS",
    }
    while i < len(args) and args[i] not in keywords:
        directories.extend(split_unquoted_list_args(args[i]))
        i += 1
    rule = InstallDirectory(
        directories=[],
        destination="",
        directory=ctx.current_source_dir,
        component=_default_component(ctx),
    )
    installed = True
    while i < len(args):
        token = args[i]
        i += 1
        if token == "DESTINATION" and i < len(args):
            rule.destination = args[i]
            i += 1
        elif token == "TYPE" and i < len(args):
            rule.destination = _type_directory(ctx, args[i])
            i += 1
        elif token in ("PATTERN", "REGEX") and i < len(args):
            rule.patterns.append((args[i], token == "REGEX", False))
            i += 1
        elif token == "EXCLUDE" and rule.patterns:
            pattern, is_regex, _ = rule.patterns[-1]
            rule.patterns[-1] = (pattern, is_regex, True)
        elif token == "FILES_MATCHING":
            rule.files_matching = True
        elif token == "COMPONENT" and i < len(args):
            rule.component = args[i] or rule.component
            i += 1
        elif token == "OPTIONAL":
            rule.optional = True
        elif token == "EXCLUDE_FROM_ALL":
            rule.exclude_from_all = True
        elif token == "CONFIGURATIONS":
            configurations: list[str] = []
            while i < len(args) and args[i] not in keywords:
                configurations.append(args[i])
                i += 1
            installed = installed and _for_this_build(ctx, configurations)
    if not installed or not rule.destination:
        return
    for directory in directories:
        if not directory:
            continue
        # Without a name at its end, what's in the directory is installed. A
        # trailing slash stands for that.
        contents = re.search(r"(^|/)\.?$", directory) is not None
        if not is_cmake_absolute_path(directory):
            directory = to_posix_path(ctx.current_source_dir / directory)
        directory = directory.rstrip("/").removesuffix("/.")
        rule.directories.append(directory + "/" if contents else directory)
    ctx.installs.append(rule)


def _parse_export(ctx: BuildContext, args: list[str]) -> None:
    rule = InstallExport(
        name=args[1],
        destination="",
        directory=ctx.current_source_dir,
        component=_default_component(ctx),
    )
    installed = True
    keywords = {
        "DESTINATION",
        "NAMESPACE",
        "FILE",
        "PERMISSIONS",
        "CONFIGURATIONS",
        "CXX_MODULES_DIRECTORY",
        "EXPORT_LINK_INTERFACE_LIBRARIES",
        "COMPONENT",
        "EXCLUDE_FROM_ALL",
        "EXPORT_PACKAGE_DEPENDENCIES",
    }
    i = 2
    while i < len(args):
        token = args[i]
        i += 1
        if token == "DESTINATION" and i < len(args):
            rule.destination = args[i]
            i += 1
        elif token == "NAMESPACE" and i < len(args):
            rule.namespace = args[i]
            i += 1
        elif token == "FILE" and i < len(args):
            rule.file = args[i]
            i += 1
        elif token == "COMPONENT" and i < len(args):
            rule.component = args[i] or rule.component
            i += 1
        elif token == "CXX_MODULES_DIRECTORY" and i < len(args):
            i += 1
        elif token == "EXCLUDE_FROM_ALL":
            rule.exclude_from_all = True
        elif token == "CONFIGURATIONS":
            configurations: list[str] = []
            while i < len(args) and args[i] not in keywords:
                configurations.append(args[i])
                i += 1
            installed = installed and _for_this_build(ctx, configurations)
    if installed and rule.destination:
        ctx.installs.append(rule)


def is_installed(
    ctx: BuildContext,
    rule: InstallTarget | InstallFiles | InstallDirectory | InstallExport,
) -> bool:
    """Like in CMake, what a directory installs isn't installed if the
    directory is excluded from the default build."""
    return rule.directory is None or not ctx.directory_excluded_from_all(
        rule.directory
    )


def target_component(rule: InstallTarget, kind: str) -> tuple[str, bool]:
    """The component of a kind of file of an install(TARGETS), and whether
    only that component installs it."""
    return rule.components.get(kind, rule.component), kind in rule.exclude_from_all


def install_prefix(ctx: BuildContext) -> str:
    return to_posix_path(
        ctx.variables.get("CMAKE_INSTALL_PREFIX", "") or ctx.default_install_prefix()
    )


def install_path(ctx: BuildContext, destination: str) -> str:
    """Where a DESTINATION is: like in CMake, in CMAKE_INSTALL_PREFIX unless
    it's an absolute path."""
    destination = to_posix_path(strip_generator_expressions(destination, ctx.variables))
    if is_cmake_absolute_path(destination):
        return destination
    prefix = install_prefix(ctx)
    path = f"{prefix}/{destination}" if destination not in ("", ".") else prefix
    return to_posix_path(os.path.normpath(path))


def target_kind(target: Library | Executable, system: str) -> str | None:
    """The kind of file a target is for install(TARGETS), or None if it has
    no file that's installed."""
    if isinstance(target, Executable):
        return "RUNTIME"
    if target.lib_type == "STATIC":
        return "ARCHIVE"
    if target.lib_type == "SHARED":
        # A DLL is next to the programs.
        return "RUNTIME" if system == "Windows" else "LIBRARY"
    if target.lib_type == "MODULE":
        return "LIBRARY"
    return None


def target_destination(
    ctx: BuildContext, rule: InstallTarget, kind: str
) -> str | None:
    """The DESTINATION of a kind of file of an install(TARGETS), or None if
    it isn't installed.

    Like in CMake, without one it's the directory for programs or libraries
    of GNUInstallDirs.
    """
    destination = rule.destinations.get(kind)
    if destination == "":
        return None
    if destination is None:
        destination = rule.destination
    if not destination:
        variable, default = (
            ("CMAKE_INSTALL_BINDIR", "bin")
            if kind == "RUNTIME"
            else ("CMAKE_INSTALL_LIBDIR", "lib")
        )
        destination = ctx.variables.get(variable, "") or default
    return destination


def _glob_to_regex(pattern: str) -> str:
    """The regular expression of a PATTERN of install(DIRECTORY)."""
    regex = ""
    i = 0
    while i < len(pattern):
        char = pattern[i]
        i += 1
        if char == "*":
            regex += "[^/]*"
        elif char == "?":
            regex += "[^/]"
        elif char == "[":
            end = pattern.find("]", i + 1)
            if end == -1:
                regex += re.escape(char)
            else:
                content = pattern[i:end].replace("\\", "\\\\")
                if content.startswith(("!", "^")):
                    content = "^" + content[1:]
                regex += f"[{content}]"
                i = end + 1
        else:
            regex += re.escape(char)
    return regex


def directory_files(rule: InstallDirectory) -> list[tuple[str, str]]:
    """The files that an install(DIRECTORY) installs, each with its path in
    the DESTINATION.

    Like in CMake, a PATTERN is matched against the end of the path of a file
    or directory, after a slash, and a REGEX against all of it. What an
    EXCLUDE matches isn't installed, a directory with all that's in it. With
    FILES_MATCHING only the files that are matched are.
    """
    patterns: list[tuple[re.Pattern[str], bool]] = []
    for pattern, is_regex, exclude in rule.patterns:
        regex = (
            cmake_regex_to_python(pattern)
            if is_regex
            else f"/{_glob_to_regex(pattern)}$"
        )
        try:
            patterns.append((re.compile(regex), exclude))
        except re.error:
            continue

    def excluded(path: str) -> bool:
        return any(exclude and regex.search(path) for regex, exclude in patterns)

    def matched(path: str) -> bool:
        return any(not exclude and regex.search(path) for regex, exclude in patterns)

    files: list[tuple[str, str]] = []
    for directory in rule.directories:
        root = directory.rstrip("/")
        # Without a trailing slash, the directory itself is installed.
        base = "" if directory.endswith("/") else Path(root).name + "/"
        if not os.path.isdir(root):
            continue
        for current, subdirectories, names in os.walk(root):
            current = to_posix_path(current)
            subdirectories[:] = sorted(
                name for name in subdirectories if not excluded(f"{current}/{name}")
            )
            for name in sorted(names):
                path = f"{current}/{name}"
                if excluded(path) or (rule.files_matching and not matched(path)):
                    continue
                files.append((path, base + path[len(root) + 1 :]))
    return files


@dataclass
class ExportedTarget:
    """A target of an install(EXPORT), with what the generator knows of it."""

    target: Library | Executable
    rule: InstallTarget
    # Where its file is installed, or None if it has none
    location: str | None = None
    # The languages of the sources of a static library
    languages: list[str] | None = None
    # What a shared library is recorded as by the ones linking it
    soname: str = ""


def _evaluate_install_interface(value: str) -> str:
    """Evaluate $<BUILD_INTERFACE:...> and $<INSTALL_INTERFACE:...> for an
    installed target: the first is nothing, the second what it holds. The
    other generator expressions are left for the one using the target."""
    result = ""
    i = 0
    while i < len(value):
        for name in ("BUILD_INTERFACE", "INSTALL_INTERFACE"):
            start = f"$<{name}:"
            if value.startswith(start, i):
                depth = 1
                j = i + len(start)
                while j < len(value) and depth:
                    if value.startswith("$<", j):
                        depth += 1
                        j += 2
                        continue
                    if value[j] == ">":
                        depth -= 1
                    j += 1
                if name == "INSTALL_INTERFACE":
                    content = value[i + len(start) : j - 1 if depth == 0 else j]
                    result += _evaluate_install_interface(content)
                i = j
                break
        else:
            result += value[i]
            i += 1
    return result.replace("$<INSTALL_PREFIX>", "${_IMPORT_PREFIX}")


def _installed_values(values: list[str]) -> list[str]:
    """The elements of a property of an installed target."""
    return [
        item
        for value in values
        for item in split_unquoted_list_args(_evaluate_install_interface(value))
        if item
    ]


def _cmake_string(value: str) -> str:
    """A value in double quotes, where only ${_IMPORT_PREFIX} is a variable."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$")
    return '"' + escaped.replace("\\${_IMPORT_PREFIX}", "${_IMPORT_PREFIX}") + '"'


def _in_prefix(ctx: BuildContext, path: str) -> str:
    """An installed path for an exported target: relative to the prefix that
    the importing project finds it in, if it's in CMAKE_INSTALL_PREFIX."""
    if not is_cmake_absolute_path(path):
        return "${_IMPORT_PREFIX}/" + path if path not in ("", ".") else "${_IMPORT_PREFIX}"
    return path


class _Exports:
    """What the targets of the install(EXPORT)s are called by the ones
    importing them."""

    def __init__(self, ctx: BuildContext) -> None:
        self.ctx = ctx
        # The export that a target is in, and the namespace of each export
        self.export_of: dict[str, str] = {}
        self.namespaces: dict[str, str] = {}
        for rule in ctx.install_targets:
            if rule.export and is_installed(ctx, rule):
                for name in rule.targets:
                    self.export_of.setdefault(name, rule.export)
        for install in ctx.installs:
            if isinstance(install, InstallExport) and is_installed(ctx, install):
                self.namespaces.setdefault(install.name, install.namespace)

    def target(self, name: str) -> Library | Executable | None:
        seen: set[str] = set()
        while (alias := self.ctx.aliased_target(name)) and name not in seen:
            seen.add(name)
            name = alias
        return self.ctx.get_library(name) or self.ctx.get_executable(name)

    def exported_name(self, target: Library | Executable, namespace: str) -> str:
        return namespace + (target.properties.get("EXPORT_NAME") or target.name)

    def link_item(
        self, item: str, export: str, others: list[str], missing: list[str]
    ) -> str:
        """An item of INTERFACE_LINK_LIBRARIES with the names that the
        targets built here are imported with."""
        if item.startswith("$<LINK_ONLY:") and item.endswith(">"):
            inner = self.link_item(item[len("$<LINK_ONLY:") : -1], export, others, missing)
            return f"$<LINK_ONLY:{inner}>"
        if "$<" in item:
            return item
        target = self.target(item)
        if target is None or (isinstance(target, Library) and target.imported):
            return item
        other = self.export_of.get(target.name)
        if other is None:
            if target.name not in missing:
                missing.append(target.name)
            return item
        name = self.exported_name(target, self.namespaces.get(other, ""))
        if other != export and name not in others:
            others.append(name)
        return name


def _interface_properties(
    ctx: BuildContext,
    exports: _Exports,
    exported: ExportedTarget,
    export: str,
    others: list[str],
    missing: list[str],
) -> dict[str, str]:
    """The INTERFACE properties that an imported target is created with."""
    target = exported.target
    properties: dict[str, str] = {}
    if isinstance(target, Executable):
        return properties
    interface = target.export_interface

    include_directories = [
        directory
        if directory.startswith(("$<", "${_IMPORT_PREFIX}"))
        else _in_prefix(ctx, to_posix_path(directory))
        for directory in _installed_values(
            interface.get("INTERFACE_INCLUDE_DIRECTORIES", [])
        )
    ]
    include_directories.extend(
        directory
        if directory.startswith("$<")
        else _in_prefix(ctx, to_posix_path(directory))
        for directory in _installed_values(exported.rule.includes)
    )
    link_libraries = [
        exports.link_item(item, export, others, missing)
        for item in _installed_values(interface.get("INTERFACE_LINK_LIBRARIES", []))
        # What was only for the build
        if item != "$<LINK_ONLY:>"
    ]
    values = {
        "INTERFACE_COMPILE_DEFINITIONS": _installed_values(
            interface.get("INTERFACE_COMPILE_DEFINITIONS", [])
        ),
        "INTERFACE_COMPILE_FEATURES": _installed_values(target.public_compile_features),
        "INTERFACE_COMPILE_OPTIONS": _installed_values(target.public_compile_options),
        "INTERFACE_INCLUDE_DIRECTORIES": list(dict.fromkeys(include_directories)),
        "INTERFACE_LINK_DIRECTORIES": _installed_values(target.public_link_directories),
        "INTERFACE_LINK_LIBRARIES": link_libraries,
        "INTERFACE_LINK_OPTIONS": _installed_values(target.public_link_options),
        "INTERFACE_POSITION_INDEPENDENT_CODE": _installed_values(
            [target.properties.get("INTERFACE_POSITION_INDEPENDENT_CODE", "")]
        ),
    }
    for name, items in values.items():
        if items:
            properties[name] = ";".join(items)
    return properties


def export_files(
    ctx: BuildContext,
    rule: InstallExport,
    targets: list[ExportedTarget],
    build_type: str,
    warn: Callable[[str], None],
) -> list[Path]:
    """Write the files of an install(EXPORT), like the ones of CMake: one that
    creates the imported targets, and one with their files for the build
    type. Returns them."""
    exports = _Exports(ctx)
    namespace = rule.namespace
    file_name = rule.file or f"{rule.name}.cmake"
    stem = file_name.removesuffix(".cmake")
    config = build_type or "NoConfig"
    directory = (
        ctx.build_dir
        / "CMakeFiles"
        / "Export"
        / re.sub(r"[^A-Za-z0-9_.-]", "_", to_posix_path(rule.destination))
    )
    names = [exports.exported_name(exported.target, namespace) for exported in targets]
    others: list[str] = []
    missing: list[str] = []

    lines = [
        "# Generated by cja",
        "",
        'if("${CMAKE_MAJOR_VERSION}.${CMAKE_MINOR_VERSION}" LESS 2.8)',
        '   message(FATAL_ERROR "CMake >= 2.8.12 required")',
        "endif()",
        'if(CMAKE_VERSION VERSION_LESS "2.8.12")',
        '   message(FATAL_ERROR "CMake >= 2.8.12 required")',
        "endif()",
        "cmake_policy(PUSH)",
        "cmake_policy(VERSION 2.8.12...3.31)",
        "#----------------------------------------------------------------",
        "# Generated CMake target import file.",
        "#----------------------------------------------------------------",
        "",
        "# Commands may need to know the format version.",
        "set(CMAKE_IMPORT_FILE_VERSION 1)",
        "",
        ("# Protect against multiple inclusion, which would fail when already"
        " imported targets are added once more."),
        'set(_cmake_targets_defined "")',
        'set(_cmake_targets_not_defined "")',
        'set(_cmake_expected_targets "")',
        f"foreach(_cmake_expected_target IN ITEMS {' '.join(names)})",
        '  list(APPEND _cmake_expected_targets "${_cmake_expected_target}")',
        '  if(TARGET "${_cmake_expected_target}")',
        '    list(APPEND _cmake_targets_defined "${_cmake_expected_target}")',
        "  else()",
        '    list(APPEND _cmake_targets_not_defined "${_cmake_expected_target}")',
        "  endif()",
        "endforeach()",
        "unset(_cmake_expected_target)",
        "if(_cmake_targets_defined STREQUAL _cmake_expected_targets)",
        "  unset(_cmake_targets_defined)",
        "  unset(_cmake_targets_not_defined)",
        "  unset(_cmake_expected_targets)",
        "  unset(CMAKE_IMPORT_FILE_VERSION)",
        "  cmake_policy(POP)",
        "  return()",
        "endif()",
        'if(NOT _cmake_targets_defined STREQUAL "")',
        ('  string(REPLACE ";" ", " _cmake_targets_defined_text'
        ' "${_cmake_targets_defined}")'),
        ('  string(REPLACE ";" ", " _cmake_targets_not_defined_text'
        ' "${_cmake_targets_not_defined}")'),
        ('  message(FATAL_ERROR "Some (but not all) targets in this export set were'
        " already defined.\\nTargets Defined: ${_cmake_targets_defined_text}\\n"
        'Targets not yet defined: ${_cmake_targets_not_defined_text}\\n")'),
        "endif()",
        "unset(_cmake_targets_defined)",
        "unset(_cmake_targets_not_defined)",
        "unset(_cmake_expected_targets)",
        "",
        "",
    ]
    destination = to_posix_path(rule.destination)
    if is_cmake_absolute_path(destination):
        lines += [
            "# The installation prefix configured by this project.",
            f"set(_IMPORT_PREFIX {_cmake_string(install_prefix(ctx))})",
        ]
    else:
        depth = len([part for part in destination.split("/") if part not in ("", ".")])
        lines += [
            "# Compute the installation prefix relative to this file.",
            'get_filename_component(_IMPORT_PREFIX "${CMAKE_CURRENT_LIST_FILE}" PATH)',
            *['get_filename_component(_IMPORT_PREFIX "${_IMPORT_PREFIX}" PATH)'] * depth,
            'if(_IMPORT_PREFIX STREQUAL "/")',
            '  set(_IMPORT_PREFIX "")',
            "endif()",
        ]
    lines.append("")

    config_lines = [
        "#----------------------------------------------------------------",
        f'# Generated CMake target import file for configuration "{config}".',
        "#----------------------------------------------------------------",
        "",
        "# Commands may need to know the format version.",
        "set(CMAKE_IMPORT_FILE_VERSION 1)",
        "",
    ]
    for exported, name in zip(targets, names):
        target = exported.target
        lines.append(f"# Create imported target {name}")
        if isinstance(target, Executable):
            lines.append(f"add_executable({name} IMPORTED)")
        else:
            # The objects of an object library aren't installed.
            kind = target.lib_type if exported.location else "INTERFACE"
            lines.append(f"add_library({name} {kind} IMPORTED)")
        lines.append("")
        properties = _interface_properties(
            ctx, exports, exported, rule.name, others, missing
        )
        if properties:
            lines.append(f"set_target_properties({name} PROPERTIES")
            lines += [
                f"  {key} {_cmake_string(value)}" for key, value in properties.items()
            ]
            lines += [")", ""]

        if exported.location is None:
            continue
        suffix = config.upper()
        location = _in_prefix(ctx, exported.location)
        config_lines += [
            f'# Import target "{name}" for configuration "{config}"',
            (f"set_property(TARGET {name} APPEND PROPERTY"
            f" IMPORTED_CONFIGURATIONS {suffix})"),
            f"set_target_properties({name} PROPERTIES",
        ]
        if exported.languages:
            config_lines.append(
                f"  IMPORTED_LINK_INTERFACE_LANGUAGES_{suffix}"
                f" {_cmake_string(';'.join(exported.languages))}"
            )
        config_lines.append(f"  IMPORTED_LOCATION_{suffix} {_cmake_string(location)}")
        if exported.soname:
            config_lines.append(
                f"  IMPORTED_SONAME_{suffix} {_cmake_string(exported.soname)}"
            )
        config_lines += [
            "  )",
            "",
            f"list(APPEND _cmake_import_check_targets {name} )",
            (f"list(APPEND _cmake_import_check_files_for_{name}"
            f" {_cmake_string(location)} )"),
            "",
        ]
    config_lines += [
        "# Commands beyond this point should not need to know the version.",
        "set(CMAKE_IMPORT_FILE_VERSION)",
    ]

    lines += [
        "# Load information for each installed configuration.",
        f'file(GLOB _cmake_config_files "${{CMAKE_CURRENT_LIST_DIR}}/{stem}-*.cmake")',
        "foreach(_cmake_config_file IN LISTS _cmake_config_files)",
        '  include("${_cmake_config_file}")',
        "endforeach()",
        "unset(_cmake_config_file)",
        "unset(_cmake_config_files)",
        "",
        "# Cleanup temporary variables.",
        "set(_IMPORT_PREFIX)",
        "",
        "# Loop over all imported files and verify that they actually exist",
        "foreach(_cmake_target IN LISTS _cmake_import_check_targets)",
        '  foreach(_cmake_file IN LISTS "_cmake_import_check_files_for_${_cmake_target}")',
        '    if(NOT EXISTS "${_cmake_file}")',
        ('      message(FATAL_ERROR "The imported target \\"${_cmake_target}\\"'
        " references the file"),
        '   \\"${_cmake_file}\\"',
        "but this file does not exist.  Possible reasons include:",
        "* The file was deleted, renamed, or moved to another location.",
        "* An install or uninstall procedure did not complete successfully.",
        "* The installation package was faulty and contained",
        '   \\"${CMAKE_CURRENT_LIST_FILE}\\"',
        "but not all the files it references.",
        '")',
        "    endif()",
        "  endforeach()",
        "  unset(_cmake_file)",
        '  unset("_cmake_import_check_files_for_${_cmake_target}")',
        "endforeach()",
        "unset(_cmake_target)",
        "unset(_cmake_import_check_targets)",
        "",
    ]
    if others:
        quoted = " ".join(f'"{name}"' for name in others)
        not_found = "${CMAKE_FIND_PACKAGE_NAME}_NOT_FOUND_MESSAGE"
        lines += [
            "# Make sure the targets which have been exported in some other",
            "# export set exist.",
            f"unset({not_found}_targets)",
            f"foreach(_target {quoted} )",
            '  if(NOT TARGET "${_target}" )',
            f'    set({not_found}_targets "${{{not_found}_targets}} ${{_target}}")',
            "  endif()",
            "endforeach()",
            "",
            f"if(DEFINED {not_found}_targets)",
            "  if(CMAKE_FIND_PACKAGE_NAME)",
            "    set( ${CMAKE_FIND_PACKAGE_NAME}_FOUND FALSE)",
            (f'    set( {not_found} "The following imported targets are referenced,'
            f' but are missing: ${{{not_found}_targets}}")'),
            "  else()",
            ('    message(FATAL_ERROR "The following imported targets are referenced,'
            f' but are missing: ${{{not_found}_targets}}")'),
            "  endif()",
            "endif()",
            f"unset({not_found}_targets)",
            "",
        ]
    else:
        lines += [
            "# This file does not depend on other imported targets which have",
            "# been exported from the same project but in a separate export set.",
            "",
        ]
    lines += [
        "# Commands beyond this point should not need to know the version.",
        "set(CMAKE_IMPORT_FILE_VERSION)",
        "cmake_policy(POP)",
    ]
    for name in missing:
        warn(
            f'install(EXPORT "{rule.name}" ...) includes a target which requires'
            f' target "{name}" that is not in any export set.'
        )

    directory.mkdir(parents=True, exist_ok=True)
    main_file = directory / file_name
    config_file = directory / f"{stem}-{config.lower()}.cmake"
    write_if_changed(main_file, "\n".join(lines) + "\n")
    write_if_changed(config_file, "\n".join(config_lines) + "\n")
    return [main_file, config_file]
