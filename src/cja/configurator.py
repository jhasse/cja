"""CMake command processor and build context population."""

import hashlib
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import typing
import urllib.request
from collections.abc import Callable
from contextlib import ExitStack, suppress
from pathlib import Path

from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    TextColumn,
    TimeRemainingColumn,
    TransferSpeedColumn,
)
from termcolor import colored

from . import git
from .build_context import (
    BUILTIN_MODULES_DIR,
    BuildContext,
    CustomCommand,
    CustomTarget,
    TrackedDict,
    find_matching_endwhile,
)
from .commands import (
    alias_rejected,
    check_lone_dash_d,
    check_target_command,
    handle_add_executable,
    handle_add_flex_bison_dependency,
    handle_add_library,
    handle_cmake_dependent_option,
    handle_cmake_language,
    handle_cmake_parse_arguments,
    handle_cmake_path,
    handle_configure_file,
    handle_file,
    handle_function,
    handle_generate_export_header,
    handle_get_directory_property,
    handle_get_filename_component,
    handle_get_property,
    handle_get_source_file_property,
    handle_get_test_property,
    handle_include_directories,
    handle_list,
    handle_macro,
    handle_math,
    handle_message,
    handle_option,
    handle_separate_arguments,
    handle_set,
    handle_set_directory_properties,
    handle_set_property,
    handle_set_target_properties,
    handle_set_tests_properties,
    handle_string,
    handle_target_compile_definitions,
    handle_target_compile_features,
    handle_target_compile_options,
    handle_target_include_directories,
    handle_target_link_directories,
    handle_target_link_libraries,
    handle_target_link_options,
    handle_target_precompile_headers,
    handle_target_sources,
    handle_unset,
    init_compiler_flag_cache_vars,
    init_project_cache_vars,
    macro_commands,
    source_file_key,
    source_file_scopes,
)
from .compilers import enable_compilers
from .config_utils import (
    _render_basic_package_version_file,
    _render_package_init_block,
    build_foreach_info,
    condition_holds,
    select_if_block,
)
from .feature_summary import (
    handle_add_feature_info,
    handle_feature_summary,
    handle_print_features,
    handle_set_feature_info,
    handle_set_package_info,
    handle_set_package_properties,
    include_feature_summary,
)
from .find_commands import (
    handle_find_file,
    handle_find_library,
    handle_find_path,
    handle_find_program,
)
from .find_package import (
    find_package_config_file,
    handle_builtin_find_package,
    handle_find_package_handle_standard_args,
    handle_pkg_get_variable,
    record_find_package_result,
    restore_find_request,
    save_find_request,
    setup_find_module_request,
    unsupported_find_package_args,
)
from .frame import Frame
from .install import parse_install
from .parser import Command, parse, unescape_argument
from .syntax import (
    FetchContentInfo,
    SourceFileProperties,
    Test,
)
from .targets import BuildEventCommand, ImportedTarget
from .utils import (
    UNDEFINED_VAR_SENTINEL,
    archive_filename_from_url,
    extract_archive,
    flatten_single_extracted_subdir,
    ipo_flag,
    is_cmake_absolute_path,
    is_truthy,
    link_option_args,
    make_relative,
    pie_link_flags,
    pie_link_options,
    position_independent_flags,
    split_flags,
    split_unquoted_list_args,
    status_marker,
    strip_generator_expressions,
    to_posix_path,
    write_if_changed,
)


class ReturnFromFunction(Exception):
    """Exception raised to exit early from a function."""


def _check_compile_flags(
    ctx: "BuildContext", language: str
) -> tuple[list[str], list[str]]:
    """What a configure check of ``language`` is compiled with besides the
    flags of its own, like in the project that try_compile() of CMake creates:
    CMAKE_<LANG>_FLAGS, which come first, and the flag for CMAKE_<LANG>_STANDARD,
    which comes after CMAKE_REQUIRED_FLAGS, followed by the one for
    CMAKE_POSITION_INDEPENDENT_CODE. The flags of a build type aren't passed
    there either. Objective-C(++) is compiled like C(++).
    """
    # It imports this module
    from .generator import default_std_flags

    lang = "CXX" if language in ("CXX", "OBJCXX") else "C"
    return (
        split_flags(ctx.variables.get(f"CMAKE_{lang}_FLAGS", "")),
        [
            *default_std_flags(ctx.variables, lang, ctx.cxx_compiler),
            *position_independent_flags(
                ctx.variables,
                ctx.variable_value("CMAKE_POSITION_INDEPENDENT_CODE"),
                ctx.variables.get("CMAKE_TRY_COMPILE_TARGET_TYPE", "")
                != "STATIC_LIBRARY",
            ),
        ],
    )


def _check_source_compiles(
    ctx: "BuildContext",
    code: str,
    language: str,
    fail_regexes: list[str],
    run: bool = False,
    outputs: list[str] | None = None,
) -> bool:
    """Compile (and, unless CMAKE_TRY_COMPILE_TARGET_TYPE is STATIC_LIBRARY,
    link) a snippet of source code, honoring the CMAKE_REQUIRED_* variables,
    CMAKE_<LANG>_FLAGS and CMAKE_<LANG>_STANDARD.
    With ``run``, the program is also run and has to exit with 0. What the
    compiler prints is added to ``outputs``.

    Mirrors the bits of CheckCSourceCompiles/CheckCXXSourceCompiles that real
    projects rely on (flags, defs, includes, libraries, link options and
    FAIL_REGEX).
    """
    import re
    import tempfile

    compiler = ctx.cxx_compiler if language in ("CXX", "OBJCXX") else ctx.c_compiler
    suffix = {"CXX": ".cpp", "OBJC": ".m", "OBJCXX": ".mm"}.get(language, ".c")

    def _as_list(name: str, split_words: bool = True) -> list[str]:
        raw = ctx.variables.get(name, "")
        if not raw:
            return []
        if not split_words:
            # Paths: shlex would eat the backslashes of Windows paths.
            return [part.strip() for part in raw.split(";") if part.strip()]
        # CMAKE_REQUIRED_* are CMake lists (";"-separated); flags may also use
        # spaces, which shlex handles.
        items: list[str] = []
        for part in raw.split(";"):
            part = part.strip()
            if part:
                items.extend(shlex.split(part))
        return items

    required_flags = _as_list("CMAKE_REQUIRED_FLAGS")
    required_defs = _as_list("CMAKE_REQUIRED_DEFINITIONS")
    required_includes = _as_list("CMAKE_REQUIRED_INCLUDES", split_words=False)
    required_link_options = link_option_args(
        [ctx.variables.get("CMAKE_REQUIRED_LINK_OPTIONS", "")], ctx.variables
    )
    required_libraries = _as_list("CMAKE_REQUIRED_LIBRARIES")
    # The compiler takes libraries as -lfoo or as file paths.
    # CMAKE_REQUIRED_LIBRARIES entries may be bare names ("dl", "m"), ".lib"
    # names (on Windows), file paths, or already-formed flags; translate the
    # first two while leaving the rest untouched.
    translated_libraries: list[str] = []
    imported_cflags: list[str] = []
    seen_imported: set[str] = set()
    while required_libraries:
        lib = required_libraries.pop(0)
        imported = ctx.imported_targets.get(lib)
        library = ctx.get_library(lib)
        if imported is not None:
            # An imported target stands for its usage requirements
            if lib not in seen_imported:
                seen_imported.add(lib)
                imported_cflags.extend(split_flags(imported.cflags))
                translated_libraries.extend(split_flags(imported.libs))
                required_libraries[:0] = imported.link_targets
        elif library is not None and library.imported:
            # The same of an imported library, and its file
            if library.name not in seen_imported:
                seen_imported.add(library.name)

                def _usage(values: list[str]) -> list[str]:
                    evaluated = [
                        strip_generator_expressions(
                            value, ctx.variables, compile_language=language
                        )
                        for value in values
                    ]
                    return [item for value in evaluated for item in value.split(";") if item]

                imported_cflags.extend(
                    f"-I{d}" for d in _usage(library.public_include_directories)
                )
                imported_cflags.extend(
                    f"-D{d}" for d in _usage(library.public_compile_definitions)
                )
                imported_cflags.extend(_usage(library.public_compile_options))
                linked = (
                    None
                    if library.lib_type in ("INTERFACE", "OBJECT")
                    else library.imported_file(ctx.variables.get("CMAKE_BUILD_TYPE", ""))
                )
                if linked:
                    translated_libraries.append(linked)
                required_libraries[:0] = _usage(library.public_link_libraries)
        elif lib.startswith("-") or "/" in lib or os.sep in lib:
            translated_libraries.append(lib)
        elif lib.lower().endswith(".lib") and Path(lib).name == lib:
            translated_libraries.append(f"-l{lib[:-4]}")
        elif Path(lib).exists() or lib.endswith((".a", ".so", ".dylib", ".o")):
            translated_libraries.append(lib)
        else:
            translated_libraries.append(f"-l{lib}")
    required_libraries = translated_libraries

    # STATIC_LIBRARY means "compile only" (no linking), matching CMake's
    # CMAKE_TRY_COMPILE_TARGET_TYPE handling.
    compile_only = not run and (
        ctx.variables.get("CMAKE_TRY_COMPILE_TARGET_TYPE", "") == "STATIC_LIBRARY"
    )

    tmpdir = Path(tempfile.mkdtemp())
    src_path = tmpdir / f"src{suffix}"
    src_path.write_text(code, encoding="utf-8")
    # .exe so that Windows can run it
    out_path = tmpdir / ("out.o" if compile_only else "out.exe")

    language_flags, std_flags = _check_compile_flags(ctx, language)
    cmd: list[str] = [compiler]
    cmd.extend(language_flags)
    cmd.extend(required_flags)
    cmd.extend(std_flags)
    cmd.extend(required_defs)
    cmd.extend(imported_cflags)
    for inc in required_includes:
        cmd.append(f"-I{inc}")
    if compile_only:
        cmd.append("-c")
    cmd.extend(["-o", str(out_path), str(src_path)])
    if not compile_only:
        cmd.extend(required_link_options)
        cmd.extend(
            pie_link_flags(
                ctx.variables,
                "CXX" if language in ("CXX", "OBJCXX") else "C",
                ctx.variables.get("CMAKE_POSITION_INDEPENDENT_CODE"),
            )
        )
        cmd.extend(required_libraries)

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except OSError as e:
        shutil.rmtree(tmpdir, ignore_errors=True)
        if outputs is not None:
            outputs.append(str(e))
        return False

    output = (result.stdout or "") + (result.stderr or "")
    if outputs is not None:
        outputs.append(output)

    success = result.returncode == 0
    if success and fail_regexes:
        for pattern in fail_regexes:
            try:
                if re.search(pattern, output):
                    success = False
                    break
            except re.error:
                continue
    if success and run:
        try:
            ran = subprocess.run([out_path], capture_output=True, check=False)
            success = ran.returncode == 0
        except OSError:
            success = False
    shutil.rmtree(tmpdir, ignore_errors=True)
    return success


# Output of compilers that ignored a flag (CMakeCheckCompilerFlagCommonPatterns)
_CHECK_FLAG_FAIL_REGEXES = (
    r"[Uu]nrecogni[sz]ed [^\n]*option",
    r"switch [^\n]* is no longer supported",
    r"unknown [^\n]*option",
    r"optimization flag [^\n]* not supported",
    r"unknown argument ignored",
    r"ignoring unknown option",
    r"warning D9002",
    r"option[^\n]*not supported",
    r"invalid argument [^\n]*option",
    r"ignoring option [^\n]*argument required",
    r"ignoring option [^\n]*argument is of wrong type",
    r"[Uu]nknown option",
    r"[Ww]arning: [Oo]ption",
    r"command option [^\n]* is not recognized",
    r"command option [^\n]* contains an incorrect subargument",
    r"Option [^\n]* is not recognized.  Option will be ignored.",
    r"not supported in this configuration. ignored",
    r"File with unknown suffix passed to linker",
    r"[Uu]nknown switch",
    r"WARNING: unknown flag:",
    r"Incorrect command line option:",
    r"Warning: illegal option",
    r"[Ww]arning: Invalid suboption",
    r"An invalid option [^\n]* appears on the command line",
    r"WARNING: invalid compiler option",
)


def _check_linker_flag(
    ctx: "BuildContext",
    language: str,
    flag: str,
    outputs: list[str] | None = None,
) -> bool:
    """Link a program with ``flag``, like check_linker_flag() of CMake. What
    the compiler prints is added to ``outputs``."""
    if language == "CXX":
        code = "int main() { return 0; }"
        language_regex = r"C\+\+"
    else:
        code = "int main(void) { return 0; }"
        language_regex = "C"
    fail_regexes = [
        "command[ -]line option [^\n]* is valid for [^\n]* but not for "
        + language_regex,
        rf"-Werror=[^\n]* argument [^\n]* is not valid for {language_regex}",
        *_CHECK_FLAG_FAIL_REGEXES,
    ]
    for item in flag.split(";"):
        fail_regexes.append(rf"warning: [^\n]*{re.escape(item)}[^\n]* ignored")
    # The flag replaces the link options, and messages are in English to match.
    saved_options = ctx.variables.get("CMAKE_REQUIRED_LINK_OPTIONS")
    ctx.variables["CMAKE_REQUIRED_LINK_OPTIONS"] = flag
    saved_locale = {
        name: os.environ.get(name) for name in ("LC_ALL", "LC_MESSAGES", "LANG")
    }
    os.environ.update(dict.fromkeys(saved_locale, "C"))
    try:
        return _check_source_compiles(
            ctx, code, language, fail_regexes, outputs=outputs
        )
    finally:
        if saved_options is None:
            ctx.variables.pop("CMAKE_REQUIRED_LINK_OPTIONS", None)
        else:
            ctx.variables["CMAKE_REQUIRED_LINK_OPTIONS"] = saved_options
        for name, value in saved_locale.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def _handle_check_pie_supported(
    ctx: "BuildContext", cmd: Command, args: list[str], strict: bool
) -> None:
    """Handle check_pie_supported([OUTPUT_VARIABLE <var>] [LANGUAGES <lang>...]).

    Like in CMake, the results are the cache entries that make the generator
    link executables like their POSITION_INDEPENDENT_CODE says.
    """
    output_variable = ""
    languages: list[str] = []
    unsupported: list[str] = []
    keyword = ""
    for arg in args:
        if arg in ("OUTPUT_VARIABLE", "LANGUAGES"):
            keyword = arg
        elif keyword == "OUTPUT_VARIABLE":
            output_variable = arg
            keyword = ""
        elif keyword == "LANGUAGES" and arg in ("C", "CXX", "OBJC", "OBJCXX"):
            languages.append(arg)
        else:
            unsupported.append(arg)
    ctx.check_unsupported_args(cmd, unsupported, strict)

    messages: list[str] = []
    for language in languages or ("C", "CXX"):
        if not pie_link_options(ctx.variables, language, True):
            ctx.set_cache(f"CMAKE_{language}_LINK_PIE_SUPPORTED", "NO")
            ctx.set_cache(f"CMAKE_{language}_LINK_NO_PIE_SUPPORTED", "NO")
            messages.append(
                f"PIE and NO_PIE are not supported by linker for {language}\n"
            )
            continue
        for mode in ("PIE", "NO_PIE"):
            result_variable = f"CMAKE_{language}_LINK_{mode}_SUPPORTED"
            if result_variable in ctx.variables:
                continue
            options = pie_link_options(ctx.variables, language, mode == "PIE")
            outputs: list[str] = []
            # In a scope of its own: the check isn't about what the project has
            # chosen with these variables.
            saved_variables = ctx.variables
            ctx.variables = saved_variables.copy()
            try:
                ctx.variables.pop("CMAKE_POSITION_INDEPENDENT_CODE", None)
                ctx.variables["CMAKE_REQUIRED_FLAGS"] = (
                    "-fPIE" if mode == "PIE" else ""
                )
                supported = _check_linker_flag(
                    ctx, language, ";".join(options), outputs
                )
            finally:
                ctx.variables = saved_variables
            ctx.set_cache(result_variable, "1" if supported else "")
            if not supported:
                messages.append(f"{mode} ({language}): {''.join(outputs)}\n")
    if output_variable:
        ctx.variables[output_variable] = "".join(messages)


def _parse_source_check_args(args: list[str]) -> tuple[str, str, list[str]]:
    """Parse check_<lang>_source_compiles(<code> <var> [FAIL_REGEX <re>...])."""
    code = args[0]
    result_var = args[1]
    fail_regexes: list[str] = []
    i = 2
    while i < len(args):
        if args[i] == "FAIL_REGEX":
            i += 1
            while i < len(args) and args[i] not in ("SRC_EXT",):
                # FAIL_REGEX may be a single ";"-separated list or several args.
                fail_regexes.extend(p for p in args[i].split(";") if p)
                i += 1
            continue
        i += 1
    return code, result_var, fail_regexes


def _custom_command_working_directory(
    ctx: BuildContext, working_directory: str | None
) -> str:
    """The directory that the commands of add_custom_command() and
    add_custom_target() run in.

    Like in CMake, that's the current binary directory, which a relative
    WORKING_DIRECTORY is about, too.
    """
    binary_dir = ctx.variables.get(
        "CMAKE_CURRENT_BINARY_DIR", to_posix_path(ctx.build_dir)
    )
    if not working_directory:
        return binary_dir
    if working_directory.startswith("$") or is_cmake_absolute_path(working_directory):
        # Absolute, or a generator expression or $builddir that stands for it
        return working_directory
    return to_posix_path(Path(binary_dir) / working_directory)


def _build_event_target_error(ctx: BuildContext, name: str) -> str | None:
    """Why add_custom_command(TARGET <name> ...) can't add to that target, if
    it can't, like CMake says."""
    lib = ctx.get_library(name)
    target = lib or ctx.get_executable(name) or ctx.get_custom_target(name)
    if (target is None and name in ctx.imported_targets) or (
        lib is not None and is_truthy(lib.properties.get("IMPORTED", ""))
    ):
        return f"TARGET '{name}' is IMPORTED and does not build here."
    if target is None:
        return f"No TARGET '{name}' has been created in this directory."
    if lib is not None and lib.lib_type in ("INTERFACE", "OBJECT"):
        return (
            f'Target "{name}" is an {lib.lib_type} library that may not have'
            " PRE_BUILD, PRE_LINK, or POST_BUILD commands."
        )
    if target.source_dir is not None and os.path.normpath(
        target.source_dir
    ) != os.path.normpath(ctx.current_source_dir):
        return f"TARGET '{name}' was not created in this directory."
    return None


def _add_custom_command_target(
    ctx: BuildContext, cmd: Command, args: list[str], strict: bool
) -> None:
    """Handle add_custom_command(TARGET <name> POST_BUILD|PRE_BUILD|PRE_LINK ...)."""
    if len(args) < 3:
        return
    acc_target_name = args[1]
    target_error = _build_event_target_error(ctx, acc_target_name)
    if target_error is not None:
        if strict:
            ctx.print_error(target_error, cmd.line)
            sys.exit(1)
        ctx.print_warning(target_error, cmd.line)
        return
    acc_when = args[2]  # POST_BUILD, PRE_BUILD, or PRE_LINK
    acc_commands: list[list[str]] = []
    acc_byproducts: list[str] = []
    acc_working_directory: str | None = None
    acc_verbatim = False
    acc_section: str | None = None
    acc_unsupported: list[str] = []
    acc_expand_lists = False
    for acc_arg in args[3:]:
        if acc_arg in ("COMMAND",):
            acc_section = acc_arg
            acc_commands.append([])
        elif acc_arg in ("VERBATIM", "USES_TERMINAL"):
            acc_verbatim = acc_verbatim or acc_arg == "VERBATIM"
            acc_section = None
        elif acc_arg == "COMMAND_EXPAND_LISTS":
            acc_expand_lists = True
            acc_section = None
        elif acc_arg in (
            "COMMENT",
            "WORKING_DIRECTORY",
            "BYPRODUCTS",
            "JOB_POOL",
            "JOB_SERVER_AWARE",
        ):
            # Only COMMENT, JOB_POOL and JOB_SERVER_AWARE are harmless to drop.
            acc_section = acc_arg
        elif acc_arg == "ARGS":
            # Legacy CMake keyword; ignored.
            pass
        else:
            expanded_acc = acc_arg
            if acc_section == "COMMAND" and acc_commands:
                acc_commands[-1].append(expanded_acc)
            elif acc_section == "BYPRODUCTS" and expanded_acc:
                acc_byproducts.extend(ctx.custom_command_outputs(expanded_acc))
            elif acc_section == "WORKING_DIRECTORY" and expanded_acc:
                acc_working_directory = expanded_acc
    if acc_expand_lists and any(
        ";" in a for c in acc_commands for a in c
    ):
        acc_unsupported.append("COMMAND_EXPAND_LISTS")
    acc_target_exe = ctx.get_executable(acc_target_name)
    acc_target_lib = ctx.get_library(acc_target_name)
    acc_target_obj = acc_target_exe or acc_target_lib
    acc_custom_target = ctx.get_custom_target(acc_target_name)
    # The POST_BUILD steps of libraries aren't generated.
    known_when = acc_when in ("PRE_BUILD", "PRE_LINK", "POST_BUILD")
    if acc_commands and (
        not known_when or (acc_when == "POST_BUILD" and acc_target_lib is not None)
    ):
        acc_unsupported.append(acc_when)
    ctx.check_unsupported_args(cmd, acc_unsupported, strict)
    if (
        acc_commands
        and known_when
        and (acc_target_obj is not None or acc_custom_target is not None)
    ):
        working_directory = _custom_command_working_directory(
            ctx, acc_working_directory
        )
        build_event_commands = [
            BuildEventCommand(command, working_directory, acc_verbatim)
            for command in acc_commands
        ]
        if acc_custom_target is not None:
            # Like in CMake, PRE_LINK isn't for custom targets: it's ignored.
            if acc_when == "PRE_BUILD":
                acc_custom_target.pre_build_commands.extend(build_event_commands)
            elif acc_when == "POST_BUILD":
                acc_custom_target.post_build_commands.extend(build_event_commands)
            if acc_when != "PRE_LINK":
                acc_custom_target.byproducts.extend(acc_byproducts)
        elif acc_target_obj is not None and acc_when == "POST_BUILD":
            acc_target_obj.post_build_commands.extend(build_event_commands)
            if acc_target_exe is not None:
                acc_target_exe.post_build_byproducts.extend(acc_byproducts)
        elif acc_target_obj is not None:
            # On other generators than Visual Studio's, PRE_BUILD is the same
            # as PRE_LINK in CMake.
            if acc_when == "PRE_BUILD":
                acc_target_obj.pre_build_commands.extend(build_event_commands)
            else:
                acc_target_obj.pre_link_commands.extend(build_event_commands)
            acc_target_obj.pre_link_byproducts.extend(acc_byproducts)


def _append_custom_command(
    ctx: BuildContext,
    cmd: Command,
    outputs: list[str],
    commands: list[list[str]],
    depends: list[str],
    strict: bool,
) -> None:
    """Handle add_custom_command(OUTPUT ... APPEND).

    Like in CMake, only the COMMANDs and DEPENDS are added, to the command that
    has the first one of the outputs.
    """
    if not outputs:
        return
    for custom_command in ctx.custom_commands:
        if outputs[0] in custom_command.outputs:
            custom_command.commands.extend(commands)
            custom_command.depends.extend(
                d for d in depends if d not in custom_command.depends
            )
            return
    message = (
        f'add_custom_command given APPEND option with output "{outputs[0]}" '
        "which is not already a custom command output."
    )
    if strict:
        ctx.print_error(message, cmd.line)
        sys.exit(1)
    ctx.print_warning(message, cmd.line)


# The keywords of try_compile()'s signatures.
_TRY_COMPILE_KEYWORDS = frozenset(
    {
        "SOURCES",
        "OUTPUT_VARIABLE",
        "CMAKE_FLAGS",
        "COMPILE_DEFINITIONS",
        "LINK_LIBRARIES",
        "COPY_FILE",
        "COPY_FILE_ERROR",
        "LINK_OPTIONS",
        "LINKER_LANGUAGE",
        "PROJECT",
        "SOURCE_DIR",
        "BINARY_DIR",
        "TARGET",
        "SOURCE_FROM_CONTENT",
        "SOURCE_FROM_VAR",
        "SOURCE_FROM_FILE",
        "NO_CACHE",
        "NO_LOG",
        "LOG_DESCRIPTION",
        "C_STANDARD",
        "C_STANDARD_REQUIRED",
        "C_EXTENSIONS",
        "CXX_STANDARD",
        "CXX_STANDARD_REQUIRED",
        "CXX_EXTENSIONS",
        "OBJC_STANDARD",
        "OBJC_STANDARD_REQUIRED",
        "OBJC_EXTENSIONS",
        "OBJCXX_STANDARD",
        "OBJCXX_STANDARD_REQUIRED",
        "OBJCXX_EXTENSIONS",
        "CUDA_STANDARD",
        "CUDA_STANDARD_REQUIRED",
        "CUDA_EXTENSIONS",
        "HIP_STANDARD",
        "HIP_STANDARD_REQUIRED",
        "HIP_EXTENSIONS",
    }
)


def _parse_try_compile_args(
    ctx: BuildContext, args: list[str]
) -> tuple[Path, list[str], str, list[str]]:
    """Parse try_compile().

    Returns ``(bindir, sources, output_var, unsupported)``.
    """
    # CMake 3.25 made the binary directory optional.
    if args[1] in _TRY_COMPILE_KEYWORDS:
        bindir = ctx.build_dir / "CMakeFiles" / "CMakeScratch"
        i = 1
    else:
        bindir = Path(args[1])
        if not bindir.is_absolute():
            bindir = ctx.current_source_dir / bindir
        i = 2
    bindir.mkdir(parents=True, exist_ok=True)

    sources: list[str] = []
    output_var = ""
    try_unsupported: list[str] = []
    if i < len(args) and args[i] not in _TRY_COMPILE_KEYWORDS:
        src_or_dir = Path(args[i])
        if not src_or_dir.is_absolute():
            src_or_dir = ctx.current_source_dir / src_or_dir
        if src_or_dir.is_dir():
            # try_compile(<result> <bindir> <srcdir> <projectName> ...)
            try_unsupported.append("PROJECT")
        else:
            # try_compile(<result> <bindir> <srcfile> ...)
            sources.append(args[i])
            i += 1
    while i < len(args):
        token = args[i]
        if token == "SOURCES":
            i += 1
            while i < len(args) and args[i] not in _TRY_COMPILE_KEYWORDS:
                sources.append(args[i])
                i += 1
            continue
        if token == "OUTPUT_VARIABLE" and i + 1 < len(args):
            output_var = args[i + 1]
            i += 2
            continue
        if token in _TRY_COMPILE_KEYWORDS and token not in (
            "NO_CACHE",
            "NO_LOG",
            "LOG_DESCRIPTION",
        ):
            try_unsupported.append(token)
        i += 1
    return bindir, sources, output_var, try_unsupported


# FetchContent_Declare() options that change what is populated but aren't
# implemented. Options that only affect logging or updates are accepted.
_UNSUPPORTED_FETCHCONTENT_OPTIONS = frozenset(
    {
        "SOURCE_SUBDIR",
        "DOWNLOAD_COMMAND",
        "PATCH_COMMAND",
        "UPDATE_COMMAND",
        "FIND_PACKAGE_ARGS",
        "OVERRIDE_FIND_PACKAGE",
        "DOWNLOAD_NO_EXTRACT",
        "DOWNLOAD_NAME",
        "SVN_REPOSITORY",
        "HG_REPOSITORY",
        "CVS_REPOSITORY",
    }
)


def _fetchcontent_values(args: list[str], keyword: str) -> list[str]:
    """Return the values of a FetchContent_Declare() option, empty ones included."""
    values: list[str] = []
    for value in args[args.index(keyword) + 1 :]:
        if re.fullmatch(r"[A-Z][A-Z0-9_]*", value):
            break
        values.append(value)
    return values


def _unsupported_fetchcontent_args(args: list[str]) -> list[str]:
    """Return the FetchContent_Declare() options cja would ignore."""
    unsupported = [arg for arg in args if arg in _UNSUPPORTED_FETCHCONTENT_OPTIONS]
    # Only the first URL is tried.
    if "URL" in args and len(list(filter(None, _fetchcontent_values(args, "URL")))) > 1:
        unsupported.append("URL")
    return unsupported


def _run_pipeline(
    commands: list[list[str]],
    cwd: str | None,
    stdout: int | typing.IO[bytes] | None,
    stderr: int | typing.IO[bytes] | None,
) -> tuple[list[int | None], str, str]:
    """Run commands connected by pipes, like execute_process().

    Returns the exit code of each command (None if it couldn't be started),
    the output of the last command and the errors of all commands.
    """
    procs: list[subprocess.Popen[str] | None] = []
    with tempfile.TemporaryFile("w+") as error_file:
        # Output of the previous command
        pipe: typing.IO[str] | None = None
        for idx, argv in enumerate(commands):
            is_last = idx == len(commands) - 1
            proc: subprocess.Popen[str] | None = None
            if argv:
                try:
                    proc = subprocess.Popen(
                        argv,
                        stdin=pipe if pipe or idx == 0 else subprocess.DEVNULL,
                        stdout=stdout if is_last else subprocess.PIPE,
                        stderr=error_file if stderr == subprocess.PIPE else stderr,
                        text=True,
                        cwd=cwd,
                    )
                except OSError:
                    # FileNotFoundError covers the usual missing-executable
                    # case on POSIX. On Windows, an invalid executable path
                    # can also surface as a generic OSError (e.g. WinError 87).
                    pass
            if pipe:
                # Only the command started above reads it now.
                pipe.close()
            pipe = proc.stdout if proc and not is_last else None
            procs.append(proc)

        output = ""
        last = procs[-1]
        if last is not None:
            output = last.communicate()[0] or ""
        returncodes = [proc.wait() if proc else None for proc in procs]
        error_file.seek(0)
        return returncodes, output, error_file.read()


def _run_redirected_pipeline(
    ctx: BuildContext,
    cmd: Command,
    commands: list[list[str]],
    cwd: str | None,
    stdout: int | None,
    stderr: int | None,
    redirections: dict[str, str],
) -> tuple[list[int | None], str, str]:
    """Run commands like _run_pipeline(), with the OUTPUT_FILE and ERROR_FILE
    of execute_process() among the redirections.

    Like in CMake, the files are relative to the working directory, and both
    can be the same one.
    """
    files: dict[str, typing.IO[bytes]] = {}
    with ExitStack() as opened_files:
        try:
            for name in redirections.values():
                if name not in files:
                    files[name] = opened_files.enter_context(
                        open(Path(cwd or ".") / name, "wb")
                    )
        except OSError as e:
            ctx.print_error(
                f"execute_process could not open {e.filename}: {e.strerror}", cmd.line
            )
            raise SystemExit(1) from None
        return _run_pipeline(
            [ctx.expand_cja_command(command) for command in commands],
            cwd,
            files.get(redirections.get("OUTPUT_FILE", ""), stdout),
            files.get(redirections.get("ERROR_FILE", ""), stderr),
        )


def process_commands(
    commands: list[Command],
    ctx: BuildContext,
    trace: bool = False,
    strict: bool = False,
    directory: bool = False,
) -> None:
    """Process CMake commands and populate the build context.

    With directory, the commands are the top-level CMakeLists.txt.
    """
    ctx.variables["CMAKE_VERSION"] = "3.28.0"
    stack: list[Frame] = [Frame(commands=commands, pc=0, kind="commands")]
    if directory:
        stack[0].kind = "directory"
        stack[0].directory = ctx.enter_directory(ctx.current_source_dir, ctx.build_dir)

    # State saved/restored by cmake_push_check_state()/cmake_pop_check_state().
    check_state_vars = (
        "CMAKE_REQUIRED_FLAGS",
        "CMAKE_REQUIRED_DEFINITIONS",
        "CMAKE_REQUIRED_LINK_OPTIONS",
        "CMAKE_REQUIRED_LIBRARIES",
        "CMAKE_REQUIRED_INCLUDES",
        "CMAKE_REQUIRED_LINK_DIRECTORIES",
        "CMAKE_REQUIRED_QUIET",
        "CMAKE_EXTRA_INCLUDE_FILES",
    )
    check_state_stack: list[dict[str, str]] = []

    while stack:
        frame = stack[-1]
        if frame.kind == "foreach":
            if frame.foreach_index >= len(frame.foreach_items):
                if frame.on_exit:
                    frame.on_exit()
                stack.pop()
                continue
            values = frame.foreach_items[frame.foreach_index]
            for loop_var, value in zip(frame.foreach_loop_vars, values, strict=True):
                if value is None:
                    # Like in CMake, a variable of ZIP_LISTS whose list has
                    # no more elements isn't defined.
                    ctx.unset_variable(loop_var)
                else:
                    ctx.variables[loop_var] = value
            frame.foreach_index += 1
            stack.append(Frame(commands=frame.foreach_body, pc=0, kind="commands"))
            continue
        if frame.kind == "while":
            assert frame.while_command is not None
            if not condition_holds(ctx, frame.while_command, strict):
                stack.pop()
                continue
            stack.append(Frame(commands=frame.while_body, pc=0, kind="commands"))
            continue
        if frame.kind == "fetchcontent":
            if frame.fetchcontent_index >= len(frame.fetchcontent_names):
                if frame.on_exit:
                    frame.on_exit()
                stack.pop()
                continue
            name = frame.fetchcontent_names[frame.fetchcontent_index]
            frame.fetchcontent_index += 1
            info = ctx.fetched_content.get(name.lower())
            if not info:
                if strict:
                    cmd_line = (
                        frame.fetchcontent_cmd.line if frame.fetchcontent_cmd else 0
                    )
                    ctx.print_error(
                        f"FetchContent_MakeAvailable called for undeclared content: {name}",
                        cmd_line,
                    )
                    sys.exit(1)
                continue

            fetch_cmd_line = (
                frame.fetchcontent_cmd.line if frame.fetchcontent_cmd else 0
            )

            url = None
            url_hash = None
            url_md5 = None
            extract_timestamp = None
            git_repo = None
            git_tag = None
            git_shallow = False
            git_submodules_recurse = True
            declared_source_dir: str | None = None
            declared_binary_dir: str | None = None
            src_dir: Path | None = None
            arg_idx = 0
            while arg_idx < len(info.args):
                key = info.args[arg_idx]
                if arg_idx + 1 < len(info.args) and key in (
                    "URL",
                    "URL_HASH",
                    "URL_MD5",
                    "DOWNLOAD_EXTRACT_TIMESTAMP",
                    "GIT_REPOSITORY",
                    "GIT_TAG",
                    "GIT_SHALLOW",
                    "GIT_SUBMODULES_RECURSE",
                    "SOURCE_DIR",
                    "BINARY_DIR",
                ):
                    val = info.args[arg_idx + 1]
                    arg_idx += 2
                    if key == "URL":
                        url = val
                    elif key == "URL_HASH":
                        url_hash = val
                    elif key == "URL_MD5":
                        url_md5 = val
                    elif key == "DOWNLOAD_EXTRACT_TIMESTAMP":
                        extract_timestamp = val
                    elif key == "GIT_REPOSITORY":
                        git_repo = val
                    elif key == "GIT_TAG":
                        git_tag = val
                    elif key == "GIT_SHALLOW":
                        git_shallow = is_truthy(val)
                    elif key == "GIT_SUBMODULES_RECURSE":
                        git_submodules_recurse = is_truthy(val)
                    elif key == "SOURCE_DIR":
                        declared_source_dir = val
                    else:
                        declared_binary_dir = val
                else:
                    arg_idx += 1
            fc_exclude_from_all = "EXCLUDE_FROM_ALL" in info.args
            fc_system = "SYSTEM" in info.args
            git_submodules: list[str] | None = None
            if "GIT_SUBMODULES" in info.args:
                listed = _fetchcontent_values(info.args, "GIT_SUBMODULES")
                # Like in CMake, only an empty value disables the submodules;
                # without any value it's as if GIT_SUBMODULES wasn't given.
                if listed:
                    git_submodules = [path for path in listed if path]

            def resolve_fetch_path(path: str) -> Path:
                # FetchContent_Declare() got it with its variables expanded.
                resolved = Path(path)
                if not resolved.is_absolute():
                    base = Path(
                        ctx.variables.get(
                            "CMAKE_CURRENT_BINARY_DIR", to_posix_path(ctx.build_dir)
                        )
                    )
                    resolved = (base / resolved).resolve()
                return resolved.resolve()

            binary_dir = (
                resolve_fetch_path(declared_binary_dir)
                if declared_binary_dir
                else ctx.build_dir / "_deps" / f"{name.lower()}-build"
            )

            def fetch_source_needs_populate(directory: Path) -> bool:
                if not directory.exists():
                    return True
                if any(directory.iterdir()):
                    return False
                # Empty dirs are left behind when a previous download skipped
                # extraction (e.g. SourceForge ``…/archive.tar.xz/download``).
                directory.rmdir()
                return True

            if url:
                if declared_source_dir:
                    src_dir = resolve_fetch_path(declared_source_dir)
                    deps_dir = src_dir.parent
                else:
                    deps_dir = ctx.build_dir / "_deps"
                    src_dir = deps_dir / f"{name.lower()}-src"
                deps_dir.mkdir(parents=True, exist_ok=True)

                # SOURCE_DIR may be a shared cache and isn't ours to delete.
                # Track the download and extraction options cja supports.
                download_info = "".join(
                    f"{key} {';'.join(_fetchcontent_values(info.args, key))}\n"
                    for key in ("URL", "URL_HASH", "URL_MD5")
                    if key in info.args
                )
                if extract_timestamp is not None:
                    download_info += f"DOWNLOAD_EXTRACT_TIMESTAMP {extract_timestamp}\n"
                info_file = deps_dir / f"{src_dir.name}.download-info"
                is_stale = (
                    not declared_source_dir
                    and src_dir.exists()
                    and (
                        not info_file.exists()
                        or info_file.read_text(encoding="utf-8") != download_info
                    )
                )

                if fetch_source_needs_populate(src_dir) or is_stale:
                    print(f"Downloading {name} from {url}")
                    archive_name = archive_filename_from_url(url) or Path(url).name
                    if not archive_name or archive_name in (".", "/", "download"):
                        archive_name = f"{name.lower()}-download"
                    download_file = deps_dir / archive_name

                    with Progress(
                        TextColumn("[bold blue]{task.description}"),
                        BarColumn(),
                        DownloadColumn(),
                        TransferSpeedColumn(),
                        "•",
                        TimeRemainingColumn(),
                        transient=True,
                    ) as progress:
                        task_id = progress.add_task(description="", total=None)

                        with urllib.request.urlopen(url) as response:
                            total_size = response.info().get("Content-Length")
                            if total_size:
                                progress.update(task_id, total=int(total_size))

                            with open(download_file, "wb") as f:
                                while True:
                                    chunk = response.read(16384)
                                    if not chunk:
                                        break
                                    f.write(chunk)
                                    progress.update(task_id, advance=len(chunk))

                    expected_hashes = [url_hash.split("=")] if url_hash else []
                    if url_md5:
                        expected_hashes.append(["MD5", url_md5])
                    for algo, expected in expected_hashes:
                        h = hashlib.new(algo.lower())
                        h.update(download_file.read_bytes())
                        actual = h.hexdigest()
                        if actual.lower() != expected.lower():
                            raise RuntimeError(
                                f"Hash mismatch for {url}: expected {expected}, got {actual}"
                            )

                    if is_stale and src_dir.exists():
                        shutil.rmtree(src_dir)
                    src_dir.mkdir(parents=True, exist_ok=True)
                    try:
                        extract_archive(
                            download_file,
                            src_dir,
                            preserve_timestamps=is_truthy(extract_timestamp or ""),
                        )
                        flatten_single_extracted_subdir(src_dir)
                    except Exception:
                        # Don't leave an empty source dir that blocks retries.
                        with suppress(OSError):
                            if src_dir.exists() and not any(src_dir.iterdir()):
                                src_dir.rmdir()
                        raise
                    if not any(src_dir.iterdir()):
                        with suppress(OSError):
                            src_dir.rmdir()
                        raise RuntimeError(
                            f"Extracted archive for {name} from {url} into an empty directory"
                        )
                    if not declared_source_dir:
                        info_file.write_text(download_info, encoding="utf-8")
            elif git_repo:
                if declared_source_dir:
                    src_dir = resolve_fetch_path(declared_source_dir)
                    deps_dir = src_dir.parent
                else:
                    deps_dir = ctx.build_dir / "_deps"
                    src_dir = deps_dir / f"{name.lower()}-src"
                deps_dir.mkdir(parents=True, exist_ok=True)

                if fetch_source_needs_populate(src_dir):
                    print(f"Cloning {name} from {git_repo}")
                    try:
                        git.clone(git_repo, src_dir, git_tag, git_shallow)
                        git.update_submodules(
                            src_dir, git_submodules, git_submodules_recurse
                        )
                    except FileNotFoundError:
                        if strict:
                            ctx.print_error(
                                "git is required for FetchContent GIT_REPOSITORY",
                                fetch_cmd_line,
                            )
                            sys.exit(1)
                    except subprocess.CalledProcessError:
                        if strict:
                            ctx.print_error(
                                f"git clone failed for {git_repo}", fetch_cmd_line
                            )
                            sys.exit(1)
                elif git_tag:
                    try:
                        git.checkout(
                            src_dir, git_tag, f"Fetching {name} from {git_repo}"
                        )
                        git.update_submodules(
                            src_dir, git_submodules, git_submodules_recurse
                        )
                    except (FileNotFoundError, subprocess.CalledProcessError):
                        if strict:
                            ctx.print_error(
                                f"git checkout failed for {git_repo} ({git_tag})",
                                fetch_cmd_line,
                            )
                            sys.exit(1)
            elif declared_source_dir:
                src_dir = resolve_fetch_path(declared_source_dir)
                if not src_dir.is_dir() or not any(src_dir.iterdir()):
                    # CMake doesn't go on without the sources either.
                    message = (
                        f"No download info given for '{name}' and its source "
                        f"directory: {to_posix_path(src_dir)} is not an existing "
                        "non-empty directory."
                    )
                    if strict:
                        ctx.print_error(message, fetch_cmd_line)
                        sys.exit(1)
                    ctx.print_warning(message, fetch_cmd_line)
                    src_dir = None

            if src_dir is not None and (url or git_repo or declared_source_dir):
                actual_src_dir = src_dir
                contents = [p for p in src_dir.iterdir() if not p.name.startswith(".")]
                if len(contents) == 1 and contents[0].is_dir():
                    actual_src_dir = contents[0]

                ctx.variables[f"{name.lower()}_SOURCE_DIR"] = to_posix_path(actual_src_dir)
                ctx.variables[f"{name.lower()}_BINARY_DIR"] = to_posix_path(binary_dir)
                ctx.variables[f"{name.lower()}_POPULATED"] = "TRUE"

                if frame.fetchcontent_make_available:
                    sub_cmakelists = actual_src_dir / "CMakeLists.txt"
                    if sub_cmakelists.exists():
                        from .parser import parse_file

                        ctx.record_cmake_file(sub_cmakelists)
                        sub_commands = parse_file(sub_cmakelists)

                        saved_current_source_dir = ctx.current_source_dir
                        saved_current_list_file = ctx.current_list_file
                        saved_parent_directory = ctx.parent_directory
                        saved_binary_dir = ctx.variables.get(
                            "CMAKE_CURRENT_BINARY_DIR", to_posix_path(ctx.build_dir)
                        )
                        saved_vars = ctx.variables.copy()
                        saved_parent_scope_vars = ctx.parent_scope_vars
                        ctx.parent_scope_vars = {}
                        ctx.directory_depth += 1

                        fc_binary_dir = binary_dir
                        fc_binary_dir.mkdir(parents=True, exist_ok=True)

                        ctx.add_subdirectory(
                            actual_src_dir,
                            saved_current_source_dir,
                            fc_exclude_from_all,
                            fc_system,
                        )
                        ctx.current_source_dir = actual_src_dir
                        ctx.current_list_file = sub_cmakelists
                        ctx.parent_directory = str(saved_current_source_dir)
                        ctx.variables["CMAKE_CURRENT_SOURCE_DIR"] = to_posix_path(actual_src_dir)
                        ctx.variables["CMAKE_CURRENT_LIST_FILE"] = to_posix_path(sub_cmakelists)
                        ctx.variables["CMAKE_CURRENT_LIST_DIR"] = to_posix_path(
                            sub_cmakelists.parent
                        )
                        ctx.variables["CMAKE_CURRENT_BINARY_DIR"] = to_posix_path(fc_binary_dir)

                        def on_exit_fetchcontent(
                            saved_current_source_dir: Path = saved_current_source_dir,
                            saved_current_list_file: Path = saved_current_list_file,
                            saved_parent_directory: str = saved_parent_directory,
                            saved_binary_dir: str = saved_binary_dir,
                            saved_vars: TrackedDict = saved_vars,
                            saved_parent_scope_vars: dict[
                                str, str | None
                            ] = saved_parent_scope_vars,
                        ) -> None:
                            cache_updates = ctx.cache_updates()
                            parent_scope_updates = ctx.parent_scope_vars
                            ctx.parent_scope_vars = saved_parent_scope_vars
                            ctx.directory_depth -= 1
                            ctx.current_source_dir = saved_current_source_dir
                            ctx.current_list_file = saved_current_list_file
                            ctx.parent_directory = saved_parent_directory
                            ctx.variables = saved_vars
                            ctx.apply_cache_updates(cache_updates)
                            for var, val in parent_scope_updates.items():
                                if val is None:
                                    ctx.variables[var] = UNDEFINED_VAR_SENTINEL
                                else:
                                    ctx.variables[var] = val
                            ctx.variables["CMAKE_CURRENT_SOURCE_DIR"] = to_posix_path(
                                saved_current_source_dir
                            )
                            ctx.variables["CMAKE_CURRENT_BINARY_DIR"] = saved_binary_dir

                        stack.append(
                            Frame(
                                commands=sub_commands,
                                on_exit=on_exit_fetchcontent,
                                kind="directory",
                                directory=ctx.enter_directory(
                                    actual_src_dir, fc_binary_dir
                                ),
                            )
                        )
            continue

        current_commands = typing.cast(list[Command], frame.commands)
        if frame.pc >= len(current_commands):
            if frame.directory is not None:
                # Like CMake, run the calls deferred to the end of the
                # directory one by one, as they can defer further calls.
                deferred_calls = frame.directory.deferred_calls
                if deferred_calls:
                    call = deferred_calls.pop(0)
                    saved_list_file = ctx.current_list_file
                    ctx.current_list_file = call.list_file

                    def on_exit_deferred_call(
                        saved_list_file: Path = saved_list_file,
                    ) -> None:
                        ctx.current_list_file = saved_list_file

                    stack.append(
                        Frame(
                            commands=[call.command],
                            on_exit=on_exit_deferred_call,
                            deferred_call_id=call.id,
                        )
                    )
                    continue
                frame.directory.deferred_calls = None
                ctx.finish_directory()
            if frame.on_exit:
                frame.on_exit()
            stack.pop()
            continue

        cmd = current_commands[frame.pc]
        ctx.variables["CMAKE_CURRENT_LIST_LINE"] = (
            f"DEFERRED:{frame.deferred_call_id}"
            if frame.deferred_call_id
            else str(cmd.line)
        )
        # cmake_language() expands its arguments itself, since those of a
        # deferred call are only expanded when it runs.
        args = [] if cmd.name == "cmake_language" else ctx.expand_arguments(cmd, strict)

        if trace:
            args_str = " ".join(cmd.args) if cmd.args else ""
            rel_file = make_relative(str(ctx.current_list_file), ctx.source_dir)
            print(f"{rel_file}:{cmd.line}: {cmd.name}({args_str})")

        match cmd.name:
            case "if":
                endif_idx, block = select_if_block(
                    ctx, current_commands, frame.pc, strict
                )
                frame.pc = endif_idx + 1
                if block:
                    block_start, block_end = block
                    stack.append(
                        Frame(commands=current_commands[block_start:block_end])
                    )
                continue

            case "endif" | "else" | "elseif":
                ctx.raise_syntax_error(f"Unexpected {cmd.name}()", cmd.line)

            case "foreach":
                endforeach_idx, loop_vars, items, body = build_foreach_info(
                    ctx, current_commands, frame.pc, args
                )
                frame.pc = endforeach_idx + 1
                loop_frame = Frame(
                    commands=None,
                    kind="foreach",
                    foreach_items=items,
                    foreach_loop_vars=loop_vars,
                    foreach_body=body,
                )
                previous = {name: ctx.normal_variable(name) for name in loop_vars}

                def on_exit_foreach(
                    loop_frame: Frame = loop_frame,
                    previous: dict[str, str | None] = previous,
                ) -> None:
                    # Like in CMake (CMP0124), the loop variables are only for
                    # the loop: they get the values that they had before, or
                    # none. A loop without iterations leaves them alone.
                    if loop_frame.foreach_index == 0:
                        return
                    for name, value in previous.items():
                        if value is None:
                            ctx.unset_variable(name)
                        else:
                            ctx.variables[name] = value

                loop_frame.on_exit = on_exit_foreach
                stack.append(loop_frame)
                continue

            case "endforeach":
                ctx.raise_syntax_error("Unexpected endforeach()", cmd.line)

            case "while":
                endwhile_idx = find_matching_endwhile(current_commands, frame.pc, ctx)
                stack.append(
                    Frame(
                        commands=None,
                        kind="while",
                        while_command=cmd,
                        while_body=current_commands[frame.pc + 1 : endwhile_idx],
                    )
                )
                frame.pc = endwhile_idx + 1
                continue

            case "endwhile":
                ctx.raise_syntax_error("Unexpected endwhile()", cmd.line)

            case "function":
                frame.pc = handle_function(ctx, current_commands, frame.pc, args)
                continue

            case "endfunction":
                ctx.raise_syntax_error("Unexpected endfunction()", cmd.line)

            case "macro":
                frame.pc = handle_macro(ctx, current_commands, frame.pc, args)
                continue

            case "endmacro":
                ctx.raise_syntax_error("Unexpected endmacro()", cmd.line)

            case "return":
                if "PROPAGATE" in args and args[-1] != "PROPAGATE":
                    ctx.check_unsupported_args(cmd, ["PROPAGATE"], strict)
                # Find the innermost function or include frame (highest index).
                # return() exits the nearest enclosing scope — an include() scope
                # takes precedence over an enclosing function if it is closer.
                scope_index = next(
                    (
                        i
                        for i in range(len(stack) - 1, -1, -1)
                        if stack[i].kind in ("function", "include")
                    ),
                    None,
                )
                if scope_index is not None:
                    while len(stack) > scope_index:
                        popped = stack.pop()
                        if popped.on_exit:
                            popped.on_exit()
                    continue

                # Directory-level return(): skip the remaining commands of the
                # directory, but still run its deferred calls.
                scope_index = next(
                    (
                        i
                        for i in range(len(stack) - 1, -1, -1)
                        if stack[i].kind == "directory"
                    ),
                    0,
                )
                while len(stack) > scope_index + 1:
                    popped = stack.pop()
                    if popped.on_exit:
                        popped.on_exit()
                stack[-1].pc = len(typing.cast(list[Command], stack[-1].commands))
                continue

            case "break" | "continue":
                # The innermost loop of the function or directory
                loop_index = None
                in_other_list_file = False
                for i in range(len(stack) - 1, -1, -1):
                    if stack[i].kind in ("foreach", "while"):
                        loop_index = i
                        break
                    if stack[i].kind in ("function", "directory"):
                        break
                    if stack[i].kind == "include":
                        in_other_list_file = True
                if loop_index is None:
                    message = (
                        f"A {cmd.name.upper()} command was found outside of a"
                        " proper FOREACH or WHILE loop scope."
                    )
                    if strict:
                        ctx.print_error(message, cmd.line)
                        sys.exit(1)
                    ctx.print_warning(message, cmd.line)
                    frame.pc += 1
                    continue
                if in_other_list_file:
                    # Like in CMake, a loop outside the current list file (e.g.
                    # around include()) isn't affected.
                    frame.pc += 1
                    continue
                # break() pops the loop frame too, continue() lets it advance to
                # its next iteration.
                while len(stack) > loop_index + (cmd.name == "continue"):
                    popped = stack.pop()
                    if popped.on_exit:
                        popped.on_exit()
                continue

            case "cmake_language" if ctx.expand_arguments(cmd, strict, 0, 1) == ["EVAL"]:
                eval_args = ctx.expand_arguments(cmd, strict)
                message = None
                if len(eval_args) < 2:
                    message = "called with incorrect number of arguments"
                elif eval_args[1] != "CODE":
                    message = "called without CODE argument"
                if message:
                    if strict:
                        ctx.print_error(f"cmake_language {message}", cmd.line)
                        sys.exit(1)
                    ctx.print_warning(f"cmake_language {message}", cmd.line)
                    frame.pc += 1
                    continue
                # Like CMake, run the code as a list file named after the call.
                eval_file = Path(f"{ctx.current_list_file}:{cmd.line}:EVAL")
                eval_commands = parse(" ".join(eval_args[2:]), filename=str(eval_file))
                frame.pc += 1
                stack.append(
                    Frame(
                        commands=eval_commands,
                        on_exit=ctx.enter_list_file(eval_file),
                        kind="include",
                    )
                )
                continue

            case "cmake_language":
                handle_cmake_language(ctx, cmd, strict)

            case "cmake_policy":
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
                        ctx.variables[var_name] = "NEW"
                    elif subcommand in ("PUSH", "POP", "VERSION"):
                        pass
                frame.pc += 1
                continue

            case "cmake_minimum_required":
                if not args:
                    if strict:
                        ctx.print_error(
                            "cmake_minimum_required requires VERSION argument",
                            cmd.line,
                        )
                        sys.exit(1)
                    frame.pc += 1
                    continue

                version = ""
                i = 0
                while i < len(args):
                    arg = args[i]
                    if arg == "VERSION" and i + 1 < len(args):
                        version = args[i + 1]
                        break
                    i += 1

                if not version:
                    if strict:
                        ctx.print_error(
                            "cmake_minimum_required missing VERSION argument",
                            cmd.line,
                        )
                        sys.exit(1)
                    frame.pc += 1
                    continue

                # CMake accepts a policy max range in the form "x.y...a.b".
                minimum_version = version.split("...", 1)[0]
                ctx.variables["CMAKE_MINIMUM_REQUIRED_VERSION"] = minimum_version

            case "project":
                if args:
                    project_name = args[0]
                    ctx.project_name = project_name
                    ctx.variables["PROJECT_NAME"] = project_name
                    is_top_level = os.path.normpath(
                        ctx.current_source_dir
                    ) == os.path.normpath(ctx.source_dir)
                    # Like CMake, keep the name of the top-level project.
                    if is_top_level or "CMAKE_PROJECT_NAME" not in ctx.variables:
                        ctx.variables.pop("CMAKE_PROJECT_NAME", None)
                        ctx.set_cache("CMAKE_PROJECT_NAME", project_name)
                    top_level = "ON" if is_top_level else "OFF"
                    ctx.variables["PROJECT_IS_TOP_LEVEL"] = top_level
                    ctx.set_cache(f"{project_name}_IS_TOP_LEVEL", top_level)
                    init_compiler_flag_cache_vars(ctx)
                    enable_compilers(ctx)
                    init_project_cache_vars(ctx)
                    current_binary_dir = ctx.variables.get(
                        "CMAKE_CURRENT_BINARY_DIR", to_posix_path(ctx.build_dir)
                    )
                    ctx.variables["PROJECT_SOURCE_DIR"] = to_posix_path(ctx.current_source_dir)
                    ctx.variables["PROJECT_BINARY_DIR"] = current_binary_dir
                    source_var = f"{project_name}_SOURCE_DIR"
                    binary_var = f"{project_name}_BINARY_DIR"
                    # Keep project source/binary dirs globally visible across scopes
                    # (e.g. when project() is called in add_subdirectory()).
                    ctx.set_cache(source_var, to_posix_path(ctx.current_source_dir))
                    ctx.set_cache(binary_var, current_binary_dir)

                    if "VERSION" in args:
                        ver_idx = args.index("VERSION")
                        if ver_idx + 1 < len(args):
                            version = args[ver_idx + 1]
                            ctx.variables["PROJECT_VERSION"] = version
                            ctx.variables[f"{project_name}_VERSION"] = version

                            # Workaround for https://github.com/erincatto/box2d/pull/1033:
                            ctx.variables[f"{project_name.upper()}_VERSION"] = version

                            ctx.variables["CMAKE_PROJECT_VERSION"] = version
                            parts = version.split(".")
                            for i, suffix in enumerate(
                                ("MAJOR", "MINOR", "PATCH", "TWEAK")
                            ):
                                val = parts[i] if i < len(parts) else ""
                                ctx.variables[f"PROJECT_VERSION_{suffix}"] = val
                                ctx.variables[f"{project_name}_VERSION_{suffix}"] = val
                                ctx.variables[f"CMAKE_PROJECT_VERSION_{suffix}"] = val

                    for keyword in ("DESCRIPTION", "HOMEPAGE_URL"):
                        value = ""
                        if keyword in args[1:]:
                            kw_idx = args.index(keyword, 1)
                            if kw_idx + 1 < len(args):
                                value = args[kw_idx + 1]
                        ctx.variables[f"PROJECT_{keyword}"] = value
                        ctx.variables[f"{project_name}_{keyword}"] = value
                        ctx.variables[f"CMAKE_PROJECT_{keyword}"] = value

                    # Like CMake, include these files as the final step of project().
                    project_include = ctx.variables.get("CMAKE_PROJECT_INCLUDE", "")
                    if project_include:
                        for include_item in split_unquoted_list_args(project_include):
                            include_target = include_item.strip()
                            if not include_target:
                                continue
                            process_commands(
                                [
                                    Command(
                                        name="include",
                                        args=[include_target],
                                        line=cmd.line,
                                    )
                                ],
                                ctx,
                                trace=trace,
                                strict=strict,
                            )

            case "enable_language":
                # Objective-C++ is always enabled; ignore for now.
                pass

            case "add_subdirectory":
                sub_exclude_from_all = "EXCLUDE_FROM_ALL" in args
                sub_system = "SYSTEM" in args[1:]
                args = [a for a in args if a not in ("EXCLUDE_FROM_ALL", "SYSTEM")]
                if args:
                    sub_dir_name = args[0]
                    sub_source_dir = ctx.current_source_dir / sub_dir_name

                    sub_cmakelists = sub_source_dir / "CMakeLists.txt"
                    if sub_cmakelists.exists():
                        from .parser import parse_file

                        ctx.record_cmake_file(sub_cmakelists)
                        sub_commands = parse_file(sub_cmakelists)

                        saved_current_source_dir = ctx.current_source_dir
                        saved_current_list_file = ctx.current_list_file
                        saved_parent_directory = ctx.parent_directory
                        saved_binary_dir = ctx.variables.get(
                            "CMAKE_CURRENT_BINARY_DIR", to_posix_path(ctx.build_dir)
                        )
                        saved_vars = ctx.variables.copy()
                        saved_parent_scope_vars = ctx.parent_scope_vars
                        ctx.parent_scope_vars = {}
                        ctx.directory_depth += 1

                        if len(args) >= 2:
                            binary_arg = Path(args[1])
                            if binary_arg.is_absolute():
                                sub_binary_dir = binary_arg
                            else:
                                sub_binary_dir = Path(saved_binary_dir) / binary_arg
                        else:
                            # For absolute source paths, keep binary output rooted
                            # under the current binary dir rather than collapsing to
                            # the absolute source path.
                            source_component = (
                                Path(sub_dir_name).name
                                if Path(sub_dir_name).is_absolute()
                                else sub_dir_name
                            )
                            sub_binary_dir = Path(saved_binary_dir) / source_component
                        sub_binary_dir.mkdir(parents=True, exist_ok=True)

                        ctx.add_subdirectory(
                            sub_source_dir,
                            saved_current_source_dir,
                            sub_exclude_from_all,
                            sub_system,
                        )
                        ctx.current_source_dir = sub_source_dir
                        ctx.current_list_file = sub_cmakelists
                        ctx.parent_directory = str(saved_current_source_dir)
                        ctx.variables["CMAKE_CURRENT_SOURCE_DIR"] = to_posix_path(sub_source_dir)
                        ctx.variables["CMAKE_CURRENT_LIST_FILE"] = to_posix_path(sub_cmakelists)
                        ctx.variables["CMAKE_CURRENT_LIST_DIR"] = to_posix_path(
                            sub_cmakelists.parent
                        )
                        ctx.variables["CMAKE_CURRENT_BINARY_DIR"] = to_posix_path(sub_binary_dir)

                        def on_exit_add_subdirectory(
                            saved_current_source_dir: Path = saved_current_source_dir,
                            saved_current_list_file: Path = saved_current_list_file,
                            saved_parent_directory: str = saved_parent_directory,
                            saved_binary_dir: str = saved_binary_dir,
                            saved_vars: TrackedDict = saved_vars,
                            saved_parent_scope_vars: dict[
                                str, str | None
                            ] = saved_parent_scope_vars,
                        ) -> None:
                            cache_updates = ctx.cache_updates()
                            parent_scope_updates = ctx.parent_scope_vars
                            ctx.parent_scope_vars = saved_parent_scope_vars
                            ctx.directory_depth -= 1
                            ctx.current_source_dir = saved_current_source_dir
                            ctx.current_list_file = saved_current_list_file
                            ctx.parent_directory = saved_parent_directory
                            ctx.variables = saved_vars
                            ctx.apply_cache_updates(cache_updates)
                            for var, val in parent_scope_updates.items():
                                if val is None:
                                    ctx.variables[var] = UNDEFINED_VAR_SENTINEL
                                else:
                                    ctx.variables[var] = val
                            ctx.variables["CMAKE_CURRENT_SOURCE_DIR"] = to_posix_path(
                                saved_current_source_dir
                            )
                            ctx.variables["CMAKE_CURRENT_BINARY_DIR"] = saved_binary_dir

                        stack.append(
                            Frame(
                                commands=sub_commands,
                                on_exit=on_exit_add_subdirectory,
                                kind="directory",
                                directory=ctx.enter_directory(
                                    sub_source_dir, sub_binary_dir
                                ),
                            )
                        )
                    else:
                        ctx.print_error(
                            f"file not found: {make_relative(str(sub_cmakelists), ctx.source_dir)}",
                            cmd.line,
                        )
                        sys.exit(1)
                frame.pc += 1
                continue

            case "fetchcontent_declare":
                if len(args) >= 2:
                    ctx.check_unsupported_args(
                        cmd, _unsupported_fetchcontent_args(args[1:]), strict
                    )
                    name = args[0]
                    ctx.fetched_content[name.lower()] = FetchContentInfo(
                        name=name, args=args[1:]
                    )

            case "fetchcontent_getproperties":
                if args:
                    name = args[0].lower()
                    if name in ctx.variables:  # Check if already populated
                        pass
                    # Set variables even if not populated yet, as CMake does
                    # Actually, we should check our internal state
                    properties = {
                        "SOURCE_DIR": ctx.variables.get(f"{name}_SOURCE_DIR", ""),
                        "BINARY_DIR": ctx.variables.get(f"{name}_BINARY_DIR", ""),
                        "POPULATED": ctx.variables.get(f"{name}_POPULATED", "FALSE"),
                    }
                    # FetchContent_GetProperties(<name> [SOURCE_DIR <var>] ...)
                    # sets only the requested variables.
                    out_vars = {
                        key: args[i + 1]
                        for i, key in enumerate(args[1:-1], 1)
                        if key in properties
                    } or {key: f"{name}_{key}" for key in properties}
                    for key, out_var in out_vars.items():
                        ctx.variables[out_var] = properties[key]

            case "fetchcontent_makeavailable" | "fetchcontent_populate":
                if cmd.name == "fetchcontent_populate" and len(args) > 1:
                    # FetchContent_Populate(<name> URL ... SOURCE_DIR ...)
                    ctx.check_unsupported_args(cmd, [args[1]], strict)
                stack.append(
                    Frame(
                        commands=None,
                        kind="fetchcontent",
                        fetchcontent_names=args,
                        fetchcontent_cmd=cmd,
                        fetchcontent_make_available=cmd.name
                        == "fetchcontent_makeavailable",
                    )
                )
                frame.pc += 1
                continue

            case "set":
                handle_set(ctx, cmd, args, strict)

            case "unset":
                handle_unset(ctx, cmd, args, strict)

            case "option":
                handle_option(ctx, args)

            case "cmake_dependent_option":
                handle_cmake_dependent_option(ctx, cmd, args, strict)

            case "cmake_parse_arguments":
                handle_cmake_parse_arguments(ctx, cmd, strict)

            case "feature_summary":
                handle_feature_summary(ctx, cmd, args, strict)

            case "set_package_properties":
                handle_set_package_properties(ctx, cmd, args)

            case "add_feature_info":
                handle_add_feature_info(ctx, cmd, args)

            case "set_package_info":
                handle_set_package_info(ctx, cmd, args)

            case "set_feature_info":
                handle_set_feature_info(ctx, cmd, args)

            case "print_enabled_features":
                handle_print_features(
                    ctx, cmd, "ENABLED_FEATURES", "Enabled features:", strict
                )

            case "print_disabled_features":
                handle_print_features(
                    ctx, cmd, "DISABLED_FEATURES", "Disabled features:", strict
                )

            case "math":
                handle_math(ctx, cmd, args, strict)

            case "string":
                handle_string(ctx, cmd, args, strict)

            case "list":
                handle_list(ctx, cmd, args, strict)

            case "include":
                if args:
                    module_name = args[0]
                    include_options = {arg.upper() for arg in args[1:]}
                    if "RESULT_VARIABLE" in args[1:]:
                        ctx.check_unsupported_args(cmd, ["RESULT_VARIABLE"], strict)
                    optional_include = "OPTIONAL" in include_options
                    known_modules = {
                        "CMakePackageConfigHelpers",
                        "CMakeParseArguments",
                        "CTest",
                        "CheckIPOSupported",
                        "CheckCXXCompilerFlag",
                        "CheckCCompilerFlag",
                        "CheckCSourceCompiles",
                        "CheckCXXSourceCompiles",
                        "CheckCSourceRuns",
                        "CheckCXXSourceRuns",
                        "CheckOBJCSourceCompiles",
                        "CheckOBJCXXSourceCompiles",
                        "CheckOBJCSourceRuns",
                        "CheckOBJCXXSourceRuns",
                        "CheckLinkerFlag",
                        "CheckPIESupported",
                        "CheckStructHasMember",
                        "CMakePushCheckState",
                        "CheckCXXSymbolExists",
                        "CheckSymbolExists",
                        "CheckIncludeFile",
                        "CheckIncludeFiles",
                        "CheckLibraryExists",
                        "CheckFunctionExists",
                        "CheckTypeSize",
                        "CMakeDependentOption",
                        "CPack",
                        "FeatureSummary",
                        "FetchContent",
                        "FindPackageHandleStandardArgs",
                        "GenerateExportHeader",
                        "GNUInstallDirs",
                    }
                    # The modules of CMake include each other by their path,
                    # e.g. ${CMAKE_CURRENT_LIST_DIR}/CheckSymbolExists.cmake,
                    # and the ones implemented in cja have no file.
                    builtin_file = Path(module_name)
                    if (
                        builtin_file.suffix == ".cmake"
                        and builtin_file.stem in known_modules
                        and builtin_file.parent == BUILTIN_MODULES_DIR
                        and not builtin_file.exists()
                    ):
                        module_name = builtin_file.stem
                    if module_name == "CTest":
                        # CTest sets BUILD_TESTING to ON by default
                        if "BUILD_TESTING" not in ctx.variables:
                            ctx.variables["BUILD_TESTING"] = "ON"
                    elif module_name == "FeatureSummary":
                        include_feature_summary(ctx)
                    elif module_name == "GNUInstallDirs":
                        project_name = ctx.variables.get("PROJECT_NAME", "")
                        # Like in CMake, cache entries: they're defined in all
                        # directories once a directory includes the module.
                        for _name, _default in (
                            ("CMAKE_INSTALL_BINDIR", "bin"),
                            ("CMAKE_INSTALL_SBINDIR", "sbin"),
                            ("CMAKE_INSTALL_LIBEXECDIR", "libexec"),
                            ("CMAKE_INSTALL_SYSCONFDIR", "etc"),
                            ("CMAKE_INSTALL_SHAREDSTATEDIR", "com"),
                            ("CMAKE_INSTALL_LOCALSTATEDIR", "var"),
                            ("CMAKE_INSTALL_LIBDIR", "lib"),
                            ("CMAKE_INSTALL_INCLUDEDIR", "include"),
                            ("CMAKE_INSTALL_OLDINCLUDEDIR", "/usr/include"),
                            ("CMAKE_INSTALL_DATAROOTDIR", "share"),
                            ("CMAKE_INSTALL_DATADIR", "share"),
                            ("CMAKE_INSTALL_INFODIR", "share/info"),
                            ("CMAKE_INSTALL_LOCALEDIR", "share/locale"),
                            ("CMAKE_INSTALL_MANDIR", "share/man"),
                            ("CMAKE_INSTALL_DOCDIR", f"share/doc/{project_name}"),
                        ):
                            if _name not in ctx.variables:
                                ctx.set_cache(_name, _default)

                        install_prefix = to_posix_path(
                            ctx.variables.get("CMAKE_INSTALL_PREFIX", "")
                        )
                        if install_prefix:
                            ctx.variables["CMAKE_INSTALL_PREFIX"] = install_prefix

                        for _dir_key in (
                            "BINDIR", "SBINDIR", "LIBEXECDIR", "SYSCONFDIR",
                            "SHAREDSTATEDIR", "LOCALSTATEDIR", "LIBDIR",
                            "INCLUDEDIR", "OLDINCLUDEDIR", "DATAROOTDIR",
                            "DATADIR", "INFODIR", "LOCALEDIR", "MANDIR", "DOCDIR",
                        ):
                            rel = ctx.variables.get(f"CMAKE_INSTALL_{_dir_key}", "")
                            if rel:
                                if Path(rel).is_absolute():
                                    full = rel
                                else:
                                    full = str(Path(install_prefix) / rel)
                                ctx.variables[f"CMAKE_INSTALL_FULL_{_dir_key}"] = (
                                    to_posix_path(full)
                                )
                    elif (
                        module_name.endswith(".cmake")
                        or "/" in module_name
                        or "." in module_name
                    ):
                        inc_file = Path(module_name)
                        if not inc_file.is_absolute():
                            inc_file = ctx.current_source_dir / inc_file

                        if inc_file.exists():
                            from .parser import parse_file

                            ctx.record_cmake_file(inc_file)
                            inc_commands = parse_file(inc_file)
                            stack.append(
                                Frame(
                                    commands=inc_commands,
                                    on_exit=ctx.enter_list_file(inc_file),
                                    kind="include",
                                )
                            )
                            frame.pc += 1
                            continue
                        elif not optional_include:
                            message = f"include() could not find file: {module_name}"
                            if strict:
                                ctx.print_error(message, cmd.line)
                                sys.exit(1)
                            ctx.print_warning(message, cmd.line)
                    elif module_name not in known_modules:
                        # Resolve bare module names from CMAKE_MODULE_PATH.
                        module_path = ctx.variables.get("CMAKE_MODULE_PATH", "")
                        search_dirs = module_path.split(";") if module_path else []
                        found_file: Path | None = None
                        for d in search_dirs:
                            if not d:
                                continue
                            path = Path(d)
                            if not path.is_absolute():
                                path = ctx.current_source_dir / path
                            candidate = path / f"{module_name}.cmake"
                            if candidate.exists():
                                found_file = candidate
                                break
                        if found_file is None:
                            candidate = BUILTIN_MODULES_DIR / f"{module_name}.cmake"
                            if candidate.exists():
                                found_file = candidate

                        if found_file:
                            from .parser import parse_file

                            ctx.record_cmake_file(found_file)
                            inc_commands = parse_file(found_file)
                            stack.append(
                                Frame(
                                    commands=inc_commands,
                                    on_exit=ctx.enter_list_file(found_file),
                                    kind="include",
                                )
                            )
                            frame.pc += 1
                            continue
                        elif not optional_include:
                            message = f"unknown module: {module_name}"
                            if strict:
                                ctx.print_error(message, cmd.line)
                                sys.exit(1)
                            ctx.print_warning(message, cmd.line)

            case "include_guard":
                scope = args[0].upper() if args else "DIRECTORY"
                if scope not in ("DIRECTORY", "GLOBAL"):
                    if strict:
                        ctx.print_error(
                            f"include_guard given unknown scope: {scope}", cmd.line
                        )
                        sys.exit(1)
                    scope = "DIRECTORY"

                guarded_file = ctx.current_list_file.resolve()
                if guarded_file in ctx.include_guarded_files:
                    scope_index = next(
                        (
                            i
                            for i in range(len(stack) - 1, -1, -1)
                            if stack[i].kind == "include"
                        ),
                        None,
                    )
                    if scope_index is not None:
                        while len(stack) > scope_index:
                            popped = stack.pop()
                            if popped.on_exit:
                                popped.on_exit()
                        continue
                    frame.pc = len(current_commands)
                    continue
                ctx.include_guarded_files.add(guarded_file)
                frame.pc += 1
                continue

            case "check_ipo_supported":
                # check_ipo_supported(RESULT <var> [OUTPUT <var>] [LANGUAGES <lang>...])
                result_var = None
                output_var = None

                arg_idx = 0
                while arg_idx < len(args):
                    if args[arg_idx] == "RESULT" and arg_idx + 1 < len(args):
                        result_var = args[arg_idx + 1]
                        arg_idx += 2
                    elif args[arg_idx] == "OUTPUT" and arg_idx + 1 < len(args):
                        output_var = args[arg_idx + 1]
                        arg_idx += 2
                    elif args[arg_idx] == "LANGUAGES":
                        # Skip languages, we just check C/C++
                        arg_idx += 1
                        while arg_idx < len(args) and args[arg_idx] not in (
                            "RESULT",
                            "OUTPUT",
                        ):
                            arg_idx += 1
                    else:
                        arg_idx += 1

                # Check if LTO is supported by trying to compile with the flag
                # the generator uses
                supported = False
                error_msg = ""
                try:
                    import tempfile

                    with tempfile.NamedTemporaryFile(suffix=".c", delete=False) as f:
                        f.write(b"int main() { return 0; }\n")
                        temp_src = f.name
                    temp_out = temp_src + ".out"
                    cmd = [
                        ctx.c_compiler,
                        ipo_flag(ctx.variables),
                        "-o",
                        temp_out,
                        temp_src,
                    ]
                    # Match the linker flags and ordering used by the generator.
                    for name in ("CMAKE_EXE_LINKER_FLAGS", "CMAKE_LINKER_FLAGS"):
                        cmd.extend(shlex.split(ctx.variables.get(name, "")))
                    # Must match the linker the generator uses with LTO.
                    if platform.system() == "Windows":
                        cmd.append("-fuse-ld=lld-link")
                    result = subprocess.run(
                        cmd,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    if result.returncode == 0:
                        supported = True
                        Path(temp_out).unlink(missing_ok=True)
                    else:
                        error_msg = result.stderr
                    Path(temp_src).unlink(missing_ok=True)
                except OSError as e:
                    error_msg = str(e)

                if result_var:
                    ctx.variables[result_var] = "TRUE" if supported else "FALSE"
                if output_var:
                    ctx.variables[output_var] = error_msg

            case "check_pie_supported":
                _handle_check_pie_supported(ctx, cmd, args, strict)

            case "check_type_size":
                # check_type_size(<type> <var> [LANGUAGE <lang>] ...)
                if len(args) >= 2:
                    import ctypes

                    type_name = args[0].strip().strip('"').strip("'")
                    result_var = args[1]

                    fixed_width_sizes = {
                        "int8_t": 1,
                        "uint8_t": 1,
                        "u_int8_t": 1,
                        "int16_t": 2,
                        "uint16_t": 2,
                        "int32_t": 4,
                        "uint32_t": 4,
                        "int64_t": 8,
                        "uint64_t": 8,
                        "size_t": ctypes.sizeof(ctypes.c_size_t),
                        "ssize_t": ctypes.sizeof(ctypes.c_ssize_t),
                        "void*": ctypes.sizeof(ctypes.c_void_p),
                    }
                    primitive_sizes = {
                        "char": ctypes.sizeof(ctypes.c_char),
                        "signed char": ctypes.sizeof(ctypes.c_byte),
                        "unsigned char": ctypes.sizeof(ctypes.c_ubyte),
                        "short": ctypes.sizeof(ctypes.c_short),
                        "unsigned short": ctypes.sizeof(ctypes.c_ushort),
                        "int": ctypes.sizeof(ctypes.c_int),
                        "unsigned int": ctypes.sizeof(ctypes.c_uint),
                        "long": ctypes.sizeof(ctypes.c_long),
                        "unsigned long": ctypes.sizeof(ctypes.c_ulong),
                        "long long": ctypes.sizeof(ctypes.c_longlong),
                        "unsigned long long": ctypes.sizeof(ctypes.c_ulonglong),
                    }

                    if type_name in fixed_width_sizes:
                        ctx.set_cache(result_var, str(fixed_width_sizes[type_name]))
                    elif type_name in primitive_sizes:
                        ctx.set_cache(result_var, str(primitive_sizes[type_name]))
                    else:
                        # Unknown/unavailable types are reported empty by CMake.
                        ctx.set_cache(result_var, "")

            case "check_cxx_compiler_flag":
                # check_cxx_compiler_flag(<flag> <var>)
                if len(args) >= 2:
                    flag = args[0]
                    result_var = args[1]

                    # Check if the C++ compiler accepts the flag
                    supported = False
                    with suppress(OSError):
                        import tempfile

                        with tempfile.NamedTemporaryFile(
                            suffix=".cpp", delete=False
                        ) as f:
                            f.write(b"int main() { return 0; }\n")
                            temp_src = f.name
                        temp_out = temp_src + ".o"
                        language_flags, std_flags = _check_compile_flags(ctx, "CXX")
                        result = subprocess.run(
                            [
                                ctx.cxx_compiler,
                                *language_flags,
                                *std_flags,
                                flag,
                                "-c",
                                "-o",
                                temp_out,
                                temp_src,
                            ],
                            capture_output=True,
                            text=True,
                            check=False,
                        )
                        # Check return code and that there are no warnings about unknown flags
                        if result.returncode == 0:
                            # Some compilers return 0 but warn about unknown flags
                            stderr_lower = result.stderr.lower()
                            if (
                                "unknown" not in stderr_lower
                                and "unrecognized" not in stderr_lower
                            ):
                                supported = True
                        Path(temp_out).unlink(missing_ok=True)
                        Path(temp_src).unlink(missing_ok=True)
                    ctx.set_cache(result_var, "1" if supported else "")

            case "cmake_push_check_state":
                # cmake_push_check_state([RESET]) - save CMAKE_REQUIRED_* state.
                snapshot = {
                    name: ctx.variables.get(name, "") for name in check_state_vars
                }
                check_state_stack.append(snapshot)
                if args and args[0] == "RESET":
                    for name in check_state_vars:
                        ctx.variables[name] = ""

            case "cmake_pop_check_state":
                # cmake_pop_check_state() - restore CMAKE_REQUIRED_* state.
                if check_state_stack:
                    snapshot = check_state_stack.pop()
                    for name in check_state_vars:
                        ctx.variables[name] = snapshot[name]

            case "cmake_reset_check_state":
                # cmake_reset_check_state() - clear CMAKE_REQUIRED_* state.
                for name in check_state_vars:
                    ctx.variables[name] = ""

            case (
                "check_c_source_compiles"
                | "check_cxx_source_compiles"
                | "check_objc_source_compiles"
                | "check_objcxx_source_compiles"
                | "check_c_source_runs"
                | "check_cxx_source_runs"
                | "check_objc_source_runs"
                | "check_objcxx_source_runs"
            ):
                # check_(c|cxx|objc|objcxx)_source_(compiles|runs)(<code> <var>
                #                                      [FAIL_REGEX <re>...])
                if len(args) >= 2:
                    if "SRC_EXT" in args[2:]:
                        ctx.check_unsupported_args(cmd, ["SRC_EXT"], strict)
                    code, result_var, fail_regexes = _parse_source_check_args(args)
                    # These are macros in CMake, which pass the code on as
                    # "${SOURCE}", so its escapes and variables are evaluated again.
                    code = ctx.expand_variables(
                        unescape_argument(code), strict, cmd.line
                    )
                    language = cmd.name.split("_")[1].upper()
                    run = cmd.name.endswith("_runs")
                    success = _check_source_compiles(
                        ctx, code, language, fail_regexes, run=run
                    )
                    ctx.set_cache(result_var, "1" if success else "")

            case "check_struct_has_member":
                # check_struct_has_member(<struct> <member> <headers> <var>
                #                         [LANGUAGE <lang>])
                if len(args) >= 4:
                    struct, member, headers, result_var = args[:4]
                    language = "C"
                    if len(args) == 6 and args[4] == "LANGUAGE":
                        language = args[5]
                    elif len(args) > 4:
                        unknown = ";".join(args[4:])
                        ctx.print_error(
                            f"check_struct_has_member() got unknown arguments: {unknown}",
                            cmd.line,
                        )
                        raise SystemExit(1)
                    if language not in ("C", "CXX"):
                        ctx.print_error(
                            f"check_struct_has_member() doesn't support {language}, "
                            "only C and CXX",
                            cmd.line,
                        )
                        raise SystemExit(1)
                    includes = "".join(
                        f"#include <{header}>\n"
                        for header in headers.split(";")
                        if header
                    )
                    test_code = f"""
{includes}
int main(void)
{{
  (void)sizeof((({struct} *)0)->{member});
  return 0;
}}
"""
                    found = _check_source_compiles(ctx, test_code, language, [])
                    ctx.set_cache(result_var, "1" if found else "")

            case "check_linker_flag":
                # check_linker_flag(<lang> <flag> <var>)
                if len(args) >= 3:
                    supported = _check_linker_flag(ctx, args[0], args[1])
                    ctx.set_cache(args[2], "1" if supported else "")

            case "check_c_compiler_flag":
                # check_c_compiler_flag(<flag> <var>)
                if len(args) >= 2:
                    flag = args[0]
                    result_var = args[1]

                    # Check if the C compiler accepts the flag
                    supported = False
                    with suppress(OSError):
                        import tempfile

                        with tempfile.NamedTemporaryFile(
                            suffix=".c", delete=False
                        ) as f:
                            f.write(b"int main() { return 0; }\n")
                            temp_src = f.name
                        temp_out = temp_src + ".o"
                        language_flags, std_flags = _check_compile_flags(ctx, "C")
                        result = subprocess.run(
                            [
                                ctx.c_compiler,
                                *language_flags,
                                *std_flags,
                                flag,
                                "-c",
                                "-o",
                                temp_out,
                                temp_src,
                            ],
                            capture_output=True,
                            text=True,
                            check=False,
                        )
                        # Check return code and that there are no warnings about unknown flags
                        if result.returncode == 0:
                            stderr_lower = result.stderr.lower()
                            if (
                                "unknown" not in stderr_lower
                                and "unrecognized" not in stderr_lower
                            ):
                                supported = True
                        Path(temp_out).unlink(missing_ok=True)
                        Path(temp_src).unlink(missing_ok=True)
                    ctx.set_cache(result_var, "1" if supported else "")

            case "check_cxx_symbol_exists":
                # check_cxx_symbol_exists(<symbol> <files> <variable>)
                if len(args) >= 3:
                    symbol = args[0]
                    # Files can be a semicolon-separated list or multiple args
                    # The last arg is the variable name
                    variable = args[-1]
                    files = args[1:-1]
                    # Handle semicolon-separated list
                    if len(files) == 1 and ";" in files[0]:
                        files = files[0].split(";")

                    # Reuse _check_source_compiles so the CMAKE_REQUIRED_*
                    # variables (e.g. -D_GNU_SOURCE in CMAKE_REQUIRED_FLAGS) are
                    # honored.
                    includes = "\n".join(f"#include <{f}>" for f in files)
                    test_code = f"""{includes}
int main() {{
    (void)({symbol});
    return 0;
}}
"""
                    found = _check_source_compiles(ctx, test_code, "CXX", [])
                    ctx.set_cache(variable, "1" if found else "")

            case "try_compile":
                # Minimal support for:
                # try_compile(<result> <bindir> SOURCES <src>... [OUTPUT_VARIABLE <var>])
                if len(args) >= 2:
                    result_var = args[0]
                    bindir, sources, output_var, try_unsupported = (
                        _parse_try_compile_args(ctx, args)
                    )
                    ctx.check_unsupported_args(cmd, try_unsupported, strict)

                    success = True
                    compile_output = ""
                    if not sources:
                        success = False
                    for source in sources:
                        src_path = Path(source)
                        if not src_path.is_absolute():
                            src_path = ctx.current_source_dir / src_path
                        obj_name = f"{src_path.stem}.o"
                        obj_path = bindir / obj_name
                        language = (
                            "CXX"
                            if src_path.suffix.lower()
                            in (".cpp", ".cxx", ".cc", ".c++", ".mm", ".mpp")
                            else "C"
                        )
                        compiler = (
                            ctx.cxx_compiler if language == "CXX" else ctx.c_compiler
                        )
                        language_flags, std_flags = _check_compile_flags(
                            ctx, language
                        )
                        result = subprocess.run(
                            [
                                compiler,
                                *language_flags,
                                *std_flags,
                                "-c",
                                str(src_path),
                                "-o",
                                str(obj_path),
                            ],
                            capture_output=True,
                            text=True,
                            check=False,
                        )
                        compile_output += result.stdout
                        compile_output += result.stderr
                        if result.returncode != 0:
                            success = False

                    ctx.variables[result_var] = "TRUE" if success else "FALSE"
                    if output_var:
                        ctx.variables[output_var] = compile_output.strip()

            case "check_function_exists":
                # check_function_exists(<function> <variable>)
                if len(args) >= 2:
                    function = args[0]
                    variable = args[-1]

                    check_quiet = ctx.quiet or is_truthy(
                        ctx.variables.get("CMAKE_REQUIRED_QUIET", "")
                    )

                    # Declare the function ourselves and call it so the linker
                    # has to resolve the symbol, mirroring CMake's
                    # CheckFunctionExists module. Reuse _check_source_compiles so
                    # the CMAKE_REQUIRED_* variables (libraries, flags, link
                    # options) are honored.
                    test_code = f"""#ifdef __cplusplus
extern "C"
#endif
char {function}(void);
int main(void) {{
    return (int)(long){function}();
}}
"""
                    found = _check_source_compiles(ctx, test_code, "C", [])

                    ctx.set_cache(variable, "1" if found else "")
                    if not check_quiet:
                        color = "green" if found else "red"
                        print(
                            f"{colored(status_marker(found), color)} {function}"
                        )

            case "check_library_exists":
                # check_library_exists(<library> <function> <location> <variable>)
                if len(args) >= 4:
                    library = args[0]
                    function = args[1]
                    location = args[2]
                    variable = args[3]

                    check_quiet = ctx.quiet or is_truthy(
                        ctx.variables.get("CMAKE_REQUIRED_QUIET", "")
                    )

                    saved_libraries = ctx.variables.get("CMAKE_REQUIRED_LIBRARIES", "")
                    saved_flags = ctx.variables.get("CMAKE_REQUIRED_FLAGS", "")
                    libs = [p for p in saved_libraries.split(";") if p]
                    libs.append(library)
                    ctx.variables["CMAKE_REQUIRED_LIBRARIES"] = ";".join(libs)
                    if location:
                        flags = saved_flags
                        loc_flag = f"-L{location}"
                        ctx.variables["CMAKE_REQUIRED_FLAGS"] = (
                            f"{flags} {loc_flag}".strip()
                        )

                    test_code = f"""#ifdef __cplusplus
extern "C"
#endif
char {function}(void);
int main(void) {{
    return (int)(long){function}();
}}
"""
                    found = _check_source_compiles(ctx, test_code, "C", [])

                    ctx.variables["CMAKE_REQUIRED_LIBRARIES"] = saved_libraries
                    if location:
                        ctx.variables["CMAKE_REQUIRED_FLAGS"] = saved_flags

                    ctx.set_cache(variable, "1" if found else "")
                    if not check_quiet:
                        color = "green" if found else "red"
                        print(
                            f"{colored(status_marker(found), color)} {library}"
                        )

            case "check_symbol_exists":
                # check_symbol_exists(<symbol> <files> <variable>)
                if len(args) >= 3:
                    symbol = args[0]
                    variable = args[-1]
                    files = args[1:-1]
                    if len(files) == 1 and ";" in files[0]:
                        files = files[0].split(";")
                    files = [f for f in files if f]

                    check_quiet = ctx.quiet or is_truthy(
                        ctx.variables.get("CMAKE_REQUIRED_QUIET", "")
                    )

                    # Reuse _check_source_compiles so the CMAKE_REQUIRED_*
                    # variables (e.g. -D_GNU_SOURCE in CMAKE_REQUIRED_FLAGS) are
                    # honored.
                    includes = "\n".join(f"#include <{f}>" for f in files)
                    test_code = f"""{includes}
int main() {{
    (void)({symbol});
    return 0;
}}
"""
                    found = _check_source_compiles(ctx, test_code, "C", [])
                    ctx.set_cache(variable, "1" if found else "")
                    if not check_quiet:
                        color = "green" if found else "red"
                        print(
                            f"{colored(status_marker(found), color)} {symbol}"
                        )

            case "check_include_file" | "check_include_files":
                # check_include_file(<include> <variable> [<flags>])
                # check_include_files(<includes> <variable> [LANGUAGE <language>])
                # <includes> may be a single semicolon-separated string or multiple args.
                if len(args) >= 2:
                    language = "C"
                    extra_flags: list[str] = []
                    trimmed_args = list(args)

                    if cmd.name.lower() == "check_include_file":
                        # Optional third argument is compile flags (CMake CheckIncludeFile).
                        if len(trimmed_args) >= 3:
                            extra_flags = shlex.split(trimmed_args[2])
                            trimmed_args = trimmed_args[:2]
                    elif "LANGUAGE" in trimmed_args:
                        lang_idx = trimmed_args.index("LANGUAGE")
                        if lang_idx + 1 < len(trimmed_args):
                            language = trimmed_args[lang_idx + 1].upper()
                        trimmed_args = trimmed_args[:lang_idx]

                    variable = trimmed_args[-1]
                    includes_args = trimmed_args[:-1]

                    # Each element may itself be a semicolon-separated list
                    files: list[str] = []
                    for inc in includes_args:
                        files.extend(inc.split(";"))
                    files = [f for f in files if f]

                    compiler = ctx.cxx_compiler if language == "CXX" else ctx.c_compiler
                    suffix = ".cpp" if language == "CXX" else ".c"

                    found = False
                    with suppress(OSError):
                        import tempfile

                        includes = "\n".join(f"#include <{f}>" for f in files)
                        test_code = f"{includes}\nint main(void) {{ return 0; }}\n"
                        with tempfile.NamedTemporaryFile(
                            suffix=suffix, delete=False, mode="w"
                        ) as tmp:
                            tmp.write(test_code)
                            temp_src = tmp.name
                        temp_out = temp_src.replace(suffix, "")
                        language_flags, std_flags = _check_compile_flags(
                            ctx, language
                        )
                        result = subprocess.run(
                            [
                                compiler,
                                *language_flags,
                                *extra_flags,
                                *std_flags,
                                "-o",
                                temp_out,
                                temp_src,
                            ],
                            capture_output=True,
                            text=True,
                            check=False,
                        )
                        if result.returncode == 0:
                            found = True
                        Path(temp_out).unlink(missing_ok=True)
                        Path(temp_src).unlink(missing_ok=True)
                    ctx.set_cache(variable, "1" if found else "")

            case "add_library":
                handle_add_library(ctx, cmd, args, strict)

            case "add_executable":
                handle_add_executable(ctx, cmd, args, strict)

            case "set_target_properties":
                handle_set_target_properties(ctx, cmd, args, strict)

            case "set_property":
                handle_set_property(ctx, cmd, args, strict)

            case "get_property":
                handle_get_property(ctx, cmd, args, strict)

            case "define_property":
                # define_property(<scope> PROPERTY <name> [INHERITED]
                #   [BRIEF_DOCS ...] [FULL_DOCS ...] [INITIALIZE_FROM_VARIABLE ...])
                # The documentation isn't needed, and only the properties of
                # directories are inherited.
                if len(args) >= 4 and args[0] == "DIRECTORY" and args[3] == "INHERITED":
                    ctx.inherited_directory_properties.add(args[2])

            case "get_cmake_property":
                # get_cmake_property(<variable> <property>)
                if len(args) == 2:
                    var_name, prop_name = args
                    ctx.check_unsupported_args(
                        cmd,
                        [prop_name]
                        if prop_name in ("COMMANDS", "COMPONENTS", "MACROS")
                        else [],
                        strict,
                    )
                    if prop_name == "VARIABLES":
                        value: str | None = ";".join(
                            sorted(
                                name
                                for name, var_value in ctx.variables.items()
                                if var_value != UNDEFINED_VAR_SENTINEL
                            )
                        )
                    elif prop_name == "CACHE_VARIABLES":
                        value = ";".join(sorted(ctx.cache_values))
                    else:
                        value = ctx.global_properties.get(prop_name)
                    ctx.variables[var_name] = "NOTFOUND" if value is None else value

            case "get_directory_property":
                handle_get_directory_property(ctx, cmd, args, strict)

            case "get_filename_component":
                handle_get_filename_component(ctx, cmd, args, strict)

            case "cmake_path":
                handle_cmake_path(ctx, cmd, args, strict)

            case "separate_arguments":
                handle_separate_arguments(ctx, cmd, args, strict)

            case "get_target_property":
                if len(args) >= 3:
                    var_name = args[0]
                    target_name = args[1]
                    prop_name = args[2]

                    value = ctx.target_property(target_name, prop_name)
                    ctx.variables[var_name] = (
                        f"{var_name}-NOTFOUND" if value is None else value
                    )

            case "target_link_libraries":
                if check_target_command(ctx, cmd, args, strict):
                    handle_target_link_libraries(ctx, cmd, args, strict)

            case "target_link_directories":
                if check_target_command(ctx, cmd, args, strict):
                    handle_target_link_directories(ctx, cmd, args, strict)

            case "target_sources":
                if check_target_command(ctx, cmd, args, strict):
                    handle_target_sources(ctx, cmd, args, strict)

            case "target_compile_features":
                if check_target_command(ctx, cmd, args, strict):
                    handle_target_compile_features(ctx, args)

            case "target_include_directories":
                if check_target_command(ctx, cmd, args, strict):
                    handle_target_include_directories(ctx, cmd, args, strict)

            case "target_compile_definitions":
                if check_target_command(ctx, cmd, args, strict):
                    handle_target_compile_definitions(ctx, cmd, args, strict)

            case "target_compile_options":
                if check_target_command(ctx, cmd, args, strict):
                    handle_target_compile_options(ctx, cmd, args, strict)

            case "target_link_options":
                if check_target_command(ctx, cmd, args, strict):
                    handle_target_link_options(ctx, cmd, args, strict)

            case "target_precompile_headers":
                if check_target_command(ctx, cmd, args, strict):
                    handle_target_precompile_headers(ctx, cmd, args, strict)

            case "include_directories":
                handle_include_directories(ctx, cmd, args, strict)

            case "write_basic_package_version_file":
                if not args:
                    frame.pc += 1
                    continue
                filename = args[0]
                version = None
                compatibility = None
                arch_independent = False
                arg_idx = 1
                while arg_idx < len(args):
                    token = args[arg_idx]
                    if token == "VERSION" and arg_idx + 1 < len(args):
                        version = args[arg_idx + 1]
                        arg_idx += 2
                    elif token == "COMPATIBILITY" and arg_idx + 1 < len(args):
                        compatibility = args[arg_idx + 1]
                        arg_idx += 2
                    elif token == "ARCH_INDEPENDENT":
                        arch_independent = True
                        arg_idx += 1
                    else:
                        arg_idx += 1

                if not version:
                    version = ctx.variables.get("PROJECT_VERSION")
                if not version or not compatibility:
                    if strict:
                        ctx.print_error(
                            "write_basic_package_version_file requires VERSION and COMPATIBILITY",
                            cmd.line,
                        )
                        sys.exit(1)
                    ctx.print_warning(
                        "write_basic_package_version_file missing VERSION or COMPATIBILITY",
                        cmd.line,
                    )
                    frame.pc += 1
                    continue

                output_path = Path(filename)
                if not output_path.is_absolute():
                    current_binary_dir = Path(
                        ctx.variables.get(
                            "CMAKE_CURRENT_BINARY_DIR", to_posix_path(ctx.build_dir)
                        )
                    )
                    output_path = current_binary_dir / output_path
                write_if_changed(
                    output_path,
                    _render_basic_package_version_file(
                        version,
                        compatibility,
                        arch_independent,
                        ctx,
                    ),
                )

            case "file":
                handle_file(ctx, cmd, args, strict)

            case "configure_file":
                handle_configure_file(ctx, cmd, args, strict)

            case "generate_export_header":
                handle_generate_export_header(ctx, cmd, args, strict)

            case "configure_package_config_file":
                # configure_package_config_file(<input> <output> INSTALL_DESTINATION <path> [PATH_VARS ...]
                #   [NO_SET_AND_CHECK_MACRO] [NO_CHECK_REQUIRED_COMPONENTS_MACRO])
                if len(args) < 2:
                    if strict:
                        ctx.print_error(
                            "configure_package_config_file requires input and output",
                            cmd.line,
                        )
                        sys.exit(1)
                    frame.pc += 1
                    continue

                input_path = args[0]
                output_path = args[1]
                install_destination = ""
                path_vars: list[str] = []
                no_set_and_check_macro = False
                no_check_required_components_macro = False

                option_tokens = {
                    "INSTALL_DESTINATION",
                    "PATH_VARS",
                    "NO_SET_AND_CHECK_MACRO",
                    "NO_CHECK_REQUIRED_COMPONENTS_MACRO",
                    "INSTALL_PREFIX",
                }
                idx = 2
                while idx < len(args):
                    token = args[idx]
                    if token == "INSTALL_DESTINATION" and idx + 1 < len(args):
                        install_destination = args[idx + 1]
                        idx += 2
                        continue
                    if token == "PATH_VARS":
                        idx += 1
                        while idx < len(args) and args[idx] not in option_tokens:
                            path_vars.append(args[idx])
                            idx += 1
                        continue
                    if token == "NO_SET_AND_CHECK_MACRO":
                        no_set_and_check_macro = True
                        idx += 1
                        continue
                    if token == "NO_CHECK_REQUIRED_COMPONENTS_MACRO":
                        no_check_required_components_macro = True
                        idx += 1
                        continue
                    if token == "INSTALL_PREFIX":
                        ctx.check_unsupported_args(cmd, [token], strict)
                        idx += 2 if idx + 1 < len(args) else 1
                        continue
                    idx += 1

                if not install_destination:
                    if strict:
                        ctx.print_error(
                            "configure_package_config_file requires INSTALL_DESTINATION",
                            cmd.line,
                        )
                        sys.exit(1)
                    frame.pc += 1
                    continue

                temp_vars: dict[str, str] = {
                    "PACKAGE_INIT": _render_package_init_block(
                        install_destination,
                        no_set_and_check_macro=no_set_and_check_macro,
                        no_check_required_components_macro=no_check_required_components_macro,
                    )
                }
                for var_name in path_vars:
                    temp_vars[f"PACKAGE_{var_name}"] = ctx.variables.get(var_name, "")

                saved_vars: dict[str, str] = {}
                missing_vars: set[str] = set()
                for var_name, value in temp_vars.items():
                    if var_name in ctx.variables:
                        saved_vars[var_name] = ctx.variables[var_name]
                    else:
                        missing_vars.add(var_name)
                    ctx.variables[var_name] = value

                try:
                    handle_configure_file(
                        ctx,
                        cmd,
                        [input_path, output_path, "@ONLY"],
                        strict,
                    )
                finally:
                    for var_name, value in saved_vars.items():
                        ctx.variables[var_name] = value
                    for var_name in missing_vars:
                        ctx.variables.pop(var_name, None)

            case "add_compile_options":
                # Directory-scoped compile options (inherit to subdirs, not parents).
                for arg in args:
                    ctx.compile_options.append(arg)
                    try:
                        abs_dir = str(ctx.current_source_dir.resolve())
                    except FileNotFoundError:
                        abs_dir = str(ctx.current_source_dir.absolute())
                    if abs_dir not in ctx.directory_properties:
                        ctx.directory_properties[abs_dir] = {}
                    existing = ctx.directory_properties[abs_dir].get("COMPILE_OPTIONS")
                    if existing:
                        ctx.directory_properties[abs_dir]["COMPILE_OPTIONS"] = (
                            existing + ";" + arg
                        )
                    else:
                        ctx.directory_properties[abs_dir]["COMPILE_OPTIONS"] = arg

            case "add_compile_definitions":
                # Directory-scoped compile definitions (inherit to subdirs, not parents).
                check_lone_dash_d(
                    ctx, cmd, [d for arg in args for d in arg.split(";")], strict
                )
                for arg in args:
                    ctx.compile_definitions.append(arg)
                    try:
                        abs_dir = str(ctx.current_source_dir.resolve())
                    except FileNotFoundError:
                        abs_dir = str(ctx.current_source_dir.absolute())
                    if abs_dir not in ctx.directory_properties:
                        ctx.directory_properties[abs_dir] = {}
                    existing = ctx.directory_properties[abs_dir].get(
                        "COMPILE_DEFINITIONS"
                    )
                    if existing:
                        ctx.directory_properties[abs_dir]["COMPILE_DEFINITIONS"] = (
                            existing + ";" + arg
                        )
                    else:
                        ctx.directory_properties[abs_dir]["COMPILE_DEFINITIONS"] = (
                            arg
                        )

            case "add_definitions":
                # Legacy form of add_compile_definitions. Arguments typically
                # look like -DFOO or -DFOO=1; strip the -D prefix so the
                # generator can re-add it uniformly.
                for arg in args:
                    if not arg:
                        continue
                    definition = (
                        arg.removeprefix("-D")
                    )
                    ctx.compile_definitions.append(definition)
                    try:
                        abs_dir = str(ctx.current_source_dir.resolve())
                    except FileNotFoundError:
                        abs_dir = str(ctx.current_source_dir.absolute())
                    if abs_dir not in ctx.directory_properties:
                        ctx.directory_properties[abs_dir] = {}
                    existing = ctx.directory_properties[abs_dir].get(
                        "COMPILE_DEFINITIONS"
                    )
                    if existing:
                        ctx.directory_properties[abs_dir]["COMPILE_DEFINITIONS"] = (
                            existing + ";" + definition
                        )
                    else:
                        ctx.directory_properties[abs_dir]["COMPILE_DEFINITIONS"] = (
                            definition
                        )

            case "add_custom_command":
                # Support TARGET form: add_custom_command(TARGET <name> POST_BUILD|PRE_BUILD|PRE_LINK COMMAND ...)
                if args and args[0] == "TARGET":
                    _add_custom_command_target(ctx, cmd, args, strict)
                else:
                    # Minimal support: add_custom_command(OUTPUT ... COMMAND ... DEPENDS ... MAIN_DEPENDENCY ... WORKING_DIRECTORY ... VERBATIM)
                    outputs: list[str] = []
                    byproducts: list[str] = []
                    command_list: list[list[str]] = []
                    depends: list[str] = []
                    main_dependency: str | None = None
                    working_directory: str | None = None
                    depfile: str | None = None
                    verbatim = False
                    uses_terminal = False
                    expand_lists = False
                    append = False
                    comment = ""
                    # IMPLICIT_DEPENDS takes pairs of a language and a file
                    implicit_depends_file = False
                    cc_unsupported: list[str] = []
                    arg_idx = 0
                    current_section = None
                    while arg_idx < len(args):
                        arg = args[arg_idx]
                        if arg in (
                            "OUTPUT",
                            "COMMAND",
                            "DEPENDS",
                            "MAIN_DEPENDENCY",
                            "WORKING_DIRECTORY",
                            "DEPFILE",
                            "IMPLICIT_DEPENDS",
                        ):
                            current_section = arg
                            if arg == "COMMAND":
                                command_list.append([])
                            implicit_depends_file = False
                        elif arg == "VERBATIM":
                            verbatim = True
                            current_section = None
                        elif arg == "USES_TERMINAL":
                            uses_terminal = True
                            current_section = None
                        elif arg == "COMMAND_EXPAND_LISTS":
                            expand_lists = True
                            current_section = None
                        elif arg == "APPEND":
                            append = True
                            current_section = None
                        elif arg in ("DEPENDS_EXPLICIT_ONLY", "CODEGEN"):
                            cc_unsupported.append(arg)
                            current_section = None
                        elif arg == "ARGS":
                            # Legacy CMake keyword; ignored.
                            pass
                        elif arg in (
                            "COMMENT",
                            "JOB_POOL",
                            "JOB_SERVER_AWARE",
                            "BYPRODUCTS",
                        ):
                            # The values of the JOB_* ones are ignored
                            current_section = arg
                        else:
                            if not arg:
                                arg_idx += 1
                                continue
                            section = current_section
                            if section == "IMPLICIT_DEPENDS":
                                # Like in CMake, the command depends on the
                                # file. Only the Makefile generators of CMake
                                # scan it for the files it includes, in the
                                # way of the language, so that isn't done.
                                if implicit_depends_file:
                                    section = "DEPENDS"
                                implicit_depends_file = not implicit_depends_file
                            if section == "OUTPUT":
                                outputs.extend(ctx.custom_command_outputs(arg))
                            elif section == "BYPRODUCTS":
                                byproducts.extend(ctx.custom_command_outputs(arg))
                            elif section == "COMMAND":
                                command_list[-1].append(arg)
                            elif section == "DEPENDS":
                                # Like in CMake, as it's given: the generator
                                # resolves it, when all targets are known.
                                depends.append(arg)
                            elif section == "MAIN_DEPENDENCY":
                                main_dependency = arg
                            elif section == "WORKING_DIRECTORY":
                                working_directory = arg
                            elif section == "DEPFILE":
                                depfile = arg
                            elif section == "COMMENT":
                                comment = arg
                        arg_idx += 1

                    if expand_lists and any(";" in a for c in command_list for a in c):
                        cc_unsupported.append("COMMAND_EXPAND_LISTS")
                    ctx.check_unsupported_args(cmd, cc_unsupported, strict)
                    if append:
                        _append_custom_command(
                            ctx, cmd, outputs, command_list, depends, strict
                        )
                    elif outputs and command_list:
                        ctx.custom_commands.append(
                            CustomCommand(
                                outputs=outputs,
                                commands=command_list,
                                depends=depends,
                                main_dependency=main_dependency,
                                working_directory=_custom_command_working_directory(
                                    ctx, working_directory
                                ),
                                verbatim=verbatim,
                                uses_terminal=uses_terminal,
                                defined_file=ctx.current_list_file,
                                defined_line=cmd.line,
                                byproducts=byproducts,
                                depfile=depfile,
                                binary_dir=ctx.variables.get(
                                    "CMAKE_CURRENT_BINARY_DIR",
                                    to_posix_path(ctx.build_dir),
                                ),
                                comment=comment,
                                source_dir=ctx.current_source_dir,
                            )
                        )

            case "add_custom_target":
                # Support: add_custom_target(<name> [ALL] [COMMAND cmd ...] [DEPENDS ...] [WORKING_DIRECTORY ...] [VERBATIM] [COMMENT ...])
                if not args:
                    if strict:
                        ctx.print_error(
                            "add_custom_target called with incorrect number of arguments",
                            cmd.line,
                        )
                        sys.exit(1)
                    frame.pc += 1
                    continue
                target_name = args[0]
                ct_commands: list[list[str]] = []
                ct_depends: list[str] = []
                ct_byproducts: list[str] = []
                ct_all = False
                ct_working_directory: str | None = None
                ct_verbatim = False
                ct_uses_terminal = False
                ct_comment = ""
                ct_section: str | None = None
                ct_expand_lists = False
                ct_unsupported: list[str] = []
                ct_idx = 1
                while ct_idx < len(args):
                    arg = args[ct_idx]
                    if arg == "ALL":
                        ct_all = True
                    elif arg in ("COMMAND", "DEPENDS", "WORKING_DIRECTORY", "COMMENT"):
                        ct_section = arg
                        if arg == "COMMAND":
                            ct_commands.append([])
                    elif arg in ("VERBATIM", "USES_TERMINAL", "COMMAND_EXPAND_LISTS"):
                        if arg == "VERBATIM":
                            ct_verbatim = True
                        elif arg == "USES_TERMINAL":
                            ct_uses_terminal = True
                        else:
                            ct_expand_lists = True
                        ct_section = None
                    elif arg == "ARGS":
                        # Legacy CMake keyword; ignored.
                        pass
                    elif arg in ("SOURCES", "BYPRODUCTS", "JOB_POOL", "JOB_SERVER_AWARE"):
                        ct_section = arg
                    else:
                        if not arg:
                            ct_idx += 1
                            continue
                        if ct_section == "BYPRODUCTS":
                            ct_byproducts.extend(ctx.custom_command_outputs(arg))
                        elif ct_section == "COMMAND":
                            ct_commands[-1].append(arg)
                        elif ct_section == "DEPENDS":
                            # As it's given, like in add_custom_command()
                            ct_depends.append(arg)
                        elif ct_section == "WORKING_DIRECTORY":
                            ct_working_directory = arg
                        elif ct_section == "COMMENT":
                            ct_comment = arg
                        elif ct_section == "SOURCES":
                            pass  # Ignored, only for IDE integration
                    ct_idx += 1
                if ct_expand_lists and any(";" in a for c in ct_commands for a in c):
                    ct_unsupported.append("COMMAND_EXPAND_LISTS")
                ctx.check_unsupported_args(cmd, ct_unsupported, strict)

                ct_properties: dict[str, str] = {}
                if not ct_all:
                    ct_properties["EXCLUDE_FROM_ALL"] = "TRUE"
                ctx.custom_targets.append(
                    CustomTarget(
                        name=target_name,
                        commands=ct_commands,
                        depends=ct_depends,
                        working_directory=_custom_command_working_directory(
                            ctx, ct_working_directory
                        ),
                        verbatim=ct_verbatim,
                        uses_terminal=ct_uses_terminal,
                        comment=ct_comment,
                        defined_file=ctx.current_list_file,
                        defined_line=cmd.line,
                        source_dir=ctx.current_source_dir,
                        binary_dir=ctx.variables.get(
                            "CMAKE_CURRENT_BINARY_DIR", to_posix_path(ctx.build_dir)
                        ),
                        properties=ct_properties,
                        byproducts=ct_byproducts,
                    )
                )

            case "add_dependencies":
                # add_dependencies(<target> [<target-dep>]...)
                if len(args) >= 2:
                    dep_target_name = ctx.expand_variables(
                        args[0], strict, cmd.line
                    )
                    dep_names = [
                        ctx.expand_variables(a, strict, cmd.line) for a in args[1:]
                    ]
                    target_exe = ctx.get_executable(dep_target_name)
                    target_lib = ctx.get_library(dep_target_name)
                    target_ct = next(
                        (ct for ct in ctx.custom_targets if ct.name == dep_target_name),
                        None,
                    )
                    if alias_rejected(
                        ctx,
                        cmd,
                        dep_target_name,
                        strict,
                        "Cannot add target-level dependencies to alias target"
                        f' "{dep_target_name}".',
                    ):
                        pass  # Reported, and not added to what it stands for
                    elif (
                        target := target_exe or target_lib or target_ct
                    ) is not None:
                        for dep in dep_names:
                            if (ctx.aliased_target(dep) or dep) == target.name:
                                # Like in CMake, a target doesn't depend on
                                # itself, also not through an alias.
                                if strict:
                                    ctx.print_warning(
                                        f'{cmd.name}: target "{target.name}"'
                                        " depends on itself, which is ignored",
                                        cmd.line,
                                    )
                            elif dep not in target.dependencies:
                                target.dependencies.append(dep)
                    elif strict:
                        ctx.print_error(
                            f"add_dependencies called on unknown target \"{dep_target_name}\"",
                            cmd.line,
                        )
                        sys.exit(1)
                    else:
                        ctx.print_warning(
                            f"add_dependencies called on unknown target \"{dep_target_name}\"",
                            cmd.line,
                        )

            case "add_test":
                # Support: add_test(NAME <name> COMMAND <command> ...
                #                   [WORKING_DIRECTORY <dir>])
                # Or: add_test(<name> <command> ...)
                if len(args) >= 2:
                    test_name = ""
                    test_command = []
                    test_working_directory: str | None = None
                    if args[0] == "NAME":
                        # NAME ... COMMAND ... [WORKING_DIRECTORY ...]
                        test_name = args[1]
                        if "COMMAND" in args:
                            cmd_idx = args.index("COMMAND")
                            # Collect command args until next keyword
                            cmd_args = []
                            for a in args[cmd_idx + 1 :]:
                                if a in (
                                    "WORKING_DIRECTORY",
                                    "CONFIGURATIONS",
                                    "COMMAND_EXPAND_LISTS",
                                ):
                                    break
                                cmd_args.append(a)
                            test_command = cmd_args
                        test_unsupported: list[str] = []
                        if "CONFIGURATIONS" in args:
                            cfg_idx = args.index("CONFIGURATIONS")
                            if args[cfg_idx + 1 : cfg_idx + 2] not in (
                                [],
                                [""],
                                ["COMMAND"],
                                ["WORKING_DIRECTORY"],
                                ["COMMAND_EXPAND_LISTS"],
                            ):
                                test_unsupported.append("CONFIGURATIONS")
                        if "COMMAND_EXPAND_LISTS" in args and any(
                            ";" in a for a in test_command
                        ):
                            test_unsupported.append("COMMAND_EXPAND_LISTS")
                        ctx.check_unsupported_args(cmd, test_unsupported, strict)
                        if "WORKING_DIRECTORY" in args:
                            wd_idx = args.index("WORKING_DIRECTORY")
                            if wd_idx + 1 < len(args):
                                test_working_directory = args[wd_idx + 1]
                    else:
                        # <name> <command> ...
                        test_name = args[0]
                        test_command = args[1:]

                    if test_name and test_command:
                        ctx.tests.append(
                            Test(
                                name=test_name,
                                command=test_command,
                                working_directory=test_working_directory,
                            )
                        )

            case "set_directory_properties":
                handle_set_directory_properties(ctx, cmd, args, strict)

            case "set_tests_properties":
                handle_set_tests_properties(ctx, cmd, args)

            case "get_test_property":
                handle_get_test_property(ctx, cmd, args, strict)

            case "get_source_file_property":
                handle_get_source_file_property(ctx, cmd, args, strict)

            case "set_source_files_properties":
                if "PROPERTIES" in args:
                    prop_idx = args.index("PROPERTIES")
                    files, scopes = source_file_scopes(
                        ctx, cmd, args[:prop_idx], strict
                    )
                    props = args[prop_idx + 1 :]

                    for scope, filename in (
                        (scope, f) for scope in scopes for f in files
                    ):
                        # Like set_property(SOURCE), so that e.g. the
                        # forward slashes of file(GLOB) results on Windows
                        # match the paths the generator looks up
                        expanded_filename = source_file_key(ctx, filename)
                        file_props = scope.setdefault(
                            expanded_filename, SourceFileProperties()
                        )

                        # Parse properties in pairs
                        i = 0
                        while i < len(props):
                            prop_name = props[i]
                            i += 1
                            if i < len(props):
                                prop_value = props[i]
                                i += 1
                                # Handle semicolon-separated lists in CMake
                                expanded_values = prop_value.split(";")

                                # Like in CMake, a list replaces what's set
                                # already, and an empty value clears it.
                                if prop_name == "OBJECT_DEPENDS":
                                    file_props.object_depends = [
                                        make_relative(
                                            str(ctx.current_source_dir / v),
                                            ctx.source_dir,
                                        )
                                        for v in expanded_values
                                        if v
                                    ]
                                elif prop_name == "INCLUDE_DIRECTORIES":
                                    file_props.include_directories = [
                                        make_relative(
                                            str(ctx.current_source_dir / v),
                                            ctx.source_dir,
                                        )
                                        for v in expanded_values
                                        if v
                                    ]
                                elif prop_name == "COMPILE_DEFINITIONS":
                                    file_props.compile_definitions = [
                                        v for v in expanded_values if v
                                    ]
                                elif prop_name == "COMPILE_OPTIONS":
                                    file_props.compile_options = [
                                        v for v in expanded_values if v
                                    ]
                                elif prop_name == "COMPILE_FLAGS":
                                    file_props.compile_flags = ";".join(
                                        expanded_values
                                    )
                                elif prop_name == "SKIP_PRECOMPILE_HEADERS":
                                    file_props.skip_precompile_headers = is_truthy(
                                        ";".join(expanded_values)
                                    )
                                else:
                                    file_props.properties[prop_name] = ";".join(
                                        expanded_values
                                    )
                            else:
                                ctx.print_warning(
                                    f"property '{prop_name}' has no value",
                                    cmd.line,
                                )

            case "source_group":
                # Visual Studio solution organization is not supported; ignore.
                pass

            case "find_program":
                handle_find_program(ctx, cmd, args, strict)

            case "find_path":
                handle_find_path(ctx, cmd, args, strict)

            case "find_file":
                handle_find_file(ctx, cmd, args, strict)

            case "find_library":
                handle_find_library(ctx, cmd, args, strict)

            case "find_package_handle_standard_args":
                handle_find_package_handle_standard_args(ctx, cmd, args)

            case "install":
                parse_install(ctx, cmd, args, strict)

            case "export":
                # Support export(TARGETS ... FILE <file> [NAMESPACE <ns>]) as a no-op
                # that materializes the requested export file.
                if "FILE" in args:
                    file_idx = args.index("FILE")
                    if file_idx + 1 < len(args):
                        export_file = Path(args[file_idx + 1])
                        if not export_file.is_absolute():
                            current_binary_dir = Path(
                                ctx.variables.get(
                                    "CMAKE_CURRENT_BINARY_DIR", to_posix_path(ctx.build_dir)
                                )
                            )
                            export_file = current_binary_dir / export_file
                        export_file.parent.mkdir(parents=True, exist_ok=True)
                        if not export_file.exists():
                            export_file.write_text(
                                "# Generated by cja: export() is partially supported.\n"
                            )

            case "find_package":
                if args:
                    ctx.check_unsupported_args(
                        cmd, unsupported_find_package_args(args), strict
                    )
                    package_name = args[0]
                    upper_args = {arg.upper() for arg in args[1:]}
                    required = "REQUIRED" in upper_args
                    no_module = "NO_MODULE" in upper_args
                    quiet = "QUIET" in upper_args or ctx.quiet
                    # The request is only visible during the call, and a call
                    # nested into a find module keeps its <Pkg>_FIND_REQUIRED.
                    find_request = save_find_request(ctx, package_name)
                    find_required_var = f"{package_name}_FIND_REQUIRED"
                    prev_required = find_request.get(find_required_var) == "TRUE"
                    ctx.variables[find_required_var] = (
                        "TRUE" if (required or prev_required) else "FALSE"
                    )
                    if handle_builtin_find_package(
                        ctx=ctx,
                        cmd=cmd,
                        args=args,
                        package_name=package_name,
                        required=required,
                        quiet=quiet,
                    ):
                        record_find_package_result(ctx, package_name, args)
                        restore_find_request(ctx, package_name, find_request)
                    else:
                        # Search for Find<PackageName>.cmake in CMAKE_MODULE_PATH
                        # and the built-in CJA modules (e.g. bundled FindGTest.cmake).
                        # NO_MODULE requests config-mode lookup only, which also
                        # avoids recursing into a Find module that calls it.
                        module_path = ctx.variables.get("CMAKE_MODULE_PATH", "")
                        search_dirs = module_path.split(";") if module_path else []
                        search_dirs.append(str(BUILTIN_MODULES_DIR))
                        if no_module:
                            search_dirs = []

                        found_file = None
                        for d in search_dirs:
                            # Resolve relative paths relative to current source dir or root?
                            # CMake usually expects them relative to root or absolute.
                            p = Path(d)
                            if not p.is_absolute():
                                p = ctx.source_dir / d

                            candidate = p / f"Find{package_name}.cmake"
                            if candidate.exists():
                                found_file = candidate
                                break

                        # Avoid infinite recursion when a Find module calls
                        # find_package(<Pkg> NO_MODULE) and we would otherwise
                        # include the same Find<Pkg>.cmake again.
                        if found_file:
                            try:
                                same_file = (
                                    found_file.resolve()
                                    == ctx.current_list_file.resolve()
                                )
                            except FileNotFoundError:
                                same_file = found_file == ctx.current_list_file
                            if same_file:
                                found_file = None

                        if found_file:
                            from .parser import parse_file

                            setup_find_module_request(ctx, package_name, args)
                            ctx.record_cmake_file(found_file)
                            find_commands = parse_file(found_file)
                            leave_find_module = ctx.enter_list_file(found_file)

                            def on_exit_find_module(
                                leave_find_module: Callable[[], None] = leave_find_module,
                                package_name: str = package_name,
                                args: list[str] = args,
                                find_request: dict[str, str] = find_request,
                            ) -> None:
                                leave_find_module()
                                record_find_package_result(ctx, package_name, args)
                                restore_find_request(ctx, package_name, find_request)

                            stack.append(
                                Frame(
                                    commands=find_commands,
                                    on_exit=on_exit_find_module,
                                    kind="include",
                                )
                            )
                            frame.pc += 1
                            continue
                        config = find_package_config_file(ctx, package_name, args)
                        if config is not None:
                            from .parser import parse_file

                            config_file, config_version = config
                            setup_find_module_request(ctx, package_name, args)
                            ctx.record_cmake_file(config_file)
                            config_commands = parse_file(config_file)
                            config_dir = to_posix_path(str(config_file.parent))
                            ctx.variables[f"{package_name}_DIR"] = config_dir
                            ctx.variables[f"{package_name}_CONFIG"] = to_posix_path(
                                str(config_file)
                            )
                            if config_version:
                                ctx.variables[f"{package_name}_VERSION"] = (
                                    config_version
                                )
                            # A config file only sets <Pkg>_FOUND to reject itself.
                            ctx.variables[f"{package_name}_FOUND"] = "TRUE"
                            saved_find_package_name = ctx.variables.get(
                                "CMAKE_FIND_PACKAGE_NAME"
                            )
                            ctx.variables["CMAKE_FIND_PACKAGE_NAME"] = package_name

                            leave_config_file = ctx.enter_list_file(config_file)

                            def on_exit_config(
                                leave_config_file: Callable[[], None] = leave_config_file,
                                saved_find_package_name: str
                                | None = saved_find_package_name,
                                package_name: str = package_name,
                                args: list[str] = args,
                                required: bool = required,
                                quiet: bool = quiet,
                                line: int = cmd.line,
                                find_request: dict[str, str] = find_request,
                            ) -> None:
                                leave_config_file()
                                if saved_find_package_name is None:
                                    ctx.variables.pop("CMAKE_FIND_PACKAGE_NAME", None)
                                else:
                                    ctx.variables["CMAKE_FIND_PACKAGE_NAME"] = (
                                        saved_find_package_name
                                    )
                                found = is_truthy(
                                    ctx.variables.get(f"{package_name}_FOUND", "")
                                )
                                value = "TRUE" if found else "FALSE"
                                ctx.variables[f"{package_name}_FOUND"] = value
                                ctx.variables[f"{package_name.upper()}_FOUND"] = value
                                record_find_package_result(ctx, package_name, args)
                                restore_find_request(ctx, package_name, find_request)
                                if not found and required:
                                    ctx.print_error(
                                        f"could not find package: {package_name}", line
                                    )
                                    raise SystemExit(1)
                                if not quiet:
                                    marker = status_marker(found)
                                    color = "green" if found else "red"
                                    print(f"{colored(marker, color)} {package_name}")

                            stack.append(
                                Frame(
                                    commands=config_commands,
                                    on_exit=on_exit_config,
                                    kind="include",
                                )
                            )
                            frame.pc += 1
                            continue
                        else:
                            # Unknown package
                            ctx.variables[f"{package_name}_FOUND"] = "FALSE"
                            record_find_package_result(ctx, package_name, args)
                            restore_find_request(ctx, package_name, find_request)
                            if required:
                                ctx.print_error(
                                    f"could not find package: {package_name}", cmd.line
                                )
                                raise SystemExit(1)
                            if not quiet:
                                print(
                                    f"{colored(status_marker(False), 'red')} {package_name}"
                                )

            case "flex_target":
                # FLEX_TARGET(<Name> <FlexInput> <FlexOutput>
                #             [COMPILE_FLAGS <flags>] [DEFINES_FILE <file>])
                if len(args) < 3:
                    if strict:
                        ctx.print_error(
                            "FLEX_TARGET requires Name, FlexInput, and FlexOutput",
                            cmd.line,
                        )
                        sys.exit(1)
                    frame.pc += 1
                    continue

                flex_name = args[0]
                flex_input = args[1]
                flex_output = args[2]
                flex_compile_flags: list[str] = []
                flex_defines_file: str | None = None

                arg_idx = 3
                while arg_idx < len(args):
                    token = args[arg_idx]
                    if token == "COMPILE_FLAGS" and arg_idx + 1 < len(args):
                        flex_compile_flags = shlex.split(args[arg_idx + 1])
                        arg_idx += 2
                    elif token == "DEFINES_FILE" and arg_idx + 1 < len(args):
                        flex_defines_file = args[arg_idx + 1]
                        arg_idx += 2
                    else:
                        if token == "OPTIONS":
                            ctx.check_unsupported_args(cmd, [token], strict)
                        arg_idx += 1

                flex_exe = ctx.variables.get("FLEX_EXECUTABLE", "") or "flex"
                current_binary_dir = Path(
                    ctx.variables.get(
                        "CMAKE_CURRENT_BINARY_DIR", to_posix_path(ctx.build_dir)
                    )
                )

                def _absolute_against(path_str: str, base: Path) -> str:
                    p = Path(path_str)
                    if p.is_absolute():
                        return str(p)
                    return str((base / p).resolve())

                input_abs = _absolute_against(flex_input, ctx.current_source_dir)
                input_rel = make_relative(input_abs, ctx.source_dir)

                # Like in CMake's FindFLEX, a relative FlexOutput is about
                # CMAKE_CURRENT_BINARY_DIR, and FLEX_<Name>_INPUT and
                # FLEX_<Name>_OUTPUTS are full paths. The command runs in the
                # top-level source directory, with the paths relative to it.
                output_abs = _absolute_against(flex_output, current_binary_dir)
                output_arg = make_relative(output_abs, ctx.source_dir)

                flex_outputs_abs = [output_abs]
                header_arg: str | None = None
                if flex_defines_file:
                    header_abs = _absolute_against(
                        flex_defines_file, current_binary_dir
                    )
                    header_arg = make_relative(header_abs, ctx.source_dir)
                    flex_outputs_abs.append(header_abs)

                flex_cmd = [flex_exe]
                if header_arg:
                    flex_cmd.append(f"--header-file={header_arg}")
                flex_cmd.extend(flex_compile_flags)
                flex_cmd.extend(["-o", output_arg, input_rel])

                ctx.custom_commands.append(
                    CustomCommand(
                        outputs=[
                            ctx.custom_command_output(p) for p in flex_outputs_abs
                        ],
                        commands=[flex_cmd],
                        depends=[to_posix_path(input_abs)],
                        main_dependency=to_posix_path(input_abs),
                        working_directory=None,
                        verbatim=False,
                        defined_file=ctx.current_list_file,
                        defined_line=cmd.line,
                        binary_dir=to_posix_path(current_binary_dir),
                        source_dir=ctx.current_source_dir,
                    )
                )

                ctx.variables[f"FLEX_{flex_name}_DEFINED"] = "TRUE"
                ctx.variables[f"FLEX_{flex_name}_OUTPUTS"] = ";".join(
                    to_posix_path(p) for p in flex_outputs_abs
                )
                ctx.variables[f"FLEX_{flex_name}_INPUT"] = to_posix_path(input_abs)
                ctx.variables[f"FLEX_{flex_name}_COMPILE_FLAGS"] = " ".join(
                    flex_compile_flags
                )
                if flex_defines_file:
                    # As it's given, like in CMake
                    ctx.variables[f"FLEX_{flex_name}_OUTPUT_HEADER"] = flex_defines_file

            case "bison_target":
                # BISON_TARGET(<Name> <BisonInput> <BisonOutput>
                #              [COMPILE_FLAGS <flags>]
                #              [DEFINES_FILE <file>]
                #              [REPORT_FILE <file>]
                #              [VERBOSE] [REPORT])
                if len(args) < 3:
                    if strict:
                        ctx.print_error(
                            "BISON_TARGET requires Name, BisonInput, and BisonOutput",
                            cmd.line,
                        )
                        sys.exit(1)
                    frame.pc += 1
                    continue

                bison_name = args[0]
                bison_input = args[1]
                bison_output = args[2]
                bison_compile_flags: list[str] = []
                bison_defines_file: str | None = None
                bison_report_file: str | None = None

                arg_idx = 3
                while arg_idx < len(args):
                    token = args[arg_idx]
                    if token == "COMPILE_FLAGS" and arg_idx + 1 < len(args):
                        bison_compile_flags = shlex.split(args[arg_idx + 1])
                        arg_idx += 2
                    elif token == "DEFINES_FILE" and arg_idx + 1 < len(args):
                        bison_defines_file = args[arg_idx + 1]
                        arg_idx += 2
                    elif token == "REPORT_FILE" and arg_idx + 1 < len(args):
                        bison_report_file = args[arg_idx + 1]
                        arg_idx += 2
                    else:
                        if token in ("VERBOSE", "REPORT", "OPTIONS"):
                            ctx.check_unsupported_args(cmd, [token], strict)
                        arg_idx += 1

                bison_exe = ctx.variables.get("BISON_EXECUTABLE", "") or "bison"
                bison_current_binary_dir = Path(
                    ctx.variables.get(
                        "CMAKE_CURRENT_BINARY_DIR", to_posix_path(ctx.build_dir)
                    )
                )

                def _bison_input_absolute(path_str: str) -> str:
                    p = Path(path_str)
                    if p.is_absolute():
                        return str(p)
                    return str((ctx.current_source_dir / p).resolve())

                def _bison_output_absolute(
                    path_str: str, binary_dir: Path = bison_current_binary_dir
                ) -> str:
                    p = Path(path_str)
                    if p.is_absolute():
                        return str(p)
                    return str((binary_dir / p).resolve())

                # Like in CMake's FindBISON, a relative BisonOutput is about
                # CMAKE_CURRENT_BINARY_DIR, BISON_<Name>_INPUT is a full path,
                # and BISON_<Name>_OUTPUT_SOURCE, _OUTPUT_HEADER and _OUTPUTS
                # are the paths as they're given. The command runs in the
                # top-level source directory, with the paths relative to it.
                input_abs = _bison_input_absolute(bison_input)
                input_rel = make_relative(input_abs, ctx.source_dir)

                output_abs = _bison_output_absolute(bison_output)
                output_arg = make_relative(output_abs, ctx.source_dir)

                # Default header: replace source extension with .h/.hpp counterpart.
                output_suffix = Path(bison_output).suffix
                suffix_map = {".cpp": ".hpp", ".cxx": ".hxx", ".cc": ".hh", ".C": ".H"}
                default_header = bison_output.removesuffix(
                    output_suffix
                ) + suffix_map.get(output_suffix, ".h")
                header_source = bison_defines_file or default_header

                header_abs = _bison_output_absolute(header_source)
                header_arg = make_relative(header_abs, ctx.source_dir)

                bison_outputs = [bison_output, header_source]
                bison_outputs_abs = [output_abs, header_abs]

                report_arg: str | None = None
                if bison_report_file:
                    report_abs = _bison_output_absolute(bison_report_file)
                    report_arg = make_relative(report_abs, ctx.source_dir)
                    bison_outputs.append(to_posix_path(report_abs))
                    bison_outputs_abs.append(report_abs)
                    ctx.variables[f"BISON_{bison_name}_REPORT_FILE"] = to_posix_path(
                        report_abs
                    )

                bison_cmd = [bison_exe]
                bison_cmd.append(f"--defines={header_arg}")
                if report_arg:
                    bison_cmd.append(f"--report-file={report_arg}")
                bison_cmd.extend(bison_compile_flags)
                bison_cmd.extend(["-o", output_arg, input_rel])

                ctx.custom_commands.append(
                    CustomCommand(
                        outputs=[
                            ctx.custom_command_output(p) for p in bison_outputs_abs
                        ],
                        commands=[bison_cmd],
                        depends=[to_posix_path(input_abs)],
                        main_dependency=to_posix_path(input_abs),
                        working_directory=None,
                        verbatim=False,
                        defined_file=ctx.current_list_file,
                        defined_line=cmd.line,
                        binary_dir=to_posix_path(bison_current_binary_dir),
                        source_dir=ctx.current_source_dir,
                    )
                )

                ctx.variables[f"BISON_{bison_name}_DEFINED"] = "TRUE"
                ctx.variables[f"BISON_{bison_name}_INPUT"] = to_posix_path(input_abs)
                ctx.variables[f"BISON_{bison_name}_OUTPUT_SOURCE"] = bison_output
                ctx.variables[f"BISON_{bison_name}_OUTPUT_HEADER"] = header_source
                ctx.variables[f"BISON_{bison_name}_OUTPUTS"] = ";".join(bison_outputs)
                ctx.variables[f"BISON_{bison_name}_COMPILE_FLAGS"] = " ".join(
                    bison_compile_flags
                )

            case "add_flex_bison_dependency":
                handle_add_flex_bison_dependency(ctx, cmd, args, strict)

            case "pkg_check_modules" | "pkg_search_module":
                # pkg_search_module() is pkg_check_modules() for the first of
                # the modules that exists.
                if args:
                    prefix = args[0]
                    pkg_args = args[1:]

                    is_required = "REQUIRED" in pkg_args
                    is_quiet = "QUIET" in pkg_args or ctx.quiet
                    is_imported_target = "IMPORTED_TARGET" in pkg_args

                    modules = [
                        arg
                        for arg in pkg_args
                        if arg
                        not in (
                            "REQUIRED",
                            "QUIET",
                            "NO_CMAKE_PATH",
                            "NO_CMAKE_ENVIRONMENT_PATH",
                            "IMPORTED_TARGET",
                            "GLOBAL",
                        )
                    ]

                    import re as _re

                    def _split_version(module: str) -> tuple[str, str]:
                        """"foo>=1.0" -> ("foo", "foo >= 1.0")"""
                        ver_match = _re.match(
                            r"^([A-Za-z0-9_.+-]+)\s*(>=|<=|=)\s*(.+)$", module
                        )
                        if ver_match:
                            mod_name = ver_match.group(1)
                            return (
                                mod_name,
                                f"{mod_name} {ver_match.group(2)} {ver_match.group(3)}",
                            )
                        return module, module

                    searched_modules = modules
                    if cmd.name == "pkg_search_module":
                        modules = []
                        for module in searched_modules:
                            try:
                                exists = subprocess.run(
                                    ["pkg-config", "--exists", _split_version(module)[1]],
                                    capture_output=True,
                                    check=False,
                                )
                            except FileNotFoundError:
                                break
                            if exists.returncode == 0:
                                modules = [module]
                                break

                    if not modules and searched_modules:
                        # pkg_search_module() found none of them
                        if not is_quiet:
                            print(
                                f"{colored(status_marker(False), 'red')} {', '.join(searched_modules)}"
                            )
                        ctx.variables[f"{prefix}_FOUND"] = "0"
                        if is_required:
                            ctx.print_error(
                                f"could not find any of the modules: {', '.join(searched_modules)}",
                                cmd.line,
                            )
                            raise SystemExit(1)

                    if modules:
                        found_all = True
                        # Like FindPkgConfig: with one module, its version etc.
                        # are <prefix>_VERSION, otherwise <prefix>_<module>_VERSION.
                        module_vars: dict[str, str] = {}
                        all_cflags = []
                        all_libs = []
                        all_include_dirs = []
                        all_lib_dirs = []
                        all_libraries = []
                        all_includedirs = []
                        all_libdirs = []
                        all_prefixes = []
                        all_cflags_other: list[str] = []
                        all_ldflags_other: list[str] = []

                        for module in modules:
                            mod_name, exists_arg = _split_version(module)
                            module_prefix = (
                                prefix if len(modules) == 1 else f"{prefix}_{mod_name}"
                            )
                            try:
                                result = subprocess.run(
                                    ["pkg-config", "--exists", exists_arg],
                                    capture_output=True,
                                    check=False,
                                )
                                if result.returncode != 0:
                                    found_all = False
                                    break

                                version_res = subprocess.run(
                                    ["pkg-config", "--modversion", mod_name],
                                    capture_output=True,
                                    text=True,
                                    check=False,
                                )
                                module_vars[f"{module_prefix}_VERSION"] = (
                                    version_res.stdout.strip()
                                )

                                cflags_res = subprocess.run(
                                    ["pkg-config", "--cflags", mod_name],
                                    capture_output=True,
                                    text=True,
                                    check=False,
                                )
                                cflags_out = cflags_res.stdout.strip()
                                all_cflags.append(cflags_out)
                                for entry in shlex.split(cflags_out):
                                    if entry.startswith("-I"):
                                        all_include_dirs.append(entry[2:])

                                libs_res = subprocess.run(
                                    ["pkg-config", "--libs", mod_name],
                                    capture_output=True,
                                    text=True,
                                    check=False,
                                )
                                libs_out = libs_res.stdout.strip()
                                all_libs.append(libs_out)
                                for entry in shlex.split(libs_out):
                                    if entry.startswith("-l"):
                                        all_libraries.append(entry[2:])
                                    elif entry.startswith("-L"):
                                        all_lib_dirs.append(entry[2:])

                                # The flags that aren't -I, or -l and -L
                                for option, other_flags in (
                                    ("--cflags-only-other", all_cflags_other),
                                    ("--libs-only-other", all_ldflags_other),
                                ):
                                    other_res = subprocess.run(
                                        ["pkg-config", option, mod_name],
                                        capture_output=True,
                                        text=True,
                                        check=False,
                                    )
                                    other_flags.extend(shlex.split(other_res.stdout))

                                # Fetch standard variables
                                for var_name, target_list in [
                                    ("includedir", all_includedirs),
                                    ("libdir", all_libdirs),
                                    ("prefix", all_prefixes),
                                ]:
                                    module_vars[
                                        f"{module_prefix}_{var_name.upper()}"
                                    ] = ""
                                    var_res = subprocess.run(
                                        [
                                            "pkg-config",
                                            f"--variable={var_name}",
                                            mod_name,
                                        ],
                                        capture_output=True,
                                        text=True,
                                        check=False,
                                    )
                                    if var_res.returncode == 0:
                                        val = var_res.stdout.strip()
                                        module_vars[
                                            f"{module_prefix}_{var_name.upper()}"
                                        ] = val
                                        if val:
                                            target_list.append(val)

                            except FileNotFoundError:
                                found_all = False
                                break

                        if found_all:
                            if not is_quiet:
                                print(
                                    f"{colored(status_marker(True), 'green')} {', '.join(modules)}"
                                )
                            ctx.variables[f"{prefix}_FOUND"] = "1"
                            cflags = " ".join(all_cflags)
                            libs = " ".join(all_libs)

                            ctx.variables[f"{prefix}_INCLUDE_DIRS"] = ";".join(
                                list(dict.fromkeys(all_include_dirs))
                            )
                            ctx.variables[f"{prefix}_LIBRARIES"] = ";".join(
                                list(dict.fromkeys(all_libraries))
                            )
                            ctx.variables[f"{prefix}_LINK_LIBRARIES"] = ";".join(
                                shlex.split(libs)
                            )
                            ctx.variables[f"{prefix}_LIBRARY_DIRS"] = ";".join(
                                list(dict.fromkeys(all_lib_dirs))
                            )
                            ctx.variables[f"{prefix}_INCLUDEDIR"] = ";".join(
                                list(dict.fromkeys(all_includedirs))
                            )
                            ctx.variables[f"{prefix}_LIBDIR"] = ";".join(
                                list(dict.fromkeys(all_libdirs))
                            )
                            ctx.variables[f"{prefix}_PREFIX"] = ";".join(
                                list(dict.fromkeys(all_prefixes))
                            )
                            ctx.variables[f"{prefix}_CFLAGS"] = cflags
                            ctx.variables[f"{prefix}_CFLAGS_OTHER"] = ";".join(
                                all_cflags_other
                            )
                            ctx.variables[f"{prefix}_LDFLAGS"] = libs
                            ctx.variables[f"{prefix}_LDFLAGS_OTHER"] = ";".join(
                                all_ldflags_other
                            )
                            ctx.variables.update(module_vars)
                            if cmd.name == "pkg_search_module":
                                ctx.variables[f"{prefix}_MODULE_NAME"] = (
                                    _split_version(modules[0])[0]
                                )

                            if is_imported_target:
                                # Create imported target PkgConfig::<prefix>
                                ctx.imported_targets[f"PkgConfig::{prefix}"] = (
                                    ImportedTarget(
                                        cflags=cflags,
                                        libs=libs,
                                        properties={
                                            "INTERFACE_INCLUDE_DIRECTORIES": ctx.variables[
                                                f"{prefix}_INCLUDE_DIRS"
                                            ],
                                            "INTERFACE_COMPILE_OPTIONS": ";".join(
                                                f
                                                for f in shlex.split(cflags)
                                                if not f.startswith("-I")
                                            ),
                                        },
                                    )
                                )
                        else:
                            if not is_quiet:
                                print(
                                    f"{colored(status_marker(False), 'red')} {', '.join(modules)}"
                                )
                            ctx.variables[f"{prefix}_FOUND"] = "0"
                            if is_required:
                                ctx.print_error(
                                    f"could not find modules: {', '.join(modules)}",
                                    cmd.line,
                                )
                                raise SystemExit(1)

            case "pkg_get_variable":
                handle_pkg_get_variable(ctx, cmd, args)

            case "message":
                handle_message(ctx, cmd, args)

            case "enable_testing":
                assert len(args) == 0
                # stub

            case "mark_as_advanced":
                pass  # not needed because we don't have a GUI (yet?)

            case "block" | "endblock":
                # Stubbed: cja treats all policies as NEW and does not model
                # CMake's per-block scopes, so block(SCOPE_FOR POLICIES) is a
                # no-op. SCOPE_FOR VARIABLES would technically leak — accepted
                # as a practical compromise until a real scope frame is needed.
                pass

            case "execute_process":
                # Parse execute_process arguments
                commands_list: list[list[str]] = []
                current_command: list[str] = []
                working_directory: str | None = None
                result_variable: str | None = None
                results_variable: str | None = None
                output_variable: str | None = None
                error_variable: str | None = None
                output_quiet = False
                error_quiet = False
                output_strip = False
                error_strip = False
                command_error_is_fatal: str | None = None
                # The files of OUTPUT_FILE and ERROR_FILE
                redirections: dict[str, str] = {}

                arg_idx = 0
                while arg_idx < len(args):
                    arg = args[arg_idx]
                    if arg == "COMMAND":
                        if current_command:
                            commands_list.append(current_command)
                        current_command = []
                    elif arg == "WORKING_DIRECTORY":
                        arg_idx += 1
                        if arg_idx < len(args):
                            working_directory = args[arg_idx]
                    elif arg == "RESULT_VARIABLE":
                        arg_idx += 1
                        if arg_idx < len(args):
                            result_variable = args[arg_idx]
                    elif arg == "RESULTS_VARIABLE":
                        arg_idx += 1
                        if arg_idx < len(args):
                            results_variable = args[arg_idx]
                    elif arg == "OUTPUT_VARIABLE":
                        arg_idx += 1
                        if arg_idx < len(args):
                            output_variable = args[arg_idx]
                    elif arg == "ERROR_VARIABLE":
                        arg_idx += 1
                        if arg_idx < len(args):
                            error_variable = args[arg_idx]
                    elif arg == "OUTPUT_QUIET":
                        output_quiet = True
                    elif arg == "ERROR_QUIET":
                        error_quiet = True
                    elif arg == "OUTPUT_STRIP_TRAILING_WHITESPACE":
                        output_strip = True
                    elif arg == "ERROR_STRIP_TRAILING_WHITESPACE":
                        error_strip = True
                    elif arg in ("OUTPUT_FILE", "ERROR_FILE"):
                        arg_idx += 1
                        if arg_idx < len(args):
                            redirections[arg] = args[arg_idx]
                    elif arg in ("INPUT_FILE", "TIMEOUT"):
                        ctx.check_unsupported_args(cmd, [arg], strict)
                        arg_idx += 1
                    elif arg in ("COMMAND_ECHO", "ENCODING"):
                        # Skip options without effect on the result
                        arg_idx += 1
                    elif arg in ("ECHO_OUTPUT_VARIABLE", "ECHO_ERROR_VARIABLE"):
                        pass
                    elif arg == "COMMAND_ERROR_IS_FATAL":
                        arg_idx += 1
                        if arg_idx < len(args):
                            command_error_is_fatal = args[arg_idx]
                    else:
                        # Part of current command
                        current_command.append(arg)
                    arg_idx += 1

                if current_command:
                    commands_list.append(current_command)

                if commands_list:
                    stdout_setting = None
                    stderr_setting = None
                    if output_quiet:
                        stdout_setting = subprocess.DEVNULL
                    elif output_variable:
                        stdout_setting = subprocess.PIPE
                    if error_quiet:
                        stderr_setting = subprocess.DEVNULL
                    elif error_variable:
                        stderr_setting = subprocess.PIPE

                    # Match CMake: unquoted variable references that expand to
                    # empty produce no argument. An empty command (e.g. only
                    # undefined variables were referenced) is treated like
                    # "command not found" rather than crashing.
                    returncodes, stdout_text, stderr_text = _run_redirected_pipeline(
                        ctx,
                        cmd,
                        [[a for a in c if a != ""] for c in commands_list],
                        working_directory,
                        stdout_setting,
                        stderr_setting,
                        redirections,
                    )
                    exit_codes = [1 if code is None else code for code in returncodes]

                    if command_error_is_fatal:
                        fatal_kind = command_error_is_fatal.upper()
                        checked = list(enumerate(returncodes))
                        if fatal_kind == "LAST":
                            checked = checked[-1:]
                        for idx, code in checked:
                            if code is None:
                                reason = (
                                    "empty command"
                                    if not commands_list[idx]
                                    else "command not found"
                                )
                                ctx.print_error(
                                    f"execute_process failed: {reason}", cmd.line
                                )
                                raise SystemExit(1)
                            if code != 0:
                                ctx.print_error(
                                    f"execute_process failed with exit code {code}",
                                    cmd.line,
                                )
                                raise SystemExit(1)

                    if result_variable:
                        ctx.variables[result_variable] = str(exit_codes[-1])
                    if results_variable:
                        ctx.variables[results_variable] = ";".join(
                            str(code) for code in exit_codes
                        )

                    if output_variable:
                        output = "" if output_quiet else stdout_text
                        if output_strip:
                            output = output.rstrip()
                        ctx.variables[output_variable] = output

                    if error_variable:
                        error = "" if error_quiet else stderr_text
                        if error_strip:
                            error = error.rstrip()
                        ctx.variables[error_variable] = error

            case _:
                # Check if this is a user-defined function or macro call
                name = cmd.name.lower()
                if name in ctx.functions:
                    func_def = ctx.functions[name]
                    # Save current variables for function scope
                    saved_vars = ctx.variables.copy()
                    saved_current_source_dir = ctx.current_source_dir
                    saved_current_list_file = ctx.current_list_file
                    saved_parent_directory = ctx.parent_directory
                    saved_binary_dir = ctx.variables.get(
                        "CMAKE_CURRENT_BINARY_DIR", to_posix_path(ctx.build_dir)
                    )

                    # Set up function arguments
                    ctx.variables["ARGC"] = str(len(args))
                    ctx.variables["ARGV"] = ";".join(args)
                    for idx, arg in enumerate(args):
                        ctx.variables[f"ARGV{idx}"] = arg
                    for idx, param in enumerate(func_def.params):
                        if idx < len(args):
                            ctx.variables[param] = args[idx]
                        else:
                            ctx.variables[param] = ""
                    extra_args = args[len(func_def.params) :]
                    ctx.variables["ARGN"] = ";".join(extra_args)
                    ctx.variables["CMAKE_CURRENT_FUNCTION"] = func_def.name
                    ctx.variables["CMAKE_CURRENT_FUNCTION_LIST_FILE"] = to_posix_path(
                        func_def.defining_file
                    )
                    ctx.variables["CMAKE_CURRENT_FUNCTION_LIST_DIR"] = to_posix_path(
                        func_def.defining_file.parent
                    )
                    ctx.variables["CMAKE_CURRENT_FUNCTION_LIST_LINE"] = str(func_def.line)

                    saved_parent_scope_vars = ctx.parent_scope_vars
                    ctx.parent_scope_vars = {}

                    # In CMake, CMAKE_CURRENT_LIST_* inside a function reflects
                    # the caller's currently processed list file, not the file
                    # where the function was originally defined. Diagnostics
                    # point into the latter, though.
                    ctx.current_list_file = func_def.defining_file

                    def on_exit_function(
                        saved_vars: TrackedDict = saved_vars,
                        saved_current_source_dir: Path = saved_current_source_dir,
                        saved_current_list_file: Path = saved_current_list_file,
                        saved_parent_directory: str = saved_parent_directory,
                        saved_binary_dir: str = saved_binary_dir,
                        saved_parent_scope_vars: dict[
                            str, str | None
                        ] = saved_parent_scope_vars,
                    ) -> None:
                        cache_updates = ctx.cache_updates()
                        for var_name, var_value in ctx.parent_scope_vars.items():
                            if var_value is None:
                                saved_vars[var_name] = UNDEFINED_VAR_SENTINEL
                            else:
                                saved_vars[var_name] = var_value
                        ctx.parent_scope_vars = saved_parent_scope_vars
                        ctx.current_source_dir = saved_current_source_dir
                        ctx.current_list_file = saved_current_list_file
                        ctx.parent_directory = saved_parent_directory
                        ctx.variables = saved_vars
                        ctx.apply_cache_updates(cache_updates)
                        ctx.variables["CMAKE_CURRENT_SOURCE_DIR"] = to_posix_path(
                            saved_current_source_dir
                        )
                        ctx.variables["CMAKE_CURRENT_BINARY_DIR"] = saved_binary_dir

                    frame.pc += 1
                    stack.append(
                        Frame(
                            commands=func_def.body,
                            on_exit=on_exit_function,
                            kind="function",
                        )
                    )
                    continue
                elif name in ctx.macros:
                    macro_def = ctx.macros[name]
                    if len(args) < len(macro_def.params):
                        # Like in CMake
                        ctx.print_error(
                            "Macro invoked with incorrect arguments for macro"
                            f" named: {macro_def.name}",
                            cmd.line,
                        )
                        sys.exit(1)
                    # Macros don't create a new scope - they operate in the caller's scope
                    saved_current_source_dir = ctx.current_source_dir
                    saved_current_list_file = ctx.current_list_file
                    saved_parent_directory = ctx.parent_directory
                    saved_binary_dir = ctx.variables.get(
                        "CMAKE_CURRENT_BINARY_DIR", to_posix_path(ctx.build_dir)
                    )

                    def on_exit(
                        saved_current_source_dir: Path = saved_current_source_dir,
                        saved_current_list_file: Path = saved_current_list_file,
                        saved_parent_directory: str = saved_parent_directory,
                        saved_binary_dir: str = saved_binary_dir,
                    ) -> None:
                        ctx.current_source_dir = saved_current_source_dir
                        ctx.current_list_file = saved_current_list_file
                        ctx.parent_directory = saved_parent_directory
                        ctx.variables["CMAKE_CURRENT_SOURCE_DIR"] = to_posix_path(
                            saved_current_source_dir
                        )
                        ctx.variables["CMAKE_CURRENT_BINARY_DIR"] = saved_binary_dir

                    # Like in functions, CMAKE_CURRENT_LIST_* stay the caller's,
                    # but diagnostics point into the file defining the macro.
                    ctx.current_list_file = macro_def.defining_file
                    frame.pc += 1
                    stack.append(
                        Frame(commands=macro_commands(macro_def, args), on_exit=on_exit)
                    )
                    continue
                elif strict:
                    ctx.print_error(f"unsupported command: {cmd.name}()", cmd.line)
                    sys.exit(1)
                # Ignore unknown commands by default

        frame.pc += 1
