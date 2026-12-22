"""Choosing the compilers and detecting what CMake provides about them."""

import functools
import os
import platform
import re
import shlex
import subprocess
from pathlib import Path

from .build_context import BuildContext, default_c_compiler, default_cxx_compiler
from .utils import is_off, split_flags, to_posix_path

# CMAKE_<LANG>_COMPILE_FEATURES as CMake reports them for current GCC and
# Clang, one line per standard.
_C_COMPILE_FEATURES = (
    "c_std_90;c_function_prototypes;"
    "c_std_99;c_restrict;c_variadic_macros;"
    "c_std_11;c_static_assert;"
    "c_std_17;"
    "c_std_23"
)
_CXX_COMPILE_FEATURES = (
    "cxx_std_98;cxx_template_template_parameters;"
    "cxx_std_11;cxx_alias_templates;cxx_alignas;cxx_alignof;cxx_attributes;"
    "cxx_auto_type;cxx_constexpr;cxx_decltype;"
    "cxx_decltype_incomplete_return_types;cxx_default_function_template_args;"
    "cxx_defaulted_functions;cxx_defaulted_move_initializers;"
    "cxx_delegating_constructors;cxx_deleted_functions;"
    "cxx_enum_forward_declarations;cxx_explicit_conversions;"
    "cxx_extended_friend_declarations;cxx_extern_templates;cxx_final;"
    "cxx_func_identifier;cxx_generalized_initializers;"
    "cxx_inheriting_constructors;cxx_inline_namespaces;cxx_lambdas;"
    "cxx_local_type_template_args;cxx_long_long_type;cxx_noexcept;"
    "cxx_nonstatic_member_init;cxx_nullptr;cxx_override;cxx_range_for;"
    "cxx_raw_string_literals;cxx_reference_qualified_functions;"
    "cxx_right_angle_brackets;cxx_rvalue_references;cxx_sizeof_member;"
    "cxx_static_assert;cxx_strong_enums;cxx_thread_local;"
    "cxx_trailing_return_types;cxx_unicode_literals;"
    "cxx_uniform_initialization;cxx_unrestricted_unions;cxx_user_literals;"
    "cxx_variadic_macros;cxx_variadic_templates;"
    "cxx_std_14;cxx_aggregate_default_initializers;cxx_attribute_deprecated;"
    "cxx_binary_literals;cxx_contextual_conversions;cxx_decltype_auto;"
    "cxx_digit_separators;cxx_generic_lambdas;cxx_lambda_init_captures;"
    "cxx_relaxed_constexpr;cxx_return_type_deduction;cxx_variable_templates;"
    "cxx_std_17;"
    "cxx_std_20;"
    "cxx_std_23;"
    "cxx_std_26"
)


def _infer_compiler_id(compiler: str) -> str:
    """Infer CMake-style compiler ID from a compiler command."""
    parts = shlex.split(compiler) if compiler else []
    if not parts:
        return "Unknown"
    tool = parts[0]
    if Path(tool).name.lower() in ("ccache", "sccache") and len(parts) > 1:
        tool = parts[1]
    base = Path(tool).name.lower()

    if "clang" in base:
        return "Clang"
    if base in ("gcc", "g++") or base.startswith(("gcc-", "g++-")):
        return "GNU"

    # Fallback for generic compiler driver names like cc/c++.
    try:
        out = subprocess.check_output(
            parts + ["--version"],
            stderr=subprocess.STDOUT,
            text=True,
        ).lower()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return "Unknown"

    if "clang" in out:
        return "Clang"
    if "gcc" in out or "gnu" in out:
        return "GNU"

    return "Unknown"


def _infer_compiler_version(compiler: str) -> str:
    """Infer compiler version (major.minor.patch) from a compiler command."""
    parts = shlex.split(compiler) if compiler else []
    if not parts:
        return ""
    tool = parts[0]
    if Path(tool).name.lower() in ("ccache", "sccache") and len(parts) > 1:
        tool = parts[1]
    cmd = [tool] + parts[1:] + ["--version"]
    try:
        out = subprocess.check_output(
            cmd,
            stderr=subprocess.STDOUT,
            text=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        return ""

    # Extract first semver-like token.
    match = re.search(r"\b(\d+)\.(\d+)(?:\.(\d+))?\b", out)
    if not match:
        return ""
    major = match.group(1)
    minor = match.group(2)
    patch = match.group(3) or "0"
    return f"{major}.{minor}.{patch}"


def _parse_include_search_list(output: str) -> list[str]:
    """The directories of the ``#include <...>`` search list that ``-v`` prints."""
    dirs: list[str] = []
    in_list = False
    for line in output.splitlines():
        if line.startswith("#include <...> search starts here:"):
            in_list = True
        elif line.startswith("End of search list."):
            break
        # macOS lists framework directories, too, which aren't include ones
        elif in_list and line.startswith(" ") and not line.endswith(
            " (framework directory)"
        ):
            dirs.append(to_posix_path(os.path.normpath(line.strip())))
    return dirs


@functools.cache
def _infer_implicit_include_dirs(compiler: str, lang: str, flags: str) -> str:
    """The include directories a compiler searches by default, as a CMake list.

    Like CMAKE_<LANG>_IMPLICIT_INCLUDE_DIRECTORIES, it's read from the search
    list that the compiler prints when it preprocesses with ``-v``.  ``flags``
    are CMAKE_<LANG>_FLAGS, as e.g. --sysroot changes the search list.
    """
    parts = shlex.split(compiler) if compiler else []
    if parts and Path(parts[0]).name.lower() in ("ccache", "sccache"):
        parts = parts[1:]
    if not parts:
        return ""
    source_lang = "c" if lang == "C" else "c++"
    try:
        result = subprocess.run(
            [*parts, *split_flags(flags), "-x", source_lang, "-E", "-v", "-"],
            input="",
            capture_output=True,
            text=True,
            check=True,
            # The search list's messages are translated.
            env={**os.environ, "LC_ALL": "C"},
        )
    except (subprocess.CalledProcessError, OSError):
        return ""
    return ";".join(_parse_include_search_list(result.stderr))


def _infer_standard_default(compiler: str, lang: str, flags: str) -> str:
    """The standard a compiler uses by default, like CMAKE_<LANG>_STANDARD_DEFAULT.

    It's derived from __STDC_VERSION__ or __cplusplus like in CMake's compiler
    identification sources. ``flags`` are CMAKE_<LANG>_FLAGS, which CMake also
    compiles them with.
    """
    parts = shlex.split(compiler) if compiler else []
    if parts and Path(parts[0]).name.lower() in ("ccache", "sccache"):
        parts = parts[1:]
    if not parts:
        return ""
    source_lang = "c" if lang == "C" else "c++"
    try:
        out = subprocess.run(
            [*parts, *split_flags(flags), "-x", source_lang, "-dM", "-E", "-"],
            input="",
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except (subprocess.CalledProcessError, OSError):
        return ""
    macro = "__STDC_VERSION__" if lang == "C" else "__cplusplus"
    match = re.search(rf"^#define {macro} (\d+)L?$", out, re.MULTILINE)
    if lang == "C":
        value = int(match.group(1)) if match else 0
        thresholds = ((201711, "23"), (201710, "17"), (201000, "11"), (199901, "99"))
        return next((std for minimum, std in thresholds if value >= minimum), "90")
    if not match:
        return ""
    value = int(match.group(1))
    thresholds = (
        (202303, "26"),
        (202003, "23"),
        (201704, "20"),
        (201703, "17"),
        (201402, "14"),
        (201103, "11"),
    )
    return next((std for minimum, std in thresholds if value >= minimum), "98")


def _infer_msvc_version(compiler: str) -> str:
    """Infer an MSVC-style version number (e.g. 1930, 1944)."""
    vc_tools_version = os.environ.get("VCToolsVersion", "").strip()
    if vc_tools_version:
        match = re.match(r"^14\.(\d+)", vc_tools_version)
        if match:
            return f"19{match.group(1)}"

    parts = shlex.split(compiler) if compiler else []
    if not parts:
        return ""
    tool = parts[0]
    if Path(tool).name.lower() in ("ccache", "sccache") and len(parts) > 1:
        tool = parts[1]
    try:
        out = subprocess.check_output(
            [tool] + parts[1:] + ["-v"],
            stderr=subprocess.STDOUT,
            text=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        return ""

    # LLVM clang on Windows prints "Target: ...-windows-msvc".
    if "windows-msvc" in out.lower():
        return "1930"
    return ""


def _choose_compiler(ctx: BuildContext, lang: str, default: str) -> str:
    """CMAKE_<LANG>_COMPILER if it's set, e.g. with -D or by the project."""
    compiler = ctx.variable_value(f"CMAKE_{lang}_COMPILER")
    return default if is_off(compiler) else compiler


def enable_compilers(ctx: BuildContext) -> None:
    """Choose the compilers and set the variables about them.

    Like in CMake, that's up to the first project(): before it, the project can
    set CMAKE_<LANG>_COMPILER, or CC and CXX with set(ENV{...}), and after it
    the compilers stay the same. The variables belong to the directory of the
    project() though, so one in another directory sets them again.
    """
    if "CMAKE_C_COMPILER_LOADED" in ctx.variables:
        return
    if not ctx.compilers_chosen:
        ctx.c_compiler = _choose_compiler(ctx, "C", default_c_compiler())
        ctx.cxx_compiler = _choose_compiler(ctx, "CXX", default_cxx_compiler())
        ctx.compilers_chosen = True

    for lang, compiler, features in (
        ("C", ctx.c_compiler, _C_COMPILE_FEATURES),
        ("CXX", ctx.cxx_compiler, _CXX_COMPILE_FEATURES),
    ):
        prefix = f"CMAKE_{lang}"
        ctx.variables[f"{prefix}_COMPILER"] = compiler
        # The languages are always enabled, whatever project() lists.
        ctx.variables[f"{prefix}_COMPILER_LOADED"] = "1"
        ctx.variables[f"{prefix}_COMPILER_ID"] = _infer_compiler_id(compiler)
        ctx.variables[f"{prefix}_COMPILER_VERSION"] = _infer_compiler_version(compiler)
        ctx.variables[f"{prefix}_COMPILE_FEATURES"] = features
        # cja only supports compilers with a GNU-like command line.
        ctx.variables[f"{prefix}_COMPILER_FRONTEND_VARIANT"] = "GNU"
        flags = ctx.variable_value(f"{prefix}_FLAGS")
        default = _infer_standard_default(compiler, lang, flags)
        if default:
            ctx.variables[f"{prefix}_STANDARD_DEFAULT"] = default
        implicit_var = f"{prefix}_IMPLICIT_INCLUDE_DIRECTORIES"
        if implicit_var not in ctx.variables:
            ctx.variables[implicit_var] = _infer_implicit_include_dirs(
                compiler, lang, flags
            )
    if platform.system() == "Windows" and "MSVC_VERSION" not in ctx.variables:
        msvc_version = _infer_msvc_version(ctx.c_compiler)
        if msvc_version:
            ctx.variables["MSVC_VERSION"] = msvc_version
