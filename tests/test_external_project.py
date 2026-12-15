"""Tests for ExternalProject_Add(), with the module that comes from CMake."""

import hashlib
import platform
import subprocess
import sys
import tarfile
import threading
from collections.abc import Iterator
from functools import partial
from http.server import HTTPServer, SimpleHTTPRequestHandler
from pathlib import Path

import pytest

from cja.generator import configure
from tests.helpers import git

EXE_EXT = ".exe" if platform.system() == "Windows" else ""

# What's built externally: a library that is installed with its header
GREET = """\
cmake_minimum_required(VERSION 3.20)
project(greet C)
message(STATUS "LIST is ${LIST}, TYPED is ${TYPED}")
add_library(greet STATIC greet.c)
target_compile_definitions(greet PRIVATE GREETING="${GREETING}")
install(TARGETS greet ARCHIVE DESTINATION lib)
install(FILES greet.h DESTINATION include)
enable_testing()
add_test(NAME greeting COMMAND ${CMAKE_COMMAND} -E echo tested)
"""

# The project using it like most projects do: by the path of the library
APP = """\
ExternalProject_Get_Property(greet INSTALL_DIR)
add_executable(app main.c)
add_dependencies(app greet)
target_include_directories(app PRIVATE ${INSTALL_DIR}/include)
target_link_libraries(app PRIVATE ${INSTALL_DIR}/${library})
"""


def _write_greet(directory: Path, suffix: str = "") -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "CMakeLists.txt").write_text(GREET)
    (directory / "greet.h").write_text("const char *greet(void);\n")
    (directory / "greet.c").write_text(
        f'#include "greet.h"\nconst char *greet(void) {{ return GREETING "{suffix}"; }}\n'
    )


def _write_project(directory: Path, cmake: str, languages: str = "NONE") -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "main.c").write_text(
        "#include <greet.h>\n#include <stdio.h>\n"
        "int main(void) { puts(greet()); return 0; }\n"
    )
    (directory / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.24)\n"
        f"project(main {languages})\n"
        "include(ExternalProject)\n"
        "set(library lib/${CMAKE_STATIC_LIBRARY_PREFIX}greet"
        "${CMAKE_STATIC_LIBRARY_SUFFIX})\n" + cmake
    )


def _ninja(directory: Path, *targets: str, fails: bool = False) -> str:
    result = subprocess.run(
        ["ninja", *targets], cwd=directory, check=False, capture_output=True, text=True
    )
    output = result.stdout + result.stderr
    assert (result.returncode != 0) == fails, output
    return output


def _build(directory: Path) -> str:
    """Configure and build, and check that there's nothing left to do."""
    configure(directory, "build", strict=True)
    output = _ninja(directory)
    assert "no work to do" in _ninja(directory)
    return output


def _run_app(directory: Path) -> str:
    return subprocess.check_output(
        [directory / "build" / f"app{EXE_EXT}"], text=True
    ).strip()


def test_cmake_project(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A CMake project is configured, built and installed with cja itself."""
    _write_greet(tmp_path / "greet")
    _write_project(
        tmp_path / "main",
        """\
ExternalProject_Add(greet
  SOURCE_DIR ${CMAKE_SOURCE_DIR}/../greet
  CMAKE_ARGS -DCMAKE_INSTALL_PREFIX:PATH=<INSTALL_DIR> -DGREETING=hello
  CMAKE_CACHE_ARGS -DLIST:STRING=a;b
  CMAKE_CACHE_DEFAULT_ARGS -DTYPED:STRING=c -DGREETING:STRING=unused
  BUILD_BYPRODUCTS <INSTALL_DIR>/${library})
"""
        + APP,
        "C",
    )

    output = _build(tmp_path / "main")

    # The module only uses what cja supports, also in strict mode
    assert capsys.readouterr().err == ""
    assert "Performing configure step for 'greet'" in output
    assert "LIST is a;b, TYPED is c" in output
    assert "warning" not in output
    assert _run_app(tmp_path / "main") == "hello"

    # Other arguments configure it again
    cmakelists = tmp_path / "main" / "CMakeLists.txt"
    cmakelists.write_text(cmakelists.read_text().replace("=hello", "=bye"))
    _ninja(tmp_path / "main")
    assert _run_app(tmp_path / "main") == "bye"
    assert "no work to do" in _ninja(tmp_path / "main")


def test_build_always(tmp_path: Path) -> None:
    """With BUILD_ALWAYS, changed sources are built, and what's linked to the
    library is linked again in the same build."""
    _write_greet(tmp_path / "greet")
    _write_project(
        tmp_path / "main",
        """\
ExternalProject_Add(greet
  SOURCE_DIR ${CMAKE_SOURCE_DIR}/../greet
  CMAKE_ARGS -DCMAKE_INSTALL_PREFIX=<INSTALL_DIR> -DGREETING=hello
  BUILD_ALWAYS TRUE
  BUILD_BYPRODUCTS <INSTALL_DIR>/${library})
"""
        + APP,
        "C",
    )
    configure(tmp_path / "main", "build", strict=True)
    _ninja(tmp_path / "main")
    assert _run_app(tmp_path / "main") == "hello"

    _write_greet(tmp_path / "greet", " again")
    output = _ninja(tmp_path / "main")
    assert "Performing build step for 'greet'" in output
    assert "Performing configure step" not in output
    assert _run_app(tmp_path / "main") == "hello again"


def test_git_repository(tmp_path: Path) -> None:
    upstream = tmp_path / "upstream"
    for version in ("1", "2"):
        _write_greet(upstream, f" v{version}")
        if version == "1":
            git(upstream, "init", "-b", "main", ".")
        git(upstream, "add", ".")
        git(upstream, "commit", "-m", version)
        git(upstream, "tag", f"v{version}")
    _write_project(
        tmp_path / "main",
        f"""\
ExternalProject_Add(greet
  GIT_REPOSITORY "{upstream.as_uri()}"
  GIT_TAG v1
  UPDATE_DISCONNECTED TRUE
  CMAKE_ARGS -DCMAKE_INSTALL_PREFIX=<INSTALL_DIR> -DGREETING=hello
  BUILD_BYPRODUCTS <INSTALL_DIR>/${{library}})
"""
        + APP,
        "C",
    )
    _build(tmp_path / "main")
    assert _run_app(tmp_path / "main") == "hello v1"

    cmakelists = tmp_path / "main" / "CMakeLists.txt"
    cmakelists.write_text(cmakelists.read_text().replace("GIT_TAG v1", "GIT_TAG v2"))
    _ninja(tmp_path / "main")
    assert _run_app(tmp_path / "main") == "hello v2"


def _archive(directory: Path) -> tuple[Path, str]:
    """An archive with a directory that has a file, and its hash."""
    (directory / "data-1.0").mkdir(parents=True)
    (directory / "data-1.0" / "in.txt").write_text("from the archive\n")
    archive = directory / "data.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(directory / "data-1.0", "data-1.0")
    return archive, hashlib.sha256(archive.read_bytes()).hexdigest()


def test_archive_with_other_build_system(tmp_path: Path) -> None:
    """The commands of all steps can be given, with placeholders."""
    _, sha256 = _archive(tmp_path / "files")
    (tmp_path / "patch.py").write_text(
        "from pathlib import Path\n"
        "path = Path('in.txt')\n"
        "path.write_text(path.read_text() + 'patched\\n')\n"
    )
    _write_project(
        tmp_path / "main",
        f"""\
ExternalProject_Add(data
  URL ${{CMAKE_SOURCE_DIR}}/../files/data.tar.gz
  URL_HASH SHA256={sha256}
  PATCH_COMMAND "{Path(sys.executable).as_posix()}" ${{CMAKE_SOURCE_DIR}}/../patch.py
  CONFIGURE_COMMAND ""
  BUILD_IN_SOURCE TRUE
  BUILD_COMMAND ${{CMAKE_COMMAND}} -E echo building <SOURCE_DIR>
  COMMAND ${{CMAKE_COMMAND}} -E copy in.txt out.txt
  INSTALL_COMMAND ${{CMAKE_COMMAND}} -E copy out.txt <INSTALL_DIR>
  LOG_BUILD TRUE)
ExternalProject_Add_Step(data check
  COMMAND ${{CMAKE_COMMAND}} -E copy <SOURCE_DIR>/out.txt <INSTALL_DIR>/checked.txt
  COMMENT "Checking the data"
  DEPENDEES build
  DEPENDERS install)
""",
    )

    output = _build(tmp_path / "main")

    prefix = tmp_path / "main" / "build" / "data-prefix"
    assert (prefix / "out.txt").read_text() == "from the archive\npatched\n"
    assert output.index("Checking the data") < output.index("Performing install step")
    log = (prefix / "src" / "data-stamp" / "data-build-out.log").read_text()
    assert log.strip() == f"building {(prefix / 'src' / 'data').as_posix()}"
    assert "building" not in output


def test_archive_with_wrong_hash(tmp_path: Path) -> None:
    _archive(tmp_path / "files")
    _write_project(
        tmp_path / "main",
        f"""\
ExternalProject_Add(data
  URL ${{CMAKE_SOURCE_DIR}}/../files/data.tar.gz
  URL_HASH SHA256={"0" * 64}
  CONFIGURE_COMMAND "" BUILD_COMMAND "" INSTALL_COMMAND "")
""",
    )
    configure(tmp_path / "main", "build", strict=True)
    output = _ninja(tmp_path / "main", fails=True)
    assert "does not match expected value" in output


@pytest.fixture
def server(tmp_path: Path) -> Iterator[str]:
    """The URL of an HTTP server with the archive."""

    class Handler(SimpleHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

    _archive(tmp_path / "files")
    handler = partial(Handler, directory=str(tmp_path / "files"))
    with HTTPServer(("127.0.0.1", 0), handler) as http:
        thread = threading.Thread(target=http.serve_forever)
        thread.start()
        yield f"http://127.0.0.1:{http.server_port}"
        http.shutdown()
        thread.join()


def test_download(tmp_path: Path, server: str) -> None:
    """The other URLs are mirrors for when one doesn't work."""
    _write_project(
        tmp_path / "main",
        f"""\
ExternalProject_Add(extracted
  URL {server}/missing.tar.gz {server}/data.tar.gz
  CONFIGURE_COMMAND "" BUILD_COMMAND "" INSTALL_COMMAND "")
ExternalProject_Add(file
  URL {server}/data.tar.gz
  DOWNLOAD_NO_EXTRACT TRUE
  DOWNLOAD_DIR ${{CMAKE_BINARY_DIR}}/downloads
  CONFIGURE_COMMAND "" INSTALL_COMMAND ""
  BUILD_COMMAND ${{CMAKE_COMMAND}} -E echo got <DOWNLOADED_FILE>)
""",
    )
    output = _build(tmp_path / "main")
    build = tmp_path / "main" / "build"
    assert (build / "extracted-prefix/src/extracted/in.txt").exists()
    assert f"got {(build / 'downloads' / 'data.tar.gz').as_posix()}" in output


def test_explicit_configure_command_in_path_with_spaces(tmp_path: Path) -> None:
    """The old style to configure with other arguments is the source directory
    as an argument, and the binary directory as the working directory."""
    _write_greet(tmp_path / "with space" / "greet")
    main = tmp_path / "with space" / "main"
    _write_project(
        main,
        """\
set(args -DCMAKE_INSTALL_PREFIX=<INSTALL_DIR> -DGREETING=hello)
ExternalProject_Add(greet
  SOURCE_DIR ${CMAKE_SOURCE_DIR}/../greet
  CONFIGURE_COMMAND ${CMAKE_COMMAND} -G ${CMAKE_GENERATOR} ${args} <SOURCE_DIR>
  TEST_BEFORE_INSTALL TRUE
  BUILD_BYPRODUCTS <INSTALL_DIR>/${library})
# A directory is copied
ExternalProject_Add(insource
  URL ${CMAKE_SOURCE_DIR}/../greet
  BUILD_IN_SOURCE TRUE
  CMAKE_ARGS ${args}
  INSTALL_COMMAND ""
  DEPENDS greet)
"""
        + APP,
        "C",
    )
    output = _build(main)
    assert "tested" in output
    assert output.index("Performing test step") < output.index("Performing install step")
    assert output.index("Completed 'greet'") < output.index("configure step for 'insource'")
    assert (main / "build/insource-prefix/src/insource/libgreet.a").exists() or (
        main / "build/insource-prefix/src/insource/libgreet.lib"
    ).exists()
    assert _run_app(main) == "hello"


def test_steps_and_directory_properties(tmp_path: Path) -> None:
    main = tmp_path / "main"
    _write_project(
        main,
        """\
set_property(DIRECTORY PROPERTY EP_PREFIX ${CMAKE_BINARY_DIR}/external)
add_subdirectory(sub)
add_custom_target(before COMMAND ${CMAKE_COMMAND} -E echo before)
ExternalProject_Add_StepDependencies(main build before)
""",
    )
    (main / "sub").mkdir()
    (main / "sub" / "CMakeLists.txt").write_text("""\
ExternalProject_Add(main
  DOWNLOAD_COMMAND "" CONFIGURE_COMMAND "" INSTALL_COMMAND ""
  BUILD_COMMAND ${CMAKE_COMMAND} -E echo building main
  STEP_TARGETS build)
ExternalProject_Add(optional
  DOWNLOAD_COMMAND "" CONFIGURE_COMMAND "" INSTALL_COMMAND ""
  EXCLUDE_FROM_ALL TRUE
  BUILD_COMMAND ${CMAKE_COMMAND} -E echo building optional)
ExternalProject_Add_Step(main environment
  COMMAND ${CMAKE_COMMAND} -E echo first
  COMMAND ${CMAKE_COMMAND} -P ${CMAKE_CURRENT_SOURCE_DIR}/environment.cmake
  ENVIRONMENT_MODIFICATION VARIABLE=set:value
  EXCLUDE_FROM_MAIN TRUE
  ALWAYS TRUE)
ExternalProject_Add_StepTargets(main environment)
""")
    (main / "sub" / "environment.cmake").write_text(
        'message(STATUS "VARIABLE is $ENV{VARIABLE}")\n'
    )
    configure(main, "build", strict=True)

    # Subdirectories inherit the property of CMake's module
    assert (main / "build" / "external" / "src" / "main-stamp").is_dir()
    output = _ninja(main, "main-build")
    assert output.index("\nbefore\n") < output.index("\nbuilding main\n")
    assert "Completed" not in output
    output = _ninja(main)
    assert "Completed 'main'" in output
    assert "optional" not in output
    assert "\nbuilding optional\n" in _ninja(main, "optional")
    assert "first\nVARIABLE is value\n" in _ninja(main, "main-environment")


def test_log_of_failed_step(tmp_path: Path) -> None:
    (tmp_path / "fail.py").write_text("print('it broke')\nraise SystemExit(3)\n")
    _write_project(
        tmp_path / "main",
        f"""\
ExternalProject_Add(broken
  DOWNLOAD_COMMAND "" CONFIGURE_COMMAND "" INSTALL_COMMAND ""
  BUILD_COMMAND "{Path(sys.executable).as_posix()}" ${{CMAKE_SOURCE_DIR}}/../fail.py
  LOG_BUILD TRUE LOG_MERGED_STDOUTERR TRUE LOG_OUTPUT_ON_FAILURE TRUE)
""",
    )
    configure(tmp_path / "main", "build", strict=True)
    output = _ninja(tmp_path / "main", fails=True)
    assert "Command failed: 3" in output
    assert "Log output is:\nit broke\n" in output


def test_removed_build_directory(tmp_path: Path) -> None:
    """The scripts that configuring writes are dependencies of the manifest,
    which configures again if they're missing."""
    _write_project(
        tmp_path,
        'ExternalProject_Add(empty DOWNLOAD_COMMAND "" CONFIGURE_COMMAND ""\n'
        '  BUILD_COMMAND "" INSTALL_COMMAND "")\n',
    )
    configure(tmp_path, "build", strict=True)
    (tmp_path / "build").rename(tmp_path / "removed")
    assert "Completed 'empty'" in _ninja(tmp_path)
    assert "no work to do" in _ninja(tmp_path)


def test_errors_of_the_module(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write_project(tmp_path, "ExternalProject_Add(nothing SOURCE_DIR missing)\n")
    with pytest.raises(SystemExit):
        configure(tmp_path, "build")
    assert "No download info given for 'nothing'" in capsys.readouterr().err


@pytest.mark.parametrize("package", ["CVS", "Hg", "Subversion"])
def test_find_modules_for_downloading(tmp_path: Path, package: str) -> None:
    """The module finds the tools for its download steps with these, whether
    they're installed or not."""
    _write_project(tmp_path, f"find_package({package})\n")
    ctx = configure(tmp_path, "build", strict=True)
    assert f"{package}_FOUND" in ctx.variables
