"""Tests for CLI argument handling."""

import errno
import importlib.metadata
import os
import platform
import signal
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from cja.cli import cmd_command_mode, parse_define
from cja.generator import _quote_ninja_cmd_part, configure
from tests.helpers import copy_unignored_tree

EXAMPLES_DIR = Path(__file__).parent.parent / "examples"
EXE_EXT = ".exe" if platform.system() == "Windows" else ""


def test_parse_define_with_value() -> None:
    """Test parsing -D with explicit value."""
    assert parse_define("CMAKE_BUILD_TYPE=Release") == ("CMAKE_BUILD_TYPE", "Release")
    assert parse_define("FOO=bar") == ("FOO", "bar")
    assert parse_define("EMPTY=") == ("EMPTY", "")


def test_parse_define_without_value() -> None:
    """Test parsing -D without value defaults to ON."""
    assert parse_define("ENABLE_FEATURE") == ("ENABLE_FEATURE", "ON")


def test_parse_define_with_type() -> None:
    """The type of a cache entry isn't a part of its name."""
    assert parse_define("PREFIX:PATH=C:/a=b") == ("PREFIX", "C:/a=b")
    assert parse_define("ENABLE_FEATURE:BOOL") == ("ENABLE_FEATURE", "ON")


def test_parse_define_with_equals_in_value() -> None:
    """Test parsing -D with = in the value."""
    assert parse_define("FLAGS=-O2 -DFOO=1") == ("FLAGS", "-O2 -DFOO=1")


def test_cli_version_flag() -> None:
    """Test cja CLI --version flag."""
    result = subprocess.run(
        [sys.executable, "-m", "cja", "--version"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0
    assert result.stderr == ""
    assert result.stdout.strip() == f"cja {importlib.metadata.version('cja')}"


def test_configure_with_variables(tmp_path: Path) -> None:
    """Test configure with variables passed via -D."""
    source_dir = tmp_path / "hello"
    copy_unignored_tree(EXAMPLES_DIR / "hello", source_dir)

    configure(source_dir, "build", variables={"CMAKE_BUILD_TYPE": "Release"})

    build_ninja = source_dir / "build.ninja"
    content = build_ninja.read_text()
    assert "-O3" in content
    assert "-DNDEBUG" in content


def test_cli_d_flag(tmp_path: Path) -> None:
    """Test cja CLI with -D flag."""
    source_dir = tmp_path / "hello"
    copy_unignored_tree(EXAMPLES_DIR / "hello", source_dir)

    result = subprocess.run(
        [sys.executable, "-m", "cja", "-DCMAKE_BUILD_TYPE=Debug"],
        capture_output=True,
        text=True,
        cwd=source_dir,
        check=False,
    )
    assert result.returncode == 0

    build_ninja = source_dir / "build.ninja"
    content = build_ninja.read_text()
    assert "-g" in content
    assert "-O0" in content


def test_cli_multiple_d_flags(tmp_path: Path) -> None:
    """Test cja CLI with multiple -D flags."""
    source_dir = tmp_path / "hello"
    copy_unignored_tree(EXAMPLES_DIR / "hello", source_dir)

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "cja",
            "-DCMAKE_BUILD_TYPE=Release",
            "-DENABLE_TESTS=ON",
        ],
        capture_output=True,
        text=True,
        cwd=source_dir,
        check=False,
    )
    assert result.returncode == 0

    build_ninja = source_dir / "build.ninja"
    content = build_ninja.read_text()
    assert "-O3" in content


def test_cmake_set_overrides_d_flag(tmp_path: Path) -> None:
    """Test that a normal set() in CMakeLists.txt hides a -D cache entry, like CMake."""
    source_dir = tmp_path / "hello"
    copy_unignored_tree(EXAMPLES_DIR / "hello", source_dir)

    # Add CMAKE_BUILD_TYPE=Debug to CMakeLists.txt
    cmake_file = source_dir / "CMakeLists.txt"
    content = cmake_file.read_text()
    content = content.replace(
        "project(hello)",
        "project(hello)\nset(CMAKE_BUILD_TYPE Debug)",
    )
    cmake_file.write_text(content)

    configure(source_dir, "build", variables={"CMAKE_BUILD_TYPE": "Release"})

    build_ninja = source_dir / "build.ninja"
    content = build_ninja.read_text()
    # Should have Debug flags, not Release
    assert "-O0" in content
    assert "-O3" not in content


def test_custom_build_dir_ninja_name(tmp_path: Path) -> None:
    """Test that -B custom-dir produces custom-dir.ninja."""
    source_dir = tmp_path / "hello"
    copy_unignored_tree(EXAMPLES_DIR / "hello", source_dir)

    configure(source_dir, "build-release")

    # Should create build-release.ninja, not build.ninja
    assert (source_dir / "build-release.ninja").exists()
    assert not (source_dir / "build.ninja").exists()


def test_build_subcommand(tmp_path: Path) -> None:
    """Test cja build subcommand."""
    source_dir = tmp_path / "hello"
    copy_unignored_tree(EXAMPLES_DIR / "hello", source_dir)

    result = subprocess.run(
        [sys.executable, "-m", "cja", "build"],
        capture_output=True,
        text=True,
        cwd=source_dir,
        check=False,
    )
    assert result.returncode == 0

    # Should have created build.ninja and built the executable
    assert (source_dir / "build.ninja").exists()
    assert (source_dir / "build" / f"hello{EXE_EXT}").exists()


def test_build_subcommand_release(tmp_path: Path) -> None:
    """Test cja build --release subcommand."""
    source_dir = tmp_path / "hello"
    copy_unignored_tree(EXAMPLES_DIR / "hello", source_dir)

    result = subprocess.run(
        [sys.executable, "-m", "cja", "build", "--release"],
        capture_output=True,
        text=True,
        cwd=source_dir,
        check=False,
    )
    assert result.returncode == 0

    # Should have created build-release.ninja with Release flags
    assert (source_dir / "build-release.ninja").exists()
    content = (source_dir / "build-release.ninja").read_text()
    assert "-O3" in content
    assert "-DNDEBUG" in content

    # Should have built the executable in build-release
    assert (source_dir / "build-release" / f"hello{EXE_EXT}").exists()


def test_configure_release_flag(tmp_path: Path) -> None:
    """Test cja --release configures like cja build --release (without building)."""
    source_dir = tmp_path / "hello"
    copy_unignored_tree(EXAMPLES_DIR / "hello", source_dir)

    result = subprocess.run(
        [sys.executable, "-m", "cja", "--release"],
        capture_output=True,
        text=True,
        cwd=source_dir,
        check=False,
    )
    assert result.returncode == 0

    # Should have created build-release.ninja with Release flags
    assert (source_dir / "build-release.ninja").exists()
    assert not (source_dir / "build.ninja").exists()
    content = (source_dir / "build-release.ninja").read_text()
    assert "-O3" in content
    assert "-DNDEBUG" in content

    # Configure-only: should not have built the executable
    assert not (source_dir / "build-release" / f"hello{EXE_EXT}").exists()


def test_build_subcommand_skips_configure_if_ninja_exists(tmp_path: Path) -> None:
    """Test cja build skips configure if ninja file already exists."""
    source_dir = tmp_path / "hello"
    copy_unignored_tree(EXAMPLES_DIR / "hello", source_dir)

    # First build - should configure
    result1 = subprocess.run(
        [sys.executable, "-m", "cja", "build"],
        capture_output=True,
        text=True,
        cwd=source_dir,
        check=False,
    )
    assert result1.returncode == 0
    assert "Configured" in result1.stdout

    # Second build - should skip configure
    result2 = subprocess.run(
        [sys.executable, "-m", "cja", "build"],
        capture_output=True,
        text=True,
        cwd=source_dir,
        check=False,
    )
    assert result2.returncode == 0
    assert "Configured" not in result2.stdout


def test_build_subcommand_build_dir_and_defines(tmp_path: Path) -> None:
    """cja build accepts -B and -D, and -D reconfigures an existing build."""
    source_dir = tmp_path / "hello"
    copy_unignored_tree(EXAMPLES_DIR / "hello", source_dir)

    def cja(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "cja", *args],
            capture_output=True,
            text=True,
            cwd=source_dir,
            check=False,
        )

    result = cja("build", "-B", "out")
    assert result.returncode == 0, result.stderr
    assert (source_dir / "out" / f"hello{EXE_EXT}").exists()
    assert not (source_dir / "build.ninja").exists()
    assert "-O3" not in (source_dir / "out.ninja").read_text()

    # -D before and after the subcommand are combined
    result = cja("-DCMAKE_BUILD_TYPE=Release", "build", "-B", "out", "-D", "FOO=1")
    assert result.returncode == 0, result.stderr
    assert "Configured" in result.stdout
    content = (source_dir / "out.ninja").read_text()
    assert "-O3" in content
    assert "-DFOO=1" in content

    # Without -D the existing configuration is kept
    result = cja("build", "-B", "out")
    assert result.returncode == 0, result.stderr
    assert "Configured" not in result.stdout


def test_build_subcommand_build_dir_overrides_release(tmp_path: Path) -> None:
    """-B wins over the build-release directory of --release."""
    source_dir = tmp_path / "hello"
    copy_unignored_tree(EXAMPLES_DIR / "hello", source_dir)

    result = subprocess.run(
        [sys.executable, "-m", "cja", "build", "--release", "-B", "rel"],
        capture_output=True,
        text=True,
        cwd=source_dir,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "-O3" in (source_dir / "rel.ninja").read_text()
    assert not (source_dir / "build-release.ninja").exists()


@pytest.mark.skipif(
    sys.platform == "win32", reason="TODO: Fix test subcommand on Windows"
)
def test_test_subcommand(tmp_path: Path) -> None:
    """Test cja test subcommand."""
    source_dir = tmp_path
    (source_dir / "CMakeLists.txt").write_text(
        """
cmake_minimum_required(VERSION 3.10)
project(test_prj)
add_test(NAME mytest COMMAND echo "Hello from test")
"""
    )

    result = subprocess.run(
        [sys.executable, "-m", "cja", "test"],
        capture_output=True,
        text=True,
        cwd=source_dir,
        check=False,
    )
    assert result.returncode == 0
    assert "Running mytest" in result.stdout
    assert "Hello from test" in result.stdout


@pytest.mark.skipif(
    sys.platform == "win32", reason="TODO: Fix test subcommand on Windows"
)
def test_test_subcommand_parallel(tmp_path: Path) -> None:
    """Test cja test --parallel."""
    source_dir = tmp_path
    (source_dir / "CMakeLists.txt").write_text(
        """
cmake_minimum_required(VERSION 3.10)
project(test_prj)
add_test(NAME first COMMAND echo "Hello from first")
add_test(NAME second COMMAND echo "Hello from second")
"""
    )

    result = subprocess.run(
        [sys.executable, "-m", "cja", "test", "--parallel"],
        capture_output=True,
        text=True,
        cwd=source_dir,
        check=False,
    )
    assert result.returncode == 0
    assert "Hello from first" in result.stdout
    assert "Hello from second" in result.stdout


@pytest.mark.skipif(
    sys.platform == "win32", reason="TODO: Fix test subcommand on Windows"
)
def test_test_subcommand_fixtures(tmp_path: Path) -> None:
    """A FIXTURES_REQUIRED test runs after its FIXTURES_SETUP test, also in parallel."""
    source_dir = tmp_path
    (source_dir / "CMakeLists.txt").write_text(
        """
cmake_minimum_required(VERSION 3.10)
project(test_prj)
add_test(NAME unpersist COMMAND sh -c "cat data.txt && rm data.txt")
add_test(NAME persist COMMAND sh -c "sleep 0.2 && echo eris > data.txt")
set_tests_properties(persist PROPERTIES FIXTURES_SETUP eris_data)
set_tests_properties(unpersist PROPERTIES FIXTURES_REQUIRED eris_data)
"""
    )

    for extra in ([], ["--parallel"]):
        result = subprocess.run(
            [sys.executable, "-m", "cja", "test", *extra],
            capture_output=True,
            text=True,
            cwd=source_dir,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "eris" in result.stdout


def test_cli_make_directory(tmp_path: Path) -> None:
    """Test cja -E make_directory command."""
    dir_path = tmp_path / "new_dir" / "nested"
    assert not dir_path.exists()

    result = subprocess.run(
        [sys.executable, "-m", "cja", "-E", "make_directory", str(dir_path)],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        check=False,
    )
    assert result.returncode == 0
    assert dir_path.exists()
    assert dir_path.is_dir()


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["echo"], "\n"),
        (["echo", "a b", "c"], "a b c\n"),
        (["echo", "", ""], " \n"),
        (["echo_append", "a", "b"], "a b"),
        (["echo_append"], ""),
        # Everything after -E is for the command, also what cja has as options
        # or subcommands itself.
        (
            ["echo", "-DNAME=x", "--version", "-P", "-E", "-n", "--", "build"],
            "-DNAME=x --version -P -E -n -- build\n",
        ),
    ],
)
def test_cli_echo(tmp_path: Path, args: list[str], expected: str) -> None:
    """Like CMake, cja -E echo prints its arguments separated by spaces."""
    result = subprocess.run(
        [sys.executable, "-m", "cja", "-E", *args],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == expected


def test_cli_command_mode_without_command(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "cja", "-E"],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        check=False,
    )
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == "error: -E requires a command\n"


def _remove_directory(tmp_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "cja", "-E", "remove_directory", *args],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        check=False,
    )


def test_cli_remove_directory(tmp_path: Path) -> None:
    """Like in CMake, cja -E remove_directory removes directories with what's
    in them, and ignores what isn't a directory."""
    (tmp_path / "a" / "nested" / "deeper").mkdir(parents=True)
    (tmp_path / "a" / "nested" / "deeper" / "file.txt").write_text("a")
    (tmp_path / "a" / "file.txt").write_text("a")
    (tmp_path / "empty").mkdir()
    (tmp_path / "file.txt").write_text("kept")

    result = _remove_directory(tmp_path, "a", "missing", "file.txt", "", "empty")

    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert [path.name for path in tmp_path.iterdir()] == ["file.txt"]


def test_cli_remove_directory_of_symlink(tmp_path: Path) -> None:
    """Like in CMake, only the link itself is removed, also inside of the
    directory."""
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "file.txt").write_text("kept")
    (tmp_path / "dir").mkdir()
    try:
        (tmp_path / "link").symlink_to("real", target_is_directory=True)
        (tmp_path / "dir" / "link").symlink_to(tmp_path / "real", target_is_directory=True)
        (tmp_path / "dangling").symlink_to("missing")
    except OSError:
        pytest.skip("creating symlinks isn't permitted")

    result = _remove_directory(tmp_path, "link", "dir", "dangling")

    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert sorted(path.name for path in tmp_path.iterdir()) == ["dangling", "real"]
    assert (tmp_path / "dangling").is_symlink()
    assert (tmp_path / "real" / "file.txt").read_text() == "kept"


def test_cli_remove_directory_read_only(tmp_path: Path) -> None:
    """Like CMake, also what's read-only: such a file can't be removed on
    Windows, and elsewhere what's in such a directory can't."""
    nested = tmp_path / "dir" / "nested"
    nested.mkdir(parents=True)
    for file in (nested / "file.txt", tmp_path / "dir" / "file.txt"):
        file.write_text("a")
        file.chmod(0o444)
    for directory in (nested, tmp_path / "dir"):
        directory.chmod(0o555)

    result = _remove_directory(tmp_path, "dir")

    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert list(tmp_path.iterdir()) == []


def test_cli_remove_directory_without_arguments(tmp_path: Path) -> None:
    result = _remove_directory(tmp_path)

    assert (result.returncode, result.stdout) == (1, "")
    assert result.stderr == "error: -E remove_directory requires at least 1 argument\n"


def test_cli_remove_directory_goes_on_after_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Like in CMake, the other directories are still removed."""
    for name in ("locked", "other"):
        (tmp_path / name).mkdir()
    monkeypatch.chdir(tmp_path)
    rmdir = os.rmdir

    def rmdir_unless_locked(path: str, **kwargs: int | None) -> None:
        if Path(path).name == "locked":
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), path)
        rmdir(path, **kwargs)

    monkeypatch.setattr(os, "rmdir", rmdir_unless_locked)

    assert cmd_command_mode(["remove_directory", "locked", "other"]) == 1

    assert capsys.readouterr().err == (
        f'error: Error removing directory "locked": {os.strerror(errno.EACCES)}\n'
    )
    assert [path.name for path in tmp_path.iterdir()] == ["locked"]


def _copy(tmp_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "cja", "-E", "copy", *args],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        check=False,
    )


def test_cli_copy_to_directory(tmp_path: Path) -> None:
    """Like CMake, cja -E copy takes the directory to copy to with -t as well,
    anywhere among the files."""
    for name in ("a.txt", "b.txt"):
        (tmp_path / name).write_text(name)
    for name in ("first", "last", "other"):
        (tmp_path / name).mkdir()

    result = _copy(tmp_path, "-t", "first", "a.txt", "b.txt")
    assert (result.returncode, result.stderr) == (0, "")
    assert sorted(path.name for path in (tmp_path / "first").iterdir()) == ["a.txt", "b.txt"]

    # The last one counts.
    result = _copy(tmp_path, "a.txt", "-t", "other", "b.txt", "-t", "last")
    assert (result.returncode, result.stderr) == (0, "")
    assert sorted(path.name for path in (tmp_path / "last").iterdir()) == ["a.txt", "b.txt"]
    assert list((tmp_path / "other").iterdir()) == []

    # Without -t, the last argument is still what to copy to.
    result = _copy(tmp_path, "a.txt", "other/renamed.txt")
    assert (result.returncode, result.stderr) == (0, "")
    assert (tmp_path / "other" / "renamed.txt").read_text() == "a.txt"


@pytest.mark.parametrize(
    ("args", "error"),
    [
        (
            ["-t", "missing", "a.txt"],
            'Target (for copy command) "missing" is not a directory.',
        ),
        (["-t", "a.txt", "a.txt"], 'Target (for copy command) "a.txt" is not a directory.'),
        (["a.txt", "-t"], "Invalid value used with -t"),
    ],
)
def test_cli_copy_to_directory_errors(tmp_path: Path, args: list[str], error: str) -> None:
    (tmp_path / "a.txt").write_text("a")

    result = _copy(tmp_path, *args)
    assert result.returncode == 1
    assert result.stderr == f"error: {error}\n"
    assert [path.name for path in tmp_path.iterdir()] == ["a.txt"]


@pytest.mark.parametrize("command", ["copy", "copy_if_different"])
def test_cli_copy_creates_directory(tmp_path: Path, command: str) -> None:
    """Like in CMake, the directory of the file to copy to is created, but
    several files are only copied to a directory there already is."""
    for name in ("a.txt", "b.txt"):
        (tmp_path / name).write_text(name)

    result = _cja(tmp_path, "-E", command, "a.txt", "new/nested/out.txt")
    assert (result.returncode, result.stderr) == (0, "")
    assert (tmp_path / "new" / "nested" / "out.txt").read_text() == "a.txt"

    result = _cja(tmp_path, "-E", command, "a.txt", "b.txt", "missing/dir")
    assert result.returncode == 1
    assert result.stderr == (
        f'error: Target (for {command} command) "missing/dir" is not a directory.\n'
    )
    assert not (tmp_path / "missing").exists()


@pytest.mark.parametrize("command", ["copy", "copy_if_different"])
def test_cli_copy_makes_new_files(tmp_path: Path, command: str) -> None:
    """Like in CMake, a copy is a new file, which ninja doesn't take to be
    older than the files a command depends on, with the permissions of the
    file it's a copy of."""
    source = tmp_path / "a.sh"
    source.write_text("a")
    source.chmod(0o755)
    os.utime(source, (1, 1))

    assert _cja(tmp_path, "-E", command, "a.sh", "out.sh").returncode == 0

    copied = tmp_path / "out.sh"
    assert copied.stat().st_mtime > 1
    if platform.system() != "Windows":
        assert copied.stat().st_mode & 0o777 == 0o755


PRINT_FOO =[sys.executable, "-c", "import os; print(os.environ.get('FOO', 'unset'))"]


def _env(tmp_path: Path, *args: str, foo: str | None = None) -> subprocess.CompletedProcess[str]:
    """Run cja -E env where FOO is foo, or isn't set."""
    environment = {name: value for name, value in os.environ.items() if name != "FOO"}
    if foo is not None:
        environment["FOO"] = foo
    return subprocess.run(
        [sys.executable, "-m", "cja", "-E", "env", *args],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env=environment,
        check=False,
    )


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ([], "orig"),
        (["FOO=bar"], "bar"),
        (["FOO=bar", "FOO=a=b"], "a=b"),
        pytest.param(
            ["FOO="],
            "",
            marks=pytest.mark.skipif(
                sys.platform == "win32", reason="Setting it to nothing unsets it on Windows"
            ),
        ),
        (["--unset=FOO"], "unset"),
        (["--unset=FOO", "FOO=bar"], "bar"),
        (["FOO=bar", "--unset=FOO"], "unset"),
        (["FOO=bar", "--"], "bar"),
        (["--modify", "FOO=set:a=b:c"], "a=b:c"),
        (["--modify", "FOO=unset:"], "unset"),
        # To what cja was launched with, not to what was set before
        (["FOO=bar", "--modify", "FOO=reset:"], "orig"),
        (["FOO=bar", "--modify", "FOO=reset:", "--modify", "FOO=string_append:x"], "origx"),
        (["--modify", "FOO=string_append:b", "--modify", "FOO=string_prepend:a"], "aorigb"),
        (
            ["--modify", "FOO=path_list_append:b", "--modify", "FOO=path_list_prepend:a"],
            os.pathsep.join(["a", "orig", "b"]),
        ),
        (
            ["--modify", "FOO=cmake_list_append:b", "--modify", "FOO=cmake_list_prepend:a"],
            "a;orig;b",
        ),
        # Nothing separates what's added to an empty value.
        (["FOO=", "--modify", "FOO=path_list_append:b"], "b"),
        (["FOO=", "--modify", "FOO=cmake_list_prepend:b"], "b"),
        # Like in CMake, a variable that was unset before has the value cja was
        # launched with again.
        (["--unset=FOO", "--modify", "FOO=string_append:x"], "origx"),
    ],
)
def test_cli_env(tmp_path: Path, args: list[str], expected: str) -> None:
    """Like CMake, cja -E env runs a command in a modified environment."""
    result = _env(tmp_path, *args, *PRINT_FOO, foo="orig")
    assert (result.returncode, result.stderr) == (0, "")
    assert result.stdout == f"{expected}\n"


def test_cli_env_of_unset_variable(tmp_path: Path) -> None:
    result = _env(tmp_path, "--modify", "FOO=path_list_append:a", *PRINT_FOO)
    assert (result.returncode, result.stdout, result.stderr) == (0, "a\n", "")

    result = _env(tmp_path, "FOO=bar", "--modify", "FOO=reset:", *PRINT_FOO)
    assert (result.returncode, result.stdout, result.stderr) == (0, "unset\n", "")


def test_cli_env_command(tmp_path: Path) -> None:
    """What follows the command is for the command, also what looks like an
    option of cja -E env, and it exits with what the command exits with."""
    script = "import sys; print(sys.argv[1:]); sys.exit(7)"
    result = _env(
        tmp_path, "FOO=bar", sys.executable, "-c", script, "--unset=FOO", "A=b", "--", "--modify"
    )
    assert (result.returncode, result.stderr) == (7, "")
    assert result.stdout == "['--unset=FOO', 'A=b', '--', '--modify']\n"

    # After "--", the command may contain a "=".
    result = _env(tmp_path, "--", "FOO=bar", *PRINT_FOO)
    assert (result.returncode, result.stdout) == (1, "")
    assert result.stderr.startswith("error: FOO=bar: ")


@pytest.mark.parametrize(
    ("args", "error"),
    [
        ([], "no command given"),
        (["FOO=bar", "--unset=BAR"], "no command given"),
        (["FOO=bar", "--"], "no command given"),
        (["--unknown", "command"], "unknown option '--unknown'"),
        (["--modify=FOO=set:x", "command"], "unknown option '--modify=FOO=set:x'"),
        (["FOO=bar", "--modify"], "--modify missing a parameter"),
        (["--modify", "FOO", "command"], "Missing `=` after the variable name in: FOO"),
        (["--modify", "FOO=set", "command"], "Missing `:` after the operation in: FOO=set"),
        (
            ["--modify", "FOO=list_append:x", "command"],
            "Unrecognized environment manipulation argument: list_append",
        ),
    ],
)
def test_cli_env_errors(tmp_path: Path, args: list[str], error: str) -> None:
    result = _env(tmp_path, *args)
    assert (result.returncode, result.stdout) == (1, "")
    assert result.stderr == f"error: -E env: {error}\n"


@pytest.mark.skipif(sys.platform == "win32", reason="Runs a shell script")
def test_cli_env_searches_command_in_new_path(tmp_path: Path) -> None:
    """Like in CMake, the command is searched in the PATH it's run with."""
    tool = tmp_path / "bin" / "tool-of-test"
    tool.parent.mkdir()
    tool.write_text("#!/bin/sh\necho found\n")
    tool.chmod(0o755)

    result = _env(tmp_path, "tool-of-test")
    assert (result.returncode, result.stdout) == (1, "")
    assert result.stderr == "error: tool-of-test: No such file or directory\n"

    result = _env(tmp_path, "--modify", f"PATH=path_list_prepend:{tool.parent}", "tool-of-test")
    assert (result.returncode, result.stdout, result.stderr) == (0, "found\n", "")


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no signals to kill with")
def test_cli_env_command_killed_by_signal(tmp_path: Path) -> None:
    """Like CMake, cja -E env reports the signal and fails with 1."""
    script = "import os, signal; os.kill(os.getpid(), signal.SIGTERM)"
    result = _env(tmp_path, sys.executable, "-c", script)
    assert (result.returncode, result.stdout) == (1, "")
    assert result.stderr == f"error: {sys.executable}: {signal.strsignal(signal.SIGTERM)}\n"


def test_unused_d_variable_warning(tmp_path: Path) -> None:
    """Unused -D variables should produce a warning at the end of configure."""
    source_dir = tmp_path / "hello"
    copy_unignored_tree(EXAMPLES_DIR / "hello", source_dir)

    result = subprocess.run(
        [sys.executable, "-m", "cja", "-DUNUSED_FOO=1", "-DUNUSED_BAR=2"],
        capture_output=True,
        text=True,
        cwd=source_dir,
        check=False,
    )
    assert result.returncode == 0
    assert "Manually-specified variables were not used by the project" in result.stderr
    assert "UNUSED_FOO" in result.stderr
    assert "UNUSED_BAR" in result.stderr


def test_used_d_variable_no_warning(tmp_path: Path) -> None:
    """A -D variable referenced by the project must not produce a warning."""
    source_dir = tmp_path
    (source_dir / "main.c").write_text("int main() { return 0; }\n")
    (source_dir / "CMakeLists.txt").write_text(
        """
cmake_minimum_required(VERSION 3.10)
project(used_d)
if(MY_FLAG)
    add_definitions(-DMY_FLAG_SET)
endif()
add_executable(used_d main.c)
"""
    )

    result = subprocess.run(
        [sys.executable, "-m", "cja", "-DMY_FLAG=ON"],
        capture_output=True,
        text=True,
        cwd=source_dir,
        check=False,
    )
    assert result.returncode == 0
    assert "Manually-specified variables were not used" not in result.stderr


def test_unused_d_variable_warning_suppressed_by_quiet(tmp_path: Path) -> None:
    """--quiet should suppress the unused variable warning."""
    source_dir = tmp_path / "hello"
    copy_unignored_tree(EXAMPLES_DIR / "hello", source_dir)

    result = subprocess.run(
        [sys.executable, "-m", "cja", "--quiet", "-DUNUSED_FOO=1"],
        capture_output=True,
        text=True,
        cwd=source_dir,
        check=False,
    )
    assert result.returncode == 0
    assert result.stderr == ""


def test_quiet_flag_suppresses_output(tmp_path: Path) -> None:
    """Test that --quiet suppresses warnings and status output."""
    source_dir = tmp_path / "hello"
    copy_unignored_tree(EXAMPLES_DIR / "hello", source_dir)

    result = subprocess.run(
        [sys.executable, "-m", "cja", "--quiet"],
        capture_output=True,
        text=True,
        cwd=source_dir,
        check=False,
    )
    assert result.returncode == 0
    assert result.stdout == ""
    assert result.stderr == ""


def test_quiet_flag_via_api(tmp_path: Path) -> None:
    """Test that quiet=True suppresses output via the Python API."""
    source_dir = tmp_path / "hello"
    copy_unignored_tree(EXAMPLES_DIR / "hello", source_dir)

    import io
    from contextlib import redirect_stderr, redirect_stdout

    stdout = io.StringIO()
    stderr = io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        configure(source_dir, "build", quiet=True)

    assert stdout.getvalue() == ""
    assert stderr.getvalue() == ""


def test_script_mode_basic(tmp_path: Path) -> None:
    """cja -P runs a script file and stops after processing it."""
    script = tmp_path / "hello.cmake"
    script.write_text('message("hello-from-cja")\n')

    result = subprocess.run(
        [sys.executable, "-m", "cja", "-P", str(script)],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        check=False,
    )
    assert result.returncode == 0
    assert "hello-from-cja" in result.stdout
    assert not (tmp_path / "build.ninja").exists()


def test_stdout_and_stderr_in_order_without_terminal(tmp_path: Path) -> None:
    """A warning doesn't overtake the output before it when both go to a pipe."""
    script = tmp_path / "order.cmake"
    script.write_text(
        'message(STATUS "first")\nmessage(WARNING "second")\nmessage(STATUS "third")\n'
    )

    result = subprocess.run(
        [sys.executable, "-m", "cja", "-P", str(script)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        cwd=tmp_path,
        check=False,
    )
    assert result.returncode == 0
    words = [
        word
        for line in result.stdout.splitlines()
        for word in ("first", "second", "third")
        if word in line
    ]
    assert words == ["first", "second", "third"]


def test_script_mode_define_variable(tmp_path: Path) -> None:
    """-D variables passed before -P are visible in the script."""
    script = tmp_path / "show.cmake"
    script.write_text('message("FOO=${FOO}")\n')

    result = subprocess.run(
        [sys.executable, "-m", "cja", "-DFOO=bar", "-P", str(script)],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        check=False,
    )
    assert result.returncode == 0
    assert "FOO=bar" in result.stdout


def test_script_mode_argv_and_script_mode_file(tmp_path: Path) -> None:
    """Script-mode variables CMAKE_ARGC/ARGV and CMAKE_SCRIPT_MODE_FILE are set."""
    script = tmp_path / "argv.cmake"
    script.write_text(
        'message("ARGC=${CMAKE_ARGC}")\n'
        'message("ARG2=${CMAKE_ARGV2}")\n'
        'message("ARG3=${CMAKE_ARGV3}")\n'
        'message("ARG4=${CMAKE_ARGV4}")\n'
        'message("SCRIPT=${CMAKE_SCRIPT_MODE_FILE}")\n'
    )

    result = subprocess.run(
        [sys.executable, "-m", "cja", "-P", str(script), "alpha", "beta"],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        check=False,
    )
    assert result.returncode == 0
    assert "ARGC=5" in result.stdout
    assert f"ARG2={script}" in result.stdout
    assert "ARG3=alpha" in result.stdout
    assert "ARG4=beta" in result.stdout
    assert f"SCRIPT={script}" in result.stdout


def test_script_mode_missing_script(tmp_path: Path) -> None:
    """cja -P without a script argument fails cleanly."""
    result = subprocess.run(
        [sys.executable, "-m", "cja", "-P"],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        check=False,
    )
    assert result.returncode != 0
    assert "-P requires a script" in result.stderr


def test_quote_ninja_cmd_part_windows_paths() -> None:
    """Windows Ninja commands must not use shlex single quotes for -D flags."""
    if platform.system() != "Windows":
        pytest.skip("Windows-specific quoting behavior")

    quoted = _quote_ninja_cmd_part("-DBoost_INCLUDE_DIR=C:\\local\\boost_1_83_0")
    assert quoted == "-DBoost_INCLUDE_DIR=C:/local/boost_1_83_0"
    assert not quoted.startswith("'")


def test_regenerate_during_build_via_ninja(tmp_path: Path) -> None:
    """Ninja reconfigure rule should re-run cja with preserved -D flags."""
    source_dir = tmp_path / "hello"
    copy_unignored_tree(EXAMPLES_DIR / "hello", source_dir)

    result = subprocess.run(
        [sys.executable, "-m", "cja", "-DMY_FLAG=ON"],
        capture_output=True,
        text=True,
        cwd=source_dir,
        check=False,
    )
    assert result.returncode == 0

    build_ninja = source_dir / "build.ninja"
    assert "-DMY_FLAG=ON" in build_ninja.read_text()

    cmake_file = source_dir / "CMakeLists.txt"
    cmake_file.write_text(cmake_file.read_text() + "\n# touch\n")

    ninja_cmd = ["ninja", "-f", "build.ninja"]
    result = subprocess.run(
        ninja_cmd,
        capture_output=True,
        text=True,
        cwd=source_dir,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_run_subcommand(tmp_path: Path) -> None:
    """Test cja run subcommand."""
    source_dir = tmp_path
    (source_dir / "main.c").write_text("int main() { return 42; }")
    (source_dir / "CMakeLists.txt").write_text(
        """
cmake_minimum_required(VERSION 3.10)
project(run_prj)
add_executable(myexe main.c)
"""
    )

    result = subprocess.run(
        [sys.executable, "-m", "cja", "run"],
        capture_output=True,
        text=True,
        cwd=source_dir,
        check=False,
    )
    assert result.returncode == 42


def test_run_subcommand_without_executable(tmp_path: Path) -> None:
    """Test cja run reports an error when there is no executable target."""
    source_dir = tmp_path
    (source_dir / "lib.c").write_text("int foo() { return 0; }")
    (source_dir / "CMakeLists.txt").write_text(
        """
cmake_minimum_required(VERSION 3.10)
project(run_prj)
add_library(mylib lib.c)
"""
    )

    result = subprocess.run(
        [sys.executable, "-m", "cja", "run"],
        capture_output=True,
        text=True,
        cwd=source_dir,
        check=False,
    )
    assert result.returncode == 1
    assert "No executable target to run" in result.stderr
    assert "Traceback" not in result.stderr


def test_run_subcommand_build_dir_and_defines(tmp_path: Path) -> None:
    """cja run accepts -B and -D, and a changed -D takes effect."""
    source_dir = tmp_path
    (source_dir / "main.c").write_text("int main() { return RET; }")
    (source_dir / "CMakeLists.txt").write_text(
        """
cmake_minimum_required(VERSION 3.10)
project(run_prj)
add_executable(myexe main.c)
target_compile_definitions(myexe PRIVATE RET=${RET})
"""
    )

    for ret in (7, 9):
        result = subprocess.run(
            [sys.executable, "-m", "cja", "run", "-B", "out", f"-DRET={ret}"],
            capture_output=True,
            text=True,
            cwd=source_dir,
            check=False,
        )
        assert result.returncode == ret, result.stderr
    assert (source_dir / "out" / f"myexe{EXE_EXT}").exists()
    assert not (source_dir / "build").exists()


def _cja(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "cja", *args],
        capture_output=True,
        text=True,
        cwd=cwd,
        check=False,
    )


@pytest.fixture
def custom_project(tmp_path: Path) -> Path:
    """A project that writes VALUE into a file, with an empty directory next
    to it for building."""
    source = tmp_path / "source"
    source.mkdir()
    (source / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\n"
        "project(custom NONE)\n"
        "add_custom_command(OUTPUT value.txt\n"
        '  COMMAND ${CMAKE_COMMAND} -E echo "${VALUE}" > value.txt\n'
        # Several commands, as Windows only then has a shell for the first one
        "  COMMAND ${CMAKE_COMMAND} -E echo done)\n"
        "add_custom_target(value ALL DEPENDS value.txt)\n"
        "add_custom_target(other COMMAND ${CMAKE_COMMAND} -E echo other target)\n"
    )
    (tmp_path / "out").mkdir()
    return source


@pytest.mark.parametrize(
    ("cwd", "args", "build_dir"),
    [
        # Other paths are relative to where cja is started, not to the source
        (".", ["-S", "source", "-B", "out/build"], "out/build"),
        (".", ["-S", "source", "-B", "source/build"], "source/build"),
        # Without -B, that's also the build directory
        ("out", ["-GNinja", "../source"], "out"),
        ("source", ["-S", "."], "source/build"),
        # In the source directory
        ("source", ["-S", ".", "-B", "."], "source"),
    ],
)
def test_source_and_build_directory(
    custom_project: Path, cwd: str, args: list[str], build_dir: str
) -> None:
    """Configure like with cmake -S and -B, and build like cmake --build."""
    root = custom_project.parent

    result = _cja(root / cwd, "-DVALUE:STRING=first", *args)
    assert result.returncode == 0, result.stderr
    in_source = build_dir == "source"
    assert (root / f"{build_dir}.ninja").is_file() != in_source

    result = _cja(root, "--build", build_dir)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (root / build_dir / "value.txt").read_text().strip() == "first"

    # The manifest is still kept up to date
    cmakelists = custom_project / "CMakeLists.txt"
    cmakelists.write_text(cmakelists.read_text().replace('"${VALUE}"', "${VALUE}-second"))
    assert _cja(root / build_dir, "--build", ".").returncode == 0
    assert (root / build_dir / "value.txt").read_text().strip() == "first-second"

    # The manifest in the build directory runs it in the source directory
    result = subprocess.run(
        ["ninja", "-C", build_dir], cwd=root, capture_output=True, text=True, check=False
    )
    assert "no work to do" in result.stdout


def test_targets_of_build_directory(tmp_path: Path) -> None:
    """ninja -C build has the targets that external projects usually build,
    also when there's a directory called like one, e.g. what's installed."""
    (tmp_path / "file.txt").write_text("first")
    (tmp_path / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\n"
        "project(install NONE)\n"
        "install(FILES file.txt DESTINATION share)\n"
        "add_test(NAME greeting COMMAND ${CMAKE_COMMAND} -E echo tested)\n"
    )
    configure(tmp_path, "build", strict=True)

    def ninja(target: str) -> str:
        return subprocess.check_output(["ninja", "-C", "build", target], cwd=tmp_path, text=True)

    installed = tmp_path / "build" / "install" / "share" / "file.txt"
    for content in ("first", "second"):
        (tmp_path / "file.txt").write_text(content)
        ninja("install")
        assert installed.read_text() == content
    assert "tested" in ninja("test")


def test_build_directory_options(custom_project: Path) -> None:
    root = custom_project.parent
    _cja(root, "-S", "source", "-B", "out/build", "-DVALUE=a")

    result = _cja(root, "--build", "out/build", "--target", "other", "--config", "Debug")
    assert "other target" in result.stdout
    assert not (root / "out/build/value.txt").exists()

    result = _cja(root, "--build", "out/build", "-j", "2", "--", "-d", "explain")
    assert result.returncode == 0
    assert "ninja explain" in result.stdout + result.stderr
    assert (root / "out/build/value.txt").exists()

    assert _cja(root, "--build", "out/build", "--target", "clean").returncode == 0
    assert not (root / "out/build/value.txt").exists()

    result = _cja(root, "--build", "source")
    assert result.returncode == 1
    assert "not configured with cja" in result.stderr


def test_install_directory(
    custom_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Install like cmake --install, where CMAKE_INSTALL_PREFIX was when
    configuring."""
    root = custom_project.parent
    cmakelists = custom_project / "CMakeLists.txt"
    project = cmakelists.read_text()

    def install(*args: str) -> subprocess.CompletedProcess[str]:
        return _cja(root, "--install", "out/build", *args)

    def configure_again() -> None:
        result = _cja(root, "-S", "source", "-B", "out/build", "-DVALUE=a")
        assert result.returncode == 0, result.stderr

    # Like in CMake, it's fine if there's nothing to install.
    configure_again()
    result = install()
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")

    # What's installed is built first.
    cmakelists.write_text(
        project
        + "install(FILES ${CMAKE_CURRENT_BINARY_DIR}/value.txt DESTINATION share)\n"
        + "install(FILES CMakeLists.txt DESTINATION share COMPONENT dev EXCLUDE_FROM_ALL)\n"
    )
    configure_again()
    result = install("--config", "Debug", "-j", "2", "-v")
    assert result.returncode == 0, result.stdout + result.stderr
    installed = root / "out" / "build" / "install" / "share" / "value.txt"
    of_component = installed.with_name("CMakeLists.txt")
    assert installed.read_text().strip() == "a"
    assert not of_component.exists()
    # The commands, with -v
    assert "value.txt" in result.stdout

    # Only a component, with what's EXCLUDE_FROM_ALL. Like in CMake, it's fine
    # if there's no such component.
    installed.unlink()
    result = install("--component", "dev")
    assert result.returncode == 0, result.stdout + result.stderr
    assert of_component.exists() and not installed.exists()
    result = install("--component", "missing")
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")

    # Rather not at all than somewhere else than asked
    result = install("--prefix", "elsewhere")
    assert result.returncode == 2
    assert "--prefix isn't supported" in result.stderr
    monkeypatch.setenv("DESTDIR", str(root / "stage"))
    result = install()
    assert result.returncode == 2
    assert "DESTDIR isn't supported" in result.stderr
    assert not installed.exists()
    assert not (root / "elsewhere").exists() and not (root / "stage").exists()
    monkeypatch.delenv("DESTDIR")

    result = _cja(root, "--install", "source")
    assert result.returncode == 1
    assert "not configured with cja" in result.stderr


def test_source_directory_errors(custom_project: Path) -> None:
    root = custom_project.parent
    result = _cja(root, "-S", "out", "-B", "build")
    assert result.returncode == 1
    assert "CMakeLists.txt not found" in result.stderr
    assert _cja(root, "-S", "missing").returncode == 1
    assert "invalid choice: 'Unix Makefiles'" in _cja(root, "-G", "Unix Makefiles").stderr
    assert "not allowed with build" in _cja(root, "-S", "source", "build").stderr


def test_initial_cache(custom_project: Path) -> None:
    """Like in CMake, the script of -C only overrides a -D before it with
    FORCE, and one after it overrides the script."""
    root = custom_project.parent
    (root / "cache.cmake").write_text(
        'set(VALUE "script;${BEFORE}" CACHE STRING "")\n'
        'set(FORCED script CACHE STRING "" FORCE)\n'
        'set(KEPT script CACHE STRING "")\n'
        'set(AFTER script CACHE STRING "")\n'
        'set(UNUSED script CACHE STRING "")\n'
    )
    cmakelists = custom_project / "CMakeLists.txt"
    cmakelists.write_text(
        cmakelists.read_text()
        + 'message(STATUS "${VALUE} ${FORCED} ${KEPT} ${AFTER} ${BEFORE}")\n'
    )
    args = ["-DBEFORE=b", "-DFORCED=b", "-DKEPT=b", "-C", "cache.cmake", "-DAFTER=a"]
    result = _cja(root, *args, "-S", "source", "-B", "out/build")
    assert result.returncode == 0, result.stderr
    assert "script;b script b a b" in result.stdout
    # Nothing about UNUSED
    assert result.stderr == ""


def test_cli_rm(tmp_path: Path) -> None:
    def rm(*args: str) -> tuple[int, str]:
        result = _cja(tmp_path, "-E", "rm", *args)
        return result.returncode, result.stderr

    (tmp_path / "dir" / "nested").mkdir(parents=True)
    for name in ("file", "-dash", "kept"):
        (tmp_path / name).touch()

    assert rm("--", "file", "-dash") == (0, "")
    assert rm("-f", "missing") == (0, "")
    code, error = rm("missing")
    assert code == 1 and "File to remove does not exist" in error
    code, error = rm("dir")
    assert code == 1 and "Error removing" in error
    assert rm("-rf", "dir", "missing") == (0, "")
    code, error = rm("-x", "kept")
    assert code == 1 and "unknown option '-x'" in error
    assert [path.name for path in tmp_path.iterdir()] == ["kept"]


def test_cli_copy_directory(tmp_path: Path) -> None:
    """Like in CMake, the contents are copied, as new files."""
    (tmp_path / "a" / "nested").mkdir(parents=True)
    (tmp_path / "a" / "nested" / "file.txt").write_text("a")
    os.utime(tmp_path / "a" / "nested" / "file.txt", (1, 1))
    (tmp_path / "b").mkdir()
    (tmp_path / "b" / "file.txt").write_text("b")

    assert _cja(tmp_path, "-E", "copy_directory", "a", "b", "to/out").returncode == 0

    copied = tmp_path / "to" / "out" / "nested" / "file.txt"
    assert copied.read_text() == "a"
    assert copied.stat().st_mtime > 1
    assert (tmp_path / "to" / "out" / "file.txt").read_text() == "b"
    assert _cja(tmp_path, "-E", "copy_directory", "missing", "out").returncode == 1
    assert _cja(tmp_path, "-E", "copy_directory", "a").returncode == 1


@pytest.mark.parametrize("touch", [False, True])
def test_cli_tar(tmp_path: Path, touch: bool) -> None:
    """The kind of archive is detected, whatever the file is called."""
    (tmp_path / "file.txt").write_text("content")
    os.utime(tmp_path / "file.txt", (1_000_000_000, 1_000_000_000))
    with tarfile.open(tmp_path / "archive", "w:gz") as tar:
        tar.add(tmp_path / "file.txt", "dir/file.txt")
    out = tmp_path / "out"
    out.mkdir()

    result = _cja(out, "-E", "tar", "xf", "../archive", *(["--touch"] if touch else []))

    assert result.returncode == 0, result.stderr
    extracted = out / "dir" / "file.txt"
    assert extracted.read_text() == "content"
    assert (extracted.stat().st_mtime == 1_000_000_000) == (not touch)


def test_cli_tar_errors(tmp_path: Path) -> None:
    (tmp_path / "file.txt").write_text("content")
    result = _cja(tmp_path, "-E", "tar", "xf", "file.txt")
    assert result.returncode == 1
    assert "Problem extracting tar: file.txt" in result.stderr
    for args in (["cf", "a.tar", "file.txt"], ["xf"], [], ["xf", "a.tar", "--format=7zip"]):
        result = _cja(tmp_path, "-E", "tar", *args)
        assert result.returncode == 1
        assert "only supports" in result.stderr


def test_cli_sleep(tmp_path: Path) -> None:
    assert _cja(tmp_path, "-E", "sleep", "0", "0.01").returncode == 0
    assert _cja(tmp_path, "-E", "sleep", "soon").returncode == 1
