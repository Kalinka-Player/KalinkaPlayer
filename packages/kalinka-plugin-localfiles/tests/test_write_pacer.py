"""A scan writes what it has read in batches sized by how long one takes."""

from kalinka_plugin_localfiles.indexer.write_pacer import WritePacer


class _Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def _read(pacer, files):
    """Whether the batch fell due on the last of ``files``, and not before."""
    due = [pacer.queued() for _ in range(files)]
    return due[-1] and not any(due[:-1])


def test_a_batch_is_due_once_it_is_full():
    pacer = WritePacer(first=4, clock=_Clock())
    assert _read(pacer, 4)


def test_a_quick_write_doubles_the_next_batch():
    pacer = WritePacer(first=4, clock=_Clock())
    _read(pacer, 4)
    pacer.written(0.01)
    assert pacer.size == 8 and _read(pacer, 8)


def test_a_slow_write_halves_the_next_batch():
    """On a card that writes slowly, the lock is held as briefly as on a
    fast disk."""
    pacer = WritePacer(first=8, clock=_Clock())
    _read(pacer, 8)
    pacer.written(2.0)
    assert pacer.size == 4


def test_a_write_near_the_target_keeps_the_size():
    pacer = WritePacer(first=8, target_seconds=0.25, clock=_Clock())
    _read(pacer, 8)
    pacer.written(0.3)
    assert pacer.size == 8


def test_the_size_stays_between_one_and_the_most():
    pacer = WritePacer(first=2, most=4, clock=_Clock())
    for _ in range(5):
        pacer.written(0.0)
    assert pacer.size == 4
    for _ in range(5):
        pacer.written(10.0)
    assert pacer.size == 1


def test_a_file_read_long_enough_ago_is_written_however_few_wait():
    """Tracks reach the library while the rest of it is still read."""
    clock = _Clock()
    pacer = WritePacer(first=100, longest_wait=1.0, clock=clock)
    assert not pacer.queued()
    clock.now = 0.5
    assert not pacer.queued()
    clock.now = 1.0
    assert pacer.waiting_too_long()


def test_nothing_read_is_never_due():
    clock = _Clock()
    pacer = WritePacer(clock=clock)
    clock.now = 100.0
    assert not pacer.waiting_too_long()
