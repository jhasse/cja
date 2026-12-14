"""The depfiles of add_custom_command(DEPFILE), in the format of `gcc -M`."""

import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

from termcolor import colored

from .utils import to_posix_path


@dataclass
class DepfileRule:
    """One rule of a depfile: `<targets>: <dependencies>`."""

    targets: list[str] = field(default_factory=list)
    dependencies: list[str] = field(default_factory=list)


# Like the lexer of CMake: a ":" only ends the targets before whitespace, so
# that the one of a drive letter is part of a path.
_TOKEN_RE = re.compile(
    r"""
      (?P<dollar>\$\$)
    | (?P<hash>\\\#)
    | (?P<escaped_space>(?:\\\\)*\\[ ])
    | (?P<backslashes>(?:\\\\)+)[ ]
    | (?P<continuation>[ \t]*\\\r?\n)
    | (?P<colon>:(?:[ \t]+|\\?\r?\n))
    | (?P<newline>\r?\n)
    | (?P<space>[ \t]+)
    | (?P<text>.)
    """,
    re.VERBOSE | re.DOTALL,
)


def parse_depfile(content: str) -> list[DepfileRule]:
    """Parse a depfile. Raises a ValueError for targets without a ":"."""
    rules: list[DepfileRule] = []
    rule = DepfileRule()
    in_dependencies = False
    word = ""

    def end_word() -> None:
        nonlocal word
        if word:
            (rule.dependencies if in_dependencies else rule.targets).append(word)
            word = ""

    def end_rule() -> None:
        nonlocal rule, in_dependencies
        end_word()
        if rule.targets:
            if not in_dependencies:
                raise ValueError(f"expected ':' after '{' '.join(rule.targets)}'")
            rules.append(rule)
        rule = DepfileRule()
        in_dependencies = False

    for match in _TOKEN_RE.finditer(content):
        token = match.group()
        match match.lastgroup:
            case "dollar":
                word += "$"
            case "hash":
                word += "#"
            case "escaped_space":
                # 2N+1 backslashes and a space are N backslashes and a space
                word += "\\" * ((len(token) - 2) // 2) + " "
            case "backslashes":
                # 2N backslashes and a space are 2N backslashes at the end of
                # a path
                word += token[:-1]
                end_word()
            case "continuation" | "space":
                end_word()
            case "colon":
                end_word()
                in_dependencies = True
                if not token.endswith(("\\\n", "\\\r\n")) and token.endswith("\n"):
                    end_rule()
            case "newline":
                end_rule()
            case _:
                word += token
    end_rule()
    return rules


def _escape(path: str) -> str:
    """Escape a path like ninja reads it from a depfile."""
    # The backslashes before a space would escape it
    path = re.sub(r"(\\*) ", lambda m: m.group(1) * 2 + "\\ ", path)
    return path.replace("#", "\\#").replace("$", "$$")


def format_depfile(rules: list[DepfileRule]) -> str:
    """Write the rules of a depfile, with one path in each line."""
    return "".join(
        " \\\n  ".join(_escape(target) for target in rule.targets)
        + ":"
        + "".join(f" \\\n  {_escape(dep)}" for dep in rule.dependencies)
        + "\n"
        for rule in rules
    )


def _ninja_path(path: str, binary_dir: Path, source_dir: Path) -> str:
    """A path of a depfile, which is relative to the binary directory of the
    command, like ninja knows the file: relative to the top-level source
    directory, where it runs, if the file is in there, and else absolute."""
    absolute = os.path.normpath(os.path.join(binary_dir, path))
    try:
        relative = os.path.relpath(absolute, source_dir)
    except ValueError:  # on another drive
        return to_posix_path(absolute)
    if relative.split(os.sep)[0] == os.pardir:
        return to_posix_path(absolute)
    return to_posix_path(relative)


def transform_depfile(
    depfile: Path, output: Path, binary_dir: Path, source_dir: Path
) -> int:
    """Write the depfile of a custom command to ``output`` with the paths that
    ninja knows the files by, like `cmake -E cmake_transform_depfile` does.

    Like in CMake, the relative paths in ``depfile`` are relative to
    ``binary_dir``, the binary directory that the command was added in. Ninja
    runs in ``source_dir``, the top-level source directory.
    """
    rules: list[DepfileRule] = []
    try:
        # Whatever the encoding of the paths is, they're written like that again
        content = depfile.read_text(errors="surrogateescape")
    except FileNotFoundError:
        # Like CMake, which goes on without the dependencies as well
        warning_label = colored("warning:", "magenta", attrs=["bold"])
        print(
            f"{warning_label} Expected depfile does not exist: {to_posix_path(depfile)}",
            file=sys.stderr,
        )
    else:
        try:
            rules = parse_depfile(content)
        except ValueError as e:
            error_label = colored("error:", "red", attrs=["bold"])
            print(f"{error_label} {to_posix_path(depfile)}: {e}", file=sys.stderr)
            return 1
    for rule in rules:
        rule.targets = [_ninja_path(p, binary_dir, source_dir) for p in rule.targets]
        rule.dependencies = [
            _ninja_path(p, binary_dir, source_dir) for p in rule.dependencies
        ]
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(format_depfile(rules), errors="surrogateescape")
    return 0
