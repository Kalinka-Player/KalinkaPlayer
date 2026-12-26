"""Runs the checks that apply to a stage, against the box that stage is about."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

import pytest

from queue_events import QueueEvents
from report import FAILED, PASSED, SKIPPED, Result, load_results, save_results, updated
from sound import SoundCard
from streamer import Streamer
from subject import Subject
from trains import version_key

logger = logging.getLogger(__name__)

#: Files pytest leaves alone unless told of them, as they need a box.
_CHECKS = Path(__file__).resolve().parent / "checks"
_CHECK_FILES = "python_files=check_*.py"


class StagePlugin:
    """Selects the stage's checks, hands them their subject and keeps how each one went."""

    def __init__(self, subject: Subject) -> None:
        self._subject = subject
        self.results: list[Result] = []

    def pytest_configure(self, config: pytest.Config) -> None:
        for marker in ("item(id, title): the item of PROTOCOL.md this checks",
                       "stages(*names): the stages it applies to, every one without it",
                       "since(version): the server version that brought what it checks"):
            config.addinivalue_line("markers", marker)

    @pytest.fixture(scope="session")
    def subject(self) -> Subject:
        return self._subject

    @pytest.fixture(scope="session")
    def streamer(self) -> Streamer:
        return self._subject.streamer

    @pytest.fixture
    def sound(self) -> SoundCard:
        if self._subject.sound is None:
            pytest.skip("nothing records this box's sound card: listen instead")
        return self._subject.sound

    @pytest.fixture
    def queue(self, streamer: Streamer):
        """An empty queue with every mode off, and the socket the app drives it over."""
        streamer.put("/queue/clear")
        streamer.put("/queue/mode", params={"shuffle": False, "repeat_single": False, "repeat_all": False})
        with QueueEvents(streamer.base_url) as events:
            yield events
        streamer.put("/queue/clear")

    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, config: pytest.Config, items: list[pytest.Item]) -> None:
        server = version_key(self._subject.server_version)

        def applies(item: pytest.Item) -> bool:
            stages = item.get_closest_marker("stages")
            since = item.get_closest_marker("since")
            return ((stages is None or self._subject.stage in stages.args)
                    and (since is None or version_key(since.args[0]) <= server))

        left_out = [item for item in items if not applies(item)]
        items[:] = [item for item in items if applies(item)]
        config.hook.pytest_deselected(items=left_out)

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_makereport(self, item: pytest.Item, call: pytest.CallInfo):
        report = (yield).get_result()
        if report.when != "call" and report.outcome == PASSED:
            return
        detail = ""
        if report.outcome == FAILED:
            detail = report.longreprtext
        elif report.outcome == SKIPPED:
            detail = report.longrepr[2].removeprefix("Skipped: ")
        identity, title = item.get_closest_marker("item").args
        self.results.append(Result(identity, title, item.name, report.outcome, detail, round(call.duration, 1)))


def run_checks(subject: Subject, results: Path, only: Optional[str] = None) -> None:
    """Check the subject's box and keep the results in ``results``. With
    ``only``, just the checks pytest selects by it run, which may be none, and
    the others keep the result they had."""
    plugin = StagePlugin(subject)
    logger.info("checking the %s box", subject.stage)
    status = pytest.main(
        [str(_CHECKS), "-p", "no:cacheprovider", "-q", "--tb=short", "-o", _CHECK_FILES, *(("-k", only) if only else ())],
        plugins=[plugin],
    )
    nothing_to_do = only and status == pytest.ExitCode.NO_TESTS_COLLECTED
    if status not in (pytest.ExitCode.OK, pytest.ExitCode.TESTS_FAILED) and not nothing_to_do:
        raise RuntimeError(f"the checks of the {subject.stage} box did not run: {status!r}")
    earlier = load_results(results) if only and results.exists() else []
    save_results(results, updated(earlier, plugin.results))
