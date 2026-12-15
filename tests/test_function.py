"""Tests for function() command."""

from pathlib import Path

import pytest

from cja.generator import BuildContext, process_commands
from cja.parser import Command
from cja.syntax import evaluate_condition


def test_function_basic() -> None:
    """Test basic function definition and call."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="function", args=["my_func", "ARG1"], line=1),
        Command(name="set", args=["RESULT", "${ARG1}_processed"], line=2),
        Command(name="endfunction", args=[], line=3),
        Command(name="my_func", args=["hello"], line=4),
    ]
    process_commands(commands, ctx)

    # Function should be defined
    assert "my_func" in ctx.functions


def test_function_with_argc_argv() -> None:
    """Test function with ARGC and ARGV variables."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="function", args=["test_func"], line=1),
        Command(name="set", args=["COUNT", "${ARGC}", "PARENT_SCOPE"], line=2),
        Command(name="set", args=["ALL_ARGS", "${ARGV}", "PARENT_SCOPE"], line=3),
        Command(name="endfunction", args=[], line=4),
        Command(name="test_func", args=["a", "b", "c"], line=5),
    ]
    process_commands(commands, ctx)

    assert ctx.variables["COUNT"] == "3"
    assert ctx.variables["ALL_ARGS"] == "a;b;c"


def test_function_argn() -> None:
    """Test function ARGN for extra arguments."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="function", args=["my_func", "FIRST"], line=1),
        Command(name="set", args=["EXTRA", "${ARGN}", "PARENT_SCOPE"], line=2),
        Command(name="endfunction", args=[], line=3),
        Command(name="my_func", args=["one", "two", "three"], line=4),
    ]
    process_commands(commands, ctx)

    # ARGN should contain arguments after FIRST
    assert ctx.variables["EXTRA"] == "two;three"


def test_function_case_insensitive() -> None:
    """Test that function names are case-insensitive."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="function", args=["MyFunc"], line=1),
        Command(name="set", args=["CALLED", "yes", "PARENT_SCOPE"], line=2),
        Command(name="endfunction", args=[], line=3),
        Command(name="MYFUNC", args=[], line=4),  # Call with different case
    ]
    process_commands(commands, ctx)

    assert ctx.variables["CALLED"] == "yes"


def test_function_scope() -> None:
    """Test that function has its own variable scope."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    ctx.variables["OUTER"] = "original"
    commands = [
        Command(name="function", args=["scope_test"], line=1),
        Command(
            name="set", args=["OUTER", "modified"], line=2
        ),  # Should not affect outer
        Command(name="set", args=["INNER", "value"], line=3),  # Should not leak out
        Command(name="endfunction", args=[], line=4),
        Command(name="scope_test", args=[], line=5),
    ]
    process_commands(commands, ctx)

    # OUTER should be unchanged, INNER should not exist
    assert ctx.variables["OUTER"] == "original"
    assert "INNER" not in ctx.variables


def test_function_parent_scope() -> None:
    """Test PARENT_SCOPE to set variables in caller's scope."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="function", args=["setter", "NAME", "VALUE"], line=1),
        Command(name="set", args=["${NAME}", "${VALUE}", "PARENT_SCOPE"], line=2),
        Command(name="endfunction", args=[], line=3),
        Command(name="setter", args=["MY_VAR", "my_value"], line=4),
    ]
    process_commands(commands, ctx)

    assert ctx.variables["MY_VAR"] == "my_value"


def test_parent_scope_survives_nested_function_calls() -> None:
    """PARENT_SCOPE updates in caller must survive nested function invocation."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="function", args=["inner"], line=1),
        Command(name="set", args=["INNER_SET", "yes", "PARENT_SCOPE"], line=2),
        Command(name="endfunction", args=[], line=3),
        Command(name="function", args=["outer"], line=4),
        Command(name="set", args=["OUTER_SET", "yes", "PARENT_SCOPE"], line=5),
        Command(name="inner", args=[], line=6),
        Command(name="endfunction", args=[], line=7),
        Command(name="outer", args=[], line=8),
    ]
    process_commands(commands, ctx)

    assert ctx.variables["OUTER_SET"] == "yes"
    assert "INNER_SET" not in ctx.variables


def test_function_argv_indexed() -> None:
    """Test ARGV0, ARGV1, etc. variables."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="function", args=["indexed_test"], line=1),
        Command(name="set", args=["FIRST", "${ARGV0}", "PARENT_SCOPE"], line=2),
        Command(name="set", args=["SECOND", "${ARGV1}", "PARENT_SCOPE"], line=3),
        Command(name="endfunction", args=[], line=4),
        Command(name="indexed_test", args=["alpha", "beta"], line=5),
    ]
    process_commands(commands, ctx)

    assert ctx.variables["FIRST"] == "alpha"
    assert ctx.variables["SECOND"] == "beta"


def test_function_error_uses_defining_file(capsys: pytest.CaptureFixture[str]) -> None:
    """Errors inside functions should report the function's defining file."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    ctx.current_list_file = Path("defs/CMakeLists.txt")
    commands = [
        Command(name="function", args=["bad_func"], line=1),
        Command(name="not_a_command", args=[], line=2),
        Command(name="endfunction", args=[], line=3),
    ]
    process_commands(commands, ctx)

    ctx.current_list_file = Path("caller/CMakeLists.txt")
    with pytest.raises(SystemExit):
        process_commands([Command(name="bad_func", args=[], line=10)], ctx, strict=True)

    err = capsys.readouterr().err
    assert "defs/CMakeLists.txt:2:" in err
    assert "caller/CMakeLists.txt" not in err


def test_cmake_parse_arguments() -> None:
    """Test basic cmake_parse_arguments behavior."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(
            name="cmake_parse_arguments",
            args=[
                "MY",
                "QUIET;REQUIRED",
                "MODE",
                "SOURCES;DEPS",
                "QUIET",
                "MODE",
                "FAST",
                "SOURCES",
                "a.cpp",
                "b.cpp",
                "EXTRA",
                "DEPS",
                "x",
                "y",
            ],
            line=1,
        ),
    ]
    process_commands(commands, ctx)

    assert ctx.variables["MY_QUIET"] == "TRUE"
    assert ctx.variables["MY_REQUIRED"] == "FALSE"
    assert ctx.variables["MY_MODE"] == "FAST"
    assert ctx.variables["MY_SOURCES"] == "a.cpp;b.cpp;EXTRA"
    assert ctx.variables["MY_DEPS"] == "x;y"
    assert ctx.normal_variable("MY_UNPARSED_ARGUMENTS") is None
    assert ctx.normal_variable("MY_KEYWORDS_MISSING_VALUES") is None


def test_cmake_parse_arguments_unparsed_and_missing() -> None:
    """Test unparsed args and missing values handling."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(
            name="cmake_parse_arguments",
            args=[
                "ARG",
                "QUIET",
                "MODE",
                "SOURCES",
                "EXTRA1",
                "QUIET",
                "MODE",
                "SOURCES",
                "a.cpp",
                "EXTRA2",
            ],
            line=1,
        ),
    ]
    process_commands(commands, ctx)

    # EXTRA1 comes before any keyword and should be unparsed.
    assert ctx.variables["ARG_UNPARSED_ARGUMENTS"] == "EXTRA1"
    # MODE is a one-value keyword but has no value (next token is keyword).
    assert ctx.variables["ARG_KEYWORDS_MISSING_VALUES"] == "MODE"
    # SOURCES collects until next keyword; EXTRA2 is part of SOURCES.
    assert ctx.variables["ARG_SOURCES"] == "a.cpp;EXTRA2"


def test_cmake_parse_arguments_parse_argv_escapes_semicolons() -> None:
    r"""With PARSE_ARGV, each argument is one element: like CMake, its
    semicolons are escaped in a list of several, as "\;"."""
    from cja.parser import parse

    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    process_commands(
        parse(
            r"""
function(parse_argv)
  cmake_parse_arguments(PARSE_ARGV 0 ARG "" "ONE" "MULTI")
  list(LENGTH ARG_MULTI length)
  foreach(name ONE MULTI UNPARSED_ARGUMENTS)
    set(ARG_${name} "${ARG_${name}}" PARENT_SCOPE)
  endforeach()
  set(MULTI_LENGTH ${length} PARENT_SCOPE)
endfunction()
parse_argv(first "p;q" ONE "a;b" MULTI "c;d" e "f\;g")
function(classic)
  cmake_parse_arguments(CLASSIC "" "" "MULTI" ${ARGN})
  set(CLASSIC_MULTI "${CLASSIC_MULTI}" PARENT_SCOPE)
endfunction()
classic(MULTI "c;d" e)
"""
        ),
        ctx,
        strict=True,
    )

    assert ctx.variables["ARG_ONE"] == "a;b"
    assert ctx.variables["ARG_MULTI"] == r"c\;d;e;f\\;g"
    assert ctx.variables["MULTI_LENGTH"] == "3"
    assert ctx.variables["ARG_UNPARSED_ARGUMENTS"] == r"first;p\;q"
    # Without PARSE_ARGV, the arguments are split into their elements.
    assert ctx.variables["CLASSIC_MULTI"] == "c;d;e"


def test_cmake_parse_arguments_repeated_multi_value_keyword() -> None:
    """A multi-value keyword that is given again adds to its values, like
    in CMake. Without values it leaves them alone and is reported."""
    from cja.parser import parse

    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    process_commands(
        parse(
            r"""
function(classic prefix)
  cmake_parse_arguments(ARG "OPT" "ONE" "MULTI;OTHER" ${ARGN})
  foreach(name ONE MULTI OTHER UNPARSED_ARGUMENTS KEYWORDS_MISSING_VALUES)
    set(${prefix}_${name} "${ARG_${name}}" PARENT_SCOPE)
  endforeach()
endfunction()
classic(REPEATED MULTI a b MULTI c)
classic(INTERLEAVED MULTI a OTHER x ONE 1 MULTI b OPT OTHER y MULTI c ONE 2)
classic(EMPTY_LAST MULTI a MULTI)
classic(EMPTY_FIRST MULTI MULTI a)
classic(EMPTY_BETWEEN MULTI a MULTI OTHER x MULTI b)
function(parse_argv)
  cmake_parse_arguments(PARSE_ARGV 0 ARGV "" "" "MULTI")
  set(ARGV_MULTI "${ARGV_MULTI}" PARENT_SCOPE)
endfunction()
parse_argv(MULTI "a;b" c MULTI "d;e")
"""
        ),
        ctx,
        strict=True,
    )

    assert ctx.variables["REPEATED_MULTI"] == "a;b;c"
    assert ctx.variables["REPEATED_KEYWORDS_MISSING_VALUES"] == ""
    assert ctx.variables["INTERLEAVED_MULTI"] == "a;b;c"
    assert ctx.variables["INTERLEAVED_OTHER"] == "x;y"
    # A one-value keyword keeps its last value.
    assert ctx.variables["INTERLEAVED_ONE"] == "2"
    assert ctx.variables["INTERLEAVED_UNPARSED_ARGUMENTS"] == ""
    assert ctx.variables["EMPTY_LAST_MULTI"] == "a"
    assert ctx.variables["EMPTY_LAST_KEYWORDS_MISSING_VALUES"] == "MULTI"
    assert ctx.variables["EMPTY_FIRST_MULTI"] == "a"
    assert ctx.variables["EMPTY_FIRST_KEYWORDS_MISSING_VALUES"] == "MULTI"
    assert ctx.variables["EMPTY_BETWEEN_MULTI"] == "a;b"
    assert ctx.variables["EMPTY_BETWEEN_OTHER"] == "x"
    assert ctx.variables["EMPTY_BETWEEN_KEYWORDS_MISSING_VALUES"] == "MULTI"
    # With PARSE_ARGV, the arguments stay one element each.
    assert ctx.variables["ARGV_MULTI"] == r"a\;b;c;d\;e"


def test_cmake_parse_arguments_multi_value_keyword_without_values() -> None:
    """Like in CMake, a multi-value keyword without any values isn't defined,
    also if there's a variable of that name already."""
    from cja.parser import parse

    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    process_commands(
        parse(
            r"""
macro(report prefix)
  foreach(name MULTI OTHER)
    if(DEFINED ARG_${name})
      set(${prefix}_${name} "[${ARG_${name}}]" PARENT_SCOPE)
    endif()
  endforeach()
  set(${prefix}_MISSING "${ARG_KEYWORDS_MISSING_VALUES}" PARENT_SCOPE)
endmacro()
function(classic)
  set(ARG_MULTI before)
  cmake_parse_arguments(ARG "" "" "MULTI;OTHER" ${ARGN})
  report(CLASSIC)
endfunction()
classic(MULTI OTHER x)
function(parse_argv)
  set(ARG_MULTI before)
  cmake_parse_arguments(PARSE_ARGV 0 ARG "" "" "MULTI;OTHER")
  report(ARGV)
endfunction()
parse_argv(MULTI OTHER "")
"""
        ),
        ctx,
        strict=True,
    )

    assert "CLASSIC_MULTI" not in ctx.variables
    assert ctx.variables["CLASSIC_OTHER"] == "[x]"
    assert ctx.variables["CLASSIC_MISSING"] == "MULTI"
    assert "ARGV_MULTI" not in ctx.variables
    # With PARSE_ARGV, an empty argument is a value.
    assert ctx.variables["ARGV_OTHER"] == "[]"
    assert ctx.variables["ARGV_MISSING"] == "MULTI"


def test_cmake_parse_arguments_keywords_missing_values_are_sorted() -> None:
    """Like in CMake, the keywords without values are listed in alphabetical
    order, and one that is given several times only once."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(
            name="cmake_parse_arguments",
            args=[
                "ARG",
                "",
                "ONE;TWO",
                "MULTI;OTHER",
                *("TWO", "OTHER", "ONE", "MULTI", "TWO", "MULTI"),
            ],
            line=1,
        ),
    ]
    process_commands(commands, ctx)

    assert ctx.variables["ARG_KEYWORDS_MISSING_VALUES"] == "MULTI;ONE;OTHER;TWO"


def test_cmake_parse_arguments_empty_arguments() -> None:
    """Like in CMake, the arguments are lists whose empty elements are left
    out. Only with PARSE_ARGV, an empty argument is a value."""
    from cja.parser import parse

    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    process_commands(
        parse(
            r"""
macro(report prefix)
  foreach(name ONE MULTI UNPARSED_ARGUMENTS KEYWORDS_MISSING_VALUES)
    if(DEFINED ARG_${name})
      set(${prefix}_${name} "[${ARG_${name}}]" PARENT_SCOPE)
    endif()
  endforeach()
endmacro()
function(classic prefix)
  cmake_parse_arguments(ARG "" "ONE" "MULTI" ${ARGN})
  report(${prefix})
endfunction()
function(quoted)
  cmake_parse_arguments(ARG "" "ONE" "MULTI" "" x ONE "" y MULTI "" "a;;b" ";c;")
  report(QUOTED)
endfunction()
quoted()
classic(FORWARDED MULTI "" a ONE)
function(only_empty)
  cmake_parse_arguments(ARG "" "ONE" "MULTI" ONE "" MULTI "")
  report(ONLY_EMPTY)
endfunction()
only_empty()
function(parse_argv)
  cmake_parse_arguments(PARSE_ARGV 0 ARG "" "ONE" "MULTI")
  report(ARGV)
endfunction()
parse_argv("" x ONE "" MULTI "" a)
"""
        ),
        ctx,
        strict=True,
    )

    assert ctx.variables["QUOTED_UNPARSED_ARGUMENTS"] == "[x]"
    assert ctx.variables["QUOTED_ONE"] == "[y]"
    assert ctx.variables["QUOTED_MULTI"] == "[a;b;c]"
    assert "QUOTED_KEYWORDS_MISSING_VALUES" not in ctx.variables
    assert ctx.variables["FORWARDED_MULTI"] == "[a]"
    assert ctx.variables["FORWARDED_KEYWORDS_MISSING_VALUES"] == "[ONE]"
    assert "ONLY_EMPTY_ONE" not in ctx.variables
    assert "ONLY_EMPTY_MULTI" not in ctx.variables
    assert ctx.variables["ONLY_EMPTY_KEYWORDS_MISSING_VALUES"] == "[MULTI;ONE]"
    assert ctx.variables["ARGV_UNPARSED_ARGUMENTS"] == "[;x]"
    assert ctx.variables["ARGV_ONE"] == "[]"
    assert ctx.variables["ARGV_MULTI"] == "[;a]"
    assert "ARGV_KEYWORDS_MISSING_VALUES" not in ctx.variables


def test_cmake_parse_arguments_nothing_unparsed_or_missing(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Like in CMake, UNPARSED_ARGUMENTS and KEYWORDS_MISSING_VALUES aren't
    defined without anything to list, also if there are variables of these
    names already. Using them is fine with --strict."""
    from cja.parser import parse

    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    process_commands(
        parse(
            r"""
macro(report prefix)
  foreach(name UNPARSED_ARGUMENTS KEYWORDS_MISSING_VALUES)
    if(DEFINED ARG_${name})
      set(${prefix}_${name} "[${ARG_${name}}]" PARENT_SCOPE)
    endif()
  endforeach()
  set(${prefix}_USED "[${ARG_UNPARSED_ARGUMENTS}][${ARG_KEYWORDS_MISSING_VALUES}]" PARENT_SCOPE)
endmacro()
function(classic prefix)
  set(ARG_UNPARSED_ARGUMENTS before)
  set(ARG_KEYWORDS_MISSING_VALUES before)
  cmake_parse_arguments(ARG "OPT" "ONE" "MULTI" ${ARGN})
  report(${prefix})
endfunction()
classic(NOTHING)
classic(RECOGNIZED OPT ONE x MULTI a b)
classic(UNPARSED x ONE y)
classic(MISSING ONE)
function(parse_argv)
  set(ARG_UNPARSED_ARGUMENTS before)
  set(ARG_KEYWORDS_MISSING_VALUES before)
  cmake_parse_arguments(PARSE_ARGV 0 ARG "OPT" "ONE" "MULTI")
  report(ARGV)
endfunction()
parse_argv(OPT ONE x MULTI a b)
"""
        ),
        ctx,
        strict=True,
    )

    for prefix in ("NOTHING", "RECOGNIZED", "ARGV"):
        assert f"{prefix}_UNPARSED_ARGUMENTS" not in ctx.variables
        assert f"{prefix}_KEYWORDS_MISSING_VALUES" not in ctx.variables
        assert ctx.variables[f"{prefix}_USED"] == "[][]"
    assert ctx.variables["UNPARSED_UNPARSED_ARGUMENTS"] == "[x]"
    assert "UNPARSED_KEYWORDS_MISSING_VALUES" not in ctx.variables
    assert "MISSING_UNPARSED_ARGUMENTS" not in ctx.variables
    assert ctx.variables["MISSING_KEYWORDS_MISSING_VALUES"] == "[ONE]"
    assert "undefined variable" not in capsys.readouterr().out


def test_cmake_parse_arguments_parse_argv_defines_keyword_without_value() -> None:
    """With PARSE_ARGV, a one-value keyword that is given is defined, also
    without a value (CMP0174). It's still listed as missing its value."""
    from cja.parser import parse

    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    process_commands(
        parse(
            r"""
macro(report prefix)
  foreach(name ONE TWO KEYWORDS_MISSING_VALUES)
    if(DEFINED ARG_${name})
      set(${prefix}_${name} "[${ARG_${name}}]" PARENT_SCOPE)
    endif()
  endforeach()
endmacro()
function(parse_argv prefix)
  cmake_parse_arguments(PARSE_ARGV 1 ARG "OPT" "ONE;TWO" "MULTI")
  report(${prefix})
endfunction()
parse_argv(AT_END ONE)
parse_argv(BEFORE_KEYWORD ONE TWO y)
parse_argv(BEFORE_OPTION ONE OPT)
parse_argv(VALUE_BEFORE ONE x ONE)
parse_argv(VALUE_AFTER ONE ONE x)
function(classic prefix)
  cmake_parse_arguments(ARG "OPT" "ONE;TWO" "MULTI" ${ARGN})
  report(${prefix})
endfunction()
classic(CLASSIC ONE TWO y)
"""
        ),
        ctx,
        strict=True,
    )

    assert ctx.variables["AT_END_ONE"] == "[]"
    assert "AT_END_TWO" not in ctx.variables
    assert ctx.variables["AT_END_KEYWORDS_MISSING_VALUES"] == "[ONE]"
    assert ctx.variables["BEFORE_KEYWORD_ONE"] == "[]"
    assert ctx.variables["BEFORE_KEYWORD_TWO"] == "[y]"
    assert ctx.variables["BEFORE_KEYWORD_KEYWORDS_MISSING_VALUES"] == "[ONE]"
    assert ctx.variables["BEFORE_OPTION_ONE"] == "[]"
    # A value that it's given another time is kept.
    assert ctx.variables["VALUE_BEFORE_ONE"] == "[x]"
    assert ctx.variables["VALUE_BEFORE_KEYWORDS_MISSING_VALUES"] == "[ONE]"
    assert ctx.variables["VALUE_AFTER_ONE"] == "[x]"
    # Not without PARSE_ARGV
    assert "CLASSIC_ONE" not in ctx.variables
    assert ctx.variables["CLASSIC_TWO"] == "[y]"
    assert ctx.variables["CLASSIC_KEYWORDS_MISSING_VALUES"] == "[ONE]"


def test_cmake_parse_arguments_missing_options_list() -> None:
    """Test cmake_parse_arguments with omitted options list (CPM.cmake style)."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(
            name="cmake_parse_arguments",
            args=[
                "CPM_ARGS",
                "NAME;FORCE;VERSION",
                "URL;OPTIONS",
                "NAME",
                "libogg",
                "URL",
                "http://example.com/libogg.tar.gz",
            ],
            line=1,
        ),
    ]
    process_commands(commands, ctx)
    assert ctx.variables["CPM_ARGS_NAME"] == "libogg"
    assert ctx.variables["CPM_ARGS_URL"] == "http://example.com/libogg.tar.gz"
    commands_defined = [
        Command(name="if", args=["DEFINED", "CPM_ARGS_VERSION"], line=2),
        Command(name="set", args=["HAS_VERSION", "yes"], line=3),
        Command(name="endif", args=[], line=4),
    ]
    process_commands(commands_defined, ctx)
    assert "HAS_VERSION" not in ctx.variables


def test_cmake_parse_arguments_optional_value_expands_empty_in_strict() -> None:
    """Missing cmake_parse_arguments values should expand empty in strict mode."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(
            name="cmake_parse_arguments",
            args=[
                "CPM_ARGS",
                "",
                "NAME;VERSION",
                "PATCHES",
                "NAME",
                "spdlog",
            ],
            line=1,
        ),
        Command(name="set", args=["PATCHES_EXPANDED", "${CPM_ARGS_PATCHES}"], line=2),
        Command(name="if", args=["DEFINED", "CPM_ARGS_PATCHES"], line=3),
        Command(name="set", args=["HAS_PATCHES", "yes"], line=4),
        Command(name="endif", args=[], line=5),
    ]
    process_commands(commands, ctx, strict=True)
    assert "PATCHES_EXPANDED" not in ctx.variables
    assert "HAS_PATCHES" not in ctx.variables


def test_unset_parent_scope() -> None:
    """Test unset(PARENT_SCOPE) clears variable in caller."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    ctx.variables["OUTER"] = "keep"
    commands = [
        Command(name="function", args=["do_unset"], line=1),
        Command(name="unset", args=["OUTER", "PARENT_SCOPE"], line=2),
        Command(name="endfunction", args=[], line=3),
        Command(name="do_unset", args=[], line=4),
    ]
    process_commands(commands, ctx)

    # After unset(PARENT_SCOPE) the variable must appear undefined to CMake:
    # DEFINED returns False and ${OUTER} expands to "".
    assert not evaluate_condition(["DEFINED", "OUTER"], ctx.variables)
    assert ctx.expand_variables("${OUTER}", strict=False, line=0) == ""


def test_enable_language_objcxx_noop() -> None:
    """enable_language(OBJCXX) should be a no-op."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [Command(name="enable_language", args=["OBJCXX"], line=1)]
    process_commands(commands, ctx)

    assert "CMAKE_OBJCXX_FLAGS" not in ctx.variables


def test_include_directories_applies_to_targets() -> None:
    """include_directories should apply to targets in the directory."""
    source_dir = Path.cwd() / "root"
    ctx = BuildContext(source_dir=source_dir, build_dir=Path("build"))
    commands = [
        Command(name="include_directories", args=["include"], line=1),
        Command(name="add_executable", args=["app", "main.c"], line=2),
    ]
    process_commands(commands, ctx)

    assert ctx.executables
    expected_dir = source_dir / "include"
    assert ctx.executables[0].include_directories == [str(expected_dir)]


def test_source_group_noop() -> None:
    """source_group should be a no-op."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(
            name="source_group",
            args=["Source Files", "FILES", "a.cpp", "b.cpp"],
            line=1,
        )
    ]
    process_commands(commands, ctx)


def test_undefined_variable_in_if_strequale_empty(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Undefined variable in if ("${VAR}" STREQUAL "") should not warn."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="if", args=["${UNDEF}", "STREQUAL", ""], line=1),
        Command(name="set", args=["HIT", "yes"], line=2),
        Command(name="endif", args=[], line=3),
    ]
    process_commands(commands, ctx)

    err = capsys.readouterr().err
    assert err == ""
    assert ctx.variables["HIT"] == "yes"


def test_undefined_variable_in_if_not_strequale_empty(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Undefined variable in if (NOT "${VAR}" STREQUAL "") should not warn."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="if", args=["NOT", "${UNDEF}", "STREQUAL", ""], line=1),
        Command(name="set", args=["HIT", "yes"], line=2),
        Command(name="endif", args=[], line=3),
    ]
    process_commands(commands, ctx)

    err = capsys.readouterr().err
    assert err == ""
    assert "HIT" not in ctx.variables


def test_undefined_variable_in_if_not_and_flags(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Undefined variable in mixed NOT/AND STREQUAL check should not warn."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="set", args=["MY_FLAG", "OFF"], line=1),
        Command(
            name="if",
            args=["NOT", "MY_FLAG", "AND", "NOT", "${UNDEF}", "STREQUAL", ""],
            line=2,
        ),
        Command(name="set", args=["HIT", "yes"], line=3),
        Command(name="endif", args=[], line=4),
    ]
    process_commands(commands, ctx)

    err = capsys.readouterr().err
    assert err == ""
    assert "HIT" not in ctx.variables


def test_undefined_variable_in_if_strequale_empty_nested_expansion(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Undefined variable with nested expansion in if should not warn."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="set", args=["FOO", "defin"], line=1),
        Command(
            name="if",
            args=["${un${FOO}ed}", "STREQUAL", ""],
            line=2,
        ),
        Command(name="set", args=["HIT", "yes"], line=3),
        Command(name="endif", args=[], line=4),
    ]
    process_commands(commands, ctx)

    err = capsys.readouterr().err
    assert err == ""
    assert ctx.variables["HIT"] == "yes"


def test_current_function_variables(tmp_path: Path) -> None:
    """They're about where the function is defined, unlike the ones about the
    current list file, which is the caller's."""
    (tmp_path / "modules").mkdir()
    (tmp_path / "modules" / "Mine.cmake").write_text("""\
function(My_Function)
  set(result "${CMAKE_CURRENT_FUNCTION}|${CMAKE_CURRENT_FUNCTION_LIST_DIR}"
    "${CMAKE_CURRENT_FUNCTION_LIST_FILE}|${CMAKE_CURRENT_FUNCTION_LIST_LINE}"
    "${CMAKE_CURRENT_LIST_DIR}" PARENT_SCOPE)
endfunction()
""")
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    ctx.variables["CMAKE_CURRENT_LIST_DIR"] = "caller"
    commands = [
        Command(name="include", args=["modules/Mine.cmake"], line=1),
        Command(name="my_function", args=[], line=2),
    ]
    process_commands(commands, ctx)
    modules = (tmp_path / "modules").as_posix()
    assert ctx.variables["result"].split(";") == [
        f"My_Function|{modules}",
        f"{modules}/Mine.cmake|1",
        "caller",
    ]
    assert "CMAKE_CURRENT_FUNCTION" not in ctx.variables
