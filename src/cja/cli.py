"""Command-line interface for cja."""

import argparse
import contextlib
import importlib.metadata
import io
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from termcolor import colored

from . import __version__
from .depfile import transform_depfile
from .format import decode, find_style, format_source, source_command_specs
from .format_specs import CmdSpec
from .generator import (
    build_source_dir,
    configure,
    manifest_name,
    run_script,
    run_test_include,
    verify_globs,
)
from .project import project_command_specs, project_root
from .rpath import RpathError, change_rpath
from .utils import extract_archive, to_posix_path


def _get_version() -> str:
    """Get cja package version."""
    try:
        return importlib.metadata.version("cja")
    except importlib.metadata.PackageNotFoundError:
        return __version__


@dataclass
class InitialCache:
    """The script of a -C argument, which comes in between the -D ones."""

    script: str


def parse_define(value: str) -> tuple[str, str]:
    """Parse a -D argument into (name, value) tuple."""
    # -DFOO without value means FOO=ON
    name, equals, val = value.partition("=")
    # The type of -DFOO:BOOL=ON doesn't matter
    return (name.partition(":")[0], val if equals else "ON")


def _build_dir_and_variables(
    args: argparse.Namespace,
) -> tuple[str, dict[str, str], set[str]]:
    """Return the build directory and variables from -B, -D, -C and --release,
    and which of the variables only come from -C."""
    if args.release:
        build_dir = "build-release"
        variables: dict[str, str] = {"CMAKE_BUILD_TYPE": "Release"}
    else:
        build_dir = "build"
        variables = {}
    # -B and -D win over --release
    if args.build_dir is not None:
        build_dir = args.build_dir
    initial_cache: set[str] = set()
    for define in args.defines:
        if isinstance(define, InitialCache):
            # Like in CMake, it sees the variables before it, which it only
            # overrides with FORCE.
            cache = run_script(Path(define.script), variables=variables).cache_values
            initial_cache |= cache.keys() - variables.keys()
            variables = dict(cache)
        else:
            name, value = parse_define(define)
            variables[name] = value
            initial_cache.discard(name)
    return build_dir, variables, initial_cache


def _absolute_build_dir(build_dir: str) -> Path:
    """A build directory like the one in its manifest, which is next to it, so
    if it's a symbolic link itself, that isn't followed."""
    parent, name = os.path.split(os.path.abspath(build_dir))
    return Path(os.path.realpath(parent)) / name


def _enter_source_dir(args: argparse.Namespace) -> None:
    """Change to the source directory of -S, where cja runs.

    Like in CMake, the other paths on the command line are relative to where
    it was started, which is also the build directory if there's no -B.
    """
    source_dir = os.path.realpath(args.source_dir)
    build_dir = args.build_dir
    if build_dir is None and source_dir != os.path.realpath("."):
        build_dir = "."
    if build_dir is not None:
        path = _absolute_build_dir(build_dir)
        with contextlib.suppress(ValueError):
            path = path.relative_to(source_dir)
        args.build_dir = to_posix_path(path)
    for define in args.defines:
        if isinstance(define, InitialCache):
            define.script = os.path.abspath(define.script)
    os.chdir(source_dir)


def _configure_for_subcommand(args: argparse.Namespace) -> tuple[str, int]:
    """Configure for build/test/run if needed; return (build_dir, exit code).

    Only configures when the ninja file is missing (from then on ninja
    regenerates it itself) or when -D asks for different variables.
    """
    build_dir, variables, initial_cache = _build_dir_and_variables(args)
    ninja_file = Path(manifest_name(build_dir))
    cja_json_path = Path(build_dir) / "cja.json"
    configured = ninja_file.exists() and (
        args.command != "run" or cja_json_path.exists()
    )
    if configured and not args.defines:
        return build_dir, 0
    try:
        configure(
            Path("."),
            build_dir,
            variables=variables if variables else None,
            initial_cache=initial_cache,
        )
    except FileNotFoundError as e:
        error_label = colored("error:", "red", attrs=["bold"])
        print(f"{error_label} {e}", file=sys.stderr)
        return build_dir, 1
    except SyntaxError as e:
        if e.filename and e.lineno:
            rel_file = e.filename
            try:
                p = Path(e.filename)
                if p.is_absolute():
                    rel_file = str(p.relative_to(Path.cwd()))
            except ValueError:
                pass
            error_label = colored("error:", "red", attrs=["bold"])
            print(f"{rel_file}:{e.lineno}: {error_label} {e.msg}", file=sys.stderr)
        else:
            error_label = colored("error:", "red", attrs=["bold"])
            print(f"{error_label} Parse error: {e}", file=sys.stderr)
        return build_dir, 1
    except RuntimeError as e:
        error_label = colored("error:", "red", attrs=["bold"])
        print(f"{error_label} {e}", file=sys.stderr)
        return build_dir, 1
    return build_dir, 0


def cmd_configure(args: argparse.Namespace) -> int:
    """Run the configure command."""
    source_dir = Path(".")

    try:
        if args.source_dir is not None:
            _enter_source_dir(args)
        build_dir, variables, initial_cache = _build_dir_and_variables(args)
        configure(
            source_dir,
            build_dir,
            variables=variables if variables else None,
            trace=args.trace,
            strict=args.strict,
            regenerate_during_build=args.regenerate_during_build,
            quiet=args.quiet or args.regenerate_during_build,
            initial_cache=initial_cache,
        )
        return 0
    except FileNotFoundError as e:
        error_label = colored("error:", "red", attrs=["bold"])
        print(f"{error_label} {e}", file=sys.stderr)
        return 1
    except SyntaxError as e:
        if e.filename and e.lineno:
            rel_file = e.filename
            try:
                # Try to make path relative to current directory for cleaner output
                p = Path(e.filename)
                if p.is_absolute():
                    rel_file = str(p.relative_to(Path.cwd()))
            except ValueError:
                pass
            error_label = colored("error:", "red", attrs=["bold"])
            print(f"{rel_file}:{e.lineno}: {error_label} {e.msg}", file=sys.stderr)
        else:
            error_label = colored("error:", "red", attrs=["bold"])
            print(f"{error_label} Parse error: {e}", file=sys.stderr)
        return 1
    except RuntimeError as e:
        error_label = colored("error:", "red", attrs=["bold"])
        print(f"{error_label} {e}", file=sys.stderr)
        return 1


def cmd_build(args: argparse.Namespace) -> int:
    """Run the build command (configure if needed + ninja)."""
    return _run_ninja(args, target=None)


def _build_directory_ninja(directory: str) -> tuple[list[str], Path] | None:
    """The ninja command for a configured build directory and where to run it,
    or None, after an error, if cja didn't configure it."""
    build_dir = _absolute_build_dir(directory)
    source_dir = build_source_dir(build_dir)
    if source_dir is None:
        error_label = colored("error:", "red", attrs=["bold"])
        print(f"{error_label} not configured with cja: {build_dir}", file=sys.stderr)
        return None
    # Like when configuring, so that the manifest has the same name as in
    # itself and ninja keeps it up to date
    with contextlib.suppress(ValueError):
        build_dir = build_dir.relative_to(source_dir)
    return ["ninja", "-f", manifest_name(to_posix_path(build_dir))], source_dir


def cmd_build_directory(argv: list[str]) -> int:
    """Build a configured build directory, like cmake --build <dir>."""
    native_args: list[str] = []
    if "--" in argv:
        index = argv.index("--")
        argv, native_args = argv[:index], argv[index + 1 :]
    parser = argparse.ArgumentParser(prog="cja --build", allow_abbrev=False)
    parser.add_argument("build_dir", metavar="DIR", help="Build directory")
    parser.add_argument(
        "-t", "--target", nargs="+", action="extend", default=[], help="What to build"
    )
    parser.add_argument(
        "-j", "--parallel", nargs="?", metavar="JOBS", help="Number of parallel jobs"
    )
    parser.add_argument(
        "--clean-first", action="store_true", help="Remove what was built before"
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Show all commands")
    # There's only the one that was configured
    parser.add_argument("--config", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    command = _build_directory_ninja(args.build_dir)
    if command is None:
        return 1
    ninja, source_dir = command
    sys.stdout.flush()
    sys.stderr.flush()
    if args.clean_first or "clean" in args.target:
        result = subprocess.run([*ninja, "-t", "clean"], cwd=source_dir, check=False)
        targets = [target for target in args.target if target != "clean"]
        if result.returncode != 0 or (args.target and not targets):
            return result.returncode
    else:
        targets = args.target
    if args.parallel:
        ninja += ["-j", args.parallel]
    if args.verbose:
        ninja.append("-v")
    return subprocess.run(
        [*ninja, *native_args, *targets], cwd=source_dir, check=False
    ).returncode


def cmd_install_directory(argv: list[str]) -> int:
    """Install what a configured build directory installs, like cmake
    --install <dir>, by building its install target."""
    parser = argparse.ArgumentParser(prog="cja --install", allow_abbrev=False)
    parser.add_argument("build_dir", metavar="DIR", help="Build directory")
    parser.add_argument(
        "--component", metavar="COMP", help="Only install this component"
    )
    parser.add_argument(
        "-j", "--parallel", metavar="JOBS", help="Number of parallel jobs"
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Show all commands")
    # There's only the one that was configured
    parser.add_argument("--config", help=argparse.SUPPRESS)
    parser.add_argument("--prefix", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    # The paths of the install target are the ones of when it was configured.
    # Installing somewhere else than asked would be worse than not at all.
    if args.prefix is not None:
        parser.error("--prefix isn't supported: set CMAKE_INSTALL_PREFIX when configuring")
    if os.environ.get("DESTDIR"):
        parser.error("DESTDIR isn't supported")

    command = _build_directory_ninja(args.build_dir)
    if command is None:
        return 1
    ninja, source_dir = command
    target = "install" if args.component is None else f"install/{args.component}"
    # Like in CMake, it's fine if nothing is installed: there's no target then.
    query = subprocess.run(
        [*ninja, "-t", "query", target],
        cwd=source_dir,
        capture_output=True,
        check=False,
    )
    if query.returncode != 0 and b"unknown target" in query.stderr:
        return 0
    if args.parallel:
        ninja += ["-j", args.parallel]
    if args.verbose:
        ninja.append("-v")
    sys.stdout.flush()
    sys.stderr.flush()
    return subprocess.run([*ninja, target], cwd=source_dir, check=False).returncode


def cmd_test(args: argparse.Namespace) -> int:
    """Run the test command (configure if needed + ninja test)."""
    return _run_ninja(args, target="test-parallel" if args.parallel else "test")


def cmd_run(args: argparse.Namespace) -> int:
    """Build and run the first executable."""
    build_dir, status = _configure_for_subcommand(args)
    if status != 0:
        return status

    ninja_file = Path(manifest_name(build_dir))
    cja_json_path = Path(build_dir) / "cja.json"

    if not cja_json_path.exists():
        error_label = colored("error:", "red", attrs=["bold"])
        print(f"{error_label} No executable target to run", file=sys.stderr)
        return 1

    cja_config = json.loads(cja_json_path.read_text())
    exe_path = cja_config["run_executable"]

    # Build just the executable
    ninja_cmd = ["ninja", "-f", str(ninja_file), exe_path]
    sys.stdout.flush()
    sys.stderr.flush()
    result = subprocess.run(ninja_cmd, check=False)
    if result.returncode != 0:
        return result.returncode

    # Run the executable directly, passing through any extra arguments
    exe_cmd = [str(Path(exe_path))]
    if hasattr(args, "ninja_args"):
        exe_cmd.extend(args.ninja_args)
    sys.stdout.flush()
    sys.stderr.flush()
    result = subprocess.run(exe_cmd, check=False)
    return result.returncode


def cmd_script(
    script_path: str,
    script_args: list[str],
    defines: list[str],
    trace: bool,
    strict: bool,
) -> int:
    """Run a CMake script file (cmake -P mode)."""
    variables: dict[str, str] = {}
    for define in defines:
        name, value = parse_define(define)
        variables[name] = value

    try:
        run_script(
            Path(script_path),
            variables=variables if variables else None,
            script_args=script_args,
            trace=trace,
            strict=strict,
        )
        return 0
    except FileNotFoundError as e:
        error_label = colored("error:", "red", attrs=["bold"])
        print(f"{error_label} {e}", file=sys.stderr)
        return 1
    except SyntaxError as e:
        error_label = colored("error:", "red", attrs=["bold"])
        if e.filename and e.lineno:
            print(f"{e.filename}:{e.lineno}: {error_label} {e.msg}", file=sys.stderr)
        else:
            print(f"{error_label} Parse error: {e}", file=sys.stderr)
        return 1
    except RuntimeError as e:
        error_label = colored("error:", "red", attrs=["bold"])
        print(f"{error_label} {e}", file=sys.stderr)
        return 1
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 1


def parse_line_range(value: str) -> tuple[int, int]:
    """Parse START:END for cja format --lines."""
    start, sep, end = value.partition(":")
    try:
        first, last = int(start), int(end)
    except ValueError:
        first = last = 0
    if not sep or first < 1 or last < first:
        raise argparse.ArgumentTypeError(
            f"invalid line range '{value}' (expected START:END with 1 <= START <= END)"
        )
    return first, last


def cmd_lsp() -> int:
    """Run the language server on stdin/stdout."""
    from .lsp import serve

    output = sys.stdout.buffer
    # Anything printed by accident must not end up in the protocol stream.
    sys.stdout = sys.stderr
    return serve(sys.stdin.buffer, output)


def cmd_format(args: argparse.Namespace) -> int:
    """Format CMake files like clang-format / cmake-format."""
    error_label = colored("error:", "red", attrs=["bold"])
    files: list[str] = args.files or ["-"]
    if args.in_place and "-" in files:
        print(f"{error_label} -i cannot be used when reading from stdin", file=sys.stderr)
        return 1
    if args.lines and len(files) > 1:
        print(f"{error_label} --lines can only be used with one file", file=sys.stderr)
        return 1

    # Calls may use functions defined in any of the given files.
    given_commands: dict[str, CmdSpec] = {}
    for name in files:
        if name != "-":
            try:
                source, _ = decode(Path(name).read_bytes())
                given_commands.update(source_command_specs(source, name))
            except (OSError, SyntaxError):
                pass  # Reported below
    # Like the language server, they also use the ones of the project's files.
    project_commands: dict[Path, dict[str, CmdSpec]] = {}

    status = 0
    for name in files:
        if name == "-":
            path = Path(args.assume_filename or "CMakeLists.txt")
            source, encoding = decode(sys.stdin.buffer.read())
            name = "<stdin>"
        else:
            path = Path(name)
            try:
                source, encoding = decode(path.read_bytes())
            except OSError as e:
                print(f"{error_label} {name}: {e.strerror}", file=sys.stderr)
                status = 1
                continue

        commands = dict(given_commands)
        root = project_root(path.parent)
        if root is not None:
            if root not in project_commands:
                project_commands[root] = project_command_specs(root)
            commands.update(project_commands[root])
        try:
            formatted = format_source(
                source, find_style(path.parent), name, args.lines, commands
            )
        except SyntaxError as e:
            print(f"{e.filename}:{e.lineno}: {error_label} {e.msg}", file=sys.stderr)
            status = 1
            continue

        if args.check:
            if formatted != source:
                print(f"{name}: would reformat", file=sys.stderr)
                status = 1
        elif args.in_place:
            if formatted != source:
                path.write_bytes(formatted.encode(encoding))
        else:
            sys.stdout.buffer.write(formatted.encode(encoding))
    sys.stdout.flush()
    return status


# What the operations of ENVIRONMENT_MODIFICATION that append or prepend put
# between the value of a variable and what they add to it
_ENV_SEPARATORS = {"string": "", "path_list": os.pathsep, "cmake_list": ";"}


def _modify_environment(changes: dict[str, str | None], operation: str) -> str | None:
    """Apply NAME=OP:VALUE, as in ENVIRONMENT_MODIFICATION, to the values to
    set variables of the environment to (None to unset them).

    Returns what's wrong with the operation, if anything.
    """
    name, equals, rest = operation.partition("=")
    if not equals:
        return f"Missing `=` after the variable name in: {operation}"
    op, colon, value = rest.partition(":")
    if not colon:
        return f"Missing `:` after the operation in: {operation}"
    if op == "reset":
        changes.pop(name, None)
    elif op == "set":
        changes[name] = value
    elif op == "unset":
        changes[name] = None
    else:
        kind, _, where = op.rpartition("_")
        if kind not in _ENV_SEPARATORS or where not in ("append", "prepend"):
            return f"Unrecognized environment manipulation argument: {op}"
        # Like in CMake, a variable that was unset before has the value it was
        # launched with again.
        current = changes.get(name)
        if current is None:
            current = os.environ.get(name, "")
        separator = _ENV_SEPARATORS[kind] if current else ""
        if where == "append":
            changes[name] = current + separator + value
        else:
            changes[name] = value + separator + current
    return None


def _command_mode_env(args: list[str]) -> int:
    """Run a command in a modified environment (-E env)."""
    error_label = colored("error:", "red", attrs=["bold"])
    changes: dict[str, str | None] = {}
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            # What follows is the command, even if it looks like an option or
            # contains a "=".
            index += 1
            break
        if arg.startswith("--unset="):
            changes[arg.removeprefix("--unset=")] = None
        elif arg == "--modify":
            index += 1
            if index == len(args):
                print(f"{error_label} -E env: --modify missing a parameter", file=sys.stderr)
                return 1
            problem = _modify_environment(changes, args[index])
            if problem is not None:
                print(f"{error_label} -E env: {problem}", file=sys.stderr)
                return 1
        elif arg.startswith("-"):
            print(f"{error_label} -E env: unknown option '{arg}'", file=sys.stderr)
            return 1
        elif "=" in arg:
            name, _, value = arg.partition("=")
            changes[name] = value
        else:
            break
        index += 1
    command = args[index:]
    if not command:
        print(f"{error_label} -E env: no command given", file=sys.stderr)
        return 1

    # Like CMake, change the environment of cja itself, so that the command is
    # also searched in the new PATH.
    for name, value in changes.items():
        if value is None:
            os.environ.pop(name, None)
        elif name:  # Like CMake, ignore a value without a name
            os.environ[name] = value

    sys.stdout.flush()
    sys.stderr.flush()
    try:
        result = subprocess.run(command, check=False)
    except OSError as e:
        print(f"{error_label} {command[0]}: {e.strerror}", file=sys.stderr)
        return 1
    if result.returncode < 0:
        # Killed by a signal, which CMake reports and fails with 1 for as well.
        reason = signal.strsignal(-result.returncode) or f"Signal {-result.returncode}"
        print(f"{error_label} {command[0]}: {reason}", file=sys.stderr)
        return 1
    return result.returncode


def _remove_directory(directory: str) -> None:
    """Remove a directory with what's in it (-E remove_directory).

    Like CMake, only the link itself if it's a symbolic link to a directory,
    and also what's read-only.
    """
    if os.path.islink(directory):
        os.unlink(directory)
        return

    def make_writable(
        function: Callable[..., object], path: str, error: BaseException
    ) -> None:
        # What shutil.rmtree() couldn't remove: a read-only file on Windows,
        # and elsewhere what's in a read-only directory.
        if function not in (os.unlink, os.rmdir):
            raise error
        # Nothing outside of the directory is changed
        parents = [] if path == directory else [os.path.dirname(path)]
        for read_only in [*parents, path]:
            if not os.path.islink(read_only):
                os.chmod(read_only, os.stat(read_only).st_mode | stat.S_IWUSR)
        function(path)

    if sys.version_info >= (3, 12):
        shutil.rmtree(directory, onexc=make_writable)
    else:
        shutil.rmtree(
            directory,
            onerror=lambda function, path, exc_info: make_writable(
                function, path, exc_info[1]
            ),
        )


def _command_mode_rm(args: list[str]) -> int:
    """Remove files and, with -r, directories (-E rm)."""
    error_label = colored("error:", "red", attrs=["bold"])
    flags = ""
    while args and args[0].startswith("-"):
        flag, *args = args
        if flag == "--":
            break
        if flag.strip("-rRf"):
            print(f"{error_label} -E rm: unknown option '{flag}'", file=sys.stderr)
            return 1
        flags += flag
    if not args:
        print(f"{error_label} -E rm: missing file or directory to remove", file=sys.stderr)
        return 1
    recursive = "r" in flags or "R" in flags
    status = 0
    for path in args:
        try:
            if recursive and os.path.isdir(path):
                _remove_directory(path)
            else:
                os.unlink(path)
        except FileNotFoundError:
            if "f" not in flags:
                print(
                    f"{error_label} File to remove does not exist and force is not set: {path}",
                    file=sys.stderr,
                )
                status = 1
        except OSError as e:
            print(f'{error_label} Error removing "{path}": {e.strerror}', file=sys.stderr)
            status = 1
    return status


def _command_mode_copy_directory(args: list[str]) -> int:
    """Copy the contents of directories into another one (-E copy_directory)."""
    error_label = colored("error:", "red", attrs=["bold"])
    if len(args) < 2:
        print(
            f"{error_label} -E copy_directory requires at least 2 arguments",
            file=sys.stderr,
        )
        return 1
    *sources, destination = args
    for source in sources:
        try:
            # Like in CMake, the copies of the files are new ones
            shutil.copytree(
                source, destination, copy_function=shutil.copy, dirs_exist_ok=True
            )
        except OSError as e:
            print(
                f'{error_label} Error copying directory from "{source}" to '
                f'"{destination}": {e.strerror or e}',
                file=sys.stderr,
            )
            return 1
    return 0


def _command_mode_tar(args: list[str]) -> int:
    """Extract an archive into the current directory (-E tar xf)."""
    error_label = colored("error:", "red", attrs=["bold"])
    options = [arg for arg in args[2:] if arg.startswith("--")]
    # Like CMake, the kind of archive is detected, so e.g. "z" is just ignored.
    if (
        len(args) != 2 + len(options)
        or not {"x", "f"} <= set(args[0]) <= set("-xfvzjJ")
        or not {*options} <= {"--touch"}
    ):
        print(
            f"{error_label} -E tar only supports: tar xf <archive> [--touch]",
            file=sys.stderr,
        )
        return 1
    try:
        extract_archive(
            Path(args[1]), Path.cwd(), preserve_timestamps="--touch" not in options
        )
    except (OSError, RuntimeError) as e:
        print(f"{error_label} Problem extracting tar: {args[1]}: {e}", file=sys.stderr)
        return 1
    return 0


def cmd_command_mode(args: list[str]) -> int:
    """Run CMake-like command mode (-E)."""
    if not args:
        error_label = colored("error:", "red", attrs=["bold"])
        print(f"{error_label} -E requires a command", file=sys.stderr)
        return 1

    cmd = args[0]
    cmd_args = args[1:]

    if cmd == "make_directory":
        for directory in cmd_args:
            Path(directory).mkdir(parents=True, exist_ok=True)
        return 0
    elif cmd in ("echo", "echo_append"):
        # Like in CMake, the arguments separated by single spaces
        sys.stdout.write(" ".join(cmd_args) + ("\n" if cmd == "echo" else ""))
        sys.stdout.flush()
        return 0
    elif cmd == "env":
        return _command_mode_env(cmd_args)
    elif cmd == "remove_directory":
        error_label = colored("error:", "red", attrs=["bold"])
        if not cmd_args:
            print(
                f"{error_label} -E remove_directory requires at least 1 argument",
                file=sys.stderr,
            )
            return 1
        status = 0
        for directory in cmd_args:
            # Like in CMake, what isn't a directory is ignored, e.g. one that
            # doesn't exist, and the other ones are still removed after an
            # error.
            if not os.path.isdir(directory):
                continue
            try:
                _remove_directory(directory)
            except OSError as e:
                print(
                    f'{error_label} Error removing directory "{directory}": {e.strerror}',
                    file=sys.stderr,
                )
                status = 1
        return status
    elif cmd == "rm":
        return _command_mode_rm(cmd_args)
    elif cmd == "copy_directory":
        return _command_mode_copy_directory(cmd_args)
    elif cmd == "tar":
        return _command_mode_tar(cmd_args)
    elif cmd == "sleep":
        try:
            for seconds in cmd_args:
                time.sleep(float(seconds))
        except ValueError:
            error_label = colored("error:", "red", attrs=["bold"])
            print(f"{error_label} -E sleep: not a number of seconds", file=sys.stderr)
            return 1
        return 0
    elif cmd == "touch":
        for f in cmd_args:
            p = Path(f)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.touch()
        return 0
    elif cmd in ("copy", "copy_if_different"):
        error_label = colored("error:", "red", attrs=["bold"])
        if len(cmd_args) < 2:
            print(f"{error_label} -E {cmd} requires at least 2 arguments", file=sys.stderr)
            return 1
        sources = list(cmd_args)
        dest: str | None = None
        # Like in CMake, copy also takes the directory to copy to with -t,
        # anywhere among the files.
        while cmd == "copy" and "-t" in sources:
            index = sources.index("-t")
            if index + 1 == len(sources):
                print(f"{error_label} Invalid value used with -t", file=sys.stderr)
                return 1
            dest = sources[index + 1]
            del sources[index : index + 2]
        # Like in CMake, only a single file can be copied to another file.
        to_directory = dest is not None
        if dest is None:
            dest = sources.pop()
            to_directory = len(sources) > 1
        if to_directory and not Path(dest).is_dir():
            print(
                f'{error_label} Target (for {cmd} command) "{dest}" is not a directory.',
                file=sys.stderr,
            )
            return 1
        dest_path = Path(dest)
        for src in sources:
            src_path = Path(src)
            if dest_path.is_dir():
                target = dest_path / src_path.name
            else:
                target = dest_path
            if (
                cmd == "copy_if_different"
                and target.exists()
                and target.read_bytes() == src_path.read_bytes()
            ):
                continue
            # Like in CMake, the directory of the file to copy to is created,
            # and the copy is a new file, which ninja takes to be up to date.
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(str(src_path), str(target))
        return 0
    else:
        error_label = colored("error:", "red", attrs=["bold"])
        print(f"{error_label} Unknown command -E {cmd}", file=sys.stderr)
        return 1


def _run_ninja(args: argparse.Namespace, target: str | None) -> int:
    """Internal helper to run ninja with configuration if needed."""
    build_dir, status = _configure_for_subcommand(args)
    if status != 0:
        return status

    ninja_file = Path(manifest_name(build_dir))

    # Run ninja
    ninja_cmd = ["ninja", "-f", str(ninja_file)]
    if target:
        ninja_cmd.append(target)
    if hasattr(args, "ninja_args"):
        ninja_cmd.extend(args.ninja_args)
    sys.stdout.flush()
    sys.stderr.flush()
    result = subprocess.run(ninja_cmd, check=False)
    return result.returncode


def _with_source_option(argv: list[str], subcommands: set[str]) -> list[str]:
    """Turn the source directory of "cmake [<options>] <source-dir>" into -S."""
    index = 0
    while index < len(argv) and argv[index].startswith("-"):
        # These have their value in the next argument, if it isn't attached
        index += 2 if argv[index] in ("-B", "--build-dir", "-C", "-D", "-G", "-S") else 1
    if index < len(argv) and argv[index] not in subcommands and os.path.isdir(argv[index]):
        return [*argv[:index], "-S", *argv[index:]]
    return argv


def main() -> int:
    """Main entry point for cja CLI."""
    # Without a terminal, stdout is block-buffered while stderr isn't, so
    # warnings and errors would show up long before the output preceding them.
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(line_buffering=True)

    parser = argparse.ArgumentParser(
        prog="cja",
        description="A CMake reimplementation in Python with Ninja generator",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {_get_version()}",
    )

    subparsers = parser.add_subparsers(dest="command")

    # Configure command (default behavior, also works without subcommand)
    parser.add_argument(
        "-B",
        "--build-dir",
        dest="build_dir",
        help="Relative path for build directory "
        "(default: build, or build-release with --release)",
    )

    parser.add_argument(
        "-D",
        dest="defines",
        action="append",
        default=[],
        metavar="VAR=VALUE",
        help="Set a CMake variable (can be used multiple times)",
    )

    parser.add_argument(
        "-C",
        dest="defines",
        action="append",
        type=InitialCache,
        metavar="SCRIPT",
        help="Set the cache variables of a CMake script",
    )

    parser.add_argument(
        "-S",
        dest="source_dir",
        metavar="DIR",
        help="Source directory (default: the current one). The build directory is the "
        "current one then, unless there's a -B",
    )

    parser.add_argument(
        "-G",
        dest="generator",
        choices=["Ninja"],
        help="For compatibility with CMake, cja always uses Ninja",
    )

    parser.add_argument(
        "--trace", action="store_true", help="Print each command as it's processed"
    )

    parser.add_argument(
        "--strict",
        action="store_true",
        help="Error on unsupported commands and arguments instead of ignoring them",
    )

    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress warnings and status output",
    )

    parser.add_argument(
        "--release",
        action="store_true",
        help="Configure in release mode (CMAKE_BUILD_TYPE=Release)",
    )

    # -E and -P are registered only so they appear in --help; the actual values
    # are extracted from sys.argv before argparse runs, so that the arguments
    # following them are not interpreted as subcommands or options.
    parser.add_argument(
        "-E",
        dest="_command_mode",
        metavar="COMMAND [ARG...]",
        help="CMake-like command mode (e.g., -E make_directory dir...)",
    )

    parser.add_argument(
        "-P",
        dest="_script",
        metavar="SCRIPT [ARG...]",
        help="Run a CMake script file (script mode)",
    )

    parser.add_argument(
        "--regenerate-during-build",
        action="store_true",
        help=argparse.SUPPRESS,
    )

    parser.add_argument(
        "--verify-globs",
        nargs=2,
        metavar=("MANIFEST", "STAMP"),
        help=argparse.SUPPRESS,
    )

    parser.add_argument(
        "--run-test-include",
        nargs=2,
        metavar=("SCRIPT", "BUILD_DIR"),
        help=argparse.SUPPRESS,
    )

    # They're handled before argparse, too: what follows are options of their own.
    parser.add_argument(
        "--build",
        dest="_build",
        metavar="DIR [ARG...]",
        help="Build a build directory, like cmake --build (see cja --build --help)",
    )
    parser.add_argument(
        "--install",
        dest="_install",
        metavar="DIR [ARG...]",
        help="Install what a build directory installs, like cmake --install "
        "(see cja --install --help)",
    )

    parser.add_argument(
        "--transform-depfile",
        nargs=4,
        metavar=("DEPFILE", "OUTPUT", "BINARY_DIR", "SOURCE_DIR"),
        help=argparse.SUPPRESS,
    )

    parser.add_argument(
        "--change-rpath",
        nargs=3,
        metavar=("FILE", "OLD", "NEW"),
        help=argparse.SUPPRESS,
    )

    def add_configure_arguments(subparser: argparse.ArgumentParser, mode: str) -> None:
        # default=SUPPRESS so `cja --release build` keeps the parent flag
        subparser.add_argument(
            "--release",
            action="store_true",
            default=argparse.SUPPRESS,
            help=f"{mode} in release mode (CMAKE_BUILD_TYPE=Release)",
        )
        subparser.add_argument(
            "-B",
            "--build-dir",
            dest="build_dir",
            default=argparse.SUPPRESS,
            help="Relative path for build directory "
            "(default: build, or build-release with --release)",
        )
        # Own dest, merged in main(), so `cja -DA=1 build -DB=2` keeps both
        subparser.add_argument(
            "-D",
            dest="subcommand_defines",
            action="append",
            default=argparse.SUPPRESS,
            metavar="VAR=VALUE",
            help="Set a CMake variable and reconfigure (can be used multiple times)",
        )

    # Build subcommand
    build_parser = subparsers.add_parser(
        "build", help="Configure and build the project"
    )
    add_configure_arguments(build_parser, "Build")

    # Test subcommand
    test_parser = subparsers.add_parser("test", help="Configure and run tests")
    add_configure_arguments(test_parser, "Run tests")
    test_parser.add_argument(
        "--parallel",
        action="store_true",
        help="Run tests in parallel instead of one after another",
    )

    # Run subcommand
    run_parser = subparsers.add_parser(
        "run", help="Configure, build and run the first executable"
    )
    add_configure_arguments(run_parser, "Run")

    # Format subcommand
    format_parser = subparsers.add_parser(
        "format",
        help="Format CMake files",
        description="Format CMake files. Indentation, column limit, blank lines and "
        "line endings are taken from the nearest .clang-format file. The nearest "
        ".cmake-format.json overrides them.",
    )
    format_parser.add_argument(
        "files",
        nargs="*",
        metavar="FILE",
        help="Files to format (default: read from stdin)",
    )
    format_parser.add_argument(
        "-i",
        "--in-place",
        action="store_true",
        help="Edit files in place instead of printing to stdout",
    )
    format_parser.add_argument(
        "--check",
        action="store_true",
        help="Don't write anything; exit with 1 if a file isn't formatted",
    )
    format_parser.add_argument(
        "--assume-filename",
        metavar="PATH",
        help="Path used to find .clang-format and .cmake-format.json when reading "
        "from stdin",
    )
    format_parser.add_argument(
        "--lines",
        action="append",
        type=parse_line_range,
        metavar="START:END",
        help="Only format statements that touch these lines (1-based, inclusive). "
        "Can be given multiple times",
    )

    # Language server subcommand
    lsp_parser = subparsers.add_parser(
        "lsp",
        help="Run a language server for CMake files",
        description="Run a Language Server Protocol server for CMake files on "
        "stdin/stdout, for editors like VS Code.",
    )
    lsp_parser.add_argument(
        "--stdio",
        action="store_true",
        help="Communicate over stdin/stdout (the default and only transport)",
    )
    # Passed by vscode-languageclient; the server exits when stdin is closed.
    lsp_parser.add_argument("--clientProcessId", help=argparse.SUPPRESS)

    # Extract -E COMMAND [ARGS...] or -P SCRIPT [ARGS...] before argparse, so
    # that the arguments after it are neither parsed as subcommands nor as
    # options: like in CMake, they're all for the command or the script.
    argv = sys.argv[1:]
    if argv and argv[0] in ("--build", "--install"):
        try:
            if argv[0] == "--build":
                return cmd_build_directory(argv[1:])
            return cmd_install_directory(argv[1:])
        except KeyboardInterrupt:
            return 130
    command_mode_args: list[str] | None = None
    script_path: str | None = None
    script_args: list[str] = []
    mode_idx = next((i for i, arg in enumerate(argv) if arg in ("-E", "-P")), None)
    if mode_idx is not None and argv[mode_idx] == "-E":
        command_mode_args = argv[mode_idx + 1 :]
        argv = argv[:mode_idx]
    elif mode_idx is not None:
        if mode_idx + 1 >= len(argv):
            error_label = colored("error:", "red", attrs=["bold"])
            print(f"{error_label} -P requires a script path", file=sys.stderr)
            return 1
        script_path = argv[mode_idx + 1]
        script_args = argv[mode_idx + 2 :]
        argv = argv[:mode_idx]

    if command_mode_args is None and script_path is None:
        argv = _with_source_option(argv, set(subparsers.choices))

    args, ninja_args = parser.parse_known_args(argv)
    if args.command and args.source_dir is not None:
        parser.error(f"argument -S: not allowed with {args.command}")
    args.defines += getattr(args, "subcommand_defines", [])
    if hasattr(args, "command") and args.command in ("build", "test", "run"):
        args.ninja_args = ninja_args
    elif args.command == "format" and ninja_args:
        format_parser.error(f"unrecognized arguments: {' '.join(ninja_args)}")
    elif args.command == "lsp" and ninja_args:
        lsp_parser.error(f"unrecognized arguments: {' '.join(ninja_args)}")

    try:
        if command_mode_args is not None:
            return cmd_command_mode(command_mode_args)

        if args.verify_globs:
            manifest, stamp = args.verify_globs
            return verify_globs(Path(manifest), Path(stamp))

        if args.run_test_include:
            include_file, build_dir = args.run_test_include
            return run_test_include(Path(include_file), Path(build_dir))

        if args.transform_depfile:
            depfile, output, binary_dir, source_dir = args.transform_depfile
            return transform_depfile(
                Path(depfile), Path(output), Path(binary_dir), Path(source_dir)
            )

        if args.change_rpath:
            file, old, new = args.change_rpath
            try:
                change_rpath(Path(file), old, new)
            except (OSError, RpathError) as e:
                error_label = colored("error:", "red", attrs=["bold"])
                print(
                    f"{error_label} Can't change the RPATH of {file}: {e}",
                    file=sys.stderr,
                )
                return 1
            return 0

        if script_path is not None:
            return cmd_script(
                script_path,
                script_args,
                args.defines,
                args.trace,
                args.strict,
            )

        if args.command == "build":
            return cmd_build(args)
        elif args.command == "test":
            return cmd_test(args)
        elif args.command == "run":
            return cmd_run(args)
        elif args.command == "format":
            return cmd_format(args)
        elif args.command == "lsp":
            return cmd_lsp()
        else:
            # Default: configure only
            return cmd_configure(args)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
