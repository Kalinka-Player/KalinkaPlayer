"""Scan state as another process reads it: the indexer's busy flag, which
the embedder waits on, and the flags the server reads."""

import multiprocessing
import os

from kalinka_plugin_localfiles.scan_control import IndexerBusy, SharedFlag


def _hold_until_released(busy, holding, release):
    with busy.hold():
        holding.set()
        release.wait(10)


def _set_then_clear(flag, was_set, cleared, release):
    flag.set()
    was_set.set()
    release.wait(10)
    flag.clear()
    cleared.set()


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


def test_a_reused_process_id_is_not_the_holder():
    busy = IndexerBusy()
    with busy.hold():
        pid, started = busy._holder[:]
        busy._holder[:] = [pid, started + 1]
        assert not busy.is_held()


def test_a_flag_set_in_one_process_reads_set_in_another():
    flag = SharedFlag()
    was_set, cleared, release = (multiprocessing.Event() for _ in range(3))
    setter = multiprocessing.Process(
        target=_set_then_clear, args=(flag, was_set, cleared, release)
    )
    setter.start()
    try:
        assert was_set.wait(10) and flag.is_set()
        release.set()
        assert cleared.wait(10) and not flag.is_set()
    finally:
        release.set()
        setter.join(10)
