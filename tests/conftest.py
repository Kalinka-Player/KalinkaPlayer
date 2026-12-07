"""What the suites that start a server of their own share: a failing test's
report carries the server's log, and a SIGTERM still stops the server."""

from __future__ import annotations

import signal

import pytest

from server_instance import KalinkaInstance

_REPORTED = pytest.StashKey[KalinkaInstance]()


def pytest_configure(config: pytest.Config) -> None:
    # A bare SIGTERM has no default cleanup; make it unwind fixtures the same
    # way Ctrl-C does, so every server started is stopped.
    signal.signal(signal.SIGTERM, signal.default_int_handler)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    instance = item.config.stash.get(_REPORTED, None)
    if report.failed and instance is not None:
        report.sections.append(("kalinka server log (tail)", instance.log_tail()))


@pytest.fixture(scope="session")
def report_server_log(request):
    """Names the server whose log a failing test's report carries: the one
    named last."""

    def report(instance: KalinkaInstance) -> None:
        request.config.stash[_REPORTED] = instance

    return report
