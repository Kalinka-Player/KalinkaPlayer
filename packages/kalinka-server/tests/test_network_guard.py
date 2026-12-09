"""The network guard every unit suite runs under (tests/support/network_guard.py):
a lookup, connection or datagram beyond loopback fails the test that made it,
by name, while loopback keeps working. Each test here takes its own refusals
back once it has checked them."""

import errno
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
SUPPORT = REPO / "tests" / "support"
LOOKUPS = {
    "getaddrinfo": ("musicbrainz.org", 443),
    "gethostbyname": ("musicbrainz.org",),
    "gethostbyname_ex": ("musicbrainz.org",),
    "gethostbyaddr": ("musicbrainz.org",),
}
ADDRESS_LOOKUPS = {
    "getaddrinfo": ("192.0.2.1", 443),
    "gethostbyname": ("192.0.2.1",),
    "gethostbyname_ex": ("192.0.2.1",),
}
REVERSE_LOOKUPS = {
    "gethostbyaddr": ("192.0.2.1",),
    "getnameinfo": (("192.0.2.1", 443), socket.NI_NAMEREQD),
}
RECORDER = r"""#!/bin/sh
printf 'pytest run\t%s\t%s\n' "$PWD" "$*"
"""
CONFTEST_LEAKS = """
import socket

try:
    socket.getaddrinfo("example.com", 80)
except OSError:
    pass
"""
LEAKS = """
import socket

import pytest

try:
    socket.getaddrinfo("example.org", 80)
except OSError:
    pass


@pytest.fixture(scope="module")
def looked_up():
    try:
        socket.getaddrinfo("example.net", 80)
    except OSError:
        pass


def test_with_a_module_fixture(looked_up):
    pass


def test_without_one():
    pass
"""
BROKEN_TEARDOWNS = """
import socket

import pytest


def _look_up():
    try:
        socket.getaddrinfo("example.com", 80)
    except OSError:
        pass


@pytest.fixture
def raises():
    yield
    _look_up()
    raise RuntimeError("teardown broke")


@pytest.fixture
def fails_quietly():
    yield
    _look_up()
    pytest.fail("teardown failed", pytrace=False)


@pytest.fixture
def skips():
    yield
    _look_up()
    pytest.skip("teardown skipped")


def test_raises(raises):
    pass


def test_fails_quietly(fails_quietly):
    pass


def test_skips(skips):
    pass
"""


def _suites_make_test_runs(tmp_path: Path) -> list[tuple[Path, str]]:
    """Each suite as make test runs it, (directory, suite), recorded by running
    the target with a stand-in python."""
    recorder = tmp_path / "python"
    recorder.write_text(RECORDER)
    recorder.chmod(0o755)
    made = subprocess.run(
        ["make", "-s", "test", f"PY={recorder}"],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert made.returncode == 0, made.stderr
    runs = []
    for line in made.stdout.splitlines():
        if line.startswith("pytest run\t"):
            _, cwd, args = line.split("\t")
            words = args.split()
            after = words[words.index("pytest") + 1 :]
            suite = next(word for word in after if not word.startswith("-"))
            runs.append((Path(cwd).resolve(), suite))
    return runs


def _pytest(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=120,
    )


@pytest.mark.skipif(shutil.which("make") is None, reason="needs make")
def test_every_suite_make_test_runs_is_guarded(tmp_path):
    runs = _suites_make_test_runs(tmp_path)
    unguarded = {}
    for cwd, suite in runs:
        result = _pytest(cwd, "--markers", suite)
        if "@pytest.mark.network:" not in result.stdout:
            unguarded[str(cwd.relative_to(REPO) / suite)] = result.stderr

    assert runs, "make test ran no pytest suite"
    assert not unguarded, f"run without network_guard: {unguarded}"


def test_a_connection_beyond_loopback_is_refused(network_refusals):
    with socket.socket() as sock, pytest.raises(OSError) as refused:
        sock.connect(("192.0.2.1", 80))

    assert refused.value.errno == errno.ENETUNREACH
    assert network_refusals == ["connection to ('192.0.2.1', 80)"]
    network_refusals.clear()


def test_a_datagram_beyond_loopback_is_refused(network_refusals):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        with pytest.raises(OSError):
            sock.sendto(b"", ("192.0.2.255", 137))

    assert network_refusals == ["datagram to ('192.0.2.255', 137)"]
    network_refusals.clear()


def test_a_datagram_without_an_address_still_sends(network_refusals):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as server:
        server.bind(("127.0.0.1", 0))
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(server.getsockname())
            assert sock.sendmsg([b"x"], [], 0, None) == 1

    assert network_refusals == []


@pytest.mark.parametrize("lookup", LOOKUPS)
def test_a_lookup_beyond_loopback_is_refused(network_refusals, lookup):
    with pytest.raises(socket.gaierror):
        getattr(socket, lookup)(*LOOKUPS[lookup])

    assert network_refusals == ["lookup of musicbrainz.org"]
    network_refusals.clear()


@pytest.mark.parametrize("lookup", ADDRESS_LOOKUPS)
def test_an_address_is_looked_up_without_a_resolver(network_refusals, lookup):
    assert getattr(socket, lookup)(*ADDRESS_LOOKUPS[lookup])
    assert network_refusals == []


@pytest.mark.parametrize("lookup", REVERSE_LOOKUPS)
def test_a_reverse_lookup_beyond_loopback_is_refused(network_refusals, lookup):
    with pytest.raises(socket.gaierror):
        getattr(socket, lookup)(*REVERSE_LOOKUPS[lookup])

    assert network_refusals == ["lookup of 192.0.2.1"]
    network_refusals.clear()


def test_a_reverse_lookup_without_a_name_required_gets_the_address(network_refusals):
    reverse = socket.getnameinfo(("192.0.2.1", 443), socket.NI_NUMERICSERV)

    assert reverse == ("192.0.2.1", "443")
    assert network_refusals == ["lookup of 192.0.2.1"]
    network_refusals.clear()


def test_a_numeric_conversion_is_no_lookup(network_refusals):
    flags = socket.NI_NUMERICHOST | socket.NI_NUMERICSERV

    assert socket.getnameinfo(("192.0.2.1", 443), flags) == ("192.0.2.1", "443")
    assert network_refusals == []


def test_loopback_still_connects(network_refusals):
    with socket.create_server(("127.0.0.1", 0)) as server:
        with socket.create_connection(server.getsockname()):
            server.accept()[0].close()

    assert network_refusals == []


@pytest.mark.network
def test_a_test_marked_network_is_let_through(network_refusals):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        # A UDP connect sends nothing, so the kernel's answer does not matter.
        sock.connect_ex(("192.0.2.1", 9))

    assert network_refusals == []


def test_a_wider_fixture_fails_its_test_and_an_import_the_run(tmp_path):
    (tmp_path / "conftest.py").write_text(CONFTEST_LEAKS)
    (tmp_path / "test_leaks.py").write_text(LEAKS)

    result = _pytest(
        tmp_path, "-p", "network_guard", "-o", f"pythonpath={SUPPORT}", "test_leaks.py"
    )

    assert result.returncode == pytest.ExitCode.TESTS_FAILED, result.stdout
    assert (
        "test_leaks.py::test_with_a_module_fixture was refused network beyond loopback:"
        " ['lookup of example.net']"
    ) in result.stdout
    assert "ERROR test_leaks.py::test_with_a_module_fixture" in result.stdout
    assert "2 passed, 1 error" in result.stdout
    assert "lookup of example.com (before any test)" in result.stdout
    assert "lookup of example.org (before any test)" in result.stdout


def test_a_fixture_whose_teardown_breaks_still_fails_its_test_for_refusals(tmp_path):
    (tmp_path / "test_breaks.py").write_text(BROKEN_TEARDOWNS)

    result = _pytest(
        tmp_path, "-p", "network_guard", "-o", f"pythonpath={SUPPORT}", "test_breaks.py"
    )

    assert result.returncode == pytest.ExitCode.TESTS_FAILED, result.stdout
    for test, own_error in (
        ("test_raises", "RuntimeError: teardown broke"),
        ("test_fails_quietly", "Failed: teardown failed"),
        ("test_skips", "Skipped: teardown skipped"),
    ):
        assert f"ERROR test_breaks.py::{test}" in result.stdout
        assert (
            f"test_breaks.py::{test} was refused network beyond loopback:"
            " ['lookup of example.com']"
        ) in result.stdout
        assert own_error in result.stdout
    assert "network refused outside any test" not in result.stdout
