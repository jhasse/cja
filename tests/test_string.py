"""Tests for string() command."""

import re
from pathlib import Path

import pytest

from cja.generator import BuildContext, process_commands
from cja.parser import Command


def test_string_regex_match_sets_cmake_match_count() -> None:
    """string(REGEX MATCH) should set CMAKE_MATCH_COUNT and captures."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(
            name="string",
            args=[
                "REGEX",
                "MATCH",
                "SPDLOG_VER_MAJOR ([0-9]+)",
                "_",
                "SPDLOG_VER_MAJOR 1",
            ],
            line=1,
        ),
        Command(name="if", args=["NOT", "CMAKE_MATCH_COUNT", "EQUAL", "1"], line=2),
        Command(name="set", args=["BAD", "1"], line=3),
        Command(name="endif", args=[], line=4),
    ]
    process_commands(commands, ctx, strict=True)

    assert "BAD" not in ctx.variables
    assert ctx.variables["CMAKE_MATCH_COUNT"] == "1"
    assert ctx.variables["CMAKE_MATCH_1"] == "1"


def test_string_regex_match_clears_previous_match_vars() -> None:
    """A failed REGEX MATCH should clear previous CMAKE_MATCH_* captures."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="string", args=["REGEX", "MATCH", "(a)", "_", "a"], line=1),
        Command(name="string", args=["REGEX", "MATCH", "(b)", "_", "x"], line=2),
    ]
    process_commands(commands, ctx, strict=True)

    assert ctx.variables["CMAKE_MATCH_COUNT"] == "0"
    assert ctx.variables["CMAKE_MATCH_0"] == ""
    assert ctx.variables.get("CMAKE_MATCH_1", "") == ""


def test_string_regex_match_count_is_the_last_matched_group() -> None:
    """Like in CMake, CMAKE_MATCH_COUNT is the number of the last group that
    matched something, and the groups that didn't aren't set."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    regex = r"^([0-9]+)\.([0-9]+)(\.([0-9]+))?$"
    commands = [
        Command(name="string", args=["REGEX", "MATCH", regex, "OUT", "1.3"], line=1),
    ]
    process_commands(commands, ctx, strict=True)

    assert ctx.variables["OUT"] == "1.3"
    assert ctx.variables["CMAKE_MATCH_COUNT"] == "2"
    assert ctx.variables["CMAKE_MATCH_2"] == "3"
    assert "CMAKE_MATCH_3" not in ctx.variables
    assert "CMAKE_MATCH_4" not in ctx.variables


def test_string_regex_match_empties_previous_groups() -> None:
    """The groups of the match before are emptied, not unset."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(
            name="string",
            args=["REGEX", "MATCH", "a([0-9])b([0-9])", "_", "a1b2"],
            line=1,
        ),
        Command(name="string", args=["REGEX", "MATCH", "q([0-9])", "_", "q7"], line=2),
    ]
    process_commands(commands, ctx, strict=True)

    assert ctx.variables["CMAKE_MATCH_COUNT"] == "1"
    assert ctx.variables["CMAKE_MATCH_0"] == "q7"
    assert ctx.variables["CMAKE_MATCH_1"] == "7"
    assert ctx.variables["CMAKE_MATCH_2"] == ""


def test_string_regex_match_without_match_or_previous_match() -> None:
    """Without a match there's only something to clear after another one."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="string", args=["REGEX", "MATCH", "(b)", "OUT", "x"], line=1),
    ]
    process_commands(commands, ctx, strict=True)

    assert ctx.variables["OUT"] == ""
    assert "CMAKE_MATCH_COUNT" not in ctx.variables
    assert "CMAKE_MATCH_0" not in ctx.variables


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        (["MATCHALL", "([a-z])([0-9])?"], "a1;b2;c"),
        (["REPLACE", "([a-z])([0-9])?", r"<\1>"], "<a><b><c>"),
    ],
)
def test_string_regex_sets_match_variables_of_the_last_match(
    mode: list[str], expected: str
) -> None:
    """Like in CMake, string(REGEX MATCHALL) and string(REGEX REPLACE) set
    the match variables for the last match, and empty the ones before."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(
            name="string",
            args=["REGEX", "MATCH", "a([0-9])b([0-9])", "_", "a1b2"],
            line=1,
        ),
        Command(name="string", args=["REGEX", *mode, "OUT", "a1b", "2c"], line=2),
    ]
    process_commands(commands, ctx, strict=True)

    assert ctx.variables["OUT"] == expected
    assert ctx.variables["CMAKE_MATCH_COUNT"] == "1"
    assert ctx.variables["CMAKE_MATCH_0"] == "c"
    assert ctx.variables["CMAKE_MATCH_1"] == "c"
    assert ctx.variables["CMAKE_MATCH_2"] == ""


@pytest.mark.parametrize("mode", [["MATCHALL", "nomatch"], ["REPLACE", "nomatch", "x"]])
def test_string_regex_without_match_clears_match_variables(mode: list[str]) -> None:
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="string", args=["REGEX", "MATCH", "(a)", "_", "a"], line=1),
        Command(name="string", args=["REGEX", *mode, "OUT", "abc"], line=2),
    ]
    process_commands(commands, ctx, strict=True)

    assert ctx.variables["CMAKE_MATCH_COUNT"] == "0"
    assert ctx.variables["CMAKE_MATCH_0"] == ""
    assert ctx.variables["CMAKE_MATCH_1"] == ""


def test_string_make_c_identifier() -> None:
    """string(MAKE_C_IDENTIFIER) should convert to a valid C identifier."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(
            name="string",
            args=["MAKE_C_IDENTIFIER", "my-flag-name", "result"],
            line=1,
        ),
    ]
    process_commands(commands, ctx, strict=True)
    assert ctx.variables["result"] == "my_flag_name"


def test_string_make_c_identifier_leading_digit() -> None:
    """string(MAKE_C_IDENTIFIER) should prepend underscore for leading digit."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(
            name="string",
            args=["MAKE_C_IDENTIFIER", "2bad", "result"],
            line=1,
        ),
    ]
    process_commands(commands, ctx, strict=True)
    assert ctx.variables["result"] == "_2bad"


def test_string_find_returns_index() -> None:
    """string(FIND) should return the first match position."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(
            name="string",
            args=["FIND", "libsharpyuv_la_SOURCES += sharpyuv.c", "=", "offset"],
            line=1,
        ),
    ]
    process_commands(commands, ctx, strict=True)
    assert ctx.variables["offset"] == "24"


def test_string_find_reverse_returns_last_match() -> None:
    """string(FIND ... REVERSE) should return the last match position."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(
            name="string",
            args=["FIND", "abc=def=ghi", "=", "offset", "REVERSE"],
            line=1,
        ),
    ]
    process_commands(commands, ctx, strict=True)
    assert ctx.variables["offset"] == "7"


def test_string_timestamp_sets_variable() -> None:
    """string(TIMESTAMP) should set the output variable to a formatted time."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="string", args=["TIMESTAMP", "VERSION", "%Y-%m"], line=1),
    ]
    process_commands(commands, ctx, strict=True)
    assert "VERSION" in ctx.variables
    assert re.fullmatch(r"\d{4}-\d{2}", ctx.variables["VERSION"])


def test_string_timestamp_honors_source_date_epoch(monkeypatch) -> None:
    """SOURCE_DATE_EPOCH should make string(TIMESTAMP) reproducible."""
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1234567890")
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(
            name="string",
            args=["TIMESTAMP", "TS", "%Y-%m-%dT%H:%M:%S", "UTC"],
            line=1,
        ),
    ]
    process_commands(commands, ctx, strict=True)
    assert ctx.variables["TS"] == "2009-02-13T23:31:30"


def test_string_timestamp_default_format(monkeypatch) -> None:
    """string(TIMESTAMP) without a format uses CMake's default."""
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1234567890")
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="string", args=["TIMESTAMP", "TS"], line=1),
    ]
    process_commands(commands, ctx, strict=True)
    # SOURCE_DATE_EPOCH forces UTC, which appends the trailing Z.
    assert ctx.variables["TS"] == "2009-02-13T23:31:30Z"


def test_string_timestamp_unix_seconds(monkeypatch) -> None:
    """The %s specifier should yield UNIX seconds even though strftime can't."""
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1234567890")
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="string", args=["TIMESTAMP", "TS", "%s"], line=1),
    ]
    process_commands(commands, ctx, strict=True)
    assert ctx.variables["TS"] == "1234567890"


def test_string_unknown_subcommand_errors_in_strict_mode(capsys) -> None:
    """An unknown string() subcommand should be reported instead of silently ignored."""
    import pytest

    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="string", args=["BOGUS", "x", "out"], line=1),
    ]
    with pytest.raises(SystemExit):
        process_commands(commands, ctx, strict=True)
    captured = capsys.readouterr()
    assert "unknown subcommand: BOGUS" in captured.err


def _run_json(*args: str) -> BuildContext:
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [Command(name="string", args=["JSON", *args], line=1)]
    process_commands(commands, ctx, strict=True)
    return ctx


_JSON_DOC = '{"name": "cja", "version": 1.0, "flag": true, "nil": null, "deps": ["a", {"b": 2}], "opts": {"z": 1, "a": []}}'


def test_string_json_get() -> None:
    """string(JSON GET) should convert scalars and serialize containers like CMake."""
    assert _run_json("R", "GET", _JSON_DOC, "name").variables["R"] == "cja"
    assert _run_json("R", "GET", _JSON_DOC, "version").variables["R"] == "1.0"
    assert _run_json("R", "GET", _JSON_DOC, "flag").variables["R"] == "ON"
    assert _run_json("R", "GET", _JSON_DOC, "nil").variables["R"] == ""
    assert _run_json("R", "GET", _JSON_DOC, "deps", "1", "b").variables["R"] == "2"
    assert (
        _run_json("R", "GET", _JSON_DOC, "deps").variables["R"]
        == '[\n  "a",\n  {\n    "b" : 2\n  }\n]'
    )
    assert (
        _run_json("R", "GET", _JSON_DOC, "opts").variables["R"]
        == '{\n  "a" : [],\n  "z" : 1\n}'
    )


def test_string_json_get_raw_and_string_encode() -> None:
    """GET_RAW keeps JSON syntax, STRING_ENCODE quotes a plain string."""
    assert _run_json("R", "GET_RAW", _JSON_DOC, "name").variables["R"] == '"cja"'
    assert _run_json("R", "GET_RAW", _JSON_DOC, "nil").variables["R"] == "null"
    assert (
        _run_json("R", "STRING_ENCODE", 'a"b\né').variables["R"]
        == '"a\\"b\\n\\u00e9"'
    )


def test_string_json_type_member_length() -> None:
    """TYPE, MEMBER and LENGTH should inspect elements; members are sorted."""
    assert _run_json("R", "TYPE", _JSON_DOC, "flag").variables["R"] == "BOOLEAN"
    assert _run_json("R", "TYPE", _JSON_DOC, "deps").variables["R"] == "ARRAY"
    assert _run_json("R", "MEMBER", _JSON_DOC, "opts", "0").variables["R"] == "a"
    assert _run_json("R", "LENGTH", _JSON_DOC, "deps").variables["R"] == "2"


def test_string_json_set_remove_equal() -> None:
    """SET, REMOVE and EQUAL should modify and compare JSON documents."""
    assert (
        _run_json("R", "SET", '{"a": [1]}', "a", "5", '"x"').variables["R"]
        == '{\n  "a" : [ 1, "x" ]\n}'
    )
    assert _run_json("R", "REMOVE", '{"a": 1, "b": 2}', "a").variables["R"] == (
        '{\n  "b" : 2\n}'
    )
    assert _run_json("R", "EQUAL", '{"a":1,"b":2}', '{"b":2, "a":1}').variables[
        "R"
    ] == "ON"
    assert _run_json("R", "EQUAL", "1", "1.0").variables["R"] == "OFF"


def test_string_json_allows_comments() -> None:
    """jsoncpp accepts comments, so CMake projects may rely on them."""
    doc = '{"a": "// not a comment", // comment\n "b": /* x */ 2}'
    assert _run_json("R", "GET", doc, "a").variables["R"] == "// not a comment"
    assert _run_json("R", "GET", doc, "b").variables["R"] == "2"


def test_string_json_error_variable() -> None:
    """Errors go to ERROR_VARIABLE and <out-var> gets the path up to the failure."""
    ctx = _run_json("R", "ERROR_VARIABLE", "E", "GET", _JSON_DOC, "name")
    assert ctx.variables["E"] == "NOTFOUND"
    ctx = _run_json("R", "ERROR_VARIABLE", "E", "GET", _JSON_DOC, "deps", "5")
    assert ctx.variables["R"] == "deps-5-NOTFOUND"
    assert ctx.variables["E"] == "expected an index less than 2 got '5'"
    ctx = _run_json("R", "ERROR_VARIABLE", "E", "GET", "{bad")
    assert ctx.variables["R"] == "NOTFOUND"
    assert ctx.variables["E"].startswith("failed parsing json string:")


def test_string_json_error_is_fatal_without_error_variable(capsys) -> None:
    """Without ERROR_VARIABLE a JSON error should stop configuration."""
    import pytest

    with pytest.raises(SystemExit):
        _run_json("R", "GET", _JSON_DOC, "missing")
    assert "string sub-command JSON member 'missing' not found." in capsys.readouterr().err


def _run_random(*args: str) -> BuildContext:
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [Command(name="string", args=["RANDOM", *args], line=1)]
    process_commands(commands, ctx, strict=True)
    return ctx


def test_string_random_defaults() -> None:
    """string(RANDOM) should produce 5 alphanumeric characters by default."""
    assert re.fullmatch(r"[a-zA-Z0-9]{5}", _run_random("R").variables["R"])


def test_string_random_length_and_alphabet() -> None:
    """LENGTH and ALPHABET should control the result; an empty ALPHABET is the default."""
    assert re.fullmatch(
        r"[ab]{12}", _run_random("LENGTH", "12", "ALPHABET", "ab", "R").variables["R"]
    )
    assert _run_random("ALPHABET", "x", "LENGTH", "3", "R").variables["R"] == "xxx"
    assert re.fullmatch(
        r"[a-zA-Z0-9]{2}",
        _run_random("ALPHABET", "", "LENGTH", "2", "R").variables["R"],
    )


def test_string_random_seed_is_reproducible() -> None:
    """The same RANDOM_SEED should always give the same string."""
    first = _run_random("LENGTH", "20", "RANDOM_SEED", "42", "R").variables["R"]
    _run_random("R")
    assert _run_random("LENGTH", "20", "RANDOM_SEED", "42", "R").variables["R"] == first
    assert _run_random("LENGTH", "20", "RANDOM_SEED", "43", "R").variables["R"] != first


def test_string_random_errors(capsys) -> None:
    """Bad argument counts and lengths should stop configuration like in CMake."""
    import pytest

    with pytest.raises(SystemExit):
        _run_random("LENGTH", "R")
    assert (
        "sub-command RANDOM requires at least one argument." in capsys.readouterr().err
    )
    with pytest.raises(SystemExit):
        _run_random("LENGTH", "0", "R")
    assert "sub-command RANDOM: Invoked with bad length." in capsys.readouterr().err


def test_string_hashes() -> None:
    """The expected hashes are the output of CMake 4.3."""
    expected = {
        "MD5": "900150983cd24fb0d6963f7d28e17f72",
        "SHA1": "a9993e364706816aba3e25717850c26c9cd0d89d",
        "SHA224": "23097d223405d8228642a477bda255b32aadbce4bda0b3f7e36c9da7",
        "SHA256": "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
        "SHA384": "cb00753f45a35e8bb5a03d699ac65007272c32ab0eded1631a8b605a43ff5bed"
        "8086072ba1e7cc2358baeca134c825a7",
        "SHA512": "ddaf35a193617abacc417349ae20413112e6fa4e89a97ea20a9eeee64b55d39a"
        "2192992a274fc1a836ba3c23a3feebbd454d4423643ce80e2a9ac94fa54ca49f",
        "SHA3_224": "e642824c3f8cf24ad09234ee7d3c766fc9a3a5168d0c94ad73b46fdf",
        "SHA3_256": "3a985da74fe225b2045c172d6bd390bd855f086e3e9d525b46bfe24511431532",
        "SHA3_384": "ec01498288516fc926459f58e2c6ad8df9b473cb0fc08c2596da7cf0e49be4b2"
        "98d88cea927ac7f539f1edf228376d25",
        "SHA3_512": "b751850b1a57168a5693cd924b6b096e08f621827444f70d884f5d0240d2712e"
        "10e116e9192af3c91a7ec57647e3934057340b4cf408d5a56592f8274eec53f0",
    }
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    commands = [
        Command(name="string", args=[name, name, "abc"], line=1) for name in expected
    ]
    commands.append(Command(name="string", args=["SHA256", "EMPTY", ""], line=2))
    process_commands(commands, ctx, strict=True)

    for name, value in expected.items():
        assert ctx.variables[name] == value
    assert ctx.variables["EMPTY"] == (
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    )


def test_string_hash_errors(capsys) -> None:
    import pytest

    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    with pytest.raises(SystemExit):
        process_commands(
            [Command(name="string", args=["SHA256", "out", "a", "b"], line=1)],
            ctx,
            strict=True,
        )
    assert (
        "string SHA256 requires an output variable and an input string"
        in capsys.readouterr().err
    )


def test_string_repeat() -> None:
    """The expected values are the output of CMake 4.3."""
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    cases = {
        "A": ("ab", "3"),
        "B": ("ab", "0"),
        "C": ("", "5"),
        "D": ("x;y", "2"),
        "E": ("ab", "+2"),
        "F": ("ab", " 2"),
    }
    commands = [
        Command(
            name="string",
            args=["REPEAT", value, count, name],
            line=1,
            is_quoted=[False, True, True, False],
        )
        for name, (value, count) in cases.items()
    ]
    process_commands(commands, ctx, strict=True)

    assert ctx.variables["A"] == "ababab"
    assert ctx.variables["B"] == ""
    assert ctx.variables["C"] == ""
    assert ctx.variables["D"] == "x;yx;y"
    assert ctx.variables["E"] == "abab"
    assert ctx.variables["F"] == "abab"


def test_string_repeat_errors(capsys) -> None:
    import pytest

    cases = [
        (["ab", "2"], "sub-command REPEAT requires three arguments."),
        (["ab", "2", "o", "p"], "sub-command REPEAT requires three arguments."),
    ]
    for count in ("-1", "x", "2x", "2.0", "0x10", "99999999999999999999"):
        cases.append((["ab", count, "o"], "repeat count is not a positive number."))
    for args, message in cases:
        ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
        with pytest.raises(SystemExit):
            process_commands(
                [Command(name="string", args=["REPEAT", *args], line=1)],
                ctx,
                strict=True,
            )
        assert message in capsys.readouterr().err


def test_string_configure(monkeypatch) -> None:
    """The expected values are the output of CMake 4.3."""
    monkeypatch.setenv("CJA_TEST_ENV", "env")
    ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
    ctx.variables["A"] = 'x"y'
    ctx.variables["ON_VAR"] = "ON"
    template = '@A@ ${A} "lit" @UNDEF@ ${UNDEF} $ENV{CJA_TEST_ENV} @A'
    commands = [
        Command(name="string", args=["CONFIGURE", template, "R1"], line=1),
        Command(name="string", args=["CONFIGURE", template, "R2", "@ONLY"], line=2),
        Command(
            name="string", args=["CONFIGURE", template, "R3", "ESCAPE_QUOTES"], line=3
        ),
        Command(
            name="string",
            args=["CONFIGURE", "#cmakedefine ON_VAR @A@\n#cmakedefine01 OFF", "R4"],
            line=4,
        ),
        Command(name="string", args=["CONFIGURE", "a;b", "R5"], line=5),
    ]
    # The arguments are bracket arguments in CMake, so they aren't expanded
    for command in commands:
        command.is_bracket = [False, True]
    process_commands(commands, ctx)

    assert ctx.variables["R1"] == 'x"y x"y "lit"   env @A'
    assert ctx.variables["R2"] == 'x"y ${A} "lit"  ${UNDEF} $ENV{CJA_TEST_ENV} @A'
    assert ctx.variables["R3"] == 'x\\"y x\\"y "lit"   env @A'
    assert ctx.variables["R4"] == '#define ON_VAR x"y\n#define OFF 0'
    assert ctx.variables["R5"] == "a;b"


def test_string_configure_errors(capsys) -> None:
    import pytest

    cases = [
        (["x"], "string No output variable specified."),
        (["x", "o", "FOO"], 'string Unrecognized argument "FOO"'),
    ]
    for args, message in cases:
        ctx = BuildContext(source_dir=Path("."), build_dir=Path("build"))
        with pytest.raises(SystemExit):
            process_commands(
                [Command(name="string", args=["CONFIGURE", *args], line=1)],
                ctx,
                strict=True,
            )
        assert message in capsys.readouterr().err
