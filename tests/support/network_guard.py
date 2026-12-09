"""Keeps every unit suite on this machine. Each suite turns it on with
``-p network_guard`` and this directory on its pytest ``pythonpath``.

From the start of the run, before the first conftest is imported, a name
lookup, connection or datagram that could leave this machine is refused with
the error an offline machine gives. Only localhost and numeric addresses pass
a lookup: the machine's own name and those in /etc/hosts are refused too, as
the resolver may ask DNS for them. A UDP connect() beyond loopback is refused
though it sends nothing, as what it answers depends on this machine's routes.

The test it happened in, its wider-scoped fixtures included, fails at teardown
naming it and each refusal, even where the code under test swallowed the
error; a refusal outside any test fails the run. A musicbrainzngs request fails
the test at once through ``pytest.fail``, a BaseException the plugins'
``except Exception`` cannot swallow. Loopback servers, Unix sockets and binds
are untouched. A test that has to reach the network says so with
``pytest.mark.network``.
"""

import errno
import functools
import ipaddress
import socket

import pytest

try:
    import musicbrainzngs.musicbrainz as musicbrainz
except ImportError:
    musicbrainz = None


class _Run:
    """The test running now, and whether it may use the network."""

    test = "before any test"
    online = False


_network_refusals: list = []
_musicbrainz_refusals: list = []
_refused_outside_tests: list = []


def _address(host):
    """``host`` as an IP address, or None when it is a name."""
    try:
        address = ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        return None
    # Before 3.13, ::ffff:127.0.0.1 is not is_loopback.
    return getattr(address, "ipv4_mapped", None) or address


def _on_this_machine(host) -> bool:
    if host in (None, "", "localhost"):
        return True
    address = _address(host)
    return address is not None and (address.is_loopback or address.is_unspecified)


def _outside(sock, address) -> bool:
    inet = sock.family in (socket.AF_INET, socket.AF_INET6)
    return inet and not _Run.online and not _on_this_machine(address[0])


def _refuse(what):
    _network_refusals.append(what)
    raise OSError(errno.ENETUNREACH, "no network in tests")


def _refuse_lookup(name):
    _network_refusals.append(f"lookup of {name}")
    raise socket.gaierror(socket.EAI_NONAME, "no network in tests")


def _lookup(original):
    def lookup(host, *args, **kwargs):
        name = host.decode() if isinstance(host, bytes) else host
        # An address is looked up without asking a resolver.
        if _Run.online or _on_this_machine(name) or _address(name) is not None:
            return original(host, *args, **kwargs)
        _refuse_lookup(name)

    return lookup


def _gethostbyaddr(original):
    def gethostbyaddr(host):
        name = host.decode() if isinstance(host, bytes) else host
        if _Run.online or _on_this_machine(name):
            return original(host)
        _refuse_lookup(name)

    return gethostbyaddr


def _getnameinfo(original):
    def getnameinfo(sockaddr, flags):
        host = sockaddr[0]
        if flags & socket.NI_NUMERICHOST or _Run.online or _on_this_machine(host):
            return original(sockaddr, flags)
        if flags & socket.NI_NAMEREQD:
            _refuse_lookup(host)
        _network_refusals.append(f"lookup of {host}")
        return original(sockaddr, flags | socket.NI_NUMERICHOST)

    return getnameinfo


def _connect(original):
    def connect(sock, address):
        if _outside(sock, address):
            _refuse(f"connection to {address}")
        return original(sock, address)

    return connect


def _connect_ex(original):
    def connect_ex(sock, address):
        if _outside(sock, address):
            _network_refusals.append(f"connection to {address}")
            return errno.ENETUNREACH
        return original(sock, address)

    return connect_ex


def _sendto(original):
    def sendto(sock, data, *rest):
        if _outside(sock, rest[-1]):
            _refuse(f"datagram to {rest[-1]}")
        return original(sock, data, *rest)

    return sendto


def _sendmsg(original):
    # sendmsg(buffers, ancdata, flags, address): a connected socket has no address.
    def sendmsg(sock, buffers, *rest):
        if len(rest) > 2 and rest[2] is not None and _outside(sock, rest[2]):
            _refuse(f"datagram to {rest[2]}")
        return original(sock, buffers, *rest)

    return sendmsg


def _musicbrainz_request(original):
    def request(path, method="GET", *rest, **kwargs):
        if _Run.online:
            return original(path, method, *rest, **kwargs)
        what = f"{method} {path} {kwargs.get('args') or ''}"
        _musicbrainz_refusals.append(what.rstrip())
        pytest.fail(
            f"{_Run.test} sent an unpatched MusicBrainz request:"
            f" {_musicbrainz_refusals[-1]}"
        )

    return request


def _guard(config, owner, name, guarded):
    original = getattr(owner, name)
    setattr(owner, name, guarded(original))
    config.add_cleanup(functools.partial(setattr, owner, name, original))


@pytest.hookimpl(tryfirst=True)
def pytest_load_initial_conftests(early_config):
    """Guards ahead of the initial conftests, which pytest imports before
    ``pytest_configure``."""
    early_config.addinivalue_line(
        "markers", "network: reaches the network on purpose, past the network guard"
    )
    for name in ("getaddrinfo", "gethostbyname", "gethostbyname_ex"):
        _guard(early_config, socket, name, _lookup)
    _guard(early_config, socket, "gethostbyaddr", _gethostbyaddr)
    _guard(early_config, socket, "getnameinfo", _getnameinfo)
    _guard(early_config, socket.socket, "connect", _connect)
    _guard(early_config, socket.socket, "connect_ex", _connect_ex)
    _guard(early_config, socket.socket, "sendto", _sendto)
    _guard(early_config, socket.socket, "sendmsg", _sendmsg)
    if musicbrainz is not None:
        # Ahead of the user-agent and login checks, whose UsageError plugins swallow.
        _guard(early_config, musicbrainz, "_mb_request", _musicbrainz_request)


def _take(refusals) -> list:
    """Empties ``refusals`` into the list returned, leaving any a background
    thread appends meanwhile for whoever takes them next."""
    taken = refusals[:]
    del refusals[: len(taken)]
    return taken


def _sweep():
    """Moves refusals no test's teardown took, made at import or between
    tests, into the run's own list."""
    for refusals in (_network_refusals, _musicbrainz_refusals):
        _refused_outside_tests.extend(
            f"{what} ({_Run.test})" for what in _take(refusals)
        )


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item):
    _sweep()
    _Run.test = item.nodeid
    _Run.online = item.get_closest_marker("network") is not None
    try:
        return (yield)
    finally:
        _Run.test = f"after {item.nodeid}"
        _Run.online = False


def _fail_for_refusals(item):
    failures = [
        f"{item.nodeid} {doing}: {refused}"
        for doing, refused in (
            ("was refused network beyond loopback", _take(_network_refusals)),
            ("sent unpatched MusicBrainz requests", _take(_musicbrainz_refusals)),
        )
        if refused
    ]
    if failures:
        pytest.fail("; ".join(failures))


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item):
    """Runs after every fixture of the test is torn down, also when its setup
    failed or skipped, and fails it for what it was refused."""
    try:
        result = yield
    except (Exception, pytest.fail.Exception, pytest.skip.Exception):
        # Raised here, the refusals chain onto the fixture's own error and pytest
        # reports both; an interrupt passes untouched, leaving them to the sweep.
        _fail_for_refusals(item)
        raise
    _fail_for_refusals(item)
    return result


@pytest.fixture
def network_refusals():
    """What the running test has been refused beyond loopback so far; a test
    of the guard clears it once it has checked it."""
    return _network_refusals


@pytest.fixture
def musicbrainz_refusals():
    """The MusicBrainz requests the running test has sent unpatched so far,
    including one from a background task whose failure nobody awaited; a
    test of the guard clears it once it has checked it."""
    return _musicbrainz_refusals


def pytest_sessionfinish(session):
    _sweep()
    if _refused_outside_tests and session.exitstatus == pytest.ExitCode.OK:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_terminal_summary(terminalreporter):
    if _refused_outside_tests:
        terminalreporter.section("network refused outside any test")
        for refusal in _refused_outside_tests:
            terminalreporter.write_line(refusal)
