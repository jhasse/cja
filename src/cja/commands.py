import contextlib
import glob as py_glob
import hashlib
import json
import os
import platform
import random
import re
import shutil
import socket
import ssl
import sys
import urllib.error
import urllib.request
from base64 import b64encode
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import NoReturn

from . import cmake_path
from .build_context import (
    BuildContext,
    ConfigureDependGlob,
    CustomTarget,
    DeferredCall,
    GeneratedFile,
    find_matching_endfunction,
    find_matching_endmacro,
)
from .parser import LITERAL_BACKSLASH_MARKER, Command, unescape_argument
from .syntax import (
    FunctionDef,
    MacroDef,
    SourceFileProperties,
    Test,
    evaluate_condition,
)
from .targets import (
    EXPORTED_AS_SET,
    TARGET_PROPERTY_FIELDS,
    Executable,
    ImportedTarget,
    Library,
)
from .utils import (
    UNDEFINED_VAR_SENTINEL,
    CompileLanguageNeeded,
    GeneratorExpressionError,
    HeadTargetNeeded,
    LinkLanguageNeeded,
    TargetsNeeded,
    cmake_regex_to_python,
    default_archiver,
    expand_list,
    find_linker,
    is_cmake_absolute_path,
    is_constant_truthy,
    is_off,
    is_on,
    is_truthy,
    is_verbatim_include,
    join_flags,
    make_relative,
    resolve_cmake_path,
    split_flags,
    split_unquoted_list_args,
    store_regex_match,
    strip_generator_expressions,
    target_objects_genex,
    target_objects_target,
    to_posix_path,
    write_if_changed,
)


def _resolve_sources(ctx: BuildContext, source: str) -> list[str]:
    """The sources that an argument of add_library(), add_executable() or
    target_sources() names, as paths.

    ``$<TARGET_OBJECTS:tgt>`` stays as it is: the generator, which knows the
    object files of every target, replaces it with those of ``tgt``.
    """
    normalized = strip_generator_expressions(
        source, target_objects=target_objects_genex
    )
    return [
        item if target_objects_target(item) else ctx.resolve_path(item)
        for item in normalized.split(";")
        if item and item.strip()
    ]


def _defer_invalid(message: str) -> None:
    """Keep what has an invalid generator expression for the generator, which
    reports it where the target is."""
    raise GeneratorExpressionError(message)


def _requirement_of_any_target(ctx: BuildContext, value: str) -> str | None:
    """Evaluate the generator expressions in a requirement that several
    targets are built with.

    Returns None if it depends on the target, because of a
    $<TARGET_PROPERTY:prop>, which is about the one being built: it's kept as
    it is then, for the generator to evaluate it for each of them. Also if it
    needs to know all targets or the language being compiled or linked as,
    which the generator does, or if it's invalid, for it to report it.
    """
    try:
        return strip_generator_expressions(
            value,
            ctx.variables,
            target_property=ctx.target_property,
            require_current_target=True,
            require_targets=True,
            require_compile_language=True,
            require_link_language=True,
            on_error=_defer_invalid,
        )
    except (
        HeadTargetNeeded,
        TargetsNeeded,
        CompileLanguageNeeded,
        LinkLanguageNeeded,
        GeneratorExpressionError,
    ):
        return None


def _record_export_interface(lib: Library, prop: str, values: list[str]) -> None:
    """Keep what's added to an INTERFACE property as it's given, see
    Library.export_interface."""
    if values:
        lib.export_interface.setdefault(prop, []).extend(values)


def _link_only(item: str) -> str:
    """What a private dependency of a static library is for the ones using it:
    like in CMake, only linked, if it can be the name of a target."""
    if "$<" in item or re.fullmatch(r"[A-Za-z0-9_.:+-]+", item):
        return f"$<LINK_ONLY:{item}>"
    return item


def _usage_requirement(
    ctx: BuildContext, value: str, target_name: str
) -> tuple[str | None, str | None]:
    """Evaluate the generator expressions in a usage requirement of a target.

    Returns what the target itself gets from it and what the targets using it
    get, see _requirement_of_any_target(). What the target gets is None too
    if it needs to know all targets or the language being compiled or linked
    as, or if it's invalid.
    """
    try:
        own = strip_generator_expressions(
            value,
            ctx.variables,
            target_property=ctx.target_property,
            current_target=target_name,
            require_targets=True,
            require_compile_language=True,
            require_link_language=True,
            on_error=_defer_invalid,
        )
    except (
        TargetsNeeded,
        CompileLanguageNeeded,
        LinkLanguageNeeded,
        GeneratorExpressionError,
    ):
        return None, None
    return own, _requirement_of_any_target(ctx, value)


def _unevaluated_directory(ctx: BuildContext, value: str) -> str:
    """A directory with generator expressions that are evaluated later.

    Like in CMake, it's relative to the current source directory unless it
    starts with a generator expression.
    """
    if value.startswith("$<"):
        return value
    return resolve_cmake_path(value, ctx.current_source_dir)


def _is_supported_include_dir_genex(value: str) -> bool:
    """Return True for include-dir generator expressions we intentionally support."""
    return bool(re.fullmatch(r"\$<(BUILD_INTERFACE|INSTALL_INTERFACE):[^>]*>", value))


def handle_cmake_policy(
    ctx: BuildContext,
    cmd: Command,
    args: list[str],
) -> None:
    """Handle cmake_policy() command."""
    if args:
        subcommand = args[0].upper()
        if subcommand == "SET" and len(args) >= 3:
            policy = args[1]
            value = args[2].upper()
            if value == "OLD":
                ctx.print_warning(
                    f"cmake_policy(SET {policy} OLD) is called, but cja always uses NEW behavior for all policies",
                    cmd.line,
                )
        elif subcommand == "GET" and len(args) >= 3:
            var_name = args[2]
            # cja always uses NEW behavior
            ctx.variables[var_name] = "NEW"
        elif subcommand in ("PUSH", "POP", "VERSION"):
            pass


def init_compiler_flag_cache_vars(ctx: BuildContext) -> None:
    """Initialize compiler/linker flag cache vars if not already set (e.g. via -D).

    Matches CMake: project()/enable_language() seeds these as CACHE STRING entries
    without FORCE, so command-line -D values are preserved.
    """
    for name in (
        "CMAKE_C_FLAGS",  # TODO: Only set when C is enabled
        "CMAKE_C_FLAGS_DEBUG",
        "CMAKE_C_FLAGS_RELEASE",
        "CMAKE_C_FLAGS_RELWITHDEBINFO",
        "CMAKE_C_FLAGS_MINSIZEREL",
        "CMAKE_CXX_FLAGS",  # TODO: Only set when CXX is enabled
        "CMAKE_CXX_FLAGS_DEBUG",
        "CMAKE_CXX_FLAGS_RELEASE",
        "CMAKE_CXX_FLAGS_RELWITHDEBINFO",
        "CMAKE_CXX_FLAGS_MINSIZEREL",
        *(
            f"CMAKE_{kind}_LINKER_FLAGS{config}"
            for kind in ("EXE", "SHARED", "MODULE")
            for config in ("", "_DEBUG", "_RELEASE", "_RELWITHDEBINFO", "_MINSIZEREL")
        ),
        "CMAKE_LINKER_FLAGS",
    ):
        if name not in ctx.cache_values:
            ctx.set_cache(name, "")


def init_project_cache_vars(ctx: BuildContext) -> None:
    """Create the other cache entries of project() if not already set.

    Like in CMake, -D values and set(... CACHE ...) before project() take
    precedence.
    """
    defaults: dict[str, Callable[[], str]] = {
        # CMake leaves the build type empty, cja defaults to a debug build.
        "CMAKE_BUILD_TYPE": lambda: "Debug",
        "CMAKE_INSTALL_PREFIX": ctx.default_install_prefix,
        "CMAKE_C_COMPILER": lambda: ctx.c_compiler,
        "CMAKE_CXX_COMPILER": lambda: ctx.cxx_compiler,
        "CMAKE_MAKE_PROGRAM": lambda: to_posix_path(shutil.which("ninja") or "ninja"),
        # The archiver that static libraries are made with
        "CMAKE_AR": lambda: default_archiver(ctx.c_compiler),
        "CMAKE_LINKER": lambda: find_linker(
            ctx.c_compiler, ctx.variables.get("CMAKE_C_COMPILER_ID", "")
        ),
    }
    for name, default in defaults.items():
        if name not in ctx.cache_values:
            ctx.set_cache(name, default())


def handle_project(
    ctx: BuildContext,
    args: list[str],
) -> None:
    """Handle project() command."""
    if args:
        ctx.project_name = args[0]
        ctx.variables["PROJECT_NAME"] = args[0]
        ctx.variables["CMAKE_PROJECT_NAME"] = args[0]
        init_compiler_flag_cache_vars(ctx)
        ctx.variables["PROJECT_SOURCE_DIR"] = to_posix_path(ctx.current_source_dir)
        ctx.variables["PROJECT_BINARY_DIR"] = to_posix_path(ctx.build_dir)
        source_var = f"{args[0]}_SOURCE_DIR"
        binary_var = f"{args[0]}_BINARY_DIR"
        ctx.set_cache(source_var, to_posix_path(ctx.current_source_dir))
        ctx.set_cache(binary_var, to_posix_path(ctx.build_dir))


def _directory_chain(ctx: BuildContext) -> list[str]:
    """The keys of the current directory and its parents, the top-level one first."""
    try:
        current = ctx.current_source_dir.resolve()
    except FileNotFoundError:
        current = ctx.current_source_dir
    try:
        root = ctx.source_dir.resolve()
    except FileNotFoundError:
        root = ctx.source_dir

    chain: list[str] = []
    path = current
    while True:
        chain.append(str(path))
        if path == root or path.parent == path:
            break
        path = path.parent
    return chain[::-1]


def _collect_directory_include_dirs(ctx: BuildContext) -> list[str]:
    """Collect INCLUDE_DIRECTORIES from current directory and parents."""
    include_dirs: list[str] = []
    for d in _directory_chain(ctx):
        props = ctx.directory_properties.get(d)
        if not props:
            continue
        value = props.get("INCLUDE_DIRECTORIES")
        if value:
            include_dirs.extend([p for p in split_unquoted_list_args(value) if p])
    return include_dirs


def _collect_directory_system_include_dirs(ctx: BuildContext) -> list[str]:
    """Collect the include_directories(SYSTEM) of current directory and parents."""
    return [
        d
        for key in _directory_chain(ctx)
        for d in ctx.directory_system_include_dirs.get(key, [])
    ]


def _default_target_properties(ctx: BuildContext) -> dict[str, str]:
    """Initialize target properties from their CMAKE_* variables."""
    properties: dict[str, str] = {}
    for lang in ("C", "CXX"):
        for prop in ("STANDARD", "EXTENSIONS"):
            value = ctx.variables.get(f"CMAKE_{lang}_{prop}", "").strip()
            if value:
                properties[f"{lang}_{prop}"] = value
    disable_pch = ctx.variables.get("CMAKE_DISABLE_PRECOMPILE_HEADERS", "")
    if disable_pch:
        properties["DISABLE_PRECOMPILE_HEADERS"] = disable_pch
    win32_executable = ctx.variables.get("CMAKE_WIN32_EXECUTABLE", "")
    if win32_executable:
        properties["WIN32_EXECUTABLE"] = win32_executable
    for prop in (
        "C_VISIBILITY_PRESET",
        "CXX_VISIBILITY_PRESET",
        "VISIBILITY_INLINES_HIDDEN",
        "COMPILE_WARNING_AS_ERROR",
        "BUILD_WITH_INSTALL_RPATH",
        "INSTALL_RPATH",
        "INSTALL_RPATH_USE_LINK_PATH",
    ):
        value = ctx.variables.get(f"CMAKE_{prop}", "")
        if value and value != UNDEFINED_VAR_SENTINEL:
            properties[prop] = value
    # Also if it's empty: unlike without the property, executables are then
    # linked with -no-pie.
    pic = ctx.variables.get("CMAKE_POSITION_INDEPENDENT_CODE")
    if pic is not None and pic != UNDEFINED_VAR_SENTINEL:
        properties["POSITION_INDEPENDENT_CODE"] = pic
    for kind in ("RUNTIME", "LIBRARY", "ARCHIVE"):
        output_dir = ctx.variables.get(f"CMAKE_{kind}_OUTPUT_DIRECTORY", "")
        if output_dir and output_dir != UNDEFINED_VAR_SENTINEL:
            properties[f"{kind}_OUTPUT_DIRECTORY"] = output_dir
    no_system_from_imported = ctx.variables.get("CMAKE_NO_SYSTEM_FROM_IMPORTED", "")
    if no_system_from_imported and no_system_from_imported != UNDEFINED_VAR_SENTINEL:
        properties["NO_SYSTEM_FROM_IMPORTED"] = no_system_from_imported
    directory = ctx.directory_properties.get(ctx.directory_key(ctx.current_source_dir))
    if directory and is_truthy(directory.get("SYSTEM", "")):
        properties["SYSTEM"] = "ON"
    return properties


def alias_rejected(
    ctx: BuildContext, cmd: Command, name: str, strict: bool, message: str = ""
) -> bool:
    """Whether a command that modifies or installs a target was given an
    alias instead.

    Like in CMake, that's an error. Without strict mode it's a warning, and
    the command leaves out the target that the alias stands for.
    """
    if ctx.aliased_target(name) is None:
        return False
    message = message or f"{cmd.name} can not be used on an ALIAS target."
    if strict:
        ctx.print_error(message, cmd.line)
        sys.exit(1)
    ctx.print_warning(message, cmd.line)
    return True


def check_target_command(
    ctx: BuildContext, cmd: Command, args: list[str], strict: bool
) -> bool:
    """Report a target_*() call that CMake doesn't allow: on a target that
    doesn't exist or on an alias.

    Returns whether to go on with the command, which an alias doesn't get.
    """
    if not args:
        return True
    name = args[0]
    if alias_rejected(ctx, cmd, name, strict):
        return False
    if ctx.target_exists(name):
        return True
    message = f'{cmd.name} called on unknown target "{name}"'
    if strict:
        ctx.print_error(message, cmd.line)
        sys.exit(1)
    ctx.print_warning(message, cmd.line)
    return True


def check_lone_dash_d(
    ctx: BuildContext, cmd: Command, definitions: list[str], strict: bool
) -> None:
    """Report a compile definition that's only -D, without a name.

    CMake ignores it or passes it to the compiler like that. Here it's an
    error in strict mode, and otherwise a warning about what's ignored.
    """
    if "-D" not in definitions:
        return
    message = f'{cmd.name} given "-D" without a definition'
    if strict:
        ctx.print_error(message, cmd.line)
        sys.exit(1)
    ctx.print_warning(message, cmd.line)


def handle_include_directories(
    ctx: BuildContext,
    cmd: Command,
    args: list[str],
    strict: bool,
) -> None:
    """Handle include_directories() command."""
    if not args:
        return

    ctx.check_unsupported_args(cmd, [arg for arg in args if arg == "BEFORE"], strict)
    # Like in CMake, SYSTEM makes the directories after it system ones.
    system = False
    dirs: list[str] = []
    system_dirs: list[str] = []
    for arg in args:
        if arg == "SYSTEM":
            system = True
            continue
        if arg in ("BEFORE", "AFTER"):
            continue
        expanded = _requirement_of_any_target(ctx, arg)
        if expanded is None:
            # It's about each target of the directory.
            dirs.append(_unevaluated_directory(ctx, arg))
            if system:
                system_dirs.append(dirs[-1])
            continue
        if "$<" in expanded:
            ctx.print_warning(
                f"generator expressions in include_directories are not yet supported: {arg}",
                cmd.line,
            )
        if not expanded:
            continue
        dirs.append(resolve_cmake_path(expanded, ctx.current_source_dir))
        if system:
            system_dirs.append(dirs[-1])

    if not dirs:
        return

    try:
        abs_dir = str(ctx.current_source_dir.resolve())
    except FileNotFoundError:
        abs_dir = str(ctx.current_source_dir.absolute())
    if abs_dir not in ctx.directory_properties:
        ctx.directory_properties[abs_dir] = {}

    existing = ctx.directory_properties[abs_dir].get("INCLUDE_DIRECTORIES")
    if existing:
        ctx.directory_properties[abs_dir]["INCLUDE_DIRECTORIES"] = (
            existing + ";" + ";".join(dirs)
        )
    else:
        ctx.directory_properties[abs_dir]["INCLUDE_DIRECTORIES"] = ";".join(dirs)
    if system_dirs:
        ctx.directory_system_include_dirs.setdefault(abs_dir, []).extend(system_dirs)

    # Directory-level include dirs apply to all targets defined in this
    # directory, including ones created before this call (matching CMake's
    # generate-time directory property behavior).
    targets: list[Library | Executable] = [*ctx.libraries, *ctx.executables]
    for target in targets:
        if target.source_dir == ctx.current_source_dir:
            for d in dirs:
                if d not in target.include_directories:
                    target.include_directories.append(d)
                if d in system_dirs and d not in target.system_include_directories:
                    target.system_include_directories.append(d)


def handle_target_link_libraries(
    ctx: BuildContext,
    cmd: Command,
    args: list[str],
    strict: bool,
) -> None:
    """Handle target_link_libraries() command."""
    if len(args) >= 2:
        target_name = args[0]
        # Linking per configuration isn't supported; "general" is the default.
        ctx.check_unsupported_args(
            cmd, [arg for arg in args[1:] if arg in ("debug", "optimized")], strict
        )
        # Parse libraries with visibility keywords
        # CMake supports: target_link_libraries(<target> <PRIVATE|PUBLIC|INTERFACE> <item>...)
        # Legacy keywords LINK_PUBLIC / LINK_PRIVATE are still used by some projects.
        visibility = "PUBLIC"  # Default visibility
        for arg in args[1:]:
            if len(arg) == 0 or arg == "general":
                continue  # Argument might be an empty variable, skip
            if arg in ("PUBLIC", "LINK_PUBLIC"):
                visibility = "PUBLIC"
            elif arg in ("INTERFACE", "LINK_INTERFACE_LIBRARIES"):
                visibility = "INTERFACE"
            elif arg in ("PRIVATE", "LINK_PRIVATE"):
                visibility = "PRIVATE"
            else:
                # It's a library name (may be a semicolon-separated list from
                # a CMake variable expansion like "${LIBS_PRIVATE}")
                raw = arg
                interface: str | None = arg
                if "$<" in arg:
                    own, interface = _usage_requirement(ctx, raw, target_name)
                    # Evaluated by the generator otherwise
                    arg = raw if own is None else own
                parts = [p for p in arg.split(";") if p]
                lib = ctx.get_library(target_name)
                if lib:
                    items = [item for item in split_unquoted_list_args(raw) if item]
                    if visibility == "PRIVATE":
                        # Like in CMake, the ones using a static library link
                        # what it needs.
                        items = (
                            [_link_only(item) for item in items]
                            if lib.lib_type in ("STATIC", "OBJECT")
                            else []
                        )
                    _record_export_interface(lib, "INTERFACE_LINK_LIBRARIES", items)
                    if visibility != "INTERFACE":
                        lib.link_libraries.extend(parts)
                    if visibility != "PRIVATE":
                        # The generator evaluates what depends on the target
                        # that links to this library.
                        lib.public_link_libraries.extend(
                            [raw] if interface is None else parts
                        )
                    continue
                exe = ctx.get_executable(target_name)
                if exe:
                    exe.link_libraries.extend(parts)
                elif target_name in ctx.imported_targets:
                    for part in (interface or "").split(";"):
                        if part:
                            _link_imported_target(
                                ctx, ctx.imported_targets[target_name], [part]
                            )


def handle_target_link_directories(
    ctx: BuildContext,
    cmd: Command,
    args: list[str],
    strict: bool,
) -> None:
    """Handle target_link_directories() command."""
    if len(args) >= 2:
        target_name = args[0]
        # Parse directories with visibility keywords
        public_dirs: list[str] = []
        target_dirs: list[str] = []
        visibility = "PUBLIC"  # Default visibility
        ctx.check_unsupported_args(cmd, ["BEFORE"] if "BEFORE" in args[1:] else [], strict)
        for arg in args[1:]:
            if arg == "PUBLIC":
                visibility = "PUBLIC"
            elif arg == "INTERFACE":
                visibility = "INTERFACE"
            elif arg == "PRIVATE":
                visibility = "PRIVATE"
            elif arg in ("BEFORE", "AFTER"):
                pass
            else:
                # Evaluate generator expressions and resolve relative paths
                expanded, interface = _usage_requirement(ctx, arg, target_name)
                if expanded is not None and "$<" in expanded:
                    ctx.print_warning(
                        f"generator expressions in target_link_directories are not yet supported: {arg}",
                        cmd.line,
                    )
                if expanded is None:
                    # Evaluated by the generator
                    directories = [_unevaluated_directory(ctx, arg)]
                elif expanded:
                    directories = [resolve_cmake_path(expanded, ctx.current_source_dir)]
                else:
                    directories = []
                if visibility != "INTERFACE":
                    target_dirs.extend(directories)
                if visibility != "PRIVATE":
                    public_dirs.extend(
                        [_unevaluated_directory(ctx, arg)]
                        if interface is None
                        else directories
                    )
        # Add directories to library or executable
        lib = ctx.get_library(target_name)
        if lib:
            lib.link_directories.extend(target_dirs)
            lib.public_link_directories.extend(public_dirs)
        else:
            exe = ctx.get_executable(target_name)
            if exe:
                # Executables don't propagate, so all dirs go to link_directories
                exe.link_directories.extend(target_dirs)
                exe.link_directories.extend(public_dirs)


def handle_target_sources(
    ctx: BuildContext,
    cmd: Command,
    args: list[str],
    strict: bool,
) -> None:
    """Handle target_sources() command.

    File sets aren't supported: their FILES are added as plain sources.
    """
    if len(args) >= 2:
        target_name = args[0]
        target_sources: list[str] = []
        interface_sources: list[str] = []
        visibility = "PRIVATE"
        ctx.check_unsupported_args(
            cmd, ["FILE_SET"] if "FILE_SET" in args[1:] else [], strict
        )
        skip_next = False
        in_base_dirs = False
        for source in args[1:]:
            if skip_next:
                skip_next = False
                continue
            if source in ("PUBLIC", "PRIVATE", "INTERFACE"):
                visibility = source
                in_base_dirs = False
                continue
            if source in ("FILE_SET", "TYPE"):
                skip_next = True
                in_base_dirs = False
                continue
            if source in ("BASE_DIRS", "FILES"):
                in_base_dirs = source == "BASE_DIRS"
                continue
            if in_base_dirs:
                continue
            resolved = _resolve_sources(ctx, source)
            if visibility in ("PUBLIC", "PRIVATE"):
                target_sources.extend(resolved)
            if visibility in ("PUBLIC", "INTERFACE"):
                interface_sources.extend(resolved)
        # Add sources to library or executable
        lib = ctx.get_library(target_name)
        if lib:
            lib.sources.extend(target_sources)
            lib.interface_sources.extend(interface_sources)
        else:
            exe = ctx.get_executable(target_name)
            if exe:
                # Nothing links against executables, so INTERFACE sources are unused.
                exe.sources.extend(target_sources)


def handle_target_compile_features(
    ctx: BuildContext,
    args: list[str],
) -> None:
    """Handle target_compile_features() command."""
    if len(args) >= 2:
        target_name = args[0]
        # Parse features with visibility keywords
        public_features: list[str] = []
        target_features: list[str] = []
        visibility = "PUBLIC"  # Default visibility
        for arg in args[1:]:
            if arg == "PUBLIC":
                visibility = "PUBLIC"
            elif arg == "INTERFACE":
                visibility = "INTERFACE"
            elif arg == "PRIVATE":
                visibility = "PRIVATE"
            else:
                if visibility == "PUBLIC":
                    public_features.append(arg)
                    target_features.append(arg)
                elif visibility == "INTERFACE":
                    public_features.append(arg)
                else:
                    target_features.append(arg)
        # Add features to library or executable
        lib = ctx.get_library(target_name)
        if lib:
            lib.compile_features.extend(target_features)
            lib.public_compile_features.extend(public_features)
        else:
            exe = ctx.get_executable(target_name)
            if exe:
                # Executables don't propagate, so all features go to compile_features
                exe.compile_features.extend(target_features)
                exe.compile_features.extend(public_features)
            elif target_name in ctx.imported_targets:
                ctx.imported_targets[target_name].compile_features.extend(
                    public_features
                )


def handle_target_include_directories(
    ctx: BuildContext,
    cmd: Command,
    args: list[str],
    strict: bool,
) -> None:
    """Handle target_include_directories() command."""
    if len(args) >= 2:
        target_name = args[0]
        # Like in CMake, SYSTEM and then BEFORE or AFTER are only options right
        # after the target name.
        start = 1
        system = args[start] == "SYSTEM"
        if system:
            start += 1
        if start < len(args) and args[start] in ("BEFORE", "AFTER"):
            if args[start] == "BEFORE":
                ctx.check_unsupported_args(cmd, ["BEFORE"], strict)
            start += 1
        # Parse directories with visibility keywords
        public_dirs: list[str] = []
        target_dirs: list[str] = []
        exported_dirs: list[str] = []
        visibility = "PUBLIC"  # Default visibility
        for arg in args[start:]:
            if arg == "PUBLIC":
                visibility = "PUBLIC"
            elif arg == "INTERFACE":
                visibility = "INTERFACE"
            elif arg == "PRIVATE":
                visibility = "PRIVATE"
            else:
                if visibility != "PRIVATE":
                    exported_dirs.extend(
                        _unevaluated_directory(ctx, item)
                        for item in split_unquoted_list_args(arg)
                        if item
                    )
                # Evaluate generator expressions and resolve relative paths
                expanded, interface = _usage_requirement(ctx, arg, target_name)
                if (
                    expanded is not None
                    and "$<" in expanded
                    and not _is_supported_include_dir_genex(expanded)
                ):
                    ctx.print_warning(
                        f"generator expressions in target_include_directories are not yet supported: {arg}",
                        cmd.line,
                    )
                pieces: list[str] = []
                if expanded is None:
                    # Evaluated by the generator
                    pieces.append(_unevaluated_directory(ctx, arg))
                    expanded = ""
                for piece in expanded.split(";"):
                    piece = piece.strip()
                    if not piece:
                        continue
                    piece = resolve_cmake_path(piece, ctx.current_source_dir)
                    if Path(piece).is_absolute():
                        piece = str(Path(piece).resolve())
                    pieces.append(piece)
                if visibility != "INTERFACE":
                    target_dirs.extend(pieces)
                if visibility != "PRIVATE":
                    public_dirs.extend(
                        [_unevaluated_directory(ctx, arg)]
                        if interface is None
                        else pieces
                    )
        # Add directories to library or executable
        lib = ctx.get_library(target_name)
        if lib:
            _record_export_interface(
                lib, "INTERFACE_INCLUDE_DIRECTORIES", exported_dirs
            )
            lib.include_directories.extend(target_dirs)
            lib.public_include_directories.extend(public_dirs)
            if system:
                lib.system_include_directories.extend(target_dirs)
                lib.public_system_include_directories.extend(public_dirs)
        else:
            exe = ctx.get_executable(target_name)
            if exe:
                # Executables don't propagate, so all dirs go to include_directories
                exe.include_directories.extend(target_dirs)
                exe.include_directories.extend(public_dirs)
                if system:
                    exe.system_include_directories.extend(target_dirs)
                    exe.system_include_directories.extend(public_dirs)


def handle_target_compile_definitions(
    ctx: BuildContext,
    cmd: Command,
    args: list[str],
    strict: bool,
) -> None:
    """Handle target_compile_definitions() command."""
    if len(args) >= 2:
        target_name = args[0]
        # Parse definitions with visibility keywords
        public_defs: list[str] = []
        target_defs: list[str] = []
        exported_defs: list[str] = []
        visibility = "PUBLIC"  # Default visibility
        for arg in args[1:]:
            if arg == "PUBLIC":
                visibility = "PUBLIC"
            elif arg == "INTERFACE":
                visibility = "INTERFACE"
            elif arg == "PRIVATE":
                visibility = "PRIVATE"
            else:
                if visibility != "PRIVATE":
                    exported_defs.extend(
                        definition
                        for item in split_unquoted_list_args(arg)
                        if (definition := item.removeprefix("-D"))
                    )
                # Evaluate generator expressions and resolve relative paths
                expanded, interface = _usage_requirement(ctx, arg, target_name)
                if expanded is None:
                    # Evaluated by the generator, which splits it into the
                    # definitions that it stands for
                    definitions = [arg]
                else:
                    if "$<" in expanded:
                        ctx.print_warning(
                            f"generator expressions in target_compile_definitions are not yet supported: {arg}",
                            cmd.line,
                        )
                    # A generator expression may stand for a list of
                    # definitions. Each one may have spaces, e.g. in the value
                    # of a string.
                    definitions = [d for d in expanded.split(";") if d]
                check_lone_dash_d(ctx, cmd, definitions, strict)
                # Like in CMake, a leading -D is removed, and what's empty
                # then is ignored.
                if any(d.startswith("-D") for d in definitions):
                    if strict:
                        ctx.print_warning(
                            f'{cmd.name}: "{arg}" has a leading -D, which is removed',
                            cmd.line,
                        )
                    definitions = [
                        d for d in (d.removeprefix("-D") for d in definitions) if d
                    ]
                if visibility != "INTERFACE":
                    target_defs.extend(definitions)
                if visibility != "PRIVATE":
                    public_defs.extend(
                        [arg.removeprefix("-D")] if interface is None else definitions
                    )
        # Add definitions to library or executable
        lib = ctx.get_library(target_name)
        if lib:
            _record_export_interface(
                lib, "INTERFACE_COMPILE_DEFINITIONS", exported_defs
            )
            lib.compile_definitions.extend(target_defs)
            lib.public_compile_definitions.extend(public_defs)
        else:
            exe = ctx.get_executable(target_name)
            if exe:
                # Executables don't propagate, so all defs go to compile_definitions
                exe.compile_definitions.extend(target_defs)
                exe.compile_definitions.extend(public_defs)


def handle_target_compile_options(
    ctx: BuildContext,
    cmd: Command,
    args: list[str],
    strict: bool,
) -> None:
    """Handle target_compile_options() command."""
    if len(args) >= 2:
        target_name = args[0]
        public_opts: list[str] = []
        target_opts: list[str] = []
        visibility = "PUBLIC"  # Default visibility
        for arg in args[1:]:
            if arg == "PUBLIC":
                visibility = "PUBLIC"
            elif arg == "INTERFACE":
                visibility = "INTERFACE"
            elif arg == "PRIVATE":
                visibility = "PRIVATE"
            elif arg == "BEFORE":
                ctx.check_unsupported_args(cmd, [arg], strict)
            else:
                # Keep generator expressions intact: $<COMPILE_LANGUAGE:...>
                # and similar predicates are evaluated per-source at ninja
                # generation time.
                if not arg:
                    continue
                if visibility == "PUBLIC":
                    public_opts.append(arg)
                    target_opts.append(arg)
                elif visibility == "INTERFACE":
                    public_opts.append(arg)
                else:
                    target_opts.append(arg)
        # Add options to library or executable
        lib = ctx.get_library(target_name)
        if lib:
            lib.compile_options.extend(target_opts)
            lib.public_compile_options.extend(public_opts)
        else:
            exe = ctx.get_executable(target_name)
            if exe:
                # Executables don't propagate, so all options are local.
                exe.compile_options.extend(target_opts)
                exe.compile_options.extend(public_opts)


def handle_target_link_options(
    ctx: BuildContext,
    cmd: Command,
    args: list[str],
    strict: bool,
) -> None:
    """Handle target_link_options() command."""
    if len(args) < 2:
        return
    target_name = args[0]
    public_opts: list[str] = []
    target_opts: list[str] = []
    all_opts: list[str] = []
    visibility = "PUBLIC"
    before = False
    for arg in args[1:]:
        if arg in ("PUBLIC", "INTERFACE", "PRIVATE"):
            visibility = arg
        elif arg == "BEFORE":
            before = True
        else:
            # Generator expressions, SHELL: and LINKER: are handled when the
            # link command is generated.
            if not arg:
                continue
            all_opts.append(arg)
            if visibility != "PRIVATE":
                public_opts.append(arg)
            if visibility != "INTERFACE":
                target_opts.append(arg)

    def add(options: list[str], new: list[str]) -> None:
        if before:
            options[:0] = new
        else:
            options.extend(new)

    lib = ctx.get_library(target_name)
    if lib:
        add(lib.link_options, target_opts)
        add(lib.public_link_options, public_opts)
        return
    exe = ctx.get_executable(target_name)
    if exe:
        # Executables don't propagate, so all options are local.
        add(exe.link_options, all_opts)


def handle_target_precompile_headers(
    ctx: BuildContext,
    cmd: Command,
    args: list[str],
    strict: bool,
) -> None:
    """Handle target_precompile_headers() command."""
    if len(args) < 2:
        return
    target_name = args[0]
    target = ctx.get_library(target_name) or ctx.get_executable(target_name)
    if target is None:
        return
    if args[1] == "REUSE_FROM":
        if len(args) >= 3:
            target.properties["PRECOMPILE_HEADERS_REUSE_FROM"] = args[2]
        return
    target_headers: list[str] = []
    public_headers: list[str] = []
    visibility = "PUBLIC"  # Default visibility
    for arg in args[1:]:
        if arg in ("PUBLIC", "INTERFACE", "PRIVATE"):
            visibility = arg
            continue
        for header in arg.split(";"):
            header = header.strip()
            if not header:
                continue
            # Relative paths inside generator expressions are resolved
            # against the target's directory at generation time.
            if "$<" not in header and not is_verbatim_include(header):
                header = resolve_cmake_path(header, ctx.current_source_dir)
            if visibility in ("PUBLIC", "PRIVATE"):
                target_headers.append(header)
            if visibility in ("PUBLIC", "INTERFACE"):
                public_headers.append(header)
    for prop_name, headers in (
        ("PRECOMPILE_HEADERS", target_headers),
        ("INTERFACE_PRECOMPILE_HEADERS", public_headers),
    ):
        if headers:
            existing = target.properties.get(prop_name)
            target.properties[prop_name] = ";".join(
                [existing, *headers] if existing else headers
            )


def _link_imported_target(
    ctx: BuildContext, imported_target: ImportedTarget, entries: list[str]
) -> None:
    """Add link-library entries to an imported target that only carries flags.

    Other targets are kept by name and resolved at generation time, because
    their properties may still be set later (e.g. IMPORTED_LOCATION from a
    ``<Pkg>Targets-release.cmake`` included after the link interface).
    """
    flags = split_flags(imported_target.libs)
    for entry in entries:
        if not entry:
            continue
        if (
            entry in ctx.imported_targets
            or "::" in entry
            or ctx.get_library(entry) is not None
        ):
            if entry not in imported_target.link_targets:
                imported_target.link_targets.append(entry)
        elif entry.startswith("-"):
            # May hold several flags, e.g. "-L<dir> -lfoo" from pkg-config
            flags.extend(split_flags(entry))
        elif (
            "/" in entry
            or "\\" in entry
            or entry.endswith((".a", ".so", ".dylib", ".lib", ".dll"))
        ):
            flags.append(entry)
        else:
            flags.append(f"-l{entry}")
    imported_target.libs = join_flags(flags)


def _apply_imported_target_property(
    ctx: BuildContext,
    imported_target: ImportedTarget,
    prop_name: str,
    prop_value: str,
) -> None:
    """Fold a property of an imported target that isn't a library of
    add_library() into its compile/link flags.

    Such imported targets only carry flags, so only the properties that map
    onto flags are applied; all of them are kept for get_target_property() and
    $<TARGET_PROPERTY:...>.
    """
    previous = imported_target.properties.get(prop_name)
    imported_target.properties[prop_name] = (
        f"{previous};{prop_value}" if previous and prop_value else prop_value
    )
    if imported_target.executable:
        # Nothing to link: its location is looked up when it's run.
        pass
    elif prop_name.startswith(("IMPORTED_LOCATION", "IMPORTED_IMPLIB")):
        if prop_value:
            # Paths derived from CMAKE_CURRENT_LIST_DIR use native separators
            imported_target.libs = join_flags(
                [*split_flags(imported_target.libs), to_posix_path(prop_value)]
            )
    elif prop_name == "INTERFACE_INCLUDE_DIRECTORIES":
        include_flags = [
            f"-I{resolve_cmake_path(d, ctx.current_source_dir)}"
            for d in prop_value.split(";")
            if d
        ]
        imported_target.cflags = join_flags(
            [*split_flags(imported_target.cflags), *include_flags]
        )
    elif prop_name == "INTERFACE_LINK_LIBRARIES":
        _link_imported_target(ctx, imported_target, prop_value.split(";"))
    elif prop_name == "INTERFACE_COMPILE_FEATURES":
        imported_target.compile_features.extend(
            f for f in prop_value.split(";") if f
        )


# The commands that set the fields of TARGET_PROPERTY_FIELDS, as they process
# the values (paths, generator expressions, ...) like the properties need.
_TARGET_PROPERTY_SETTERS: dict[
    str, Callable[[BuildContext, Command, list[str], bool], None]
] = {
    "SOURCES": handle_target_sources,
    "INCLUDE_DIRECTORIES": handle_target_include_directories,
    "COMPILE_DEFINITIONS": handle_target_compile_definitions,
    "COMPILE_OPTIONS": handle_target_compile_options,
    "COMPILE_FEATURES": lambda ctx, cmd, args, strict: handle_target_compile_features(
        ctx, args
    ),
    "LINK_LIBRARIES": handle_target_link_libraries,
    "LINK_OPTIONS": handle_target_link_options,
    "LINK_DIRECTORIES": handle_target_link_directories,
}


def _set_property_value(
    properties: dict[str, str],
    name: str,
    values: list[str],
    append: bool = False,
    append_string: bool = False,
) -> None:
    """Set a property like set_property() does.

    Like in CMake, no values unset it, unless they're appended, which leaves
    it alone. APPEND adds list elements and APPEND_STRING extends the string.
    """
    if not values:
        if not append:
            properties.pop(name, None)
        return
    value = ";".join(values)
    existing = properties.get(name) if append else None
    if existing:
        value = existing + ("" if append_string else ";") + value
    properties[name] = value


def _set_target_property(
    ctx: BuildContext,
    cmd: Command,
    target: Library | Executable | CustomTarget,
    prop_name: str,
    values: list[str],
    strict: bool,
    append: bool = False,
    append_string: bool = False,
) -> None:
    """Set (or append to) a property of a library, executable or custom target."""
    if append and not values:
        return
    field_name = TARGET_PROPERTY_FIELDS.get(prop_name)
    if field_name is not None and hasattr(target, field_name):
        # Like CMake, APPEND_STRING adds list elements to these, too.
        if not append:
            # In place, as aliases share the lists.
            getattr(target, field_name).clear()
        items = [item for value in values for item in split_unquoted_list_args(value)]
        visibility = "INTERFACE" if prop_name.startswith("INTERFACE_") else "PRIVATE"
        setter = _TARGET_PROPERTY_SETTERS[prop_name.removeprefix("INTERFACE_")]
        # The setter records its items as arguments of the command, which
        # differ from the property, e.g. LINK_LIBRARIES isn't in the interface.
        exported = (
            {name: list(value) for name, value in target.export_interface.items()}
            if isinstance(target, Library)
            else None
        )
        setter(ctx, cmd, [target.name, visibility, *items], strict)
        if isinstance(target, Library) and exported is not None:
            if prop_name in EXPORTED_AS_SET:
                if not append:
                    exported.pop(prop_name, None)
                exported.setdefault(prop_name, []).extend(item for item in items if item)
            target.export_interface = exported
        return
    _set_property_value(target.properties, prop_name, values, append, append_string)


def handle_set_target_properties(
    ctx: BuildContext,
    cmd: Command,
    args: list[str],
    strict: bool,
) -> None:
    """Handle set_target_properties() command."""
    if len(args) >= 3 and "PROPERTIES" in args:
        props_idx = args.index("PROPERTIES")
        target_names = args[:props_idx]
        prop_args = args[props_idx + 1 :]

        if len(prop_args) % 2 != 0:
            message = "set_target_properties called with incorrect number of arguments."
            if strict:
                ctx.print_error(message, cmd.line)
                sys.exit(1)
            ctx.print_warning(message, cmd.line)
            return
        properties = dict(zip(prop_args[::2], prop_args[1::2]))

        for target_name in target_names:
            if alias_rejected(ctx, cmd, target_name, strict):
                continue
            target = (
                ctx.get_library(target_name)
                or ctx.get_executable(target_name)
                or ctx.get_custom_target(target_name)
            )
            imported_target = ctx.imported_targets.get(target_name)

            for prop_name, prop_value in properties.items():
                if imported_target is not None:
                    _apply_imported_target_property(
                        ctx, imported_target, prop_name, prop_value
                    )
                elif target is not None:
                    _set_target_property(
                        ctx, cmd, target, prop_name, [prop_value], strict
                    )
                elif strict:
                    ctx.print_warning(
                        f"set_target_properties: property '{prop_name}' not yet supported",
                        cmd.line,
                    )


def _find_test(
    ctx: BuildContext, cmd: Command, name: str, command_name: str
) -> Test | None:
    """The test added by add_test(NAME name), or None after a warning."""
    for test in ctx.tests:
        if test.name == name:
            return test
    ctx.print_warning(f'{command_name}: can not find test "{name}"', cmd.line)
    return None


def handle_get_test_property(
    ctx: BuildContext,
    cmd: Command,
    args: list[str],
    strict: bool,
) -> None:
    """Handle get_test_property() command."""
    # get_test_property(<test> <property> [DIRECTORY <dir>] <variable>)
    if len(args) != 3 and not (len(args) == 5 and args[2] == "DIRECTORY"):
        message = "get_test_property called with incorrect number of arguments"
        if strict:
            ctx.print_error(message, cmd.line)
            sys.exit(1)
        ctx.print_warning(message, cmd.line)
        return
    # Like in CMake, a test that doesn't exist is no error here.
    test = next((test for test in ctx.tests if test.name == args[0]), None)
    value = test.properties.get(args[1]) if test else None
    ctx.variables[args[-1]] = "NOTFOUND" if value is None else value


def handle_set_tests_properties(
    ctx: BuildContext,
    cmd: Command,
    args: list[str],
) -> None:
    """Handle set_tests_properties() command."""
    # set_tests_properties(test1 [test2...] [DIRECTORY dir] PROPERTIES prop1 value1 ...)
    if "PROPERTIES" not in args:
        ctx.print_warning("set_tests_properties() requires PROPERTIES", cmd.line)
        return
    prop_idx = args.index("PROPERTIES")
    test_names = args[:prop_idx]
    if "DIRECTORY" in test_names:
        test_names = test_names[: test_names.index("DIRECTORY")]
    props = args[prop_idx + 1 :]
    if len(props) % 2 != 0:
        ctx.print_warning(
            f"set_tests_properties(): property '{props[-1]}' has no value",
            cmd.line,
        )
        props = props[:-1]

    for test_name in test_names:
        test = _find_test(ctx, cmd, test_name, "set_tests_properties()")
        if test is None:
            continue
        for i in range(0, len(props), 2):
            test.properties[props[i]] = props[i + 1]


def handle_set_directory_properties(
    ctx: BuildContext,
    cmd: Command,
    args: list[str],
    strict: bool,
) -> None:
    """Handle set_directory_properties() command."""
    # set_directory_properties(PROPERTIES <prop1> <value1> [<prop2> <value2>] ...)
    message = ""
    if not args:
        message = "set_directory_properties called with incorrect number of arguments"
    elif len(args) % 2 == 0:
        message = "set_directory_properties Wrong number of arguments"
    if message:
        if strict:
            ctx.print_error(message, cmd.line)
            sys.exit(1)
        ctx.print_warning(message, cmd.line)
        return
    key = ctx.directory_key(ctx.current_source_dir)
    ctx.directory_properties.setdefault(key, {}).update(zip(args[1::2], args[2::2]))


def handle_set_property(
    ctx: BuildContext,
    cmd: Command,
    args: list[str],
    strict: bool,
) -> None:
    """Handle set_property() command."""
    # set_property(scope_type [scope_args] [APPEND] [APPEND_STRING] PROPERTY prop_name [values...])
    if len(args) < 3:
        if strict:
            ctx.print_error(
                "set_property() requires scope, PROPERTY keyword, and property name",
                cmd.line,
            )
            sys.exit(1)
        return

    scope_type = args[0].upper()

    # Find PROPERTY keyword
    if "PROPERTY" not in args:
        if strict:
            ctx.print_error("set_property() requires PROPERTY keyword", cmd.line)
        return

    prop_idx = args.index("PROPERTY")
    scope_args = args[1:prop_idx]

    # Check for APPEND or APPEND_STRING
    append_mode = False
    append_string = False
    filtered_scope_args = []
    for arg in scope_args:
        if arg == "APPEND":
            append_mode = True
        elif arg == "APPEND_STRING":
            append_string = True
            append_mode = True
        else:
            filtered_scope_args.append(arg)
    scope_args = filtered_scope_args

    if prop_idx + 1 >= len(args):
        if strict:
            ctx.print_error(
                "set_property() requires property name after PROPERTY keyword",
                cmd.line,
            )
            sys.exit(1)
        return

    prop_name = args[prop_idx + 1]
    prop_values = args[prop_idx + 2 :]

    if scope_type == "GLOBAL":
        _set_property_value(
            ctx.global_properties, prop_name, prop_values, append_mode, append_string
        )

    elif scope_type == "TARGET":
        # Target property
        for target_name in scope_args:
            if alias_rejected(ctx, cmd, target_name, strict):
                continue
            lib = ctx.get_library(target_name)
            exe = ctx.get_executable(target_name)
            imported_target = ctx.imported_targets.get(target_name)

            if imported_target is not None and lib is None and exe is None:
                if prop_values:
                    _apply_imported_target_property(
                        ctx, imported_target, prop_name, ";".join(prop_values)
                    )
                elif not append_mode:
                    # The flags it was folded into stay, though.
                    imported_target.properties.pop(prop_name, None)
                continue

            target = lib or exe or ctx.get_custom_target(target_name)
            if target is not None:
                _set_target_property(
                    ctx,
                    cmd,
                    target,
                    prop_name,
                    prop_values,
                    strict,
                    append_mode,
                    append_string,
                )
            elif strict:
                ctx.print_warning(
                    f"set_property(TARGET): property '{prop_name}' not yet supported",
                    cmd.line,
                )

    elif scope_type == "SOURCE":
        files, scopes = source_file_scopes(ctx, cmd, scope_args, strict)
        for scope, source_file in ((scope, f) for scope in scopes for f in files):
            expanded_filename = source_file_key(ctx, source_file)
            file_props = scope.setdefault(expanded_filename, SourceFileProperties())

            if prop_name == "COMPILE_DEFINITIONS":
                if append_mode:
                    file_props.compile_definitions.extend(prop_values)
                else:
                    file_props.compile_definitions = list(prop_values)
            elif prop_name == "INCLUDE_DIRECTORIES":
                for value in prop_values:
                    expanded = resolve_cmake_path(value, ctx.current_source_dir)
                    if append_mode:
                        file_props.include_directories.append(expanded)
                    else:
                        file_props.include_directories = [expanded]
            elif prop_name == "OBJECT_DEPENDS":
                if append_mode:
                    file_props.object_depends.extend(prop_values)
                else:
                    file_props.object_depends = list(prop_values)
            elif prop_name == "COMPILE_OPTIONS":
                if not append_mode:
                    file_props.compile_options.clear()
                for value in prop_values:
                    file_props.compile_options.extend(split_unquoted_list_args(value))
            elif prop_name == "COMPILE_FLAGS":
                value = " ".join(prop_values)
                if append_mode and file_props.compile_flags:
                    separator = "" if append_string else " "
                    file_props.compile_flags += separator + value
                else:
                    file_props.compile_flags = value
            elif prop_name == "SKIP_PRECOMPILE_HEADERS":
                file_props.skip_precompile_headers = is_truthy(";".join(prop_values))
            else:
                _set_property_value(
                    file_props.properties,
                    prop_name,
                    prop_values,
                    append_mode,
                    append_string,
                )

    elif scope_type == "DIRECTORY":
        # Directory property
        # scope_args can be empty (current directory) or contain a path
        dirs = scope_args if scope_args else [str(ctx.current_source_dir)]
        for d in dirs:
            abs_dir = resolve_cmake_path(d, ctx.current_source_dir)
            _set_property_value(
                ctx.directory_properties.setdefault(abs_dir, {}),
                prop_name,
                prop_values,
                append_mode,
                append_string,
            )

    elif scope_type == "TEST":
        test_names = scope_args
        if "DIRECTORY" in test_names:
            test_names = test_names[: test_names.index("DIRECTORY")]
        for test_name in test_names:
            test = _find_test(ctx, cmd, test_name, "set_property(TEST)")
            if test is None:
                continue
            _set_property_value(
                test.properties, prop_name, prop_values, append_mode, append_string
            )

    elif scope_type in ("CACHE", "INSTALL"):
        ctx.check_unsupported_args(cmd, [scope_type], strict)
    else:
        if strict:
            ctx.print_error(
                f"set_property() unknown scope type: {scope_type}",
                cmd.line,
            )
            sys.exit(1)


def source_file_key(ctx: BuildContext, name: str) -> str:
    """The path that the properties of a source file are kept under.

    Like in CMake, a relative name is about the current source directory, also
    if the properties are for the targets of another directory.
    """
    return os.path.normpath(resolve_cmake_path(name, ctx.current_source_dir))


def source_file_scopes(
    ctx: BuildContext, cmd: Command, args: list[str], strict: bool
) -> tuple[list[str], list[dict[str, SourceFileProperties]]]:
    """Split the source files of a command from its directory options.

    Returns the files and the properties of the directories that the command is
    about, see BuildContext.source_file_scope(): the ones of DIRECTORY and of
    the targets of TARGET_DIRECTORY, or else the current one.
    """
    files: list[str] = []
    scopes: list[dict[str, SourceFileProperties]] = []
    option = ""
    for arg in args:
        if arg in ("DIRECTORY", "TARGET_DIRECTORY"):
            option = arg
        elif not option:
            files.append(arg)
        elif option == "DIRECTORY":
            key = resolve_cmake_path(arg, ctx.current_source_dir)
            scopes.append(ctx.source_file_properties.setdefault(key, {}))
        else:
            target = (
                ctx.get_library(arg)
                or ctx.get_executable(arg)
                or ctx.get_custom_target(arg)
            )
            if target is None or target.source_dir is None:
                message = (
                    f"{cmd.name} given non-existent target for TARGET_DIRECTORY {arg}"
                )
                if strict:
                    ctx.print_error(message, cmd.line)
                    sys.exit(1)
                ctx.print_warning(message, cmd.line)
                continue
            scopes.append(ctx.source_file_scope(target.source_dir))
    if not option:
        scopes.append(ctx.source_file_scope(ctx.current_source_dir))
    return files, scopes


def _custom_command_makes(ctx: BuildContext, path: str) -> bool:
    """Whether a file is an output or byproduct of a custom command or target."""
    output = ctx.custom_command_output(path)
    return (
        any(
            output in command.outputs or output in command.byproducts
            for command in ctx.custom_commands
        )
        or any(output in target.byproducts for target in ctx.custom_targets)
        or any(output in exe.post_build_byproducts for exe in ctx.executables)
    )


def _source_file_generated(ctx: BuildContext, name: str) -> bool:
    """Whether a source file is generated by the build.

    Like in CMake, that's an output or byproduct of a custom command or target,
    in the current source directory or else in the current binary directory if
    its name is relative, or a file whose GENERATED property is set, for the
    targets of whatever directory.
    """
    filename = source_file_key(ctx, name)
    if _custom_command_makes(ctx, filename) or _custom_command_makes(ctx, name):
        return True
    return any(
        is_truthy(scope[filename].properties.get("GENERATED", ""))
        for scope in ctx.source_file_properties.values()
        if filename in scope
    )


def _source_file_known(ctx: BuildContext, name: str) -> bool:
    """Whether a source file has been used: for a target or to set a property."""
    filename = source_file_key(ctx, name)
    if any(filename in scope for scope in ctx.source_file_properties.values()):
        return True
    source = ctx.resolve_path(name)
    targets: list[Library | Executable] = [*ctx.libraries, *ctx.executables]
    return any(source in target.sources for target in targets)


def _source_file_location(ctx: BuildContext, name: str) -> str | None:
    """The full path of a source file, or None if there's no such file.

    Like in CMake, a generated file is taken to be in the current binary
    directory, unless a file of its name is in the source directory, or is
    generated there.
    """
    path = Path(source_file_key(ctx, name))
    if not path.exists():
        if not _source_file_generated(ctx, name):
            return None
        if not is_cmake_absolute_path(name) and not _custom_command_makes(
            ctx, str(path)
        ):
            binary_dir = ctx.variables.get(
                "CMAKE_CURRENT_BINARY_DIR", to_posix_path(ctx.build_dir)
            )
            path = Path(binary_dir) / name
    return to_posix_path(os.path.normpath(path))


def handle_add_flex_bison_dependency(
    ctx: BuildContext, cmd: Command, args: list[str], strict: bool
) -> None:
    """Handle ADD_FLEX_BISON_DEPENDENCY(<FlexTarget> <BisonTarget>).

    Like in CMake's FindFLEX, the header of the BISON_TARGET() becomes the
    OBJECT_DEPENDS of the outputs of the FLEX_TARGET(), so that it's generated
    before they're compiled, also for a target without it among its sources.
    """
    if len(args) < 2:
        if strict:
            ctx.print_error(
                "ADD_FLEX_BISON_DEPENDENCY requires FlexTarget and BisonTarget",
                cmd.line,
            )
            sys.exit(1)
        return
    flex_target, bison_target = args[:2]
    outputs = ctx.variables.get(f"FLEX_{flex_target}_OUTPUTS", "")
    header = ctx.variables.get(f"BISON_{bison_target}_OUTPUT_HEADER", "")
    if not is_truthy(outputs):
        ctx.print_error(f"Flex target `{flex_target}' does not exist.", cmd.line)
        ctx.send_error = True
    if not is_truthy(header):
        ctx.print_error(f"Bison target `{bison_target}' does not exist.", cmd.line)
        ctx.send_error = True
    if not is_truthy(outputs) or not is_truthy(header):
        return

    if not is_cmake_absolute_path(header):
        # CMake's Ninja generator takes a relative OBJECT_DEPENDS to be about
        # the top-level binary directory. It's about the current one if
        # BISON_TARGET() makes the header there, which CMake fails to find.
        if _custom_command_makes(ctx, header):
            binary_dir = ctx.variables.get("CMAKE_CURRENT_BINARY_DIR")
        else:
            binary_dir = ctx.variables.get("CMAKE_BINARY_DIR")
        header = to_posix_path(Path(binary_dir or ctx.build_dir) / header)
    # CMake sets it with set_source_files_properties(), which replaces an
    # OBJECT_DEPENDS that's set already.
    depends = make_relative(header, ctx.source_dir)
    scope = ctx.source_file_scope(ctx.current_source_dir)
    for output in outputs.split(";"):
        if output:
            key = source_file_key(ctx, output)
            scope.setdefault(key, SourceFileProperties()).object_depends = [depends]


def _source_file_property(
    scope: dict[str, SourceFileProperties], filename: str, prop: str
) -> str | None:
    """A property that a source file has in the scope of a directory, or None
    if it isn't set.

    ``filename`` is the resolved path that the properties are stored under.
    """
    file_props = scope.get(filename)
    if file_props is None:
        return None
    lists = {
        "COMPILE_DEFINITIONS": file_props.compile_definitions,
        "COMPILE_OPTIONS": file_props.compile_options,
        "INCLUDE_DIRECTORIES": file_props.include_directories,
        "OBJECT_DEPENDS": file_props.object_depends,
    }
    if prop in lists:
        return ";".join(lists[prop]) or None
    if prop == "COMPILE_FLAGS":
        return file_props.compile_flags or None
    if prop == "SKIP_PRECOMPILE_HEADERS":
        return "ON" if file_props.skip_precompile_headers else None
    return file_props.properties.get(prop)


def handle_get_source_file_property(
    ctx: BuildContext,
    cmd: Command,
    args: list[str],
    strict: bool,
) -> None:
    """Handle get_source_file_property() command."""
    # get_source_file_property(<variable> <file>
    #                          [DIRECTORY <dir> | TARGET_DIRECTORY <target>] <property>)
    if len(args) != 3 and not (
        len(args) == 5 and args[2] in ("DIRECTORY", "TARGET_DIRECTORY")
    ):
        message = "get_source_file_property called with incorrect number of arguments"
        if strict:
            ctx.print_error(message, cmd.line)
            sys.exit(1)
        ctx.print_warning(message, cmd.line)
        return
    files, scopes = source_file_scopes(ctx, cmd, args[1:-1], strict)
    name, prop = files[0], args[-1]
    value: str | None = None
    if prop == "LOCATION":
        value = _source_file_location(ctx, name)
        if value is None:
            # Like CMake, which goes on as well and fails in the end.
            message = f"Cannot find source file: {name}"
            if strict:
                ctx.print_error(message, cmd.line)
                sys.exit(1)
            ctx.print_warning(message, cmd.line)
    elif prop == "GENERATED":
        # Like in CMake, only files that it has heard of aren't generated.
        if _source_file_generated(ctx, name):
            value = "1"
        elif _source_file_known(ctx, name):
            value = "0"
    elif scopes:
        value = _source_file_property(scopes[0], source_file_key(ctx, name), prop)
    ctx.variables[args[0]] = "NOTFOUND" if value is None else value


def handle_get_property(
    ctx: BuildContext,
    cmd: Command,
    args: list[str],
    strict: bool,
) -> None:
    """Handle get_property() command."""
    # get_property(<variable> scope_type [scope_args] PROPERTY <prop_name> [SET|DEFINED|BRIEF_DOCS|FULL_DOCS])
    if len(args) < 4:
        if strict:
            ctx.print_error(
                "get_property() requires variable, scope, PROPERTY keyword, and property name",
                cmd.line,
            )
            sys.exit(1)
        return

    var_name = args[0]
    scope_type = args[1].upper()

    # Find PROPERTY keyword
    if "PROPERTY" not in args:
        if strict:
            ctx.print_error("get_property() requires PROPERTY keyword", cmd.line)
        return

    prop_idx = args.index("PROPERTY")
    scope_args = args[2:prop_idx]

    if prop_idx + 1 >= len(args):
        if strict:
            ctx.print_error(
                "get_property() requires property name after PROPERTY keyword",
                cmd.line,
            )
            sys.exit(1)
        return

    prop_name = args[prop_idx + 1]

    # Check for optional query type (SET, DEFINED, etc.)
    query_type = None
    if prop_idx + 2 < len(args):
        query_type = args[prop_idx + 2].upper()

    value: str | None = None
    if scope_type == "GLOBAL":
        if query_type == "DEFINED":
            ctx.variables[var_name] = "1" if prop_name in ctx.global_properties else "0"
            return
        value = ctx.global_properties.get(prop_name)

    elif scope_type == "TARGET":
        if not scope_args:
            return
        value = ctx.target_property(scope_args[0], prop_name)

    elif scope_type == "SOURCE":
        files, scopes = source_file_scopes(ctx, cmd, scope_args, strict)
        if not files or not scopes:
            return
        source_name = files[0]
        if prop_name == "LOCATION":
            value = _source_file_location(ctx, source_name)
        elif prop_name == "GENERATED":
            value = "1" if _source_file_generated(ctx, source_name) else "0"
        else:
            value = _source_file_property(
                scopes[0], source_file_key(ctx, source_name), prop_name
            )

    elif scope_type == "DIRECTORY":
        directory = scope_args[0] if scope_args else str(ctx.current_source_dir)
        abs_dir = resolve_cmake_path(directory, ctx.current_source_dir)
        value = ctx.directory_property(abs_dir, prop_name)

    elif scope_type == "TEST":
        if not scope_args:
            return
        test = _find_test(ctx, cmd, scope_args[0], "get_property(TEST)")
        if test is not None:
            value = test.properties.get(prop_name)

    elif scope_type == "CACHE":
        if not scope_args:
            return
        # cja doesn't record the types and help strings of cache entries.
        if prop_name == "VALUE":
            value = ctx.cache_values.get(scope_args[0])
        else:
            ctx.check_unsupported_args(cmd, [prop_name], strict)

    else:
        ctx.check_unsupported_args(cmd, [scope_type], strict)

    if query_type in ("DEFINED", "SET"):
        ctx.variables[var_name] = "0" if value is None else "1"
    elif value is None:
        # Like CMake, an unset property unsets the variable.
        ctx.unset_variable(var_name)
    else:
        ctx.variables[var_name] = value


# In order of verbosity
_MESSAGE_LOG_LEVELS = (
    "ERROR",
    "WARNING",
    "NOTICE",
    "STATUS",
    "VERBOSE",
    "DEBUG",
    "TRACE",
)


def _message_log_level(ctx: BuildContext) -> str:
    """The most verbose level of message() that is shown."""
    log_level = ctx.variables.get("CMAKE_MESSAGE_LOG_LEVEL", "").upper()
    return log_level if log_level in _MESSAGE_LOG_LEVELS else "STATUS"


def handle_message(ctx: BuildContext, cmd: Command, args: list[str]) -> None:
    """Handle message() command."""
    if args:
        log_levels = _MESSAGE_LOG_LEVELS
        modes = (
            "NOTICE",
            "STATUS",
            "VERBOSE",
            "DEBUG",
            "TRACE",
            "WARNING",
            "AUTHOR_WARNING",
            "SEND_ERROR",
            "FATAL_ERROR",
            "DEPRECATION",
            "CHECK_START",
            "CHECK_PASS",
            "CHECK_FAIL",
        )
        # Check for mode keyword
        mode = ""
        message_parts = args
        if args[0] in modes:
            mode = args[0]
            message_parts = args[1:]

        message = "".join(message_parts)

        log_level = _message_log_level(ctx)
        message_level = mode or "NOTICE"
        # Checks are STATUS messages, and CHECK_PASS/CHECK_FAIL
        # complete the message of the latest CHECK_START.
        if mode.startswith("CHECK_"):
            message_level = "STATUS"
        is_result = mode in ("CHECK_PASS", "CHECK_FAIL")
        orphaned_result = is_result and not ctx.check_messages
        if mode == "CHECK_START":
            ctx.check_messages.append(message)
        elif is_result and not orphaned_result:
            message = f"{ctx.check_messages.pop()} - {message}"
        if message_level in log_levels[log_levels.index("NOTICE") :]:
            indent = ctx.variables.get("CMAKE_MESSAGE_INDENT", "")
            indent = indent.replace(";", "")
            message = indent + message.replace("\n", "\n" + indent)
        if orphaned_result:
            ctx.print_warning(f"Ignored {mode} without CHECK_START", cmd.line)
        elif message_level in log_levels and log_levels.index(
            message_level
        ) > log_levels.index(log_level):
            pass  # Hidden at the current log level
        elif mode == "FATAL_ERROR":
            ctx.print_error(message, cmd.line)
            raise SystemExit(1)
        elif mode == "SEND_ERROR":
            ctx.print_error(message, cmd.line)
            ctx.send_error = True
        elif mode in ("WARNING", "AUTHOR_WARNING", "DEPRECATION"):
            ctx.print_warning(message, cmd.line)
        elif mode == "STATUS":
            print(f"{message}")
        else:
            print(message)


def handle_get_directory_property(
    ctx: BuildContext,
    cmd: Command,
    args: list[str],
    strict: bool,
) -> None:
    """Handle get_directory_property() command."""
    # get_directory_property(<variable> [DIRECTORY <dir>] <prop>)
    if len(args) < 2:
        if strict:
            ctx.print_error(
                "get_directory_property() requires at least a variable and property name",
                cmd.line,
            )
            sys.exit(1)
        return

    var_name = args[0]
    # Last argument is the property name
    prop_name = args[-1]
    ctx.check_unsupported_args(
        cmd, [arg for arg in args[1:-1] if arg in ("DIRECTORY", "DEFINITION")], strict
    )

    value = ctx.directory_property(ctx.directory_key(ctx.current_source_dir), prop_name)
    if prop_name == "PARENT_DIRECTORY":
        # For now, we don't support DIRECTORY <dir> argument properly,
        # just return parent of current directory
        ctx.variables[var_name] = ctx.parent_directory
    elif value is not None or prop_name in ("SYSTEM", *ctx.inherited_directory_properties):
        ctx.variables[var_name] = value or ""
    else:
        if strict:
            ctx.print_warning(
                f"get_directory_property: property '{prop_name}' not yet supported",
                cmd.line,
            )
        ctx.variables[var_name] = ""


def _split_program_from_args(command: str) -> tuple[str, str]:
    """Find the program at the start of a command line, like CMake does.

    Returns ``(program, args)``, or ``("", "")`` if no program was found.
    """

    def find(candidate: str) -> str:
        if Path(candidate).is_file():
            return candidate
        return shutil.which(candidate) or ""

    if program := find(command):
        return program, ""
    for idx, char in enumerate(command):
        if char == " " and (program := find(command[:idx])):
            return program, command[idx:]
    return "", ""


def _parse_unix_command_line(command: str) -> tuple[list[str], int]:
    """Split a command line like CMake does for separate_arguments(UNIX_COMMAND).

    Whitespace separates the arguments, unless it's in single or double quotes,
    and a backslash makes the next character a literal one, anywhere. Returns
    the arguments and the index that the first one ends at.
    """
    args: list[str] = []
    ends: list[int] = []
    current: list[str] = []
    in_argument = in_escape = in_single = in_double = False
    for index, char in enumerate(command):
        if in_escape:
            in_argument = True
            in_escape = False
            current.append(char)
        elif char == "\\":
            in_escape = True
        elif char == "'" and not in_double:
            in_single = not in_single
            in_argument = True
        elif char == '"' and not in_single:
            in_double = not in_double
            in_argument = True
        elif not char.isspace() or in_single or in_double:
            in_argument = True
            current.append(char)
        elif in_argument:
            args.append("".join(current))
            ends.append(index)
            current = []
            in_argument = False
    if in_argument:
        args.append("".join(current))
        ends.append(len(command))
    return args, ends[0] if ends else 0


def _parse_windows_command_line(command: str) -> tuple[list[str], int]:
    """Split a command line like CMake does for separate_arguments(WINDOWS_COMMAND).

    These are the rules of the Microsoft C runtime: whitespace separates the
    arguments, unless it's in double quotes, and backslashes are literal ones
    unless they precede a double quote, which an odd number of them escapes.
    Returns the arguments and the index that the first one ends at.
    """
    args: list[str] = []
    ends: list[int] = []
    current: list[str] = []
    in_argument = in_quotes = False
    backslashes = 0
    for index, char in enumerate(command):
        if char == "\\":
            backslashes += 1
            in_argument = True
            continue
        if char == '"':
            current.append("\\" * (backslashes // 2))
            if backslashes % 2:
                current.append('"')
            else:
                in_quotes = not in_quotes
            in_argument = True
        else:
            current.append("\\" * backslashes)
            if not char.isspace() or in_quotes:
                in_argument = True
                current.append(char)
            elif in_argument:
                args.append("".join(current))
                ends.append(index)
                current = []
                in_argument = False
        backslashes = 0
    current.append("\\" * backslashes)
    if in_argument:
        args.append("".join(current))
        ends.append(len(command))
    return args, ends[0] if ends else 0


def handle_separate_arguments(
    ctx: BuildContext,
    cmd: Command,
    args: list[str],
    strict: bool,
) -> None:
    """Handle separate_arguments() command."""
    message = ""
    modes = ("UNIX_COMMAND", "WINDOWS_COMMAND", "NATIVE_COMMAND")
    if not args:
        message = "separate_arguments must be given at least one argument."
    elif len(args) == 1:
        # separate_arguments(<variable>): the spaces in it separate list elements
        value = ctx.variables.get(args[0])
        if value is not None and value != UNDEFINED_VAR_SENTINEL:
            ctx.variables[args[0]] = value.replace(" ", ";")
        return
    elif args[1] not in modes:
        message = (
            "separate_arguments missing required option: 'UNIX_COMMAND' or "
            "'WINDOWS_COMMAND' or 'NATIVE_COMMAND'"
        )
    # separate_arguments(<variable> <mode> [PROGRAM [SEPARATE_ARGS]] <args>)
    rest = args[2:]
    program = rest[:1] == ["PROGRAM"]
    if program:
        rest = rest[1:]
    separate_args = program and rest[:1] == ["SEPARATE_ARGS"]
    if separate_args:
        rest = rest[1:]
    if not message and len(rest) > 1:
        message = "separate_arguments given unexpected argument(s)"
    if message:
        if strict:
            ctx.print_error(message, cmd.line)
            sys.exit(1)
        ctx.print_warning(message, cmd.line)
        return

    command = rest[0] if rest else ""
    windows = args[1] == "WINDOWS_COMMAND" or (
        args[1] == "NATIVE_COMMAND" and sys.platform == "win32"
    )
    parse = _parse_windows_command_line if windows else _parse_unix_command_line
    values, program_end = parse(command)
    if program and values:
        # The program is looked up, and its arguments are kept as they are.
        found = shutil.which(values[0])
        if found is None:
            values = []
        elif separate_args:
            values[0] = to_posix_path(found)
        else:
            values = [to_posix_path(found), command[program_end:]]
    ctx.variables[args[0]] = ";".join(value.replace(";", "\\;") for value in values)


def handle_get_filename_component(
    ctx: BuildContext,
    cmd: Command,
    args: list[str],
    strict: bool,
) -> None:
    """Handle get_filename_component() command."""
    if len(args) >= 3:
        var_name = args[0]
        filename = args[1]
        mode = args[2]
        modes = (
            "DIRECTORY",
            "PATH",
            "NAME",
            "EXT",
            "NAME_WE",
            "LAST_EXT",
            "NAME_WLE",
            "ABSOLUTE",
            "REALPATH",
            "PROGRAM",
        )
        if mode not in modes:
            ctx.check_unsupported_args(cmd, [mode], strict)
        cache = args[-1] == "CACHE"
        # Like set(... CACHE ...), an existing cache entry is kept.
        if cache and var_name in ctx.cache_values:
            return

        # Optional BASE_DIR
        base_dir = str(ctx.current_source_dir)
        if "BASE_DIR" in args:
            try:
                idx = args.index("BASE_DIR")
                if idx + 1 < len(args):
                    base_dir = args[idx + 1]
            except ValueError:
                pass

        results: dict[str, str] = {}
        result = ""
        basename = os.path.basename(filename)
        if mode in ("DIRECTORY", "PATH"):
            result = os.path.dirname(filename)
        elif mode == "NAME":
            result = basename
        elif mode in ("EXT", "NAME_WE", "LAST_EXT", "NAME_WLE"):
            # EXT is everything from the first dot of the name, LAST_EXT
            # from the last one (a leading dot counts, too).
            dot = basename.find(".") if mode in ("EXT", "NAME_WE") else basename.rfind(".")
            if dot == -1:
                dot = len(basename)
            result = basename[dot:] if mode.endswith("EXT") else basename[:dot]
        elif mode in ("ABSOLUTE", "REALPATH"):
            p = Path(filename)
            if not p.is_absolute():
                p = Path(base_dir) / p
            if mode == "REALPATH":
                result = str(p.resolve())
            else:
                # Collapses ".." without resolving symlinks.
                result = os.path.normpath(p.absolute())
        elif mode == "PROGRAM":
            result, program_args = _split_program_from_args(filename)
            if result and "PROGRAM_ARGS" in args[3:-1]:
                results[args[args.index("PROGRAM_ARGS") + 1]] = program_args

        results[var_name] = result
        for name, value in results.items():
            if cache:
                ctx.set_cache(name, value)
            else:
                ctx.variables[name] = value


class _PathError(Exception):
    """A cmake_path() call CMake rejects."""


# The parts of a path for cmake_path(GET) and cmake_path(HAS_<part>)
_PATH_PARTS: dict[str, Callable[[str], str]] = {
    "ROOT_NAME": lambda path: cmake_path.split_root(path)[0],
    "ROOT_DIRECTORY": lambda path: cmake_path.split_root(path)[1],
    "ROOT_PATH": lambda path: "".join(cmake_path.split_root(path)[:2]),
    "FILENAME": cmake_path.filename,
    "EXTENSION": cmake_path.extension,
    "STEM": cmake_path.stem,
    "RELATIVE_PART": lambda path: cmake_path.split_root(path)[2],
    "PARENT_PATH": cmake_path.parent_path,
}
# The options of the subcommands that change a path, or write the result to
# OUTPUT_VARIABLE, and how many inputs they take at most
_PATH_CHANGES: dict[str, tuple[tuple[str, ...], int | None]] = {
    "APPEND": ((), None),
    "APPEND_STRING": ((), None),
    "REMOVE_FILENAME": ((), 0),
    "REPLACE_FILENAME": ((), 1),
    "REMOVE_EXTENSION": (("LAST_ONLY",), 0),
    "REPLACE_EXTENSION": (("LAST_ONLY",), 1),
    "NORMAL_PATH": ((), 0),
    "RELATIVE_PATH": (("BASE_DIRECTORY",), 0),
    "ABSOLUTE_PATH": (("BASE_DIRECTORY", "NORMALIZE"), 0),
}


def handle_cmake_path(
    ctx: BuildContext,
    cmd: Command,
    args: list[str],
    strict: bool,
) -> None:
    """Handle cmake_path() command."""
    try:
        name, value = _run_cmake_path(ctx, args)
        if not name:
            raise _PathError("Invalid name for output variable.")
    except _PathError as e:
        message = f"cmake_path {e}"
        if strict:
            ctx.print_error(message, cmd.line)
            sys.exit(1)
        ctx.print_warning(message, cmd.line)
        return
    ctx.variables[name] = value


def _run_cmake_path(ctx: BuildContext, args: list[str]) -> tuple[str, str]:
    """The variable that a cmake_path() call sets, and its value."""
    if len(args) < 2:
        raise _PathError("must be called with at least two arguments.")
    subcommand = args[0]

    def check_count(valid: bool, expected: str) -> None:
        if not valid:
            raise _PathError(f"{subcommand} must be called with {expected} arguments.")

    def parse(
        start: int, options: tuple[str, ...], min_inputs: int, max_inputs: int | None
    ) -> tuple[list[str], dict[str, str]]:
        inputs, values = _parse_path_options(args[start:], options)
        if len(inputs) < min_inputs or (
            max_inputs is not None and len(inputs) > max_inputs
        ):
            raise _PathError(f"{subcommand} called with unexpected arguments.")
        return inputs, values

    def path_variable() -> str:
        value = ctx.variables.get(args[1])
        if value is None or value == UNDEFINED_VAR_SENTINEL:
            raise _PathError(f"undefined variable for input path: {args[1]}")
        return cmake_path.generic_path(value)

    def normalized(path: str, options: dict[str, str]) -> str:
        return cmake_path.normalize_path(path) if "NORMALIZE" in options else path

    def boolean(value: bool) -> str:
        return "ON" if value else "OFF"

    if subcommand == "GET":
        # cmake_path(GET <path-var> <part> [LAST_ONLY] <out-var>)
        check_count(len(args) >= 4, "at least three")
        part = args[2]
        if part not in _PATH_PARTS:
            raise _PathError(f"GET called with an unknown action: {part}.")
        last_only = ("LAST_ONLY",) if part in ("EXTENSION", "STEM") else ()
        (output,), options = parse(3, last_only, 1, 1)
        path = path_variable()
        if "LAST_ONLY" not in options:
            return output, _PATH_PARTS[part](path)
        if part == "STEM":
            return output, cmake_path.stem(path, last_only=True)
        return output, cmake_path.extension(path, last_only=True)

    if subcommand.startswith("HAS_") and subcommand[4:] in _PATH_PARTS:
        # cmake_path(HAS_<part> <path-var> <out-var>)
        check_count(len(args) == 3, "two")
        return args[2], boolean(bool(_PATH_PARTS[subcommand[4:]](path_variable())))

    if subcommand in ("IS_ABSOLUTE", "IS_RELATIVE"):
        # cmake_path(IS_ABSOLUTE|IS_RELATIVE <path-var> <out-var>)
        check_count(len(args) == 3, "two")
        absolute = cmake_path.is_absolute(path_variable())
        return args[2], boolean(absolute == (subcommand == "IS_ABSOLUTE"))

    if subcommand == "IS_PREFIX":
        # cmake_path(IS_PREFIX <path-var> <input> [NORMALIZE] <out-var>)
        check_count(len(args) in (4, 5), "three or four")
        (path, output), options = parse(2, ("NORMALIZE",), 2, 2)
        return output, boolean(
            cmake_path.is_path_prefix(
                normalized(path_variable(), options),
                normalized(cmake_path.generic_path(path), options),
            )
        )

    if subcommand == "COMPARE":
        # cmake_path(COMPARE <input1> EQUAL|NOT_EQUAL <input2> <out-var>)
        check_count(len(args) == 5, "four")
        if args[2] not in ("EQUAL", "NOT_EQUAL"):
            raise _PathError(
                f"COMPARE called with an unknown comparison operator: {args[2]}."
            )
        left, right = (
            cmake_path.path_components(cmake_path.generic_path(path))
            for path in (args[1], args[3])
        )
        return args[4], boolean((left == right) == (args[2] == "EQUAL"))

    if subcommand == "SET":
        # cmake_path(SET <path-var> [NORMALIZE] <input>)
        check_count(len(args) in (3, 4), "two or three")
        (path,), options = parse(2, ("NORMALIZE",), 1, 1)
        return args[1], normalized(cmake_path.from_native_path(path), options)

    if subcommand == "NATIVE_PATH":
        # cmake_path(NATIVE_PATH <path-var> [NORMALIZE] <out-var>)
        check_count(len(args) in (3, 4), "two or three")
        (output,), options = parse(2, ("NORMALIZE",), 1, 1)
        return output, cmake_path.to_native_path(normalized(path_variable(), options))

    if subcommand == "CONVERT":
        # cmake_path(CONVERT <input> TO_CMAKE_PATH_LIST|TO_NATIVE_PATH_LIST
        #   <out-var> [NORMALIZE])
        check_count(len(args) in (4, 5), "three or four")
        if args[2] not in ("TO_CMAKE_PATH_LIST", "TO_NATIVE_PATH_LIST"):
            raise _PathError(f"CONVERT called with an unknown action: {args[2]}.")
        _, options = parse(4, ("NORMALIZE",), 0, 0)
        # Only Windows separates the paths of a search path like a list.
        separator = ";" if platform.system() == "Windows" else ":"
        if args[2] == "TO_CMAKE_PATH_LIST":
            paths = [p for part in args[1].split(separator) for p in expand_list(part)]
            return args[3], ";".join(
                normalized(cmake_path.from_native_path(path), options)
                for path in paths
                if path
            )
        return args[3], separator.join(
            cmake_path.to_native_path(
                normalized(cmake_path.generic_path(path), options)
            )
            for path in expand_list(args[1])
            if path
        )

    if subcommand == "HASH":
        # cmake_path(HASH <path-var> <out-var>)
        check_count(len(args) == 3, "two")
        path = cmake_path.normalize_path(path_variable())
        # CMake only documents that equal paths have the same hash.
        return args[2], hashlib.sha256(path.encode()).hexdigest()[:16]

    if subcommand not in _PATH_CHANGES:
        raise _PathError(f"does not recognize sub-command {subcommand}")

    # cmake_path(<subcommand> <path-var> [<input>...] [<options>...]
    #   [OUTPUT_VARIABLE <out-var>])
    option_names, max_inputs = _PATH_CHANGES[subcommand]
    inputs, options = parse(2, ("OUTPUT_VARIABLE", *option_names), 0, max_inputs)
    output = options.get("OUTPUT_VARIABLE", args[1])
    inputs = [cmake_path.generic_path(path) for path in inputs]
    last_only = "LAST_ONLY" in options
    base = cmake_path.generic_path(
        options.get("BASE_DIRECTORY", str(ctx.current_source_dir))
    )
    if subcommand == "APPEND":
        # The only subcommand that takes an undefined variable
        path = cmake_path.generic_path(ctx.variable_value(args[1]))
        for other in inputs:
            path = cmake_path.append_path(path, other)
        return output, path
    path = path_variable()
    if subcommand == "APPEND_STRING":
        path += "".join(inputs)
    elif subcommand == "REMOVE_FILENAME":
        path = cmake_path.remove_filename(path)
    elif subcommand == "REPLACE_FILENAME":
        path = cmake_path.replace_filename(path, "".join(inputs))
    elif subcommand in ("REMOVE_EXTENSION", "REPLACE_EXTENSION"):
        path = cmake_path.replace_extension(path, "".join(inputs), last_only)
    elif subcommand == "NORMAL_PATH":
        path = cmake_path.normalize_path(path)
    elif subcommand == "RELATIVE_PATH":
        path = cmake_path.relative_path(path, base)
    elif subcommand == "ABSOLUTE_PATH":
        path = normalized(cmake_path.absolute_path(path, base), options)
    return output, path


def _parse_path_options(
    args: list[str], options: tuple[str, ...]
) -> tuple[list[str], dict[str, str]]:
    """Split arguments of cmake_path() into its inputs and the given options.

    Flags have an empty value.
    """
    inputs: list[str] = []
    values: dict[str, str] = {}
    i = 0
    while i < len(args):
        name = args[i]
        i += 1
        if name not in options:
            inputs.append(name)
        elif name in ("LAST_ONLY", "NORMALIZE"):
            values[name] = ""
        else:
            if i == len(args) or args[i] in options:
                raise _PathError(f"{name} is missing a value.")
            values[name] = args[i]
            i += 1
    return inputs, values


def _add_imported_library(
    ctx: BuildContext,
    cmd: Command,
    name: str,
    lib_type: str,
    is_global: bool,
    strict: bool,
) -> None:
    """Handle add_library(<name> <type> IMPORTED [GLOBAL]).

    An imported library is kept as a library, so that it supports everything
    that the ones built here do. It isn't built, but stands for a file from
    elsewhere: the one that its IMPORTED_LOCATION is set to afterwards.
    """
    existing = next((lib for lib in ctx.libraries if lib.name == name), None)
    if ctx.target_exists(name):
        # Imported targets are only visible in the directory they're created
        # in and below, unless they're GLOBAL. cja knows all of them
        # everywhere, so one that isn't GLOBAL may be created again, e.g. by
        # find_package() in another directory: it stays the one there is.
        redeclared = (
            existing is not None
            and existing.imported
            and not is_truthy(existing.properties.get("IMPORTED_GLOBAL", ""))
        )
        imported_target = ctx.imported_targets.get(name)
        if redeclared or (imported_target is not None and not imported_target.executable):
            if existing is not None and is_global:
                existing.properties["IMPORTED_GLOBAL"] = "TRUE"
            return
        message = (
            f'add_library cannot create imported target "{name}" because another'
            " target with the same name already exists."
        )
        if strict:
            ctx.print_error(message, cmd.line)
            sys.exit(1)
        ctx.print_warning(message, cmd.line)
        return
    ctx.libraries.append(
        Library(
            name=name,
            sources=[],
            lib_type=lib_type,
            # Unlike the libraries built here, without the properties that
            # are initialized from variables and the current directory.
            properties={
                "IMPORTED": "TRUE",
                "IMPORTED_GLOBAL": "TRUE" if is_global else "FALSE",
                "SYSTEM": "ON",
            },
            defined_file=ctx.current_list_file,
            defined_line=cmd.line,
            source_dir=ctx.current_source_dir,
            binary_dir=ctx.variables.get(
                "CMAKE_CURRENT_BINARY_DIR", to_posix_path(ctx.build_dir)
            ),
        )
    )


def handle_add_library(
    ctx: BuildContext,
    cmd: Command,
    args: list[str],
    strict: bool,
) -> None:
    """Handle add_library() command."""
    if len(args) >= 1:
        name = args[0]
        if len(name) == 0:
            ctx.print_error("add_library() requires a non-empty target name", cmd.line)
            sys.exit(1)
        # Check for ALIAS
        if len(args) >= 3 and args[1] == "ALIAS":
            target_name = args[2]
            # For now, just register the alias in imported_targets or something?
            # Or just ignore it if we don't need it.
            # CMake aliases are just pointers to other targets.
            # In cja, we can probably just ignore them or add them to ctx.libraries
            # as a copy if we want to support linking against the alias.
            lib = ctx.get_library(target_name)
            if lib:
                ctx.libraries.append(
                    Library(
                        name=name,
                        sources=lib.sources,
                        lib_type=lib.lib_type,
                        include_directories=lib.include_directories,
                        compile_definitions=lib.compile_definitions,
                        compile_options=lib.compile_options,
                        compile_features=lib.compile_features,
                        link_libraries=lib.link_libraries,
                        link_directories=lib.link_directories,
                        link_options=lib.link_options,
                        public_link_options=lib.public_link_options,
                        public_include_directories=lib.public_include_directories,
                        system_include_directories=lib.system_include_directories,
                        public_system_include_directories=lib.public_system_include_directories,
                        public_compile_definitions=lib.public_compile_definitions,
                        public_compile_options=lib.public_compile_options,
                        public_compile_features=lib.public_compile_features,
                        public_link_directories=lib.public_link_directories,
                        is_alias=True,
                        alias_for=target_name,
                        defined_file=ctx.current_list_file,
                        defined_line=cmd.line,
                        source_dir=lib.source_dir,
                        binary_dir=lib.binary_dir,
                    )
                )
            else:
                # Aliases of executables and of the imported targets that
                # aren't from add_library() aren't supported.
                ctx.check_unsupported_args(cmd, ["ALIAS"], strict)
            return

        # Check for STATIC/SHARED/OBJECT/MODULE/INTERFACE keyword
        sources = args[1:]
        build_shared = ctx.variables.get("BUILD_SHARED_LIBS", "")
        lib_type = "SHARED" if is_constant_truthy(build_shared) else "STATIC"
        library_types = ["STATIC", "SHARED", "OBJECT", "MODULE", "INTERFACE"]
        imported = "IMPORTED" in sources
        if imported:
            # Only an imported library can be of a type that isn't known.
            library_types.append("UNKNOWN")
            lib_type = "UNKNOWN"
        if sources and sources[0] in library_types:
            lib_type = sources[0]
            sources = sources[1:]
        if imported:
            _add_imported_library(ctx, cmd, name, lib_type, "GLOBAL" in sources, strict)
            return
        exclude_from_all = bool(sources) and sources[0] == "EXCLUDE_FROM_ALL"
        if exclude_from_all:
            sources = sources[1:]
        if lib_type == "INTERFACE":
            sources = []
        resolved_sources: list[str] = []
        for source in sources:
            resolved_sources.extend(_resolve_sources(ctx, source))
        include_directories = _collect_directory_include_dirs(ctx)
        default_properties = _default_target_properties(ctx)
        # Like in CMake, the variable isn't about these.
        if lib_type in ("SHARED", "MODULE"):
            default_properties["POSITION_INDEPENDENT_CODE"] = "True"
        elif lib_type == "INTERFACE":
            default_properties.pop("POSITION_INDEPENDENT_CODE", None)
        if exclude_from_all:
            default_properties["EXCLUDE_FROM_ALL"] = "TRUE"
        # Unlike executables, libraries get CMAKE_<CONFIG>_POSTFIX.
        for var_name in list(ctx.variables):
            match = re.fullmatch(r"CMAKE_(\w+)_POSTFIX", var_name)
            value = ctx.variables[var_name] if match else ""
            if match and value and value != UNDEFINED_VAR_SENTINEL:
                default_properties[f"{match.group(1)}_POSTFIX"] = value
        ctx.libraries.append(
            Library(
                name=name,
                sources=resolved_sources,
                lib_type=lib_type,
                include_directories=include_directories,
                system_include_directories=_collect_directory_system_include_dirs(ctx),
                properties=default_properties,
                defined_file=ctx.current_list_file,
                defined_line=cmd.line,
                source_dir=ctx.current_source_dir,
                binary_dir=ctx.variables.get(
                    "CMAKE_CURRENT_BINARY_DIR", to_posix_path(ctx.build_dir)
                ),
            )
        )


def _add_executable_alias(
    ctx: BuildContext, cmd: Command, args: list[str], strict: bool
) -> None:
    """Handle add_executable(<name> ALIAS <target>).

    The name then stands for the executable wherever one is run or read.
    """
    name, target = args[0], args[-1]
    if target in ctx.executable_aliases:
        reason = "is itself an ALIAS"
    elif ctx.get_executable(target) or ctx.is_imported_executable(target):
        reason = ""
    elif ctx.target_exists(target):
        reason = "is not an executable"
    else:
        reason = "does not already exist"
    error = ""
    if len(args) != 3:
        error = "add_executable ALIAS requires exactly one target argument."
    elif reason:
        error = (
            f'add_executable cannot create ALIAS target "{name}" because '
            f'target "{target}" {reason}.'
        )
    if error:
        if strict:
            ctx.print_error(error, cmd.line)
            sys.exit(1)
        ctx.print_warning(error, cmd.line)
        return
    ctx.executable_aliases[name] = target
    if target in ctx.imported_targets:
        # The same target, so that the alias has the properties it gets later.
        ctx.imported_targets[name] = ctx.imported_targets[target]


def handle_add_executable(
    ctx: BuildContext,
    cmd: Command,
    args: list[str],
    strict: bool,
) -> None:
    """Handle add_executable() command."""
    if len(args) >= 2 and args[1] == "IMPORTED":
        # add_executable(<name> IMPORTED [GLOBAL]): commands and tests run the
        # file its IMPORTED_LOCATION is set to afterwards.
        if args[0] not in ctx.imported_targets:
            ctx.imported_targets[args[0]] = ImportedTarget(
                executable=True,
                properties={
                    "TYPE": "EXECUTABLE",
                    "IMPORTED": "TRUE",
                    "IMPORTED_GLOBAL": "TRUE" if "GLOBAL" in args[2:] else "FALSE",
                },
            )
        return
    if len(args) >= 2 and args[1] == "ALIAS":
        _add_executable_alias(ctx, cmd, args, strict)
        return
    if args:
        # Without sources here, they're usually added with target_sources().
        sources: list[str] = []
        default_properties = _default_target_properties(ctx)
        for source in args[1:]:
            if source == "WIN32":
                default_properties["WIN32_EXECUTABLE"] = "TRUE"
                continue
            if source == "MACOSX_BUNDLE":
                default_properties["MACOSX_BUNDLE"] = "TRUE"
                continue
            if source == "EXCLUDE_FROM_ALL":
                default_properties["EXCLUDE_FROM_ALL"] = "TRUE"
                continue
            sources.extend(_resolve_sources(ctx, source))
        include_directories = _collect_directory_include_dirs(ctx)
        ctx.executables.append(
            Executable(
                name=args[0],
                sources=sources,
                include_directories=include_directories,
                system_include_directories=_collect_directory_system_include_dirs(ctx),
                properties=default_properties,
                defined_file=ctx.current_list_file,
                defined_line=cmd.line,
                source_dir=ctx.current_source_dir,
                binary_dir=ctx.variables.get(
                    "CMAKE_CURRENT_BINARY_DIR", to_posix_path(ctx.build_dir)
                ),
                directory_depth=ctx.directory_depth,
            )
        )


def handle_list(
    ctx: BuildContext,
    cmd: Command,
    args: list[str],
    strict: bool,
) -> None:
    """Handle list() command."""
    # list(SUBCOMMAND <list_var> ...)
    if len(args) < 2:
        if strict:
            ctx.print_error(
                "list() requires at least a subcommand and variable name",
                cmd.line,
            )
            sys.exit(1)
        return

    subcommand = args[0].upper()

    if subcommand == "LENGTH":
        # list(LENGTH <list> <output variable>)
        if len(args) < 3:
            if strict:
                ctx.print_error(
                    "list(LENGTH) requires list and output variable", cmd.line
                )
                sys.exit(1)
        else:
            list_name = args[1]
            out_var = args[2]
            list_val = ctx.variable_value(list_name)
            if list_val:
                items = expand_list(list_val)
                ctx.variables[out_var] = str(len(items))
            else:
                ctx.variables[out_var] = "0"

    elif subcommand == "GET":
        # list(GET <list> <element index> [<element index> ...] <output variable>)
        if len(args) < 4:
            if strict:
                ctx.print_error(
                    "list(GET) requires list, indices, and output variable",
                    cmd.line,
                )
                sys.exit(1)
        else:
            list_name = args[1]
            indices = args[2:-1]
            out_var = args[-1]
            list_val = ctx.variable_value(list_name)
            items = expand_list(list_val)
            result = []
            for idx_str in indices:
                try:
                    idx = int(idx_str)
                    if -len(items) <= idx < len(items):
                        result.append(items[idx])
                except (ValueError, IndexError):
                    pass
            ctx.variables[out_var] = ";".join(result)

    elif subcommand == "APPEND":
        # list(APPEND <list> [<element> ...])
        list_name = args[1]
        elements = args[2:]
        list_val = ctx.variable_value(list_name)
        if list_val:
            items = list_val.split(";")
            items.extend(elements)
            ctx.variables[list_name] = ";".join(items)
        elif elements:
            ctx.variables[list_name] = ";".join(elements)

    elif subcommand == "PREPEND":
        # list(PREPEND <list> [<element> ...])
        list_name = args[1]
        elements = args[2:]
        list_val = ctx.variable_value(list_name)
        if list_val:
            items = list_val.split(";")
            items = elements + items
            ctx.variables[list_name] = ";".join(items)
        elif elements:
            ctx.variables[list_name] = ";".join(elements)

    elif subcommand == "INSERT":
        # list(INSERT <list> <element_index> <element> [<element> ...])
        if len(args) < 4:
            if strict:
                ctx.print_error(
                    "list(INSERT) requires list, index, and at least one element",
                    cmd.line,
                )
                sys.exit(1)
        else:
            list_name = args[1]
            try:
                index = int(args[2])
                elements = args[3:]
                list_val = ctx.variable_value(list_name)
                items = expand_list(list_val)
                # Insert elements at index
                for i_offset, elem in enumerate(elements):
                    items.insert(index + i_offset, elem)
                ctx.variables[list_name] = ";".join(items)
            except ValueError:
                if strict:
                    ctx.print_error("list(INSERT) index must be an integer", cmd.line)
                    sys.exit(1)

    elif subcommand == "REMOVE_ITEM":
        # list(REMOVE_ITEM <list> <value> [<value> ...])
        list_name = args[1]
        values_to_remove = args[2:]
        list_val = ctx.variable_value(list_name)
        if list_val:
            items = expand_list(list_val)
            items = [item for item in items if item not in values_to_remove]
            ctx.variables[list_name] = ";".join(items)

    elif subcommand == "REMOVE_AT":
        # list(REMOVE_AT <list> <index> [<index> ...])
        if len(args) < 3:
            if strict:
                ctx.print_error(
                    "list(REMOVE_AT) requires list and at least one index",
                    cmd.line,
                )
                sys.exit(1)
        else:
            list_name = args[1]
            indices = args[2:]
            list_val = ctx.variable_value(list_name)
            if list_val:
                items = expand_list(list_val)
                # Convert indices and sort in reverse to remove from end
                idx_set = set()
                for idx_str in indices:
                    try:
                        idx = int(idx_str)
                        # Handle negative indices
                        if idx < 0:
                            idx = len(items) + idx
                        if 0 <= idx < len(items):
                            idx_set.add(idx)
                    except ValueError:
                        pass
                items = [item for i, item in enumerate(items) if i not in idx_set]
                ctx.variables[list_name] = ";".join(items)

    elif subcommand == "REMOVE_DUPLICATES":
        # list(REMOVE_DUPLICATES <list>)
        list_name = args[1]
        list_val = ctx.variable_value(list_name)
        if list_val:
            items = expand_list(list_val)
            seen = set()
            unique_items = []
            for item in items:
                if item not in seen:
                    seen.add(item)
                    unique_items.append(item)
            ctx.variables[list_name] = ";".join(unique_items)

    elif subcommand == "REVERSE":
        # list(REVERSE <list>)
        list_name = args[1]
        list_val = ctx.variable_value(list_name)
        if list_val:
            items = expand_list(list_val)
            items.reverse()
            ctx.variables[list_name] = ";".join(items)

    elif subcommand == "SORT":
        # list(SORT <list> [COMPARE <compare>] [CASE <case>] [ORDER <order>])
        list_name = args[1]
        defaults = {"COMPARE": "STRING", "CASE": "SENSITIVE", "ORDER": "ASCENDING"}
        ctx.check_unsupported_args(
            cmd,
            [
                f"{option} {value}"
                for option, value in zip(args[2::2], args[3::2])
                if defaults.get(option, value) != value
            ],
            strict,
        )
        list_val = ctx.variable_value(list_name)
        if list_val:
            items = expand_list(list_val)
            items.sort()
            ctx.variables[list_name] = ";".join(items)

    elif subcommand == "FIND":
        # list(FIND <list> <value> <output variable>)
        if len(args) < 4:
            if strict:
                ctx.print_error(
                    "list(FIND) requires list, value, and output variable",
                    cmd.line,
                )
                sys.exit(1)
        else:
            list_name = args[1]
            value = args[2]
            out_var = args[3]
            list_val = ctx.variable_value(list_name)
            if list_val:
                items = expand_list(list_val)
                try:
                    idx = items.index(value)
                    ctx.variables[out_var] = str(idx)
                except ValueError:
                    ctx.variables[out_var] = "-1"
            else:
                ctx.variables[out_var] = "-1"

    elif subcommand == "JOIN":
        # list(JOIN <list> <glue> <output variable>)
        if len(args) < 4:
            if strict:
                ctx.print_error(
                    "list(JOIN) requires list, glue, and output variable",
                    cmd.line,
                )
                sys.exit(1)
        else:
            list_name = args[1]
            glue = args[2]
            out_var = args[3]
            list_val = ctx.variable_value(list_name)
            if list_val:
                items = expand_list(list_val)
                ctx.variables[out_var] = glue.join(items)
            else:
                ctx.variables[out_var] = ""

    elif subcommand == "SUBLIST":
        # list(SUBLIST <list> <begin> <length> <output variable>)
        if len(args) < 5:
            if strict:
                ctx.print_error(
                    "list(SUBLIST) requires list, begin, length, and output variable",
                    cmd.line,
                )
                sys.exit(1)
        else:
            list_name = args[1]
            try:
                begin = int(args[2])
                length = int(args[3])
                out_var = args[4]
                list_val = ctx.variable_value(list_name)
                if list_val:
                    items = expand_list(list_val)
                    # Handle negative length (means all remaining)
                    if length < 0:
                        sublist = items[begin:]
                    else:
                        sublist = items[begin : begin + length]
                    ctx.variables[out_var] = ";".join(sublist)
                else:
                    ctx.variables[out_var] = ""
            except ValueError:
                if strict:
                    ctx.print_error(
                        "list(SUBLIST) begin and length must be integers",
                        cmd.line,
                    )
                    sys.exit(1)

    elif subcommand == "TRANSFORM":
        # list(TRANSFORM <list> <ACTION> [<SELECTOR>] [OUTPUT_VARIABLE <output variable>])
        # Simplified implementation - handle common actions used by projects.
        if len(args) < 3:
            if strict:
                ctx.print_error("list(TRANSFORM) requires list and action", cmd.line)
                sys.exit(1)
        else:
            list_name = args[1]
            action = args[2].upper()
            # Check for OUTPUT_VARIABLE
            out_var = list_name
            if "OUTPUT_VARIABLE" in args:
                idx = args.index("OUTPUT_VARIABLE")
                if idx + 1 < len(args):
                    out_var = args[idx + 1]

            transform_args_end = (
                args.index("OUTPUT_VARIABLE")
                if "OUTPUT_VARIABLE" in args
                else len(args)
            )
            transform_args = args[3:transform_args_end]
            num_action_args = {"PREPEND": 1, "APPEND": 1, "REPLACE": 2}
            selected_regex: str | None = None
            if action in ("TOUPPER", "TOLOWER", "STRIP", *num_action_args):
                selector = transform_args[num_action_args.get(action, 0) :]
                if len(selector) == 2 and selector[0] == "REGEX":
                    selected_regex = cmake_regex_to_python(selector[1])
                else:
                    # The AT and FOR selectors aren't supported.
                    ctx.check_unsupported_args(cmd, selector[:1], strict)
            else:
                ctx.check_unsupported_args(cmd, [action], strict)

            list_val = ctx.variable_value(list_name)
            if list_val:
                all_items = expand_list(list_val)
                selected = [
                    i
                    for i, item in enumerate(all_items)
                    if selected_regex is None or re.search(selected_regex, item)
                ]
                items = [all_items[i] for i in selected]
                if action == "TOUPPER":
                    items = [item.upper() for item in items]
                elif action == "TOLOWER":
                    items = [item.lower() for item in items]
                elif action == "STRIP":
                    items = [item.strip() for item in items]
                elif action in num_action_args:
                    if len(transform_args) < num_action_args[action]:
                        if strict:
                            ctx.print_error(
                                f"list(TRANSFORM ... {action}) requires a value",
                                cmd.line,
                            )
                            sys.exit(1)
                    elif action == "PREPEND":
                        prefix = transform_args[0]
                        items = [f"{prefix}{item}" for item in items]
                    elif action == "APPEND":
                        suffix = transform_args[0]
                        items = [f"{item}{suffix}" for item in items]
                    else:
                        regex = cmake_regex_to_python(transform_args[0])
                        # Like in CMake, the match variables are those of the
                        # last match, if there's one.
                        for item in items:
                            for match in re.finditer(regex, item):
                                store_regex_match(ctx.variables, match)
                        items = [re.sub(regex, transform_args[1], item) for item in items]
                for i, item in zip(selected, items, strict=True):
                    all_items[i] = item
                ctx.variables[out_var] = ";".join(all_items)

    elif subcommand == "FILTER":
        # list(FILTER <list> <INCLUDE|EXCLUDE> REGEX <regex>)
        if len(args) < 5:
            if strict:
                ctx.print_error(
                    "list(FILTER) requires list, mode, REGEX, and pattern",
                    cmd.line,
                )
                sys.exit(1)
        else:
            list_name = args[1]
            mode = args[2].upper()
            if mode not in ("INCLUDE", "EXCLUDE") or args[3].upper() != "REGEX":
                ctx.check_unsupported_args(cmd, [f"{args[2]} {args[3]}"], strict)
            if args[3].upper() == "REGEX" and len(args) >= 5:
                pattern = args[4]
                list_val = ctx.variable_value(list_name)
                if list_val:
                    items = expand_list(list_val)
                    import re as regex_module

                    py_pattern = cmake_regex_to_python(pattern)
                    if mode == "INCLUDE":
                        items = [
                            item for item in items if regex_module.search(py_pattern, item)
                        ]
                    elif mode == "EXCLUDE":
                        items = [
                            item
                            for item in items
                            if not regex_module.search(py_pattern, item)
                        ]
                    ctx.variables[list_name] = ";".join(items)

    elif subcommand in ("POP_FRONT", "POP_BACK"):
        # list(POP_FRONT <list> [<out-var>...])
        # list(POP_BACK <list> [<out-var>...])
        if len(args) < 2:
            if strict:
                ctx.print_error(f"list({subcommand}) requires a list", cmd.line)
                sys.exit(1)
        else:
            list_name = args[1]
            out_vars = args[2:]
            list_val = ctx.variable_value(list_name)
            items = expand_list(list_val)
            pop_index = 0 if subcommand == "POP_FRONT" else -1
            if not out_vars and items:
                # Without output variables a single element is dropped.
                items.pop(pop_index)
            for out_var in out_vars:
                if items:
                    ctx.variables[out_var] = items.pop(pop_index)
                else:
                    # An exhausted list unsets the remaining output variables.
                    ctx.unset_variable(out_var)
            if list_name in ctx.variables or items:
                ctx.variables[list_name] = ";".join(items)
    else:
        if strict:
            ctx.print_error(f"list() unknown subcommand: {subcommand}", cmd.line)
            sys.exit(1)


def handle_set(
    ctx: BuildContext,
    cmd: Command,
    args: list[str],
    strict: bool,
) -> None:
    """Handle set() command."""
    if args:
        var_name = args[0]
        values = args[1:]

        if env_match := re.fullmatch(r"ENV\{(.+)\}", var_name):
            # Only the first value is used; none or an empty one clears it.
            if values and values[0]:
                os.environ[env_match.group(1)] = values[0]
            else:
                os.environ.pop(env_match.group(1), None)
            return

        # Handle CMAKE_POLICY_DEFAULT_CMPxxxx specially
        if var_name.startswith("CMAKE_POLICY_DEFAULT_CMP"):
            # Extract the value (should be NEW or OLD)
            policy_value = values[0] if values else ""
            if policy_value == "OLD":
                # cja always uses NEW behavior, warn about OLD
                ctx.print_warning(
                    f"{var_name} is set to OLD, but cja always uses NEW behavior for all policies",
                    cmd.line,
                )
            # For NEW, silently accept (this is what we want)
            # Don't actually set the variable, just acknowledge it
            return

        # Like CMake, PARENT_SCOPE and CACHE <type> <docstring> [FORCE] are
        # only recognized at the end of the arguments.
        has_parent_scope = has_force = has_cache = False
        if values and values[-1] == "PARENT_SCOPE":
            has_parent_scope = True
            values = values[:-1]
        else:
            if len(values) > 3 and values[-1] == "FORCE":
                has_force = True
                values = values[:-1]
            if len(values) > 2 and values[-3] == "CACHE":
                has_cache = True
                # INTERNAL implies FORCE.
                has_force = has_force or values[-2] == "INTERNAL"
                values = values[:-3]
            elif "CACHE" in values[-2:]:
                if strict:
                    ctx.print_error("set given invalid arguments for CACHE mode.", cmd.line)
                    sys.exit(1)
                return
        filtered_values = values

        if has_cache:
            # An existing cache entry is only overwritten with FORCE, and a
            # normal binding of the same name keeps hiding it (CMP0126 NEW).
            if var_name in ctx.cache_values and not has_force:
                return
            # Cache variables are global and survive function/directory scopes.
            ctx.set_cache(var_name, ";".join(filtered_values))
        elif has_parent_scope:
            # Set in parent scope (for function calls)
            if filtered_values:
                ctx.parent_scope_vars[var_name] = ";".join(filtered_values)
            else:
                ctx.parent_scope_vars[var_name] = ""
        elif filtered_values:
            # A normal variable hides a cache entry of the same name.
            ctx.variables[var_name] = ";".join(filtered_values)
        else:
            # set(VAR) with no value unsets the variable
            ctx.unset_variable(var_name)


def handle_unset(
    ctx: BuildContext,
    cmd: Command,
    args: list[str],
    strict: bool,
) -> None:
    """Handle unset() command."""
    if not args:
        return
    var_name = args[0]
    scope = args[1].upper() if len(args) > 1 else ""
    if env_match := re.fullmatch(r"ENV\{(.+)\}", var_name):
        os.environ.pop(env_match.group(1), None)
    elif scope == "PARENT_SCOPE":
        # Signal caller to remove the variable
        ctx.parent_scope_vars[var_name] = None
    elif scope == "CACHE":
        if ctx.cache_values.pop(var_name, None) is not None and (
            var_name not in ctx.variables.normal_bindings
        ):
            dict.pop(ctx.variables, var_name, None)
    else:
        ctx.unset_variable(var_name)


def handle_option(
    ctx: BuildContext,
    args: list[str],
) -> None:
    """Handle option() command."""
    # option(<variable> "<help_text>" [value])
    # Defines a boolean cache variable, default OFF
    # Does nothing if variable already defined
    if args:
        var_name = args[0]
        if var_name not in ctx.variables:
            # Default to OFF, or use provided value (3rd arg) as ON or OFF
            enabled = len(args) >= 3 and is_on(args[2])
            ctx.variables[var_name] = "ON" if enabled else "OFF"


def handle_cmake_dependent_option(
    ctx: BuildContext,
    cmd: Command,
    args: list[str],
    strict: bool,
) -> None:
    """Handle cmake_dependent_option() command."""
    # cmake_dependent_option(<var> "<help>" <value> <depends> <force>)
    if len(args) < 5:
        if strict:
            ctx.print_error(
                "cmake_dependent_option requires variable, help, value, depends, and force value",
                cmd.line,
            )
            sys.exit(1)
        return

    option_name = args[0]
    default_value = ctx.expand_variables(args[2], strict, cmd.line)
    depends_expr = ctx.expand_variables(args[3], strict, cmd.line)
    force_value = ctx.expand_variables(args[4], strict, cmd.line)

    clauses = [clause.strip() for clause in depends_expr.split(";") if clause.strip()]
    condition_met = True
    for clause in clauses:
        if not evaluate_condition(clause.split(), ctx.variables, ctx.cache_values):
            condition_met = False
            break

    if condition_met:
        # Behaves like option(): don't override an already-defined value.
        if option_name not in ctx.variables:
            ctx.variables[option_name] = "ON" if is_on(default_value) else "OFF"
    else:
        # When dependency is not satisfied, force to fallback value.
        ctx.variables[option_name] = force_value


def handle_cmake_parse_arguments(
    ctx: BuildContext,
    cmd: Command,
    strict: bool,
) -> None:
    """Handle cmake_parse_arguments() command."""
    parse_argv = bool(cmd.args) and cmd.args[0] == "PARSE_ARGV"
    expanded_args: list[str] = []

    def expand(idx: int) -> str:
        """An argument with its variables expanded, unless it's a bracket one."""
        if idx < len(cmd.is_bracket) and cmd.is_bracket[idx]:
            return cmd.args[idx]
        return ctx.expand_variables(cmd.args[idx], strict, cmd.line)

    if parse_argv:
        # cmake_parse_arguments(PARSE_ARGV <N> <prefix> <options> <one> <multi>)
        # parses the function's arguments ARGV<N>... one by one.
        header = [expand(idx) for idx in range(1, min(6, len(cmd.args)))]
        if len(header) == 5 and header[0].isdigit():
            expanded_args = header[1:]
            argc = int(ctx.variables.get("ARGC", "0") or "0")
            for idx in range(int(header[0]), argc):
                expanded_args.append(ctx.variables.get(f"ARGV{idx}", ""))
    else:
        for idx in range(len(cmd.args)):
            expanded = expand(idx)
            if idx < 4:
                expanded_args.append(expanded)
            else:
                # Like CMake, this signature takes each argument as a list and
                # leaves out its empty elements.
                expanded_args.extend(part for part in expanded.split(";") if part)

    if len(expanded_args) < 4:
        if strict:
            ctx.print_error(
                "cmake_parse_arguments() requires PREFIX, OPTIONS, ONE_VALUE, and MULTI_VALUE lists",
                cmd.line,
            )
            sys.exit(1)
        return

    prefix = expanded_args[0]
    options_raw = expanded_args[1]
    one_value_raw = expanded_args[2]
    multi_value_raw = expanded_args[3]
    values = expanded_args[4:]

    options = options_raw.split(";") if options_raw else []
    one_value = one_value_raw.split(";") if one_value_raw else []
    multi_value = multi_value_raw.split(";") if multi_value_raw else []

    # Heuristic: allow missing OPTIONS list (common CPM.cmake pattern).
    # Detect when "options" tokens are actually used like one-value keywords.
    if not parse_argv and expanded_args[3:] and options_raw and one_value_raw:
        keyword_set = set(options + one_value + multi_value)
        candidate_values = expanded_args[3:]
        candidate_values_flat: list[str] = []
        for raw in candidate_values:
            candidate_values_flat.extend(part for part in raw.split(";") if part)
        treat_as_missing_options = False
        for idx, token in enumerate(candidate_values_flat[:-1]):
            if token in options and candidate_values_flat[idx + 1] not in keyword_set:
                treat_as_missing_options = True
                break
        if treat_as_missing_options:
            options = []
            one_value = options_raw.split(";") if options_raw else []
            multi_value = one_value_raw.split(";") if one_value_raw else []
            values = candidate_values_flat

    keyword_set = set(options + one_value + multi_value)

    # Initialize outputs
    for opt in options:
        ctx.variables[f"{prefix}_{opt}"] = "FALSE"
    for key in one_value + multi_value:
        ctx.variables[f"{prefix}_{key}"] = UNDEFINED_VAR_SENTINEL
    # Like in CMake, these are only defined if there's something to list.
    ctx.variables[f"{prefix}_UNPARSED_ARGUMENTS"] = UNDEFINED_VAR_SENTINEL
    ctx.variables[f"{prefix}_KEYWORDS_MISSING_VALUES"] = UNDEFINED_VAR_SENTINEL

    def join(elements: list[str]) -> str:
        """The list of several arguments. With PARSE_ARGV, each of them is one
        element: like CMake, escape its semicolons."""
        if parse_argv:
            elements = [element.replace(";", "\\;") for element in elements]
        return ";".join(elements)

    unparsed: list[str] = []
    missing: list[str] = []
    multi_values: dict[str, list[str]] = {}
    i = 0
    while i < len(values):
        token = values[i]
        if token in options:
            ctx.variables[f"{prefix}_{token}"] = "TRUE"
            i += 1
            continue
        if token in one_value:
            if i + 1 >= len(values) or values[i + 1] in keyword_set:
                missing.append(token)
                # CMP0174 NEW: with PARSE_ARGV, a keyword that is given is
                # defined, also without a value.
                name = f"{prefix}_{token}"
                if parse_argv and ctx.variables[name] == UNDEFINED_VAR_SENTINEL:
                    ctx.variables[name] = ""
                i += 1
            else:
                ctx.variables[f"{prefix}_{token}"] = values[i + 1]
                i += 2
            continue
        if token in multi_value:
            # Like in CMake, a keyword that is given again adds to its values.
            collected = multi_values.setdefault(token, [])
            count = len(collected)
            i += 1
            while i < len(values) and values[i] not in keyword_set:
                collected.append(values[i])
                i += 1
            if len(collected) == count:
                missing.append(token)
            else:
                ctx.variables[f"{prefix}_{token}"] = join(collected)
            continue
        unparsed.append(token)
        i += 1

    if unparsed:
        ctx.variables[f"{prefix}_UNPARSED_ARGUMENTS"] = join(unparsed)
    if missing:
        # Like in CMake, each of them once and in alphabetical order
        ctx.variables[f"{prefix}_KEYWORDS_MISSING_VALUES"] = ";".join(
            sorted(set(missing))
        )


def handle_math(
    ctx: BuildContext,
    cmd: Command,
    args: list[str],
    strict: bool,
) -> None:
    """Handle math() command."""
    # math(EXPR <variable> "<expression>" [OUTPUT_FORMAT <format>])
    if len(args) >= 3 and args[0] == "EXPR":
        var_name = args[1]

        # Find if OUTPUT_FORMAT is present
        output_format = "DECIMAL"
        expr_args = args[2:]
        if "OUTPUT_FORMAT" in args:
            idx = args.index("OUTPUT_FORMAT")
            if idx + 1 < len(args):
                output_format = args[idx + 1]
            # Expression is everything between var_name and OUTPUT_FORMAT
            expr_args = args[2:idx]
        if output_format not in ("DECIMAL", "HEXADECIMAL"):
            ctx.check_unsupported_args(
                cmd, [f"OUTPUT_FORMAT {output_format}"], strict
            )

        expr = " ".join(expr_args)
        expr = " ".join(expr.split())

        # Convert C-style operators to Python if necessary
        # Integer division is // in Python.
        # CMake's / is integer division.
        expr = expr.replace("/", "//")

        # Normalize leading-zero integer literals (CMake treats as decimal)
        def normalize_literals(match: re.Match) -> str:
            lit = match.group(0)
            if lit.startswith("0") and len(lit) > 1:
                stripped = lit.lstrip("0")
                return stripped if stripped else "0"
            return lit

        expr = re.sub(r"\b0\d+\b", normalize_literals, expr)

        try:
            # Evaluate expression in a restricted environment
            # Supporting basic arithmetic and bitwise operators
            result = eval(expr, {"__builtins__": {}}, {})
            if output_format == "HEXADECIMAL":
                ctx.variables[var_name] = hex(int(result))
            else:
                ctx.variables[var_name] = str(int(result))
        except (
            SyntaxError,
            TypeError,
            ValueError,
            ZeroDivisionError,
            OverflowError,
            NameError,
        ) as e:
            if strict:
                ctx.print_error(
                    f"math(EXPR) failed to evaluate '{expr}': {e}", cmd.line
                )
                sys.exit(1)


def handle_function(
    ctx: BuildContext,
    commands: list[Command],
    pc: int,
    args: list[str],
) -> int:
    """Handle function() command."""
    cmd = commands[pc]
    if not args:
        ctx.raise_syntax_error("function() requires a name", cmd.line)

    # Find matching endfunction
    endfunction_idx = find_matching_endfunction(commands, pc, ctx)
    body = commands[pc + 1 : endfunction_idx]

    func_name = cmd.args[0].lower()  # CMake functions are case-insensitive
    func_params = cmd.args[1:]  # Parameter names

    # Store the function definition
    ctx.functions[func_name] = FunctionDef(
        name=cmd.args[0],
        params=func_params,
        body=body,
        defining_file=ctx.current_list_file,
        line=cmd.line,
    )

    # Skip to after endfunction
    return endfunction_idx + 1


def handle_macro(
    ctx: BuildContext,
    commands: list[Command],
    pc: int,
    args: list[str],
) -> int:
    """Handle macro() command."""
    cmd = commands[pc]
    if not args:
        ctx.raise_syntax_error("macro() requires a name", cmd.line)

    # Find matching endmacro
    endmacro_idx = find_matching_endmacro(commands, pc, ctx)
    body = commands[pc + 1 : endmacro_idx]

    macro_name = cmd.args[0].lower()  # CMake macros are case-insensitive
    macro_params = cmd.args[1:]  # Parameter names

    # Store the macro definition
    ctx.macros[macro_name] = MacroDef(
        name=macro_name,
        params=macro_params,
        body=body,
        defining_file=ctx.current_list_file,
    )

    # Skip to after endmacro
    return endmacro_idx + 1


def macro_commands(macro: MacroDef, args: list[str]) -> list[Command]:
    """The commands of a macro's body for a call with these arguments.

    Like in CMake, the parameters of a macro aren't variables: the references
    to them and to ARGC, ARGN, ARGV and ARGV<n> are replaced as text in the
    arguments of the commands, in that order. Those are evaluated like any
    others afterwards, so the escape sequences and variable references that
    the value of an argument has are evaluated (again).
    """
    # The escape sequences of text in the body were evaluated when parsing
    # it, so the ones of the values are when replacing.
    values = [unescape_argument(arg) for arg in args]
    replacements = [
        *((f"${{{param}}}", value) for param, value in zip(macro.params, values)),
        ("${ARGC}", str(len(args))),
        ("${ARGN}", unescape_argument(";".join(args[len(macro.params) :]))),
        ("${ARGV}", unescape_argument(";".join(args))),
    ]
    argv = [(f"${{ARGV{index}}}", values[index]) for index in range(len(args))]

    def substitute(text: str) -> str:
        for reference, value in replacements:
            text = text.replace(reference, value)
        if "${ARGV" in text:
            for reference, value in argv:
                text = text.replace(reference, value)
        return text

    commands: list[Command] = []
    for cmd in macro.body:
        if not any("${" in arg for arg in cmd.args):
            commands.append(cmd)
            continue
        substituted = Command(cmd.name, [], line=cmd.line)
        for index, arg in enumerate(cmd.args):
            quoted = index < len(cmd.is_quoted) and cmd.is_quoted[index]
            bracket = index < len(cmd.is_bracket) and cmd.is_bracket[index]
            text = arg if bracket else substitute(arg)
            if arg and not text and not quoted:
                # An unquoted argument that there's nothing left of is dropped.
                continue
            substituted.args.append(text)
            substituted.is_quoted.append(quoted)
            substituted.is_bracket.append(bracket)
        commands.append(substituted)
    return commands


# Commands that cmake_language(DEFER CALL) can't call
_DEFER_INVALID_COMMANDS = frozenset(
    {
        "function", "endfunction", "macro", "endmacro", "if", "elseif", "else",
        "endif", "while", "endwhile", "foreach", "endforeach", "block", "endblock",
        "return",
    }
)


class _DeferError(Exception):
    """A cmake_language() call CMake rejects, e.g. one of cmake_language(DEFER)."""


def handle_cmake_language(ctx: BuildContext, cmd: Command, strict: bool) -> None:
    """Handle cmake_language(DEFER) and cmake_language(GET_MESSAGE_LOG_LEVEL).

    The configurator runs the code of cmake_language(EVAL) itself.
    """
    # Like CMake, expand the arguments one at a time, so that the arguments of
    # a deferred call are expanded only when it runs.
    pending: list[str] = []
    next_raw = 0

    def take() -> str | None:
        nonlocal next_raw
        while not pending:
            if next_raw == len(cmd.args):
                return None
            pending.extend(ctx.expand_arguments(cmd, strict, next_raw, next_raw + 1))
            next_raw += 1
        return pending.pop(0)

    try:
        subcommand = take()
        if subcommand is None:
            raise _DeferError("called with incorrect number of arguments")
        if subcommand == "GET_MESSAGE_LOG_LEVEL":
            args = pending + ctx.expand_arguments(cmd, strict, next_raw)
            if len(args) != 1:
                raise _DeferError("GET_MESSAGE_LOG_LEVEL expects one argument")
            ctx.variables[args[0]] = _message_log_level(ctx)
            return
        if subcommand != "DEFER":
            ctx.check_unsupported_args(cmd, [subcommand], strict)
            return

        options: dict[str, str] = {}
        while True:
            option = take()
            if option is None or option == "CALL":
                break
            if option in ("GET_CALL_IDS", "GET_CALL", "CANCEL_CALL"):
                if "ID" in options or "ID_VAR" in options:
                    raise _DeferError(f"DEFER {option} does not accept ID or ID_VAR.")
                args = pending + ctx.expand_arguments(cmd, strict, next_raw)
                _query_deferred_calls(ctx, option, args, options.get("DIRECTORY"))
                return
            if option not in ("DIRECTORY", "ID", "ID_VAR"):
                raise _DeferError(f"DEFER unknown option: {option}")
            if option in options:
                raise _DeferError(f"DEFER given multiple {option} arguments")
            value = take()
            if value is None:
                raise _DeferError(f"DEFER {option} missing value")
            if not value:
                raise _DeferError(f"DEFER {option} may not be empty")
            if option == "ID" and "A" <= value[0] <= "Z":
                raise _DeferError("DEFER ID may not start in A-Z.")
            options[option] = value
        if option is None:
            raise _DeferError("DEFER must be followed by a CALL argument")

        name = take()
        if name is None:
            raise _DeferError("CALL missing command name")
        if pending:
            raise _DeferError("CALL command's arguments must be literal")
        if name.lower() in _DEFER_INVALID_COMMANDS:
            raise _DeferError(f"invalid command specified: {name}")
        deferred_calls = _deferred_calls(ctx, options.get("DIRECTORY"), "CALL")
        call_id = options.get("ID")
        if call_id is None:
            call_id = f"__{ctx.deferred_call_ids}"
            ctx.deferred_call_ids += 1
        if "ID_VAR" in options:
            ctx.variables[options["ID_VAR"]] = call_id
        command = Command(
            name=name.lower(),
            args=cmd.args[next_raw:],
            is_quoted=cmd.is_quoted[next_raw:],
            line=cmd.line,
            is_bracket=cmd.is_bracket[next_raw:],
        )
        deferred_calls.append(DeferredCall(call_id, command, ctx.current_list_file))
    except _DeferError as e:
        message = f"cmake_language {e}"
        if strict:
            ctx.print_error(message, cmd.line)
            sys.exit(1)
        ctx.print_warning(message, cmd.line)


def _query_deferred_calls(
    ctx: BuildContext, subcommand: str, args: list[str], directory: str | None
) -> None:
    """Handle cmake_language(DEFER GET_CALL_IDS|GET_CALL|CANCEL_CALL)."""
    deferred_calls = _deferred_calls(ctx, directory, subcommand)
    if subcommand == "CANCEL_CALL":
        deferred_calls[:] = [call for call in deferred_calls if call.id not in args]
        return
    params = ["output variable"]
    if subcommand == "GET_CALL":
        params.insert(0, "id")
    if len(args) < len(params):
        raise _DeferError(f"DEFER {subcommand} missing {params[len(args)]}")
    if len(args) > len(params):
        raise _DeferError(f"DEFER {subcommand} given too many arguments")
    if subcommand == "GET_CALL_IDS":
        ctx.variables[args[0]] = ";".join(call.id for call in deferred_calls)
        return
    call = next((call for call in deferred_calls if call.id == args[0]), None)
    # The arguments of the call are the unexpanded ones.
    ctx.variables[args[1]] = (
        ";".join([call.command.name, *call.command.args]) if call else ""
    )


def _deferred_calls(
    ctx: BuildContext, directory: str | None, subcommand: str
) -> list[DeferredCall]:
    """The calls deferred to the given directory, or the current one."""
    if directory is None:
        found = ctx.current_directory()
    else:
        path = Path(os.path.normpath(ctx.current_source_dir / directory))
        found = next(
            (d for d in ctx.directories if path in (d.source_dir, d.binary_dir)),
            None,
        )
        if found is None:
            raise _DeferError(
                f"DEFER DIRECTORY {to_posix_path(path)} is not known. "
                "It may not have been processed yet."
            )
    if found is None or found.deferred_calls is None:
        # In script mode, there's no directory to defer calls to.
        binary_dir = (
            to_posix_path(found.binary_dir)
            if found
            else ctx.variables.get("CMAKE_CURRENT_BINARY_DIR", "")
        )
        action = "be scheduled in" if subcommand == "CALL" else "access"
        raise _DeferError(
            f"DEFER {subcommand} may not {action} directory {binary_dir} at this time."
        )
    return found.deferred_calls


# The hash algorithms of string(<HASH>), by their hashlib names
_STRING_HASHES = {
    "MD5": "md5",
    "SHA1": "sha1",
    "SHA224": "sha224",
    "SHA256": "sha256",
    "SHA384": "sha384",
    "SHA512": "sha512",
    "SHA3_224": "sha3_224",
    "SHA3_256": "sha3_256",
    "SHA3_384": "sha3_384",
    "SHA3_512": "sha3_512",
}


def handle_string(
    ctx: BuildContext,
    cmd: Command,
    args: list[str],
    strict: bool,
) -> None:
    """Handle string() command."""
    if len(args) < 2:
        if strict:
            ctx.print_error("string() requires at least a subcommand", cmd.line)
            sys.exit(1)
        return

    subcommand = args[0].upper()

    if subcommand == "REPLACE":
        # string(REPLACE <match_string> <replace_string> <out_var> <input> [<input>...])
        if len(args) >= 5:
            match_str = args[1]
            replace_str = args[2]
            out_var = args[3]
            inputs = args[4:]
            full_input = "".join(inputs)
            ctx.variables[out_var] = full_input.replace(match_str, replace_str)

    elif subcommand == "REGEX":
        if len(args) >= 4:
            regex_sub = args[1].upper()
            if regex_sub == "MATCH":
                # string(REGEX MATCH <regex> <out_var> <input> [<input>...])
                if len(args) >= 5:
                    pattern = args[2]
                    out_var = args[3]
                    inputs = args[4:]
                    full_input = "".join(inputs)
                    match = re.search(cmake_regex_to_python(pattern), full_input)
                    store_regex_match(ctx.variables, match)
                    ctx.variables[out_var] = match.group(0) if match else ""
            elif regex_sub == "MATCHALL":
                # string(REGEX MATCHALL <regex> <out_var> <input> [<input>...])
                if len(args) >= 5:
                    pattern = args[2]
                    out_var = args[3]
                    inputs = args[4:]
                    full_input = "".join(inputs)
                    # Like in CMake, the match variables are those of the last
                    # match, or cleared without one.
                    store_regex_match(ctx.variables, None)
                    matches: list[str] = []
                    for m in re.finditer(cmake_regex_to_python(pattern), full_input):
                        store_regex_match(ctx.variables, m)
                        matches.append(m.group(0))
                    ctx.variables[out_var] = ";".join(matches)
            elif regex_sub == "REPLACE" and len(args) >= 6:
                # string(REGEX REPLACE <regex> <replace_string> <out_var> <input> [<input>...])
                pattern = args[2]
                replace_str = args[3]
                out_var = args[4]
                inputs = args[5:]
                full_input = "".join(inputs)

                # CMake uses \1, \2 etc for backreferences, Python uses \1, \2
                # but also supports \g<1> which is safer.
                # Actually CMake's REGEX REPLACE is a bit different.
                regex = cmake_regex_to_python(pattern)
                # Like in CMake, the match variables are those of the last
                # match, or cleared without one.
                store_regex_match(ctx.variables, None)
                for m in re.finditer(regex, full_input):
                    store_regex_match(ctx.variables, m)
                ctx.variables[out_var] = re.sub(regex, replace_str, full_input)

    elif subcommand == "SUBSTRING":
        # string(SUBSTRING <string> <begin> <length> <out_var>)
        if len(args) >= 5:
            string_val = args[1]
            try:
                begin = int(args[2])
                length = int(args[3])
                out_var = args[4]
                if length == -1:
                    ctx.variables[out_var] = string_val[begin:]
                else:
                    ctx.variables[out_var] = string_val[begin : begin + length]
            except ValueError:
                pass

    elif subcommand == "FIND":
        # string(FIND <string> <substring> <out_var> [REVERSE])
        if len(args) >= 4:
            string_val = args[1]
            substring = args[2]
            out_var = args[3]
            reverse = len(args) >= 5 and args[4] == "REVERSE"
            idx = (
                string_val.rfind(substring)
                if reverse
                else string_val.find(substring)
            )
            ctx.variables[out_var] = str(idx)

    elif subcommand == "TOLOWER":
        # string(TOLOWER <string> <out_var>)
        if len(args) >= 3:
            string_val = args[1]
            out_var = args[2]
            ctx.variables[out_var] = string_val.lower()

    elif subcommand == "TOUPPER":
        # string(TOUPPER <string> <out_var>)
        if len(args) >= 3:
            string_val = args[1]
            out_var = args[2]
            ctx.variables[out_var] = string_val.upper()

    elif subcommand == "LENGTH":
        # string(LENGTH <string> <out_var>)
        if len(args) >= 3:
            string_val = args[1]
            out_var = args[2]
            ctx.variables[out_var] = str(len(string_val))

    elif subcommand == "APPEND":
        # string(APPEND <var> [<string>...])
        if len(args) >= 2:
            out_var = args[1]
            current_val = ctx.variables.get(out_var, "")
            ctx.variables[out_var] = current_val + "".join(args[2:])

    elif subcommand == "CONCAT":
        # string(CONCAT <out_var> [<string>...])
        if len(args) >= 2:
            out_var = args[1]
            ctx.variables[out_var] = "".join(args[2:])

    elif subcommand == "JOIN":
        # string(JOIN <glue> <out_var> [<string>...])
        if len(args) >= 3:
            glue = args[1]
            out_var = args[2]
            ctx.variables[out_var] = glue.join(args[3:])

    elif subcommand == "STRIP":
        # string(STRIP <string> <out_var>)
        if len(args) >= 3:
            string_val = args[1]
            out_var = args[2]
            ctx.variables[out_var] = string_val.strip()

    elif subcommand in _STRING_HASHES:
        # string(<HASH> <out_var> <input>)
        if len(args) != 3:
            message = (
                f"string {subcommand} requires an output variable and an input string"
            )
            if strict:
                ctx.print_error(message, cmd.line)
                sys.exit(1)
            ctx.print_warning(message, cmd.line)
            return
        algorithm = _STRING_HASHES[subcommand]
        ctx.variables[args[1]] = hashlib.new(algorithm, args[2].encode()).hexdigest()

    elif subcommand == "COMPARE":
        # string(COMPARE <OP> <string1> <string2> <out_var>)
        if len(args) >= 5:
            op = args[1].upper()
            s1 = args[2]
            s2 = args[3]
            out_var = args[4]
            result = False
            if op == "EQUAL":
                result = s1 == s2
            elif op == "NOTEQUAL":
                result = s1 != s2
            elif op == "LESS":
                result = s1 < s2
            elif op == "GREATER":
                result = s1 > s2
            else:
                ctx.check_unsupported_args(cmd, [op], strict)
            ctx.variables[out_var] = "1" if result else "0"

    elif subcommand == "ASCII":
        # string(ASCII <number> [<number> ...] <output_variable>)
        if len(args) >= 3:
            out_var = args[-1]
            chars: list[str] = []
            for number in args[1:-1]:
                try:
                    code = int(number)
                except ValueError:
                    continue
                if 0 <= code <= 255:
                    chars.append(chr(code))
            ctx.variables[out_var] = "".join(chars)

    elif subcommand == "MAKE_C_IDENTIFIER":
        # string(MAKE_C_IDENTIFIER <string> <output_variable>)
        if len(args) >= 3:
            string_val = args[1]
            out_var = args[2]
            result = re.sub(r"[^a-zA-Z0-9_]", "_", string_val)
            if result and result[0].isdigit():
                result = "_" + result
            ctx.variables[out_var] = result

    elif subcommand == "TIMESTAMP":
        # string(TIMESTAMP <out_var> [<format string>] [UTC])
        if len(args) >= 2:
            out_var = args[1]
            rest = args[2:]
            use_utc = bool(rest) and rest[-1] == "UTC"
            if use_utc:
                rest = rest[:-1]
            fmt = rest[0] if rest else None

            # Honor SOURCE_DATE_EPOCH for reproducible builds, like CMake does.
            source_date_epoch = os.environ.get("SOURCE_DATE_EPOCH")
            if source_date_epoch is not None:
                try:
                    now = datetime.fromtimestamp(
                        int(source_date_epoch), tz=timezone.utc
                    )
                    use_utc = True
                except ValueError:
                    now = datetime.now(timezone.utc if use_utc else None)
            else:
                now = datetime.now(timezone.utc if use_utc else None)

            ctx.variables[out_var] = _cmake_timestamp_format(now, fmt, use_utc)

    elif subcommand == "JSON":
        _handle_string_json(ctx, cmd, args[1:])

    elif subcommand == "RANDOM":
        _handle_string_random(ctx, cmd, args[1:])

    elif subcommand == "REPEAT":
        _handle_string_repeat(ctx, cmd, args[1:], strict)

    elif subcommand == "CONFIGURE":
        _handle_string_configure(ctx, cmd, args[1:], strict)

    else:
        if strict:
            ctx.print_error(f"string() unknown subcommand: {subcommand}", cmd.line)
            sys.exit(1)
        else:
            ctx.print_warning(
                f"string() unknown subcommand: {subcommand}", cmd.line
            )


_RANDOM_DEFAULT_ALPHABET = (
    "qwertyuiopasdfghjklzxcvbnmQWERTYUIOPASDFGHJKLZXCVBNM0123456789"
)
# Shared by all string(RANDOM) calls, like the srand() state in CMake.
_string_random = random.Random()


def _atoi(value: str) -> int:
    """Parse a leading integer like C's atoi(), returning 0 if there is none."""
    match = re.match(r"\s*([+-]?\d+)", value)
    return int(match.group(1)) if match else 0


def _handle_string_configure(
    ctx: BuildContext, cmd: Command, args: list[str], strict: bool
) -> None:
    """Handle string(CONFIGURE <string> <out-var> [@ONLY] [ESCAPE_QUOTES])."""
    message = None
    if not args:
        message = "string No input string specified."
    elif len(args) < 2:
        message = "string No output variable specified."
    else:
        unknown = [arg for arg in args[2:] if arg not in ("@ONLY", "ESCAPE_QUOTES")]
        if unknown:
            message = f'string Unrecognized argument "{unknown[0]}"'
    if message:
        if strict:
            ctx.print_error(message, cmd.line)
            sys.exit(1)
        ctx.print_warning(message, cmd.line)
        return
    ctx.variables[args[1]] = configure_string(
        ctx, args[0], "@ONLY" in args[2:], "ESCAPE_QUOTES" in args[2:], strict, cmd.line
    )


def _handle_string_repeat(
    ctx: BuildContext, cmd: Command, args: list[str], strict: bool
) -> None:
    """Handle string(REPEAT <string> <count> <out-var>)."""
    message = None
    if len(args) != 3:
        message = "sub-command REPEAT requires three arguments."
    else:
        # Parsed like CMake does with strtoul(), into an unsigned long
        match = re.fullmatch(r"[ \t\n\v\f\r]*\+?([0-9]+)", args[1])
        if not match or int(match.group(1)) >= 2**64:
            message = "repeat count is not a positive number."
    if message:
        if strict:
            ctx.print_error(message, cmd.line)
            sys.exit(1)
        ctx.print_warning(message, cmd.line)
        return
    ctx.variables[args[2]] = args[0] * int(args[1])


def _handle_string_random(ctx: BuildContext, cmd: Command, args: list[str]) -> None:
    """Handle string(RANDOM [LENGTH <n>] [ALPHABET <a>] [RANDOM_SEED <s>] <out-var>)."""
    # Same argument count check as CMake.
    if not args or len(args) in (2, 4):
        ctx.print_error(
            "string sub-command RANDOM requires at least one argument.", cmd.line
        )
        sys.exit(1)
    length = 5
    alphabet = ""
    seed: int | None = None
    # CMake only looks for keywords before the last two arguments and silently
    # skips anything it doesn't recognize.
    i = 0
    while i < len(args) - 2:
        if args[i] == "LENGTH":
            i += 1
            length = _atoi(args[i])
        elif args[i] == "ALPHABET":
            i += 1
            alphabet = args[i]
        elif args[i] == "RANDOM_SEED":
            i += 1
            seed = _atoi(args[i]) % 2**32  # CMake casts to unsigned int
        i += 1
    if length < 1:
        ctx.print_error("string sub-command RANDOM: Invoked with bad length.", cmd.line)
        sys.exit(1)
    if seed is not None:
        _string_random.seed(seed)
    ctx.variables[args[-1]] = "".join(
        _string_random.choices(alphabet or _RANDOM_DEFAULT_ALPHABET, k=length)
    )


class _JsonError(Exception):
    """A string(JSON) failure; ``context`` is the path that led to it."""

    def __init__(self, message: str, context: "list[str] | None" = None) -> None:
        super().__init__(message)
        self.context = context


_JSON_MODES = (
    "GET",
    "GET_RAW",
    "TYPE",
    "MEMBER",
    "LENGTH",
    "REMOVE",
    "SET",
    "EQUAL",
    "STRING_ENCODE",
)


def _handle_string_json(ctx: BuildContext, cmd: Command, args: list[str]) -> None:
    """Handle string(JSON <out-var> [ERROR_VARIABLE <var>] <mode> ...)."""
    rest = list(args)
    out_var: str | None = None
    error_var: str | None = None
    try:
        out_var = _json_pop_front(rest, "missing out-var argument")
        if rest and rest[0] == "ERROR_VARIABLE":
            rest.pop(0)
            error_var = _json_pop_front(rest, "missing error-var argument")
            ctx.variables[error_var] = "NOTFOUND"
        mode = _json_pop_front(rest, "missing mode argument")
        if mode not in _JSON_MODES:
            # Same message as CMake, including its double space.
            raise _JsonError(
                f"got an invalid mode '{mode}', expected one of GET, GET_RAW, "
                "TYPE, MEMBER, LENGTH, REMOVE, SET,  EQUAL, STRING_ENCODE"
            )
        json_str = _json_pop_front(rest, "missing json string argument")
        if mode == "STRING_ENCODE":
            ctx.variables[out_var] = _json_scalar(json_str)
        else:
            ctx.variables[out_var] = _json_run_mode(mode, _json_parse(json_str), rest)
    except _JsonError as e:
        if out_var is not None:
            ctx.variables[out_var] = (
                "NOTFOUND" if e.context is None else "-".join(e.context) + "-NOTFOUND"
            )
        if error_var is not None:
            ctx.variables[error_var] = str(e)
        else:
            ctx.print_error(f"string sub-command JSON {e}.", cmd.line)
            sys.exit(1)


def _json_run_mode(mode: str, root: object, args: list[str]) -> str:
    """Run one string(JSON) mode and return the value of <out-var>."""
    if mode == "GET":
        value = _json_resolve(root, args)
        if isinstance(value, (dict, list)):
            return _json_write(value)
        if isinstance(value, bool):
            return "ON" if value else "OFF"
        if value is None:
            return ""
        if isinstance(value, str):
            return value
        return _json_scalar(value)

    if mode == "GET_RAW":
        return _json_write(_json_resolve(root, args))

    if mode == "TYPE":
        return _json_type_name(_json_resolve(root, args))

    if mode == "MEMBER":
        index_str = _json_pop_back(args, "missing member index")
        value = _json_resolve(root, args)
        if not isinstance(value, dict):
            raise _JsonError(
                "MEMBER needs to be called with an element of type OBJECT, got "
                + _json_type_name(value),
                args,
            )
        index = _json_parse_index(index_str, [*args, index_str], len(value))
        return sorted(value)[index]

    if mode == "LENGTH":
        value = _json_resolve(root, args)
        if not isinstance(value, (dict, list)):
            raise _JsonError(
                "LENGTH needs to be called with an element of type ARRAY or OBJECT, got "
                + _json_type_name(value),
                args,
            )
        return str(len(value))

    if mode == "REMOVE":
        to_remove = _json_pop_back(args, "missing member or index to remove")
        value = _json_resolve(root, args)
        if isinstance(value, list):
            del value[_json_parse_index(to_remove, [*args, to_remove], len(value))]
        elif isinstance(value, dict):
            value.pop(to_remove, None)
        else:
            raise _JsonError(
                "REMOVE needs to be called with an element of type ARRAY or OBJECT, got "
                + _json_type_name(value),
                args,
            )
        return _json_write(root)

    if mode == "SET":
        new_value_str = _json_pop_back(args, "missing new value remove")
        to_add = _json_pop_back(args, "missing member name to add")
        value = _json_resolve(root, args)
        new_value = _json_parse(new_value_str)
        if isinstance(value, dict):
            value[to_add] = new_value
        elif isinstance(value, list):
            index = _json_parse_index(to_add, [*args, to_add])
            if index < len(value):
                value[index] = new_value
            else:
                value.append(new_value)
        else:
            raise _JsonError(
                "SET needs to be called with an element of type OBJECT or ARRAY, got "
                + _json_type_name(value)
            )
        return _json_write(root)

    # EQUAL
    other = _json_parse(_json_pop_front(args, "missing second json string argument"))
    return "ON" if _json_equal(root, other) else "OFF"


def _json_pop_front(args: list[str], error: str) -> str:
    if not args:
        raise _JsonError(error)
    return args.pop(0)


def _json_pop_back(args: list[str], error: str) -> str:
    if not args:
        raise _JsonError(error)
    return args.pop()


def _json_parse(text: str) -> object:
    """Parse JSON leniently like CMake's jsoncpp reader.

    Comments are allowed and anything after the first value is ignored.
    """

    def reject_constant(name: str) -> object:
        raise ValueError(name)

    def parse_int(digits: str) -> object:
        # jsoncpp stores integers outside of 64 bits as doubles.
        value = int(digits)
        return value if -(2**63) <= value < 2**64 else float(value)

    decoder = json.JSONDecoder(parse_constant=reject_constant, parse_int=parse_int)
    stripped = _json_strip_comments(text.removeprefix("\ufeff"))
    start = len(stripped) - len(stripped.lstrip(" \t\r\n"))
    try:
        return decoder.raw_decode(stripped, start)[0]
    except json.JSONDecodeError as e:
        detail = f"* Line {e.lineno}, Column {e.colno}\n  {e.msg}"
    except ValueError:
        detail = "  Syntax error: value, object or array expected."
    raise _JsonError(f"failed parsing json string:\n{text}\n{detail}\n")


def _json_strip_comments(text: str) -> str:
    """Replace // and /* */ comments outside of JSON strings with spaces."""
    if "/" not in text:
        return text
    out: list[str] = []
    i = 0
    in_string = False
    while i < len(text):
        ch = text[i]
        if in_string:
            if ch == "\\":
                out.append(text[i : i + 2])
                i += 2
                continue
            in_string = ch != '"'
        elif ch == '"':
            in_string = True
        elif text.startswith("//", i):
            end = text.find("\n", i)
            i = len(text) if end == -1 else end
            out.append(" ")
            continue
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            if end == -1:
                raise _JsonError(
                    f"failed parsing json string:\n{text}\n  Unterminated comment\n"
                )
            i = end + 2
            out.append(" ")
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _json_resolve(root: object, path: list[str]) -> object:
    """Walk <member|index> arguments down from the root element."""
    search = root
    for i, field in enumerate(path):
        progress = path[: i + 1]
        if isinstance(search, dict):
            if field not in search:
                raise _JsonError(f"member '{field}' not found", progress)
            search = search[field]
        elif isinstance(search, list):
            search = search[_json_parse_index(field, progress, len(search))]
        else:
            raise _JsonError(
                f"invalid path '{' '.join(progress)}', need element of OBJECT or "
                f"ARRAY type to lookup '{field}' got {_json_type_name(search)}",
                progress,
            )
    return search


def _json_parse_index(
    text: str, context: "list[str] | None", size: "int | None" = None
) -> int:
    stripped = text.lstrip()
    if not re.fullmatch(r"\+?[0-9]+", stripped):
        raise _JsonError(f"expected an array index, got: '{text}'", context)
    index = int(stripped)
    if size is not None and index >= size:
        raise _JsonError(f"expected an index less than {size} got '{text}'", context)
    return index


def _json_type_name(value: object) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "BOOLEAN"
    if isinstance(value, (int, float)):
        return "NUMBER"
    if isinstance(value, str):
        return "STRING"
    if isinstance(value, list):
        return "ARRAY"
    return "OBJECT"


def _json_equal(a: object, b: object) -> bool:
    """Compare like jsoncpp: integers, unsigned integers and reals never match."""

    def kind(value: object) -> str:
        if isinstance(value, bool):
            return "bool"
        if isinstance(value, int):
            return "int" if value < 2**63 else "uint"
        return type(value).__name__

    if kind(a) != kind(b):
        return False
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(map(_json_equal, a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_json_equal(a[k], b[k]) for k in a)
    return a == b


def _json_scalar(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        text = f"{value:.17g}"
        return text if "." in text or "e" in text else text + ".0"
    if isinstance(value, int):
        return str(value)
    return json.dumps(value)


def _json_write(value: object, level: int = 0, at_line_start: bool = True) -> str:
    """Serialize like jsoncpp's StreamWriter with an indentation of two spaces."""
    pad = "  " * level
    inner = "  " * (level + 1)
    head_pad = "" if at_line_start else f"\n{pad}"
    if isinstance(value, dict) and value:
        members = [
            f"\n{inner}{json.dumps(key)} : {_json_write(value[key], level + 1, False)}"
            for key in sorted(value)
        ]
        return f"{head_pad}{{" + ",".join(members) + f"\n{pad}}}"
    if isinstance(value, list) and value:
        # Short arrays of scalars stay on one line, like jsoncpp's 74 column margin.
        children: list[str] | None = None
        multiline = len(value) * 3 >= 74 or any(
            isinstance(child, (dict, list)) and child for child in value
        )
        if not multiline:
            children = [_json_write(child) for child in value]
            line_length = 4 + (len(value) - 1) * 2 + sum(map(len, children))
            if line_length < 74:
                return "[ " + ", ".join(children) + " ]"
        if children is None:
            children = [_json_write(child, level + 1) for child in value]
        items = [f"\n{inner}{child}" for child in children]
        return f"{head_pad}[" + ",".join(items) + f"\n{pad}]"
    if isinstance(value, dict):
        return "{}"
    if isinstance(value, list):
        return "[]"
    return _json_scalar(value)


def _cmake_timestamp_format(
    now: datetime, fmt: "str | None", use_utc: bool
) -> str:
    """Format a datetime using CMake's string(TIMESTAMP) format specifiers."""
    if fmt is None:
        fmt = "%Y-%m-%dT%H:%M:%SZ" if use_utc else "%Y-%m-%dT%H:%M:%S"

    # %s (seconds since the UNIX epoch) is not portable via strftime, so handle
    # it explicitly. Everything else CMake supports maps onto strftime.
    result: list[str] = []
    i = 0
    while i < len(fmt):
        ch = fmt[i]
        if ch == "%" and i + 1 < len(fmt):
            spec = fmt[i + 1]
            if spec == "s":
                result.append(str(int(now.timestamp())))
            else:
                result.append(now.strftime("%" + spec))
            i += 2
        else:
            result.append(ch)
            i += 1
    return "".join(result)


def _pattern_has_wildcard(pattern: str) -> bool:
    return any(ch in pattern for ch in "*?[")


def _glob_literal_dir(pattern: str, source_dir: Path) -> Path:
    """Return the non-wildcard directory prefix of a glob pattern.

    ``src/*.cpp`` → ``<source_dir>/src``; ``*.cpp`` → ``<source_dir>``.
    """
    path = Path(pattern)
    parts = path.parts
    prefix: list[str] = []
    start = 0
    if path.is_absolute() and parts:
        prefix.append(parts[0])
        start = 1
    for part in parts[start:]:
        if _pattern_has_wildcard(part):
            break
        prefix.append(part)
    if path.is_absolute():
        watch = Path(*prefix) if prefix else path.parent
    elif not prefix:
        watch = source_dir
    else:
        watch = source_dir.joinpath(*prefix)
    if watch.is_file():
        return watch.parent
    return watch


def _glob_configure_depend_dirs(
    pattern: str, source_dir: Path, recursive: bool
) -> list[Path]:
    """Directories whose timestamps should trigger reconfigure for this glob.

    Ninja restats directory mtimes, which update when entries are added,
    removed, or renamed — enough to notice GLOB results changing.
    """
    watch = _glob_literal_dir(pattern, source_dir)
    if not watch.is_dir():
        return []
    dirs = [watch]
    if recursive:
        for child in watch.rglob("*"):
            if child.is_dir():
                dirs.append(child)
    return dirs


def _cmake_glob_files(pattern: str, source_dir: Path, recursive: bool) -> list[str]:
    """Match files like CMake file(GLOB) / file(GLOB_RECURSE)."""
    if Path(pattern).is_absolute():
        if not recursive or not _pattern_has_wildcard(pattern):
            return py_glob.glob(pattern)
        abs_parent = Path(pattern).parent
        name = Path(pattern).name
        return py_glob.glob(str(abs_parent / "**" / name), recursive=True)

    full_pattern = str(source_dir / pattern)
    if not recursive or not _pattern_has_wildcard(pattern):
        return py_glob.glob(full_pattern)

    parts = Path(pattern).parts
    if len(parts) == 1:
        return py_glob.glob(str(source_dir / "**" / pattern), recursive=True)

    parent = Path(*parts[:-1])
    name = parts[-1]
    return py_glob.glob(str(source_dir / parent / "**" / name), recursive=True)


def evaluate_glob(
    pattern: str, source_dir: Path, recursive: bool, list_directories: bool | None
) -> list[str]:
    """Sorted matches of one file(GLOB) / file(GLOB_RECURSE) pattern."""
    matched = _cmake_glob_files(pattern, source_dir, recursive)
    if list_directories is False:
        matched = [m for m in matched if not Path(m).is_dir()]
    return sorted(matched)


def glob_watch_dirs(pattern: str, source_dir: Path, recursive: bool) -> list[str]:
    """Sorted directories watched for a CONFIGURE_DEPENDS glob."""
    return sorted(
        str(d) for d in _glob_configure_depend_dirs(pattern, source_dir, recursive)
    )


def _read_file_strings(
    path: Path,
    *,
    regex: re.Pattern[str] | None,
    length_minimum: int,
    length_maximum: int,
    limit_count: int,
    limit_input: int,
    limit_output: int,
    newline_consume: bool,
) -> tuple[list[str], list[re.Match[str]]]:
    """Extract the text strings of a file for ``file(STRINGS)``.

    Lines are the strings; binary (control) characters end a string just like
    a newline does.  Returns the strings and the matches of the strings that
    satisfied ``regex`` (if any).
    """
    data = path.read_bytes()
    if limit_input > 0:
        data = data[:limit_input]
    text = data.decode("utf-8", errors="replace").replace("\r", "")
    # Tab is text. A newline only ends a string unless NEWLINE_CONSUME is set.
    separators = r"[\x00-\x08\x0b-\x1f\x7f]+" if newline_consume else r"[\x00-\x08\x0a-\x1f\x7f]+"

    strings: list[str] = []
    matches: list[re.Match[str]] = []
    output_length = 0
    for piece in re.split(separators, text):
        if not piece:
            continue
        step = length_maximum if length_maximum > 0 else len(piece)
        for start in range(0, len(piece), step):
            chunk = piece[start : start + step]
            if len(chunk) < length_minimum:
                continue
            if regex is not None:
                match = regex.search(chunk)
                if match is None:
                    continue
                matches.append(match)
            if limit_output > 0 and output_length + len(chunk) > limit_output:
                return strings, matches
            strings.append(chunk)
            output_length += len(chunk)
            if 0 < limit_count <= len(strings):
                return strings, matches
    return strings, matches


def handle_file(
    ctx: BuildContext,
    cmd: Command,
    args: list[str],
    strict: bool,
) -> None:
    """Handle file() command."""
    if not args:
        if strict:
            ctx.print_error("file() requires at least a subcommand", cmd.line)
            sys.exit(1)
        return

    subcommand = args[0].upper()

    if subcommand in ("WRITE", "APPEND"):
        # file(WRITE <filename> <content>...)
        if len(args) >= 2:
            filename = args[1]
            if not Path(filename).is_absolute():
                filename = str(ctx.current_source_dir / filename)
            content = "".join(args[2:])
            mode = "w" if subcommand == "WRITE" else "a"
            assert len(str(ctx.build_dir)) > 1
            if strict and not str(Path(filename).resolve()).startswith(
                str(ctx.build_dir.resolve())
            ):
                ctx.print_warning(
                    f"writing to files ({filename}) outside of build directory ({ctx.build_dir!s}) is not allowed",
                    cmd.line,
                )
            Path(filename).parent.mkdir(parents=True, exist_ok=True)
            with open(filename, mode) as f:
                f.write(content)

    elif subcommand == "READ":
        # file(READ <filename> <variable> [OFFSET <offset>] [LIMIT <limit>] [HEX])
        if len(args) >= 3:
            filename = args[1]
            if not Path(filename).is_absolute():
                filename = str(ctx.current_source_dir / filename)
            var_name = args[2]
            limits = {"OFFSET": 0, "LIMIT": -1}
            for option in limits:
                if option in args[3:-1]:
                    number = args[args.index(option, 3) + 1]
                    if not number.isdigit():
                        ctx.print_error(
                            f"file(READ) {option} is not a number: {number}", cmd.line
                        )
                        sys.exit(1)
                    limits[option] = int(number)
            ctx.check_unsupported_args(
                cmd, [arg for arg in args[3:] if arg == "HEX"], strict
            )
            if not Path(filename).exists():
                ctx.variables[var_name] = ""
            elif limits == {"OFFSET": 0, "LIMIT": -1}:
                with open(filename, "r") as f:
                    ctx.variables[var_name] = f.read()
            else:
                with open(filename, "rb") as f:
                    f.seek(limits["OFFSET"])
                    data = f.read(limits["LIMIT"])
                # They may cut a character in half
                ctx.variables[var_name] = data.decode(errors="replace")

    elif subcommand == "SIZE":
        # file(SIZE <filename> <variable>)
        if len(args) >= 3:
            path = ctx.current_source_dir / args[1]
            try:
                ctx.variables[args[2]] = str(path.stat().st_size)
            except OSError:
                ctx.print_error(
                    f"file(SIZE) requested of path that is not readable: {path}", cmd.line
                )
                sys.exit(1)

    elif subcommand in _STRING_HASHES:
        # file(<HASH> <filename> <variable>)
        if len(args) >= 3:
            path = ctx.current_source_dir / args[1]
            try:
                ctx.variables[args[2]] = _file_hash(path, _STRING_HASHES[subcommand])
            except OSError as e:
                ctx.print_error(
                    f"file({subcommand}) failed to read: {path}: {e.strerror}", cmd.line
                )
                sys.exit(1)

    elif subcommand == "RENAME":
        # file(RENAME <oldname> <newname> [RESULT <result>] [NO_REPLACE])
        if len(args) >= 3:
            ctx.check_unsupported_args(
                cmd, [arg for arg in args[3:] if arg == "NO_REPLACE"], strict
            )
            old_path = ctx.current_source_dir / args[1]
            new_path = ctx.current_source_dir / args[2]
            result_var = (
                args[args.index("RESULT", 3) + 1] if "RESULT" in args[3:-1] else None
            )
            rename_error = ""
            try:
                os.replace(old_path, new_path)
            except OSError as e:
                rename_error = e.strerror or str(e)
            if result_var is not None:
                ctx.variables[result_var] = rename_error or "0"
            elif rename_error:
                ctx.print_error(
                    f"file(RENAME) failed to rename\n  {old_path}\nto\n  {new_path}\n"
                    f"because: {rename_error}",
                    cmd.line,
                )
                sys.exit(1)

    elif subcommand == "CONFIGURE":
        # file(CONFIGURE OUTPUT <output> CONTENT <content> [ESCAPE_QUOTES]
        #   [@ONLY] [NEWLINE_STYLE ...])
        configure_values: dict[str, str] = {}
        configure_flags: list[str] = []
        i = 1
        while i < len(args):
            if args[i] in ("OUTPUT", "CONTENT", "NEWLINE_STYLE") and i + 1 < len(args):
                configure_values[args[i]] = args[i + 1]
                i += 2
            else:
                configure_flags.append(args[i])
                i += 1
        ctx.check_unsupported_args(
            cmd, [name for name in configure_values if name == "NEWLINE_STYLE"], strict
        )
        if "OUTPUT" not in configure_values or "CONTENT" not in configure_values:
            if strict:
                ctx.print_error("file(CONFIGURE) requires OUTPUT and CONTENT", cmd.line)
                sys.exit(1)
            return
        binary_dir = Path(
            ctx.variables.get("CMAKE_CURRENT_BINARY_DIR", to_posix_path(ctx.build_dir))
        )
        write_if_changed(
            binary_dir / configure_values["OUTPUT"],
            configure_string(
                ctx,
                configure_values["CONTENT"],
                "@ONLY" in configure_flags,
                "ESCAPE_QUOTES" in configure_flags,
                strict,
                cmd.line,
            ),
        )

    elif subcommand == "STRINGS":
        # file(STRINGS <file> <variable> [LENGTH_MAXIMUM <max-len>]
        #      [LENGTH_MINIMUM <min-len>] [LIMIT_COUNT <max-num>]
        #      [LIMIT_INPUT <max-in>] [LIMIT_OUTPUT <max-out>]
        #      [NEWLINE_CONSUME] [REGEX <regex>] [NO_HEX_CONVERSION]
        #      [ENCODING <type>])
        if len(args) >= 3:
            filename = args[1]
            if not Path(filename).is_absolute():
                filename = str(ctx.current_source_dir / filename)
            var_name = args[2]

            numeric_options = {
                "LENGTH_MAXIMUM": 0,
                "LENGTH_MINIMUM": 0,
                "LIMIT_COUNT": 0,
                "LIMIT_INPUT": 0,
                "LIMIT_OUTPUT": 0,
            }
            regex_pattern: str | None = None
            newline_consume = False
            i = 3
            while i < len(args):
                token = args[i].upper()
                if token in numeric_options and i + 1 < len(args):
                    try:
                        numeric_options[token] = int(args[i + 1])
                    except ValueError:
                        pass
                    i += 2
                elif token == "REGEX" and i + 1 < len(args):
                    regex_pattern = args[i + 1]
                    i += 2
                elif token == "ENCODING" and i + 1 < len(args):
                    i += 2
                else:
                    if token == "NEWLINE_CONSUME":
                        newline_consume = True
                    i += 1

            strings: list[str] = []
            matches: list[re.Match[str]] = []
            if Path(filename).is_file():
                strings, matches = _read_file_strings(
                    Path(filename),
                    regex=(
                        re.compile(cmake_regex_to_python(regex_pattern))
                        if regex_pattern is not None
                        else None
                    ),
                    length_minimum=numeric_options["LENGTH_MINIMUM"],
                    length_maximum=numeric_options["LENGTH_MAXIMUM"],
                    limit_count=numeric_options["LIMIT_COUNT"],
                    limit_input=numeric_options["LIMIT_INPUT"],
                    limit_output=numeric_options["LIMIT_OUTPUT"],
                    newline_consume=newline_consume,
                )
            ctx.variables[var_name] = ";".join(strings)

            # CMP0159 NEW: REGEX updates the CMAKE_MATCH_<n> variables, with
            # each string that it matches.
            for match in matches:
                store_regex_match(ctx.variables, match)

    elif subcommand in ("GLOB", "GLOB_RECURSE"):
        if len(args) >= 3:
            recursive = subcommand == "GLOB_RECURSE"
            var_name = args[1]
            patterns: list[str] = []
            relative_base: Path | None = None
            list_directories: bool | None = None
            configure_depends = False

            i = 2
            while i < len(args):
                token = args[i]
                token_upper = token.upper()
                if token_upper == "RELATIVE" and i + 1 < len(args):
                    rel_value = args[i + 1]
                    relative_base = Path(rel_value)
                    if not relative_base.is_absolute():
                        relative_base = ctx.current_source_dir / relative_base
                    i += 2
                    continue
                if token_upper == "CONFIGURE_DEPENDS":
                    configure_depends = True
                    i += 1
                    continue
                if recursive and token_upper == "FOLLOW_SYMLINKS":
                    # Directory symlinks are always followed.
                    i += 1
                    continue
                if token_upper == "LIST_DIRECTORIES" and i + 1 < len(args):
                    list_directories = is_truthy(args[i + 1])
                    i += 2
                    continue
                patterns.append(token)
                i += 1

            matched_files: list[str] = []
            for pattern in patterns:
                expanded_pattern = pattern
                matched = evaluate_glob(
                    expanded_pattern,
                    ctx.current_source_dir,
                    recursive,
                    list_directories,
                )
                if configure_depends:
                    watch_dirs = glob_watch_dirs(
                        expanded_pattern, ctx.current_source_dir, recursive
                    )
                    for glob_dir in watch_dirs:
                        ctx.record_configure_depend(Path(glob_dir))
                    ctx.configure_depend_globs.append(
                        ConfigureDependGlob(
                            pattern=expanded_pattern,
                            base_dir=ctx.current_source_dir,
                            recursive=recursive,
                            list_directories=list_directories,
                            files=matched,
                            dirs=watch_dirs,
                        )
                    )
                if relative_base is not None:
                    try:
                        base_resolved = relative_base.resolve()
                    except OSError:
                        base_resolved = relative_base
                    for m in matched:
                        m_path = Path(m)
                        try:
                            m_resolved = m_path.resolve()
                        except OSError:
                            m_resolved = m_path
                        try:
                            rel = m_resolved.relative_to(base_resolved)
                            matched_files.append(to_posix_path(rel))
                        except ValueError:
                            matched_files.append(to_posix_path(m))
                else:
                    matched_files.extend(to_posix_path(m) for m in matched)
            ctx.variables[var_name] = ";".join(matched_files)

    elif subcommand in ("REMOVE", "REMOVE_RECURSE"):
        # file(REMOVE [<files>...])
        # file(REMOVE_RECURSE [<files>...])
        for arg in args[1:]:
            filename = arg
            if not filename:
                # Would otherwise name the current source directory itself.
                ctx.print_warning(f"Ignoring empty file name in {subcommand}.", cmd.line)
                continue
            p = Path(filename)
            if not p.is_absolute():
                p = ctx.current_source_dir / p
            if p.is_dir() and not p.is_symlink():
                # REMOVE leaves directories alone, like CMake does.
                if subcommand == "REMOVE_RECURSE":
                    shutil.rmtree(p)
            else:
                # CMake doesn't report files that can't be removed either.
                with contextlib.suppress(OSError):
                    p.unlink()

    elif subcommand in ("TO_CMAKE_PATH", "TO_NATIVE_PATH"):
        # file(TO_CMAKE_PATH "<path>" <var>) also turns a native search path
        # (separated by ":" or ";" on Windows) into a list.
        if len(args) < 3:
            return
        path = ";".join(args[1:-1])
        if subcommand == "TO_CMAKE_PATH":
            result = ";".join(p.replace("\\", "/") for p in path.split(os.pathsep))
        elif sys.platform == "win32":
            result = path.replace("/", "\\")
        else:
            result = path
        ctx.variables[args[-1]] = result

    elif subcommand == "RELATIVE_PATH":
        # file(RELATIVE_PATH <variable> <directory> <file>)
        message = ""
        if len(args) != 4:
            message = "file RELATIVE_PATH called with incorrect number of arguments"
        elif not _is_full_path(args[2]):
            message = f"file RELATIVE_PATH must be passed a full path to the directory: {args[2]}"
        elif not _is_full_path(args[3]):
            message = f"file RELATIVE_PATH must be passed a full path to the file: {args[3]}"
        if message:
            if strict:
                ctx.print_error(message, cmd.line)
                sys.exit(1)
            ctx.print_warning(message, cmd.line)
            return
        ctx.variables[args[1]] = _relative_path(args[2], args[3])

    elif subcommand == "MAKE_DIRECTORY":
        # file(MAKE_DIRECTORY [<directories>...])
        for arg in args[1:]:
            dirname = arg
            if not Path(dirname).is_absolute():
                dirname = str(ctx.current_source_dir / dirname)
            Path(dirname).mkdir(parents=True, exist_ok=True)

    elif subcommand == "COPY":
        # file(COPY <files>... DESTINATION <dir> [options...])
        if "DESTINATION" not in args:
            if strict:
                ctx.print_error("file(COPY) requires DESTINATION", cmd.line)
                sys.exit(1)
            return

        dst_idx = args.index("DESTINATION")
        if dst_idx + 1 >= len(args):
            if strict:
                ctx.print_error("file(COPY) requires destination path", cmd.line)
                sys.exit(1)
            return

        # Permissions are always copied from the source (USE_SOURCE_PERMISSIONS).
        ctx.check_unsupported_args(
            cmd,
            [arg for arg in args[dst_idx + 2 :] if arg in _FILE_COPY_UNSUPPORTED],
            strict,
        )
        source_args = args[1:dst_idx]
        destination = args[dst_idx + 1]
        if not Path(destination).is_absolute():
            current_binary_dir = Path(
                ctx.variables.get("CMAKE_CURRENT_BINARY_DIR", to_posix_path(ctx.build_dir))
            )
            destination = str(current_binary_dir / destination)
        destination_path = Path(destination)
        destination_path.mkdir(parents=True, exist_ok=True)

        for source_arg in source_args:
            source = source_arg
            if not source:
                continue
            source_path = Path(source)
            if not source_path.is_absolute():
                source_path = ctx.current_source_dir / source_path
            if not source_path.exists():
                if strict:
                    ctx.print_error(f"file(COPY) source not found: {source}", cmd.line)
                    sys.exit(1)
                continue

            target_path = destination_path / source_path.name
            if source_path.is_dir():
                shutil.copytree(source_path, target_path, dirs_exist_ok=True)
            else:
                shutil.copy2(source_path, target_path)

    elif subcommand == "TOUCH":
        # file(TOUCH [<files>...])
        for arg in args[1:]:
            filename = arg
            if not Path(filename).is_absolute():
                filename = str(ctx.current_source_dir / filename)
            p = Path(filename)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.touch()

    elif subcommand == "READ_SYMLINK":
        # file(READ_SYMLINK <linkname> <variable>)
        if len(args) >= 3:
            link = ctx.current_source_dir / args[1]
            try:
                ctx.variables[args[2]] = to_posix_path(os.readlink(link))
            except OSError:
                ctx.print_error(
                    f"file(READ_SYMLINK) requested of path that is not a symlink: {link}",
                    cmd.line,
                )
                sys.exit(1)

    elif subcommand == "LOCK":
        # file(LOCK <path> [DIRECTORY] [RELEASE] [GUARD <FUNCTION|FILE|PROCESS>] [RESULT_VARIABLE <variable>] [TIMEOUT <seconds>])
        # Stub for now, just succeeds
        if "RESULT_VARIABLE" in args[:-1]:
            ctx.variables[args[args.index("RESULT_VARIABLE") + 1]] = "0"

    elif subcommand == "GENERATE":
        # file(GENERATE OUTPUT <output> [INPUT <input> | CONTENT <content>]
        #   [CONDITION <expr>] [TARGET <target>] [NEWLINE_STYLE ...] ...)
        # Like in CMake, the generator writes the file, see GeneratedFile.
        output_path: str | None = None
        input_path: str | None = None
        content_val: str | None = None
        condition_val: str | None = None
        target_val: str | None = None
        unsupported: list[str] = []
        i = 1
        while i < len(args):
            token = args[i].upper()
            if token in (
                "NEWLINE_STYLE",
                "FILE_PERMISSIONS",
                "USE_SOURCE_PERMISSIONS",
            ):
                unsupported.append(token)
            if token == "OUTPUT" and i + 1 < len(args):
                output_path = args[i + 1]
                i += 2
            elif token == "INPUT" and i + 1 < len(args):
                input_path = args[i + 1]
                i += 2
            elif token == "CONTENT" and i + 1 < len(args):
                content_val = args[i + 1]
                i += 2
            elif token == "CONDITION" and i + 1 < len(args):
                condition_val = args[i + 1]
                i += 2
            elif token == "TARGET" and i + 1 < len(args):
                target_val = args[i + 1]
                i += 2
            else:
                i += 1

        ctx.check_unsupported_args(cmd, unsupported, strict)
        if output_path is None:
            if strict:
                ctx.print_error("file(GENERATE) requires OUTPUT", cmd.line)
                sys.exit(1)
            return

        if content_val is None and input_path is None:
            if strict:
                ctx.print_error("file(GENERATE) requires INPUT or CONTENT", cmd.line)
                sys.exit(1)
            return

        ctx.generated_files.append(
            GeneratedFile(
                output=output_path,
                input=input_path if content_val is None else None,
                content=content_val,
                condition=condition_val,
                target=target_val,
                binary_dir=Path(
                    ctx.variables.get(
                        "CMAKE_CURRENT_BINARY_DIR", to_posix_path(ctx.build_dir)
                    )
                ),
                source_dir=ctx.current_source_dir,
                defined_file=ctx.current_list_file,
                defined_line=cmd.line,
            )
        )

    elif subcommand == "DOWNLOAD":
        _handle_file_download(ctx, cmd, args, strict)

    else:
        ctx.check_unsupported_args(cmd, [subcommand], strict)


def _is_full_path(path: str) -> bool:
    """Whether CMake takes a path as a full one, e.g. for file(RELATIVE_PATH)."""
    if sys.platform == "win32":
        return len(path) >= 2 and (path[1] == ":" or path[0] in "/\\")
    return path.startswith(("/", "~"))


def _split_full_path(path: str) -> tuple[str, list[str]]:
    """Split a full path into its root and its components.

    Like CMake, ``.`` and ``..`` are collapsed without looking at the file
    system (so symlinks aren't resolved), backslashes are separators, too,
    and ``~`` is the home directory except on Windows.
    """
    path = path.replace("\\", "/")
    if sys.platform != "win32" and path.startswith("~"):
        path = os.path.expanduser(path).replace("\\", "/")
    root, rest = (path[:2], path[2:]) if path[1:2] == ":" else ("/", path)
    components: list[str] = []
    for part in rest.split("/"):
        if part == "..":
            if components:
                components.pop()
        elif part not in ("", "."):
            components.append(part)
    return root, components


def _relative_path(directory: str, file: str) -> str:
    """The path of file relative to directory, like file(RELATIVE_PATH).

    As in CMake, a path that only goes up ends with a slash (``../../``), and
    on Windows and macOS, the components are compared case-insensitively.
    """
    dir_root, dir_parts = _split_full_path(directory)
    file_root, file_parts = _split_full_path(file)

    def key(part: str) -> str:
        return part.lower() if sys.platform in ("win32", "darwin") else part

    if key(dir_root) != key(file_root):
        # Only possible on Windows, for different drives
        return file
    common = 0
    while (
        common < min(len(dir_parts), len(file_parts))
        and key(dir_parts[common]) == key(file_parts[common])
    ):
        common += 1
    return "../" * (len(dir_parts) - common) + "/".join(file_parts[common:])


# file(DOWNLOAD) options, with the number of values they take
_FILE_DOWNLOAD_OPTIONS = {
    "INACTIVITY_TIMEOUT": 1,
    "LOG": 1,
    "SHOW_PROGRESS": 0,
    "STATUS": 1,
    "TIMEOUT": 1,
    "USERPWD": 1,
    "HTTPHEADER": 1,
    "NETRC": 1,
    "NETRC_FILE": 1,
    "TLS_VERIFY": 1,
    "TLS_VERSION": 1,
    "TLS_CAINFO": 1,
    "EXPECTED_HASH": 1,
    "EXPECTED_MD5": 1,
    "RANGE_START": 1,
    "RANGE_END": 1,
}
_FILE_DOWNLOAD_UNSUPPORTED = frozenset(
    {"NETRC", "NETRC_FILE", "TLS_VERSION", "RANGE_START", "RANGE_END"}
)


def _file_hash(path: Path, algorithm: str) -> str:
    h = hashlib.new(algorithm)
    with open(path, "rb") as f:
        while chunk := f.read(1 << 16):
            h.update(chunk)
    return h.hexdigest()


def _download_error_status(error: Exception) -> tuple[int, str]:
    """Map a failed download to the curl error code and message CMake reports."""
    if isinstance(error, urllib.error.HTTPError):
        return 22, "HTTP response code said error"
    reason = error.reason if isinstance(error, urllib.error.URLError) else error
    if isinstance(reason, TimeoutError):
        return 28, "Timeout was reached"
    if isinstance(reason, socket.gaierror):
        return 6, "Could not resolve hostname"
    if isinstance(reason, ssl.SSLError):
        return 60, "SSL peer certificate or SSH remote key was not OK"
    if isinstance(reason, FileNotFoundError):
        return 37, "Couldn't read a file:// file"
    if isinstance(reason, ConnectionError):
        return 7, "Could not connect to server"
    if isinstance(error, ValueError):
        return 3, "URL using bad/illegal format or missing URL"
    return 1, str(reason) or type(error).__name__


def _handle_file_download(
    ctx: BuildContext, cmd: Command, args: list[str], strict: bool
) -> None:
    """Handle file(DOWNLOAD <url> [<file>] [<options>...])."""

    def fatal(message: str) -> NoReturn:
        ctx.print_error(message, cmd.line)
        raise SystemExit(1)

    if len(args) < 2:
        fatal("file(DOWNLOAD) must be called with at least a URL")
    url = args[1]
    i = 2
    # Without a <file> the download is only checked, not saved
    output: Path | None = None
    if i < len(args) and args[i] not in _FILE_DOWNLOAD_OPTIONS:
        output = Path(args[i])
        if not output.is_absolute():
            output = (
                Path(
                    ctx.variables.get(
                        "CMAKE_CURRENT_BINARY_DIR", to_posix_path(ctx.build_dir)
                    )
                )
                / output
            )
        i += 1

    options: dict[str, str] = {}
    headers: dict[str, str] = {}
    unsupported: list[str] = []
    while i < len(args):
        token = args[i]
        count = _FILE_DOWNLOAD_OPTIONS.get(token)
        if count is None:
            fatal(f"file(DOWNLOAD) given unknown argument: {token}")
        if count and i + 1 >= len(args):
            fatal(f"file(DOWNLOAD) missing value for {token}")
        value = args[i + 1] if count else ""
        if token in _FILE_DOWNLOAD_UNSUPPORTED:
            unsupported.append(token)
        elif token == "HTTPHEADER":
            key, _, header_value = value.partition(":")
            headers[key.strip()] = header_value.strip()
        else:
            options[token] = value
        i += 1 + count
    ctx.check_unsupported_args(cmd, unsupported, strict)

    status_var = options.get("STATUS")
    log_var = options.get("LOG")

    algo_name = ""
    algorithm = ""
    expected_hash = ""
    if "EXPECTED_HASH" in options:
        algo_name, sep, expected_hash = options["EXPECTED_HASH"].partition("=")
        algorithm = _STRING_HASHES.get(algo_name, "")
        if not sep or not algorithm or not expected_hash:
            fatal(
                "file(DOWNLOAD) EXPECTED_HASH expects ALGO=value but got: "
                + options["EXPECTED_HASH"]
            )
    elif "EXPECTED_MD5" in options:
        algo_name, algorithm, expected_hash = "MD5", "md5", options["EXPECTED_MD5"]
    expected_hash = expected_hash.lower()

    # An existing file with the expected hash doesn't need to be downloaded again
    if (
        output is not None
        and algorithm
        and output.is_file()
        and _file_hash(output, algorithm) == expected_hash
    ):
        if status_var:
            ctx.variables[status_var] = (
                '0;"returning early; file already exists with expected '
                f'{algo_name} hash"'
            )
        if log_var:
            ctx.variables[log_var] = ""
        return

    timeouts: list[float] = []
    for name in ("TIMEOUT", "INACTIVITY_TIMEOUT"):
        try:
            seconds = float(options.get(name, "0"))
        except ValueError:
            fatal(f"file(DOWNLOAD) {name} is not a number: {options[name]}")
        if seconds > 0:
            timeouts.append(seconds)

    if "USERPWD" in options:
        headers["Authorization"] = (
            "Basic " + b64encode(options["USERPWD"].encode()).decode()
        )

    tls_verify = options.get("TLS_VERIFY") or ctx.variables.get("CMAKE_TLS_VERIFY", "")
    cainfo = options.get("TLS_CAINFO") or ctx.variables.get("CMAKE_TLS_CAINFO", "")
    ssl_context = ssl.create_default_context(cafile=cainfo or None)
    if tls_verify and is_off(tls_verify):
        ssl_context.check_hostname = False
        ssl_context.verify_mode = ssl.CERT_NONE

    status = (0, "No error")
    hasher = hashlib.new(algorithm) if algorithm else None
    log = ""
    try:
        request = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(
            request, timeout=min(timeouts) if timeouts else None, context=ssl_context
        ) as response:
            log = f"{getattr(response, 'status', None) or 200} {response.geturl()}\n"
            if output is not None:
                output.parent.mkdir(parents=True, exist_ok=True)
            with open(output if output is not None else os.devnull, "wb") as f:
                while chunk := response.read(1 << 16):
                    f.write(chunk)
                    if hasher is not None:
                        hasher.update(chunk)
    except (OSError, ValueError) as e:
        status = _download_error_status(e)
        log = f"{e}\n"

    status_text = f'{status[0]};"{status[1]}"'
    if log_var:
        ctx.variables[log_var] = log

    if status[0] == 0 and hasher is not None and hasher.hexdigest() != expected_hash:
        # Don't let a later run mistake the wrong file for a finished download
        if output is not None:
            output.unlink(missing_ok=True)
        fatal(
            "file(DOWNLOAD) HASH mismatch\n"
            f"  for file: [{output if output is not None else ''}]\n"
            f"    expected hash: [{expected_hash}]\n"
            f"      actual hash: [{hasher.hexdigest()}]\n"
            f"           status: [{status_text}]"
        )

    if status_var:
        ctx.variables[status_var] = status_text
    elif status[0] != 0:
        fatal(f"file(DOWNLOAD) failed for {url}\n  status: [{status_text}]\n  {log.strip()}")


_FILE_COPY_UNSUPPORTED = frozenset(
    {
        "FILES_MATCHING",
        "PATTERN",
        "REGEX",
        "EXCLUDE",
        "PERMISSIONS",
        "FILE_PERMISSIONS",
        "DIRECTORY_PERMISSIONS",
        "NO_SOURCE_PERMISSIONS",
        "FOLLOW_SYMLINK_CHAIN",
    }
)


_CMAKEDEFINE_RE = re.compile(r"#([ \t]*)cmakedefine[ \t]+([A-Za-z_0-9]*)")
_CMAKEDEFINE01_RE = re.compile(r"#([ \t]*)cmakedefine01[ \t]+([A-Za-z_0-9]*)")


def configure_string(
    ctx: BuildContext,
    content: str,
    at_only: bool,
    escape_quotes: bool,
    strict: bool,
    line: int,
) -> str:
    """Substitute like configure_file() and string(CONFIGURE) do."""

    def is_defined(name: str) -> bool:
        value = ctx.variables.get(name)
        return value is not None and value != UNDEFINED_VAR_SENTINEL and not is_off(value)

    def replace_cmakedefine(text: str) -> str:
        if match := _CMAKEDEFINE_RE.search(text):
            if not is_defined(match.group(2)):
                return f"/* #undef {match.group(2)} */"
            indentation = match.group(1)
            return text.replace(f"#{indentation}cmakedefine", f"#{indentation}define")
        if match := _CMAKEDEFINE01_RE.search(text):
            indentation = match.group(1)
            text = text.replace(f"#{indentation}cmakedefine01", f"#{indentation}define")
            return f"{text} {'1' if is_defined(match.group(2)) else '0'}"
        return text

    lines = []
    for text in content.splitlines(keepends=True):
        core = text.rstrip("\r\n")
        lines.append(replace_cmakedefine(core) + text[len(core) :])
    content = "".join(lines)

    # @VAR@ and ${VAR} are substituted in one pass, so substituted values aren't
    # scanned again. Unlike in arguments, a backslash doesn't escape "${".
    parts = re.split(r"@([A-Za-z0-9/_.+-]+)@", content)
    for i, part in enumerate(parts):
        if i % 2:
            value = ctx.variables.get(part)
            if value is None and strict and not ctx.in_bundled_module():
                ctx.print_warning(f"undefined variable referenced: {part}", line)
            if value is None or value == UNDEFINED_VAR_SENTINEL:
                value = ""
            parts[i] = value.replace('"', '\\"') if escape_quotes else value
        elif not at_only:
            parts[i] = ctx.expand_variables(
                part.replace("\\$", f"{LITERAL_BACKSLASH_MARKER}$"),
                strict,
                line,
                escape_quotes=escape_quotes,
            )
    return "".join(parts)


def handle_configure_file(
    ctx: BuildContext,
    cmd: Command,
    args: list[str],
    strict: bool,
) -> None:
    """Handle configure_file() command."""
    # configure_file(<input> <output> [COPYONLY] [@ONLY] [ESCAPE_QUOTES] [NEWLINE_STYLE ...])
    if len(args) < 2:
        if strict:
            ctx.print_error("configure_file requires input and output", cmd.line)
            sys.exit(1)
        return

    input_path = args[0]
    output_path = args[1]

    copyonly = "COPYONLY" in args[2:]
    at_only = "@ONLY" in args[2:]
    escape_quotes = "ESCAPE_QUOTES" in args[2:]
    # Permissions are never copied (NO_SOURCE_PERMISSIONS).
    ctx.check_unsupported_args(
        cmd,
        [
            arg
            for arg in args[2:]
            if arg in ("FILE_PERMISSIONS", "USE_SOURCE_PERMISSIONS", "NEWLINE_STYLE")
        ],
        strict,
    )

    src = Path(input_path)
    if not src.is_absolute():
        src = ctx.current_source_dir / src

    dst = Path(output_path)
    if not dst.is_absolute():
        current_binary_dir = Path(
            ctx.variables.get("CMAKE_CURRENT_BINARY_DIR", to_posix_path(ctx.build_dir))
        )
        dst = current_binary_dir / dst

    if not src.exists():
        if strict:
            ctx.print_error(f"configure_file input does not exist: {src}", cmd.line)
            sys.exit(1)
        return

    if copyonly:
        # Like CMake, copy the file as it is
        write_if_changed(dst, src.read_bytes())
        return
    content = src.read_text()
    # Like CMake, which configures the file line by line, end the last line
    if content and not content.endswith("\n"):
        content += "\n"
    content = configure_string(ctx, content, at_only, escape_quotes, strict, cmd.line)
    write_if_changed(dst, content)


def make_c_identifier(value: str) -> str:
    """Mirror CMake string(MAKE_C_IDENTIFIER)."""
    result = re.sub(r"[^a-zA-Z0-9_]", "_", value)
    if result and result[0].isdigit():
        result = "_" + result
    return result


_EXPORT_HEADER_TEMPLATE = """
#ifndef {include_guard_name}
#define {include_guard_name}

#ifdef {static_define}
#  define {export_macro_name}
#  define {no_export_macro_name}
#else
#  ifndef {export_macro_name}
#    ifdef {export_import_condition}
        /* We are building this library */
#      define {export_macro_name} {define_export}
#    else
        /* We are using this library */
#      define {export_macro_name} {define_import}
#    endif
#  endif

#  ifndef {no_export_macro_name}
#    define {no_export_macro_name} {define_no_export}
#  endif
#endif

#ifndef {deprecated_macro_name}
#  define {deprecated_macro_name} {define_deprecated}
#endif

#ifndef {deprecated_macro_name}_EXPORT
#  define {deprecated_macro_name}_EXPORT {export_macro_name} {deprecated_macro_name}
#endif

#ifndef {deprecated_macro_name}_NO_EXPORT
#  define {deprecated_macro_name}_NO_EXPORT {no_export_macro_name} {deprecated_macro_name}
#endif

/* NOLINTNEXTLINE(readability-avoid-unconditional-preprocessor-if) */
#if {define_no_deprecated} /* DEFINE_NO_DEPRECATED */
#  ifndef {no_deprecated_macro_name}
#    define {no_deprecated_macro_name}
#  endif
#endif
{custom_content}
#endif /* {include_guard_name} */
"""


def handle_generate_export_header(
    ctx: BuildContext,
    cmd: Command,
    args: list[str],
    strict: bool,
) -> None:
    """Handle generate_export_header() from the GenerateExportHeader module."""
    if not args:
        if strict:
            ctx.print_error("generate_export_header requires a target", cmd.line)
            sys.exit(1)
        return

    target_name = args[0]
    lib = ctx.get_library(target_name)
    if lib is None:
        if strict:
            ctx.print_error(
                f"generate_export_header given unknown target: {target_name}",
                cmd.line,
            )
            sys.exit(1)
        return

    if lib.lib_type not in ("STATIC", "SHARED", "OBJECT", "MODULE"):
        print(
            f"CMake Warning at {ctx.current_list_file}:{cmd.line} "
            f"(generate_export_header):\n"
            f"  This macro can only be used with libraries"
        )
        return

    options = {"DEFINE_NO_DEPRECATED"}
    one_value = {
        "PREFIX_NAME",
        "BASE_NAME",
        "EXPORT_MACRO_NAME",
        "EXPORT_FILE_NAME",
        "DEPRECATED_MACRO_NAME",
        "NO_EXPORT_MACRO_NAME",
        "STATIC_DEFINE",
        "NO_DEPRECATED_MACRO_NAME",
        "CUSTOM_CONTENT_FROM_VARIABLE",
        "INCLUDE_GUARD_NAME",
    }
    parsed: dict[str, str | bool] = {}
    i = 1
    while i < len(args):
        token = args[i]
        if token in options:
            parsed[token] = True
            i += 1
            continue
        if token in one_value:
            if i + 1 >= len(args):
                if strict:
                    ctx.print_error(
                        f"generate_export_header missing value for {token}",
                        cmd.line,
                    )
                    sys.exit(1)
                return
            parsed[token] = args[i + 1]
            i += 2
            continue
        if strict:
            ctx.print_error(
                f'Unknown keywords given to generate_export_header(): "{token}"',
                cmd.line,
            )
            sys.exit(1)
        return

    prefix_name = str(parsed.get("PREFIX_NAME", ""))
    base_name = str(parsed.get("BASE_NAME", target_name))
    base_upper = base_name.upper()
    base_lower = base_name.lower()

    export_macro_name = str(
        parsed.get("EXPORT_MACRO_NAME", f"{prefix_name}{base_upper}_EXPORT")
    )
    if "EXPORT_MACRO_NAME" in parsed:
        export_macro_name = f"{prefix_name}{export_macro_name}"
    export_macro_name = make_c_identifier(export_macro_name)

    no_export_macro_name = str(
        parsed.get("NO_EXPORT_MACRO_NAME", f"{prefix_name}{base_upper}_NO_EXPORT")
    )
    if "NO_EXPORT_MACRO_NAME" in parsed:
        no_export_macro_name = f"{prefix_name}{no_export_macro_name}"
    no_export_macro_name = make_c_identifier(no_export_macro_name)

    deprecated_macro_name = str(
        parsed.get("DEPRECATED_MACRO_NAME", f"{prefix_name}{base_upper}_DEPRECATED")
    )
    if "DEPRECATED_MACRO_NAME" in parsed:
        deprecated_macro_name = f"{prefix_name}{deprecated_macro_name}"
    deprecated_macro_name = make_c_identifier(deprecated_macro_name)

    static_define = str(
        parsed.get("STATIC_DEFINE", f"{prefix_name}{base_upper}_STATIC_DEFINE")
    )
    if "STATIC_DEFINE" in parsed:
        static_define = f"{prefix_name}{static_define}"
    static_define = make_c_identifier(static_define)

    no_deprecated_macro_name = str(
        parsed.get(
            "NO_DEPRECATED_MACRO_NAME", f"{prefix_name}{base_upper}_NO_DEPRECATED"
        )
    )
    if "NO_DEPRECATED_MACRO_NAME" in parsed:
        no_deprecated_macro_name = f"{prefix_name}{no_deprecated_macro_name}"
    no_deprecated_macro_name = make_c_identifier(no_deprecated_macro_name)

    include_guard_name = str(
        parsed.get("INCLUDE_GUARD_NAME", f"{export_macro_name}_H")
    )

    current_binary_dir = Path(
        ctx.variables.get("CMAKE_CURRENT_BINARY_DIR", to_posix_path(ctx.build_dir))
    )
    if "EXPORT_FILE_NAME" in parsed:
        export_file_name = Path(str(parsed["EXPORT_FILE_NAME"]))
        if not export_file_name.is_absolute():
            export_file_name = current_binary_dir / export_file_name
    else:
        export_file_name = current_binary_dir / f"{base_lower}_export.h"

    export_import_condition = lib.properties.get("DEFINE_SYMBOL", "")
    if not export_import_condition:
        export_import_condition = f"{target_name}_EXPORTS"
    export_import_condition = make_c_identifier(export_import_condition)

    define_export = ""
    define_import = ""
    define_no_export = ""
    define_deprecated = ""

    win32 = is_truthy(ctx.variables.get("WIN32", ""))
    cygwin = is_truthy(ctx.variables.get("CYGWIN", ""))

    if not win32:
        define_deprecated = "__attribute__ ((__deprecated__))"
    else:
        define_deprecated = "__declspec(deprecated)"

    if lib.lib_type != "STATIC":
        if win32 or cygwin:
            define_export = "__declspec(dllexport)"
            define_import = "__declspec(dllimport)"
        else:
            # Assume modern GCC/Clang hidden-visibility support (matches CMake
            # on Linux/macOS after CheckCompilerFlag succeeds).
            define_export = '__attribute__((visibility("default")))'
            define_import = '__attribute__((visibility("default")))'
            define_no_export = '__attribute__((visibility("hidden")))'

    custom_content = ""
    if "CUSTOM_CONTENT_FROM_VARIABLE" in parsed:
        var_name = str(parsed["CUSTOM_CONTENT_FROM_VARIABLE"])
        if var_name in ctx.variables:
            custom_content = ctx.variables[var_name]

    define_no_deprecated = "1" if parsed.get("DEFINE_NO_DEPRECATED") else "0"

    content = _EXPORT_HEADER_TEMPLATE.format(
        include_guard_name=include_guard_name,
        static_define=static_define,
        export_macro_name=export_macro_name,
        no_export_macro_name=no_export_macro_name,
        export_import_condition=export_import_condition,
        define_export=define_export,
        define_import=define_import,
        define_no_export=define_no_export,
        deprecated_macro_name=deprecated_macro_name,
        define_deprecated=define_deprecated,
        define_no_deprecated=define_no_deprecated,
        no_deprecated_macro_name=no_deprecated_macro_name,
        custom_content=custom_content,
    )

    write_if_changed(export_file_name, content)
