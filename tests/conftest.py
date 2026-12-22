"""Setup shared by all tests."""

import pytest
import termcolor

from cja import compilers, generator


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--network",
        action="store_true",
        help="run the tests that need internet access (marked with network)",
    )


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    if config.getoption("--network"):
        return
    skip = pytest.mark.skip(reason="needs internet access, run with --network")
    for item in items:
        if item.get_closest_marker("network") is not None:
            item.add_marker(skip)


@pytest.fixture(autouse=True)
def _no_color(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep cja's messages plain, even when e.g. CI sets FORCE_COLOR.

    Unlike NO_COLOR, ANSI_COLORS_DISABLED only affects termcolor, not e.g. the
    compilers. termcolor caches whether to colorize, so make it check again.

    FORCE_COLOR also makes rich animate its progress bars as if the captured
    output was a terminal, which TTY_COMPATIBLE=0 overrides.
    """
    monkeypatch.setenv("ANSI_COLORS_DISABLED", "1")
    monkeypatch.setenv("TTY_COMPATIBLE", "0")
    termcolor.can_colorize.cache_clear()


@pytest.fixture(autouse=True)
def _unknown_standard_default(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Make -std flags independent of the compiler running the tests.

    Compile features only build on the compiler's default standard when cja
    could detect it, so tests act as if that failed, unless they're marked
    with compiler_standard_default.
    """
    if request.node.get_closest_marker("compiler_standard_default") is None:
        monkeypatch.setattr(compilers, "_infer_standard_default", lambda *_: None)


@pytest.fixture(autouse=True)
def _no_macos_sdk(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Make what is found independent of the Mac running the tests.

    The find commands search the macOS SDK, so tests act as if there was
    none, unless they're marked with macos_sdk.
    """
    if request.node.get_closest_marker("macos_sdk") is None:
        monkeypatch.setattr(generator, "default_osx_sysroot", lambda: "")
