"""Tests for file command."""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from cja.generator import (
    BuildContext,
    configure,
    generate_ninja,
    process_commands,
    verify_globs,
)
from cja.parser import Command


def test_file_glob(tmp_path: Path) -> None:
    """Test file(GLOB ...) command."""
    # Create some files
    (tmp_path / "file1.cpp").touch()
    (tmp_path / "file2.cpp").touch()
    (tmp_path / "other.txt").touch()

    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    commands = [
        Command(name="file", args=["GLOB", "src_files", "*.cpp"], line=1),
    ]
    process_commands(commands, ctx)

    assert "src_files" in ctx.variables
    # Values are semicolon separated absolute paths (since we use py_glob on full paths)
    files = ctx.variables["src_files"].split(";")
    assert len(files) == 2
    assert any(f.endswith("file1.cpp") for f in files)
    assert any(f.endswith("file2.cpp") for f in files)
    assert not any(f.endswith("other.txt") for f in files)


def test_file_glob_with_target(tmp_path: Path) -> None:
    """Test using file(GLOB ...) results in add_executable."""
    (tmp_path / "main.cpp").touch()
    (tmp_path / "util.cpp").touch()

    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    commands = [
        Command(name="file", args=["GLOB", "SOURCES", "*.cpp"], line=1),
        Command(name="add_executable", args=["myapp", "${SOURCES}"], line=2),
    ]
    process_commands(commands, ctx)

    exe = ctx.get_executable("myapp")
    assert exe is not None
    assert len(exe.sources) == 2
    assert any(s.endswith("main.cpp") for s in exe.sources)
    assert any(s.endswith("util.cpp") for s in exe.sources)


def test_file_glob_relative(tmp_path: Path) -> None:
    """Test file(GLOB ... RELATIVE <path> ...)."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "a.webp").touch()
    (data_dir / "b.webp").touch()
    (data_dir / "readme.txt").touch()

    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    ctx.variables["CMAKE_SOURCE_DIR"] = str(tmp_path)
    commands = [
        Command(
            name="file",
            args=[
                "GLOB",
                "GFX_FILES",
                "RELATIVE",
                "${CMAKE_SOURCE_DIR}/data",
                "data/*.webp",
            ],
            line=1,
        ),
    ]
    process_commands(commands, ctx)

    assert "GFX_FILES" in ctx.variables
    assert ctx.variables["GFX_FILES"] == "a.webp;b.webp"


def test_file_glob_recurse_finds_nested(tmp_path: Path) -> None:
    """file(GLOB_RECURSE *.cpp) finds sources in subdirectories."""
    sub = tmp_path / "Source"
    sub.mkdir()
    (sub / "SharedCode.cpp").touch()
    (tmp_path / "top.cpp").touch()

    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    process_commands(
        [Command(name="file", args=["GLOB_RECURSE", "srcs", "*.cpp"], line=1)],
        ctx,
    )

    files = ctx.variables["srcs"].split(";")
    assert len(files) == 2
    assert any(f.endswith("SharedCode.cpp") for f in files)
    assert any(f.endswith("top.cpp") for f in files)


def test_file_glob_configure_depends_records_dir(tmp_path: Path) -> None:
    """file(GLOB ... CONFIGURE_DEPENDS src/*.cpp) watches the glob directory."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.cpp").touch()

    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    process_commands(
        [
            Command(
                name="file",
                args=["GLOB", "SRC", "CONFIGURE_DEPENDS", "src/*.cpp"],
                line=1,
            )
        ],
        ctx,
    )

    assert src.resolve() in ctx.configure_depends
    assert tmp_path.resolve() not in ctx.configure_depends


def test_file_glob_without_configure_depends_does_not_record_dir(
    tmp_path: Path,
) -> None:
    """file(GLOB ...) without CONFIGURE_DEPENDS does not watch directories."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.cpp").touch()

    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    process_commands(
        [Command(name="file", args=["GLOB", "SRC", "src/*.cpp"], line=1)],
        ctx,
    )

    assert ctx.configure_depends == set()


def test_file_glob_configure_depends_in_ninja(tmp_path: Path) -> None:
    """CONFIGURE_DEPENDS glob directories feed a glob check before reconfigure."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.cpp").touch()
    (tmp_path / "CMakeLists.txt").touch()

    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    process_commands(
        [
            Command(
                name="file",
                args=["GLOB", "SRC", "CONFIGURE_DEPENDS", "src/*.cpp"],
                line=1,
            )
        ],
        ctx,
    )
    ninja_path = tmp_path / "build.ninja"
    generate_ninja(ctx, ninja_path, "build")

    ninja = ninja_path.read_text()
    assert "build $builddir/CMakeFiles/cja.verify_globs: verify_globs src\n" in ninja
    assert (
        "build build.ninja: reconfigure CMakeLists.txt $\n"
        "    $builddir/CMakeFiles/cja.verify_globs\n"
    ) in ninja
    manifest = json.loads(
        (tmp_path / "build" / "CMakeFiles" / "VerifyGlobs.json").read_text()
    )
    assert manifest[0]["files"] == [str(src / "a.cpp")]
    assert (tmp_path / "build" / "CMakeFiles" / "cja.verify_globs").exists()


def test_file_glob_recurse_configure_depends_records_subdirs(tmp_path: Path) -> None:
    """GLOB_RECURSE CONFIGURE_DEPENDS watches nested directories too."""
    nested = tmp_path / "src" / "nested"
    nested.mkdir(parents=True)
    (nested / "a.cpp").touch()

    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    process_commands(
        [
            Command(
                name="file",
                args=["GLOB_RECURSE", "SRC", "CONFIGURE_DEPENDS", "src/*.cpp"],
                line=1,
            )
        ],
        ctx,
    )

    assert (tmp_path / "src").resolve() in ctx.configure_depends
    assert nested.resolve() in ctx.configure_depends


def test_file_glob_configure_depends_reconfigure_on_new_file(tmp_path: Path) -> None:
    """Adding a file under a CONFIGURE_DEPENDS glob dir retriggers ninja reconfigure."""
    source_dir = tmp_path / "proj"
    src = source_dir / "src"
    src.mkdir(parents=True)
    (src / "main.cpp").write_text("int main() { return 0; }\n")
    (source_dir / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.10)\n"
        "project(glob_cfg)\n"
        "file(GLOB SRC CONFIGURE_DEPENDS src/*.cpp)\n"
        "add_executable(app ${SRC})\n"
    )

    configure(source_dir, "build")
    ninja = (source_dir / "build.ninja").read_text()
    assert "verify_globs src\n" in ninja
    assert "extra.cpp" not in ninja

    time.sleep(0.05)
    (src / "extra.cpp").write_text("int extra() { return 1; }\n")

    result = subprocess.run(
        ["ninja"],
        cwd=source_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    rebuilt = (source_dir / "build.ninja").read_text()
    assert "extra.cpp" in rebuilt


def test_file_glob_configure_depends_no_reconfigure_on_unmatched_file(
    tmp_path: Path,
) -> None:
    """A new file the glob doesn't match only runs the glob check, not cja."""
    source_dir = tmp_path / "proj"
    src = source_dir / "src"
    src.mkdir(parents=True)
    (src / "main.cpp").write_text("int main() { return 0; }\n")
    (source_dir / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.10)\n"
        "project(glob_cfg)\n"
        "file(GLOB SRC CONFIGURE_DEPENDS src/*.cpp)\n"
        "add_executable(app ${SRC})\n"
    )

    configure(source_dir, "build")
    subprocess.run(["ninja"], cwd=source_dir, check=True, capture_output=True)

    time.sleep(0.05)
    (src / "notes.txt").write_text("not a source\n")

    result = subprocess.run(
        ["ninja"],
        cwd=source_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert "Checking globs" in result.stdout
    assert "Re-running cja" not in result.stdout


@pytest.mark.skip(reason="Will be fixed once we have proper directory support in ninja")
def test_file_glob_configure_depends_missing_dir_still_reconfigures(
    tmp_path: Path,
) -> None:
    """A deleted glob directory must not block reconfigure when CMakeLists changes."""
    source_dir = tmp_path / "proj"
    music = source_dir / "data" / "music"
    music.mkdir(parents=True)
    (music / "theme.ogg").write_text("x")
    src = source_dir / "src"
    src.mkdir()
    (src / "main.cpp").write_text("int main() { return 0; }\n")
    cmake = source_dir / "CMakeLists.txt"
    cmake.write_text(
        "cmake_minimum_required(VERSION 3.10)\n"
        "project(glob_missing_dir)\n"
        "file(GLOB MUSIC CONFIGURE_DEPENDS data/music/*.ogg)\n"
        "file(GLOB SRC CONFIGURE_DEPENDS src/*.cpp)\n"
        "add_executable(app ${SRC})\n"
    )

    configure(source_dir, "build")
    ninja = (source_dir / "build.ninja").read_text()
    assert "verify_globs cja_check_globs\n" in ninja
    assert "verify_globs data/music" not in ninja
    manifest = json.loads(
        (source_dir / "build" / "CMakeFiles" / "VerifyGlobs.json").read_text()
    )
    assert any("music" in f for g in manifest for f in g["files"])

    shutil.rmtree(music)
    time.sleep(0.05)
    cmake.write_text(
        "cmake_minimum_required(VERSION 3.10)\n"
        "project(glob_missing_dir)\n"
        "file(GLOB SRC CONFIGURE_DEPENDS src/*.cpp)\n"
        "add_executable(app ${SRC})\n"
    )

    result = subprocess.run(
        ["ninja"],
        cwd=source_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert "Re-running cja" in result.stdout
    assert "missing and no known rule" not in result.stderr
    rebuilt_manifest = json.loads(
        (source_dir / "build" / "CMakeFiles" / "VerifyGlobs.json").read_text()
    )
    assert not any("music" in f for g in rebuilt_manifest for f in g["files"])
    assert len(rebuilt_manifest) == 1


def test_verify_globs_touches_stamp_only_on_change(tmp_path: Path) -> None:
    """cja --verify-globs leaves the stamp alone while glob results match."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.cpp").touch()

    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    process_commands(
        [
            Command(
                name="file",
                args=["GLOB", "SRC", "CONFIGURE_DEPENDS", "src/*.cpp"],
                line=1,
            )
        ],
        ctx,
    )
    generate_ninja(ctx, tmp_path / "build.ninja", "build")
    manifest = tmp_path / "build" / "CMakeFiles" / "VerifyGlobs.json"
    stamp = tmp_path / "build" / "CMakeFiles" / "cja.verify_globs"
    os.utime(stamp, (0, 0))

    (src / "notes.txt").touch()
    verify_globs(manifest, stamp)
    assert stamp.stat().st_mtime == 0

    (src / "b.cpp").touch()
    verify_globs(manifest, stamp)
    assert stamp.stat().st_mtime > 0


def test_file_glob_recurse_literal_path(tmp_path: Path) -> None:
    """file(GLOB_RECURSE) with a literal relative path finds that file."""
    sub = tmp_path / "Source"
    sub.mkdir()
    (sub / "SharedCode.cpp").touch()

    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    process_commands(
        [
            Command(
                name="file",
                args=["GLOB_RECURSE", "srcs", "Source/SharedCode.cpp"],
                line=1,
            )
        ],
        ctx,
    )

    assert ctx.variables["srcs"].endswith("Source/SharedCode.cpp")


def test_file_write_creates_parent_dir(tmp_path: Path) -> None:
    """file(WRITE ...) should create parent directories."""
    source_dir = Path.cwd() / f"tmp_file_write_{tmp_path.name}"
    build_dir = source_dir / "build"
    source_dir.mkdir(parents=True, exist_ok=True)
    try:
        ctx = BuildContext(source_dir=source_dir, build_dir=build_dir)
        commands = [
            Command(
                name="file",
                args=["WRITE", "build/nested/out.txt", "hello"],
                line=1,
            ),
        ]
        process_commands(commands, ctx)

        assert (build_dir / "nested" / "out.txt").read_text() == "hello"
    finally:
        import shutil

        shutil.rmtree(source_dir, ignore_errors=True)


def test_file_copy_to_current_binary_dir(tmp_path: Path) -> None:
    """file(COPY ... DESTINATION ...) should copy files into binary dir destination."""
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "a.h").write_text("// a\n")
    (source_dir / "b.h").write_text("// b\n")

    build_dir = tmp_path / "build"
    ctx = BuildContext(source_dir=source_dir, build_dir=build_dir)
    ctx.variables["CMAKE_CURRENT_BINARY_DIR"] = str(build_dir / "sub")

    commands = [
        Command(
            name="file",
            args=[
                "COPY",
                "a.h",
                "b.h",
                "DESTINATION",
                "${CMAKE_CURRENT_BINARY_DIR}/include",
            ],
            line=1,
        ),
    ]
    process_commands(commands, ctx)

    assert (build_dir / "sub" / "include" / "a.h").read_text() == "// a\n"
    assert (build_dir / "sub" / "include" / "b.h").read_text() == "// b\n"


def test_file_touch_creates_parent_dirs(tmp_path: Path) -> None:
    """file(TOUCH) should create missing parent directories."""
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    ctx = BuildContext(source_dir=source_dir, build_dir=build_dir)

    target = build_dir / "deep" / "nested" / "dir" / "marker.hash"
    commands = [
        Command(name="file", args=["TOUCH", str(target)], line=1),
    ]
    process_commands(commands, ctx)

    assert target.exists()


def test_file_remove(tmp_path: Path) -> None:
    """file(REMOVE) deletes files, but leaves directories and missing files alone."""
    source_dir = tmp_path / "src"
    (source_dir / "dir").mkdir(parents=True)
    (source_dir / "relative.txt").touch()
    (source_dir / "dir" / "inner.txt").touch()
    absolute = tmp_path / "absolute.txt"
    absolute.touch()
    ctx = BuildContext(source_dir=source_dir, build_dir=tmp_path / "build")

    commands = [
        Command(
            name="file",
            args=["REMOVE", "relative.txt", str(absolute), "missing.txt", "dir"],
            line=1,
        ),
    ]
    process_commands(commands, ctx, strict=True)

    assert not (source_dir / "relative.txt").exists()
    assert not absolute.exists()
    assert (source_dir / "dir" / "inner.txt").exists()


@pytest.mark.parametrize("subcommand", ["REMOVE", "REMOVE_RECURSE"])
def test_file_remove_symlinks(tmp_path: Path, subcommand: str) -> None:
    """file(REMOVE) and file(REMOVE_RECURSE) delete symlinks, not what they point to."""
    (tmp_path / "dir").mkdir()
    (tmp_path / "dir" / "inner.txt").touch()
    try:
        (tmp_path / "dirlink").symlink_to("dir", target_is_directory=True)
        (tmp_path / "dangling").symlink_to("missing.txt")
    except OSError:
        pytest.skip("creating symlinks isn't permitted")
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")

    commands = [Command(name="file", args=[subcommand, "dirlink", "dangling"], line=1)]
    process_commands(commands, ctx, strict=True)

    assert not (tmp_path / "dirlink").is_symlink()
    assert not (tmp_path / "dangling").is_symlink()
    assert (tmp_path / "dir" / "inner.txt").exists()


@pytest.mark.parametrize("subcommand", ["REMOVE", "REMOVE_RECURSE"])
def test_file_remove_ignores_empty_name(
    tmp_path: Path, subcommand: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """An empty file name must not be taken for the current source directory."""
    (tmp_path / "keep.txt").touch()
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")

    process_commands([Command(name="file", args=[subcommand, ""], line=1)], ctx)

    assert (tmp_path / "keep.txt").exists()
    assert f"Ignoring empty file name in {subcommand}." in capsys.readouterr().err


def test_file_generate_with_config_genex(tmp_path: Path) -> None:
    """file(GENERATE) resolves $<LOWER_CASE:$<CONFIG>> and copies INPUT to OUTPUT.

    Reproduces SDL's two-step SDL_build_config.h generation, where the output
    lives in a build-type-dependent folder that must match the include path.
    """
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    intermediate = build_dir / "SDL_build_config.h.intermediate"
    intermediate.write_text("#define SDL_CONFIG 1\n")

    ctx = BuildContext(source_dir=source_dir, build_dir=build_dir)
    ctx.variables["CMAKE_BUILD_TYPE"] = "Debug"
    ctx.variables["SDL3_BINARY_DIR"] = str(build_dir)

    commands = [
        Command(
            name="file",
            args=[
                "GENERATE",
                "OUTPUT",
                (
                    "${SDL3_BINARY_DIR}/include-config-$<LOWER_CASE:$<CONFIG>>"
                    "/build_config/SDL_build_config.h"
                ),
                "INPUT",
                str(intermediate),
            ],
            line=1,
        ),
    ]
    process_commands(commands, ctx)

    generated = (
        build_dir / "include-config-debug" / "build_config" / "SDL_build_config.h"
    )
    # Like in CMake, it's only written by the generator.
    assert not generated.exists()
    generate_ninja(ctx, source_dir / "build.ninja", "build")
    assert generated.read_text() == "#define SDL_CONFIG 1\n"


def test_file_generate_content(tmp_path: Path) -> None:
    """file(GENERATE ... CONTENT ...) writes inline content to the output."""
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    build_dir = tmp_path / "build"
    build_dir.mkdir()

    ctx = BuildContext(source_dir=source_dir, build_dir=build_dir)
    ctx.variables["CMAKE_CURRENT_BINARY_DIR"] = str(build_dir)

    commands = [
        Command(
            name="file",
            args=["GENERATE", "OUTPUT", "gen/out.txt", "CONTENT", "hello world"],
            line=1,
        ),
    ]
    process_commands(commands, ctx)
    generate_ninja(ctx, source_dir / "build.ninja", "build")

    assert (build_dir / "gen" / "out.txt").read_text() == "hello world"


def test_file_generate_once_all_targets_are_known(tmp_path: Path) -> None:
    """Like in CMake, the generator expressions are evaluated once all targets
    are known: the file of a target, also one that's added later, and its
    properties as they are in the end. That's in the content, in an INPUT
    file and in its path, and in the condition."""
    (tmp_path / "sub").mkdir()
    (tmp_path / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\n"
        "project(Generate C)\n"
        "add_subdirectory(sub)\n"
        "add_executable(tool main.c)\n"
        "set_target_properties(tool PROPERTIES VERSION 1.2)\n"
    )
    (tmp_path / "sub" / "CMakeLists.txt").write_text(
        "file(GENERATE OUTPUT content.txt\n"
        "    CONTENT \"$<TARGET_FILE:tool> $<TARGET_PROPERTY:tool,VERSION>\")\n"
        "file(GENERATE OUTPUT input.txt INPUT $<IF:$<BOOL:1>,in.txt,other.txt>)\n"
        "file(GENERATE OUTPUT skipped.txt CONTENT x\n"
        "    CONDITION $<STREQUAL:$<TARGET_FILE_DIR:tool>,elsewhere>)\n"
    )
    (tmp_path / "sub" / "in.txt").write_text("dir=$<TARGET_FILE_DIR:tool>\n")
    (tmp_path / "main.c").write_text("int main(void) { return 0; }\n")

    configure(tmp_path, "build", strict=True, quiet=True)

    build = (tmp_path / "build").as_posix()
    exe = ".exe" if os.name == "nt" else ""
    sub = tmp_path / "build" / "sub"
    assert (sub / "content.txt").read_text() == f"{build}/tool{exe} 1.2"
    assert (sub / "input.txt").read_text() == f"dir={build}\n"
    assert not (sub / "skipped.txt").exists()


def test_file_generate_target(tmp_path: Path) -> None:
    """TARGET is what $<TARGET_PROPERTY:prop> and the like are about, also
    through an alias."""
    (tmp_path / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\n"
        "project(Generate C)\n"
        "add_executable(app main.c)\n"
        "add_executable(ns::app ALIAS app)\n"
        "set_target_properties(app PROPERTIES MYPROP hello)\n"
        "file(GENERATE OUTPUT target.txt TARGET app\n"
        "    CONTENT $<TARGET_PROPERTY:MYPROP>)\n"
        "file(GENERATE OUTPUT alias.txt TARGET ns::app\n"
        "    CONTENT $<TARGET_PROPERTY:NAME>)\n"
    )
    (tmp_path / "main.c").write_text("int main(void) { return 0; }\n")

    configure(tmp_path, "build", strict=True, quiet=True)

    assert (tmp_path / "build" / "target.txt").read_text() == "hello"
    assert (tmp_path / "build" / "alias.txt").read_text() == "app"


def test_file_generate_input_does_not_exist(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\n"
        "project(Generate NONE)\n"
        "file(GENERATE OUTPUT out.txt INPUT missing.txt)\n"
    )

    configure(tmp_path, "build", quiet=True)
    assert "file(GENERATE) input does not exist" in capsys.readouterr().err
    assert not (tmp_path / "build" / "out.txt").exists()

    with pytest.raises(SystemExit):
        configure(tmp_path, "build", strict=True, quiet=True)


@pytest.mark.skipif(os.name != "nt", reason="drive letters only exist on Windows")
def test_file_write_with_other_drive_letter_case_in_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cwd of d:/proj must match the resolved D:/proj/build (case-insensitive)."""
    (tmp_path / "CMakeLists.txt").write_text(
        "project(DriveCase)\nfile(WRITE ${CMAKE_BINARY_DIR}/out.txt hello)\n"
    )
    cwd = str(tmp_path)
    monkeypatch.chdir(cwd[0].swapcase() + cwd[1:])

    configure(Path("."), "build")

    assert (tmp_path / "build" / "out.txt").read_text() == "hello"


def _download(tmp_path: Path, *args: str, strict: bool = False) -> BuildContext:
    build_dir = tmp_path / "build"
    build_dir.mkdir(exist_ok=True)
    ctx = BuildContext(source_dir=tmp_path, build_dir=build_dir)
    ctx.variables["CMAKE_CURRENT_BINARY_DIR"] = str(build_dir)
    process_commands(
        [Command(name="file", args=["DOWNLOAD", *args], line=1)], ctx, strict=strict
    )
    return ctx


def test_file_download(tmp_path: Path) -> None:
    """file(DOWNLOAD) saves relative paths below the current binary directory."""
    remote = tmp_path / "remote.txt"
    remote.write_bytes(b"hello\r\nworld\n")

    ctx = _download(
        tmp_path, remote.as_uri(), "sub/out.txt", "STATUS", "status", "LOG", "log"
    )

    assert (tmp_path / "build" / "sub" / "out.txt").read_bytes() == b"hello\r\nworld\n"
    assert ctx.variables["status"] == '0;"No error"'
    assert "log" in ctx.variables


def test_file_download_expected_hash(tmp_path: Path) -> None:
    remote = tmp_path / "remote.txt"
    remote.write_text("hello")
    sha256 = "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"

    _download(tmp_path, remote.as_uri(), "out.txt", "EXPECTED_HASH", f"SHA256={sha256}")
    out = tmp_path / "build" / "out.txt"
    assert out.read_text() == "hello"

    # A file that already has the expected hash isn't downloaded again
    remote.unlink()
    ctx = _download(
        tmp_path,
        remote.as_uri(),
        "out.txt",
        "EXPECTED_MD5",
        "5D41402ABC4B2A76B9719D911017C592",
        "STATUS",
        "status",
    )
    assert ctx.variables["status"].startswith('0;"returning early')


def test_file_download_hash_mismatch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    remote = tmp_path / "remote.txt"
    remote.write_text("hello")

    with pytest.raises(SystemExit):
        _download(
            tmp_path,
            remote.as_uri(),
            "out.txt",
            "EXPECTED_HASH",
            "SHA1=0000",
            "STATUS",
            "status",
        )

    assert "HASH mismatch" in capsys.readouterr().err
    assert not (tmp_path / "build" / "out.txt").exists()


def test_file_download_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A failed download is only fatal when the status isn't queried."""
    missing = (tmp_path / "missing.txt").as_uri()

    ctx = _download(tmp_path, missing, "out.txt", "STATUS", "status")
    code, _, message = ctx.variables["status"].partition(";")
    assert code == "37"
    assert message.startswith('"') and message.endswith('"')

    with pytest.raises(SystemExit):
        _download(tmp_path, missing, "out.txt")
    assert "file(DOWNLOAD) failed" in capsys.readouterr().err


def test_file_download_without_file(tmp_path: Path) -> None:
    """Without a <file> the download is only checked."""
    remote = tmp_path / "remote.txt"
    remote.write_text("hello")

    ctx = _download(tmp_path, remote.as_uri(), "STATUS", "status")

    assert ctx.variables["status"] == '0;"No error"'
    assert list((tmp_path / "build").iterdir()) == []


def test_file_download_http(tmp_path: Path) -> None:
    """HTTPHEADER and USERPWD are sent, HTTP errors end up in STATUS."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    seen: dict[str, str | None] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path != "/data":
                self.send_error(404)
                return
            seen["token"] = self.headers.get("X-Token")
            seen["auth"] = self.headers.get("Authorization")
            self.send_response(200)
            self.send_header("Content-Length", "4")
            self.end_headers()
            self.wfile.write(b"data")

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        _download(
            tmp_path,
            f"{base}/data",
            str(tmp_path / "abs.bin"),
            "HTTPHEADER",
            "X-Token: abc",
            "USERPWD",
            "user:pw",
            "TIMEOUT",
            "30",
            "SHOW_PROGRESS",
        )
        assert (tmp_path / "abs.bin").read_bytes() == b"data"
        assert seen == {"token": "abc", "auth": "Basic dXNlcjpwdw=="}

        ctx = _download(tmp_path, f"{base}/nope", "STATUS", "status")
        assert ctx.variables["status"] == '22;"HTTP response code said error"'
    finally:
        server.shutdown()
        server.server_close()


def test_file_download_strict_unsupported(tmp_path: Path) -> None:
    remote = tmp_path / "remote.txt"
    remote.write_text("hello")

    with pytest.raises(SystemExit):
        _download(tmp_path, remote.as_uri(), "out.txt", "RANGE_START", "1", strict=True)


def test_file_read_symlink(tmp_path: Path) -> None:
    """file(READ_SYMLINK) stores the path a symlink points to, as written."""
    (tmp_path / "libfoo.so.1").touch()
    try:
        (tmp_path / "libfoo.so").symlink_to("libfoo.so.1")
    except OSError:
        pytest.skip("creating symlinks isn't permitted")

    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    commands = [
        Command(name="file", args=["READ_SYMLINK", "libfoo.so", "TARGET"], line=1),
    ]
    process_commands(commands, ctx, strict=True)
    assert ctx.variables["TARGET"] == "libfoo.so.1"

    commands = [
        Command(name="file", args=["READ_SYMLINK", "libfoo.so.1", "TARGET"], line=1),
    ]
    with pytest.raises(SystemExit):
        process_commands(commands, ctx)


def _relative_path(tmp_path: Path, *args: str, strict: bool = False) -> str | None:
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    commands = [Command(name="file", args=["RELATIVE_PATH", "v", *args], line=1)]
    process_commands(commands, ctx, strict=strict)
    return ctx.variables.get("v")


# Like in CMake, a full path has at least two characters on Windows, so a lone
# slash is the root everywhere else, but not a full path there.
slash_is_root = pytest.mark.skipif(
    sys.platform == "win32", reason="/ isn't a full path on Windows"
)
slash_isnt_full_path = pytest.mark.skipif(
    sys.platform != "win32", reason="/ is a full path except on Windows"
)


@pytest.mark.parametrize(
    ("directory", "file", "expected"),
    [
        ("/a", "/a", ""),
        ("/a", "/a/b/c", "b/c"),
        ("/a/b", "/a/c", "../c"),
        # Like in CMake, a path that only goes up ends with a slash
        ("/a/b/c", "/a", "../../"),
        pytest.param("/a/b", "/", "../../", marks=slash_is_root),
        ("/a/", "/a/b/", "b"),
        pytest.param("/", "/a/b", "a/b", marks=slash_is_root),
        ("/a/./b/../c", "/a/d", "../d"),
        ("/a//b", "/a/b/c", "c"),
        ("/..", "/a", "a"),
        ("/a", "/a\\b\\c", "b/c"),
        ("/a", "/a/b c/d", "b c/d"),
    ],
)
def test_file_relative_path(
    tmp_path: Path, directory: str, file: str, expected: str
) -> None:
    """file(RELATIVE_PATH) gives the same results as CMake."""
    assert _relative_path(tmp_path, directory, file, strict=True) == expected


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges")
def test_file_relative_path_doesnt_resolve_symlinks(tmp_path: Path) -> None:
    (tmp_path / "real" / "sub").mkdir(parents=True)
    (tmp_path / "link").symlink_to(tmp_path / "real")

    result = _relative_path(
        tmp_path, (tmp_path / "link" / "sub").as_posix(), (tmp_path / "real").as_posix()
    )

    assert result == "../../real"


def test_file_relative_path_case(tmp_path: Path) -> None:
    """Like in CMake, paths are only compared case-insensitively on Windows and macOS."""
    result = _relative_path(tmp_path, "/A/b", "/a/b/c")

    assert result == ("c" if sys.platform in ("win32", "darwin") else "../../a/b/c")


@pytest.mark.skipif(sys.platform == "win32", reason="~ isn't a full path on Windows")
def test_file_relative_path_home(tmp_path: Path) -> None:
    assert _relative_path(tmp_path, os.path.expanduser("~"), "~/x/y") == "x/y"


@pytest.mark.skipif(sys.platform != "win32", reason="drive letters")
def test_file_relative_path_drives(tmp_path: Path) -> None:
    assert _relative_path(tmp_path, "C:\\a", "c:/a/b") == "b"
    # Like in CMake, there is no relative path to another drive.
    assert _relative_path(tmp_path, "C:/a", "D:/b") == "D:/b"


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["rel", "/a"], "must be passed a full path to the directory: rel"),
        (["/a", "rel"], "must be passed a full path to the file: rel"),
        pytest.param(
            ["/", "/a"],
            "must be passed a full path to the directory: /",
            marks=slash_isnt_full_path,
        ),
        pytest.param(
            ["/a", "/"],
            "must be passed a full path to the file: /",
            marks=slash_isnt_full_path,
        ),
        (["/a"], "called with incorrect number of arguments"),
        (["/a", "/b", "/c"], "called with incorrect number of arguments"),
    ],
)
def test_file_relative_path_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], args: list[str], message: str
) -> None:
    with pytest.raises(SystemExit):
        _relative_path(tmp_path, *args, strict=True)
    assert f"file RELATIVE_PATH {message}" in capsys.readouterr().err

    # Without --strict, it's a warning and the variable stays unset.
    assert _relative_path(tmp_path, *args) is None
    assert f"file RELATIVE_PATH {message}" in capsys.readouterr().err


def _file(tmp_path: Path, *args: str) -> BuildContext:
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    process_commands([Command(name="file", args=list(args), line=1)], ctx, strict=True)
    return ctx


def test_file_read_part(tmp_path: Path) -> None:
    (tmp_path / "in.txt").write_bytes(b"0123456789")
    assert _file(tmp_path, "READ", "in.txt", "v", "OFFSET", "7").variables["v"] == "789"
    assert _file(tmp_path, "READ", "in.txt", "v", "LIMIT", "2").variables["v"] == "01"
    ctx = _file(tmp_path, "READ", "in.txt", "v", "OFFSET", "3", "LIMIT", "2")
    assert ctx.variables["v"] == "34"
    with pytest.raises(SystemExit):
        _file(tmp_path, "READ", "in.txt", "v", "OFFSET", "x")


def test_file_size_and_hash(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "in.txt").write_bytes(b"abc")
    assert _file(tmp_path, "SIZE", "in.txt", "v").variables["v"] == "3"
    md5 = "900150983cd24fb0d6963f7d28e17f72"
    assert _file(tmp_path, "MD5", "in.txt", "v").variables["v"] == md5
    for subcommand in ("SIZE", "SHA256"):
        with pytest.raises(SystemExit):
            _file(tmp_path, subcommand, "missing", "v")
        assert "missing" in capsys.readouterr().err


def test_file_rename(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "dir").mkdir()
    (tmp_path / "dir" / "a.txt").write_text("a")
    _file(tmp_path, "RENAME", "dir", "renamed")
    (tmp_path / "b.txt").write_text("b")
    ctx = _file(tmp_path, "RENAME", "b.txt", "renamed/a.txt", "RESULT", "result")
    assert ctx.variables["result"] == "0"
    assert (tmp_path / "renamed" / "a.txt").read_text() == "b"

    ctx = _file(tmp_path, "RENAME", "missing", "x", "RESULT", "result")
    assert ctx.variables["result"] not in ("", "0")
    with pytest.raises(SystemExit):
        _file(tmp_path, "RENAME", "missing", "x")
    assert "file(RENAME) failed to rename" in capsys.readouterr().err


def test_file_configure(tmp_path: Path) -> None:
    ctx = BuildContext(source_dir=tmp_path, build_dir=tmp_path / "build")
    ctx.variables["NAME"] = "value"
    output = tmp_path / "build" / "out.txt"

    def configure_content(*options: str) -> None:
        args = ["CONFIGURE", "OUTPUT", "out.txt", "CONTENT", "@NAME@ ${NAME}", *options]
        command = Command(name="file", args=args, line=1, is_bracket=[False] * 4 + [True])
        process_commands([command], ctx, strict=True)

    configure_content()
    assert output.read_text() == "value value"
    configure_content("@ONLY")
    assert output.read_text() == "value ${NAME}"

    # Not written again if it's the same
    os.utime(output, (1, 1))
    configure_content("@ONLY")
    assert output.stat().st_mtime == 1
