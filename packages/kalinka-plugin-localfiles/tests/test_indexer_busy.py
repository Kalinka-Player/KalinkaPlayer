"""The indexer's busy flag, as the embedder in another process reads it."""

import multiprocessing
import os

from kalinka_plugin_localfiles.scan_control import IndexerBusy


def _hold_until_released(busy, holding, release):
    with busy.hold():
        holding.set()
        release.wait(10)


def _die_holding(busy, holding):
    with busy.hold():
        holding.set()
        os._exit(1)


def test_another_process_sees_the_indexer_busy_while_it_holds():
    busy = IndexerBusy()
    holding, release = multiprocessing.Event(), multiprocessing.Event()
    holder = multiprocessing.Process(
        target=_hold_until_released, args=(busy, holding, release)
    )
    holder.start()
    try:
        assert holding.wait(10)
        assert busy.is_held()
        release.set()
        holder.join(10)
        assert not busy.is_held()
    finally:
        release.set()
        holder.join(10)


def test_a_holder_that_dies_holding_stops_counting_before_it_is_reaped():
    busy = IndexerBusy()
    holding = multiprocessing.Event()
    holder = multiprocessing.Process(target=_die_holding, args=(busy, holding))
    holder.start()
    assert holding.wait(10)
    os.waitid(os.P_PID, holder.pid, os.WEXITED | os.WNOWAIT)

    assert not busy.is_held()
    holder.join(10)
    assert not busy.is_held()


def test_the_outermost_hold_decides():
    busy = IndexerBusy()
    with busy.hold():
        with busy.hold():
            pass
        assert busy.is_held()
    assert not busy.is_held()
