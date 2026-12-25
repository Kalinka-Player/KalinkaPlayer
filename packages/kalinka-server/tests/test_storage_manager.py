"""The volumes the storage manager lists, and the mounts it asks for."""

import asyncio
import json
import logging

import pytest
from kalinka_plugin_sdk.mounts import list_mounts
from kalinka_plugin_sdk.storage import (
    LocationStatus,
    StorageLocation,
    VolumeKind,
    VolumeState,
)

from kalinka_server.config_model import DiskMount, NfsMount, StorageConfig
from kalinka_server.storage import requests as requests_mod
from kalinka_server.storage.manager import Adopter, StorageManager
from kalinka_server.storage.requests import MountRequests
from kalinka_server.storage.share_retries import BUSY_WAIT_S

MOUNTINFO = "\n".join(
    [
        "1 0 179:2 / / rw - ext4 /dev/mmcblk0p2 rw",
        "50 1 8:1 / /media/kalinka/3A1F-9C2B ro,nosuid - vfat /dev/sda1 ro",
        "51 1 8:17 / /mnt/archive ro - ext4 /dev/sdb1 ro",
        "52 1 0:60 / /media/kalinka/rec_nas ro - nfs4 nas.local:/export/music ro",
        "53 1 8:17 /films /mnt/films ro - ext4 /dev/sdb1 ro",
        "54 1 0:70 / /run/media/me/scratch rw - tmpfs tmpfs rw",
    ]
)


def _udev(tmp_path):
    data = tmp_path / "udev"
    data.mkdir()
    (data / "b8:1").write_text(
        "E:ID_FS_LABEL=SANDISK\nE:ID_FS_UUID=3A1F-9C2B\nE:ID_FS_TYPE=vfat\n"
        "E:ID_FS_USAGE=filesystem\nE:ID_BUS=usb\nE:ID_VENDOR=SanDisk\n"
    )
    (data / "b8:17").write_text(
        "E:ID_FS_LABEL=Archive\nE:ID_FS_UUID=aaaa-bbbb\nE:ID_FS_TYPE=ext4\n"
        "E:ID_FS_USAGE=filesystem\nE:ID_BUS=ata\n"
    )
    (data / "b8:33").write_text(
        "E:ID_FS_LABEL=Spare\nE:ID_FS_UUID=1111-2222\nE:ID_FS_TYPE=ext4\n"
        "E:ID_FS_USAGE=filesystem\nE:ID_BUS=ata\n"
    )
    (data / "b8:49").write_text(
        "E:ID_FS_UUID=9999-0000\nE:ID_FS_TYPE=vfat\nE:ID_FS_USAGE=filesystem\nE:ID_BUS=usb\n"
    )
    return str(data)


class _Timer:
    def __init__(self, delay, callback):
        self.delay = delay
        self.callback = callback
        self.cancelled = False

    def cancel(self):
        self.cancelled = True


class _Timers:
    """The event loop's timers, run by hand."""

    def __init__(self):
        self.set: list[_Timer] = []

    def __call__(self, delay, callback):
        timer = _Timer(delay, callback)
        self.set.append(timer)
        return timer

    def waiting(self):
        return [timer.delay for timer in self.set if not timer.cancelled]

    def run(self):
        due, self.set = [timer for timer in self.set if not timer.cancelled], []
        for timer in due:
            timer.callback()


class _Box:
    def __init__(self, tmp_path, config=None, mountinfo=MOUNTINFO, adopters=()):
        self.config = config or StorageConfig(
            mounts=[
                NfsMount(id="rec_nas", label="nas/music", host="nas.local", export="/export/music"),
                DiskMount(id="rec_disk", label="Spare", fs_uuid="1111-2222"),
            ]
        )
        self.events = []
        self.media = tmp_path / "music"
        self.media.mkdir()
        self.requests_dir = tmp_path / "requests"
        self.requests_dir.mkdir()
        #: Where the requests answered go, as the helper takes them away.
        self.taken_dir = tmp_path / "taken"
        self.taken_dir.mkdir()
        self.results_dir = tmp_path / "results"
        self.results_dir.mkdir()
        self.marker = tmp_path / "state" / "no-automount"
        self.remembered = tmp_path / "state" / "mount-when-present"
        self.mountinfo = mountinfo
        self.space = (31_000_000_000, 12_000_000_000)
        self.timers = _Timers()
        self.manager = StorageManager(
            config=lambda: self.config,
            media_dir=str(self.media),
            dispatch=self.events.append,
            adopters=lambda: adopters,
            requests=MountRequests(str(self.requests_dir), str(self.results_dir)),
            mountinfo=lambda: list_mounts(self.mountinfo),
            udev_data_dir=_udev(tmp_path),
            marker=str(self.marker),
            remembered=str(self.remembered),
            statvfs=lambda _p: self.space,
            fstab=str(tmp_path / "fstab"),
            sys_dev_block=str(tmp_path / "sysdev"),
            later=self.timers,
        )

    def _files(self, volume_id):
        """Every request for ``volume_id``, queued or taken, in the order asked."""
        found = [*self.requests_dir.glob(f"*.{volume_id}.json"), *self.taken_dir.glob(f"*.{volume_id}.json")]
        return sorted(found, key=lambda p: p.name)

    def asked(self, volume_id):
        """What was asked for ``volume_id``, in order."""
        return [json.loads(p.read_text())["action"] for p in self._files(volume_id)]

    def _latest(self, volume_id):
        return json.loads(self._files(volume_id)[-1].read_text())

    def request(self, volume_id):
        """The latest request for ``volume_id``, as the helper reads it."""
        asked = self._latest(volume_id)
        del asked["seq"]
        return asked

    def answer(self, volume_id, ok, error=None, at=None):
        """Answers the latest request for ``volume_id``, and takes it out of
        the queue, as the helper does."""
        import time

        latest = self._files(volume_id)[-1]
        (self.results_dir / f"{volume_id}.json").write_text(
            json.dumps(
                {"ok": ok, "error": error, "seq": json.loads(latest.read_text())["seq"], "at": at or time.time() + 1}
            )
        )
        if latest.parent == self.requests_dir:
            latest.replace(self.taken_dir / latest.name)


def test_volumes_are_the_music_folder_drives_and_mounts(tmp_path):
    box = _Box(tmp_path)

    volumes = box.manager.snapshot()

    assert [(v.id, v.kind, v.label, v.state) for v in volumes] == [
        ("internal", VolumeKind.INTERNAL, "Internal storage", VolumeState.MOUNTED),
        ("3A1F-9C2B", VolumeKind.REMOVABLE, "SANDISK", VolumeState.MOUNTED),
        ("aaaa-bbbb", VolumeKind.MOUNT, "Archive", VolumeState.MOUNTED),
        ("rec_nas", VolumeKind.MOUNT, "nas/music", VolumeState.MOUNTED),
        ("rec_disk", VolumeKind.MOUNT, "Spare", VolumeState.UNMOUNTED),
    ]
    stick = volumes[1]
    assert (stick.fs_type, stick.device, stick.bus, stick.size_bytes) == (
        "vfat", "/dev/sda1", "usb", 31_000_000_000,
    )


def test_a_bind_view_and_a_memory_filesystem_are_not_volumes(tmp_path):
    points = {v.mount_point for v in _Box(tmp_path).manager.snapshot()}

    assert "/mnt/films" not in points and "/run/media/me/scratch" not in points


def test_two_sticks_with_one_uuid_are_two_volumes(tmp_path):
    box = _Box(
        tmp_path,
        config=StorageConfig(),
        mountinfo="\n".join(
            [
                "1 0 179:2 / / rw - ext4 /dev/mmcblk0p2 rw",
                "60 1 8:49 / /run/media/me/9999-0000 rw - vfat /dev/sdd1 rw",
                "61 1 8:65 / /run/media/me/9999-00001 rw - vfat /dev/sde1 rw",
                "62 1 8:49 / /mnt/again rw - vfat /dev/sdd1 rw",
            ]
        ),
    )
    (tmp_path / "udev" / "b8:65").write_text(
        "E:ID_FS_UUID=9999-0000\nE:ID_FS_TYPE=vfat\nE:ID_FS_USAGE=filesystem\nE:ID_BUS=usb\n"
    )

    drives = {v.id: v.mount_point for v in box.manager.snapshot() if v.kind != VolumeKind.INTERNAL}

    # The second is told apart by its device; the first, mounted twice, is one.
    assert drives == {
        "9999-0000": "/run/media/me/9999-0000",
        "9999-0000-sde1": "/run/media/me/9999-00001",
    }


def test_a_mount_waiting_on_the_helper_is_mounting(tmp_path):
    box = _Box(tmp_path)
    box.manager.mount("rec_disk")

    assert box.manager.snapshot()[-1].state == VolumeState.MOUNTING
    assert box.request("rec_disk") == {
        "id": "rec_disk", "action": "mount", "fstype": "disk",
        "source": "UUID=1111-2222", "options": ["ro"],
    }


def test_a_mount_the_helper_refused_is_failed_with_its_reason(tmp_path):
    box = _Box(tmp_path)
    box.manager.mount("rec_disk")
    box.answer("rec_disk", ok=False, error="no filesystem with UUID 1111-2222")

    volume = box.manager.snapshot()[-1]
    assert (volume.state, volume.error) == (VolumeState.FAILED, "no filesystem with UUID 1111-2222")


async def test_a_change_reaches_subscribers_then_clients_then_listeners(tmp_path):
    box = _Box(tmp_path)
    order = []
    box.manager.subscribe(lambda volumes: order.append(("subscriber", len(volumes))))

    async def listener():
        order.append(("listener", len(box.events)))

    box.manager.after_change(listener)

    await box.manager.refresh()
    await box.manager.refresh()

    assert order == [("subscriber", 5), ("listener", 1)]
    assert len(box.events) == 1 and len(box.events[0].volumes) == 5


class _Library:
    """A library holding the volume ``aaaa-bbbb``."""

    async def location_status(self, location: StorageLocation):
        return LocationStatus(holds=location.volume_id == "aaaa-bbbb")

    async def adopt_location(self, location):
        return None

    async def release_location(self, location):
        return None


async def test_a_library_says_what_it_holds_of_each_volume(tmp_path):
    box = _Box(tmp_path, adopters=[Adopter("localfiles", "My Library", _Library())])
    await box.manager.refresh()

    libraries = {v.id: v.library for v in box.manager.volumes()}
    assert libraries["aaaa-bbbb"].holds and not libraries["3A1F-9C2B"].holds
    assert libraries["rec_disk"] is None
    assert await box.manager.library_holding("/mnt/archive/Jazz") == "My Library"
    assert await box.manager.library_holding("/media/kalinka/3A1F-9C2B/Jazz") is None


async def test_each_volume_is_summed_up_for_clients(tmp_path):
    box = _Box(tmp_path)
    await box.manager.refresh()

    summaries = {v.id: v.summary for v in box.manager.volumes()}
    assert summaries["3A1F-9C2B"].startswith("USB drive")
    assert summaries["rec_disk"] == "Disk"


async def test_a_path_is_located_on_the_deepest_volume(tmp_path):
    box = _Box(tmp_path)
    await box.manager.refresh()

    located = box.manager.location_of("/media/kalinka/3A1F-9C2B/Jazz/Kind of Blue")

    assert (located.volume_id, located.subpath, located.label) == ("3A1F-9C2B", "Jazz/Kind of Blue", "SANDISK")
    assert box.manager.location_of("/etc/passwd") is None


@pytest.mark.parametrize("enabled", [False, True])
def test_the_automount_switch_is_left_where_the_helper_reads_it(tmp_path, enabled):
    box = _Box(tmp_path, config=StorageConfig(automount_usb=enabled))
    box.marker.parent.mkdir(parents=True)
    if enabled:
        box.marker.write_text("")

    box.manager._apply_automount()

    assert box.marker.exists() is not enabled


async def test_saved_mounts_are_mounted_at_start_only_with_their_switch_on(tmp_path):
    box = _Box(
        tmp_path,
        config=StorageConfig(
            mounts=[
                NfsMount(id="rec_nas", host="nas.local", export="/export/music"),
                DiskMount(id="rec_disk", fs_uuid="1111-2222", at_start=False),
            ]
        ),
    )

    await box.manager.start()
    await box.manager.stop()

    assert box.request("rec_nas")["options"] == ["ro", "soft", "timeo=100", "vers=4.2"]
    assert box.request("rec_nas")["fstype"] == "nfs4"
    assert list(box.requests_dir.glob("*.rec_disk.json")) == []


async def test_saving_a_mount_mounts_nothing_and_forgetting_one_unmounts_it(tmp_path):
    box = _Box(tmp_path, config=StorageConfig())
    await box.manager.start()
    await box.manager.stop()

    box.config = StorageConfig(mounts=[NfsMount(id="rec_nas", host="nas.local", export="/export/music")])
    await box.manager.config_changed()
    assert list(box.requests_dir.iterdir()) == []

    box.config = StorageConfig()
    await box.manager.config_changed()
    assert box.request("rec_nas") == {"id": "rec_nas", "action": "unmount", "eject": False}


async def test_a_mounted_share_set_to_mount_another_way_is_mounted_again(tmp_path):
    """rec_nas is mounted; its name and switch are no reason to touch it."""
    box = _Box(tmp_path)
    await box.manager.start()
    await box.manager.stop()
    asked = len(list(box.requests_dir.iterdir()))
    nas, disk = box.config.mounts

    box.config = StorageConfig(mounts=[nas.model_copy(update={"label": "Music", "at_start": False}), disk])
    await box.manager.config_changed()
    assert len(list(box.requests_dir.iterdir())) == asked

    box.config = StorageConfig(mounts=[nas.model_copy(update={"read_only": False}), disk])
    await box.manager.config_changed()
    unmount, mount = sorted(box.requests_dir.glob("*.rec_nas.json"))[-2:]
    assert json.loads(unmount.read_text())["action"] == "unmount"
    assert json.loads(mount.read_text())["options"][0] == "rw"


async def test_a_record_changed_while_not_mounted_is_left_unmounted(tmp_path):
    box = _Box(tmp_path)
    await box.manager.start()
    await box.manager.stop()
    nas, disk = box.config.mounts

    box.config = StorageConfig(mounts=[nas, disk.model_copy(update={"read_only": False})])
    await box.manager.config_changed()

    assert [json.loads(p.read_text())["action"] for p in box.requests_dir.glob("*.rec_disk.json")] == ["mount"]


AWAY = NfsMount(id="rec_away", label="Away", host="nas.local", export="/export/away")
AWAY_MOUNTED = "\n60 1 0:61 / /media/kalinka/rec_away ro - nfs4 nas.local:/export/away ro"
TIMED_OUT = "mount.nfs: Connection timed out"


async def _away_at_start(tmp_path, error=TIMED_OUT, mounts=(AWAY,)):
    """A box whose share's mount at start failed with ``error``."""
    box = _Box(tmp_path, config=StorageConfig(mounts=list(mounts)))
    await box.manager.start()
    box.answer("rec_away", ok=False, error=error)
    await box.manager.refresh()
    return box


async def _tried(box, error=TIMED_OUT):
    """Lets the waiting try go out, and answers it with ``error``."""
    box.timers.run()
    await box.manager.refresh()
    box.answer("rec_away", ok=False, error=error)
    await box.manager.refresh()


async def test_a_successful_retry_ends_the_startup_mount_attempts(tmp_path):
    box = await _away_at_start(tmp_path)
    first = box.request("rec_away")

    assert box.timers.waiting() == [30.0]
    away = box.manager.volume("rec_away")
    assert (away.state, away.error) == (VolumeState.FAILED, TIMED_OUT)

    box.timers.run()
    await box.manager.refresh()
    assert box.asked("rec_away") == ["mount", "mount"] and box.request("rec_away") == first
    assert box.manager.volume("rec_away").state == VolumeState.MOUNTING

    box.mountinfo += AWAY_MOUNTED
    box.answer("rec_away", ok=True)
    await box.manager.refresh()

    assert box.manager.volume("rec_away").state == VolumeState.MOUNTED
    assert box.timers.waiting() == []
    await box.manager.stop()


async def test_an_offline_share_stops_after_four_retries_and_can_be_mounted_by_hand(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="share_retries")
    box = await _away_at_start(tmp_path)

    for delay in (30, 60, 120, 300):
        assert box.timers.waiting() == [delay]
        await _tried(box)

    await box.manager.refresh()
    assert box.timers.waiting() == []
    assert box.asked("rec_away") == ["mount"] * 5
    away = box.manager.volume("rec_away")
    assert (away.state, away.error) == (VolumeState.FAILED, TIMED_OUT)
    said = [r.getMessage() for r in caplog.records if r.name == "share_retries"]
    assert said[0] == f"nas.local:/export/away did not mount: {TIMED_OUT}; trying again in 30 s"
    assert len([line for line in said if "trying again" in line]) == 4

    assert box.manager.mount("rec_away")
    assert box.asked("rec_away") == ["mount"] * 6
    box.answer("rec_away", ok=False, error=TIMED_OUT)
    await box.manager.refresh()
    assert box.timers.waiting() == []
    await box.manager.stop()


@pytest.mark.parametrize(
    "said",
    [
        "mount.nfs: Connection refused",
        "mount.nfs4: No route to host",
        "mount.nfs: Network is unreachable",
        "mount.nfs: Failed to resolve server nas.local: Name or service not known",
        "mount.nfs: Resource temporarily unavailable",
        "media-kalinka-rec_away.mount: Mounting timed out. Terminating.",
    ],
)
async def test_a_share_whose_server_was_not_there_is_asked_for_again(tmp_path, said):
    box = await _away_at_start(tmp_path, error=said)

    assert box.timers.waiting() == [30.0]
    await box.manager.stop()


async def test_a_share_the_helper_never_answered_for_is_asked_for_again(tmp_path, monkeypatch):
    box = _Box(tmp_path, config=StorageConfig(mounts=[AWAY]))
    await box.manager.start()
    monkeypatch.setattr(requests_mod, "ANSWER_TIMEOUT_S", 0.0)

    await box.manager.refresh()

    assert box.manager.volume("rec_away").error == requests_mod.UNANSWERED
    assert box.timers.waiting() == [30.0]
    await box.manager.stop()


@pytest.mark.parametrize(
    "said",
    [
        "mount.nfs4: access denied by server while mounting nas.local:/export/away",
        "mount.nfs4: mounting nas.local:/export/away failed, reason given by server: No such file or directory",
        "mount.nfs4: Protocol not supported",
    ],
)
async def test_a_share_refused_for_another_reason_is_not_asked_for_again(tmp_path, said):
    box = await _away_at_start(tmp_path, error=said)

    assert box.timers.waiting() == []
    away = box.manager.volume("rec_away")
    assert (away.state, away.error) == (VolumeState.FAILED, said)
    assert box.asked("rec_away") == ["mount"]
    await box.manager.stop()


async def _forget(box):
    box.config = StorageConfig()
    await box.manager.config_changed()


async def _switch_off(box):
    box.config = StorageConfig(mounts=[AWAY.model_copy(update={"at_start": False})])
    await box.manager.config_changed()


async def _clear_host(box):
    box.config = StorageConfig(mounts=[AWAY.model_copy(update={"host": ""})])
    await box.manager.config_changed()


async def _mount_by_hand(box):
    assert box.manager.mount("rec_away")


async def _unmount_by_hand(box):
    assert box.manager.unmount("rec_away")


@pytest.mark.parametrize("act", [_forget, _switch_off, _clear_host, _mount_by_hand, _unmount_by_hand])
@pytest.mark.parametrize("try_out", [False, True], ids=["between tries", "while a try is out"])
async def test_forgetting_switching_off_or_acting_by_hand_ends_the_tries(tmp_path, act, try_out):
    box = await _away_at_start(tmp_path)
    if try_out:
        box.timers.run()
        await box.manager.refresh()

    await act(box)
    asked = box.asked("rec_away")
    box.answer("rec_away", ok=False, error=TIMED_OUT)
    await box.manager.refresh()
    box.timers.run()
    await box.manager.refresh()

    assert box.timers.waiting() == []
    assert box.asked("rec_away") == asked
    await box.manager.stop()


async def test_a_share_that_turns_up_mounted_between_tries_is_asked_for_no_more(tmp_path):
    box = await _away_at_start(tmp_path)

    box.mountinfo += AWAY_MOUNTED
    await box.manager.refresh()
    box.timers.run()

    assert box.timers.waiting() == []
    assert box.asked("rec_away") == ["mount"]
    await box.manager.stop()


async def test_a_try_waits_while_another_request_is_out(tmp_path):
    box = await _away_at_start(tmp_path, mounts=(AWAY, DiskMount(id="rec_disk", fs_uuid="1111-2222", at_start=False)))
    box.manager.mount("rec_disk")

    box.timers.run()
    box.timers.run()
    assert box.asked("rec_away") == ["mount"]
    assert box.timers.waiting() == [BUSY_WAIT_S]

    box.answer("rec_disk", ok=False, error="no filesystem with UUID 1111-2222")
    box.timers.run()
    await box.manager.refresh()
    assert box.asked("rec_away") == ["mount", "mount"]
    await box.manager.stop()


@pytest.mark.parametrize("blocked_by", ["another volume", "own queued request"])
async def test_a_blocked_retry_stops_after_one_helper_timeout(tmp_path, monkeypatch, blocked_by):
    loop = asyncio.get_running_loop()
    now = loop.time()
    monkeypatch.setattr(loop, "time", lambda: now)
    helper_timeout = requests_mod.ANSWER_TIMEOUT_S
    if blocked_by == "another volume":
        disk = DiskMount(id="rec_disk", fs_uuid="1111-2222", at_start=False)
        box = await _away_at_start(tmp_path, mounts=(AWAY, disk))
        box.manager.mount("rec_disk")
    else:
        box = _Box(tmp_path, config=StorageConfig(mounts=[AWAY]))
        await box.manager.start()
        monkeypatch.setattr(requests_mod, "ANSWER_TIMEOUT_S", 0.0)
        await box.manager.refresh()

    assert box.timers.waiting() == [30.0]
    now += 30
    box.timers.run()
    assert box.timers.waiting() == [BUSY_WAIT_S]
    now += helper_timeout
    box.timers.run()
    await box.manager.refresh()
    assert box.timers.waiting() == []
    assert box.asked("rec_away") == ["mount"]

    box.answer("rec_away" if blocked_by == "own queued request" else "rec_disk", ok=False, error=TIMED_OUT)
    await box.manager.refresh()
    assert box.timers.waiting() == []
    await box.manager.stop()


@pytest.mark.parametrize(
    "said, waiting",
    [(TIMED_OUT, [60.0]), ("mount.nfs4: access denied by server while mounting nas.local:/export/away", [])],
    ids=["did not answer", "refused"],
)
async def test_a_try_waits_for_the_helper_to_take_the_shares_last_request(tmp_path, monkeypatch, said, waiting):
    """The helper is not running, so the request at start timed out unanswered.
    Its answer once the helper is back is a try in itself, and the row shows it."""
    box = _Box(tmp_path, config=StorageConfig(mounts=[AWAY]))
    await box.manager.start()
    monkeypatch.setattr(requests_mod, "ANSWER_TIMEOUT_S", 0.0)
    await box.manager.refresh()

    box.timers.run()
    box.timers.run()
    assert box.asked("rec_away") == ["mount"]
    assert box.timers.waiting() == [BUSY_WAIT_S]

    shown = asyncio.Event()
    box.manager.subscribe(
        lambda volumes: shown.set()
        if any((v.id, v.state, v.error) == ("rec_away", VolumeState.FAILED, said) for v in volumes)
        else None
    )
    box.answer("rec_away", ok=False, error=said)
    box.timers.run()
    await asyncio.wait_for(shown.wait(), 5)

    assert box.asked("rec_away") == ["mount"]
    assert box.timers.waiting() == waiting
    await box.manager.stop()


async def test_the_drives_kept_with_their_switch_on_are_left_where_the_helper_reads_them(tmp_path):
    """Only a record named after its UUID: the helper mounts a drive there."""
    box = _Box(
        tmp_path,
        config=StorageConfig(
            automount_usb=False,
            mounts=[
                DiskMount(id="9999-0000", fs_uuid="9999-0000", usb=True),
                DiskMount(id="AB12-CD34", fs_uuid="AB12-CD34", usb=True, read_only=False),
                DiskMount(id="5555-6666", fs_uuid="5555-6666", usb=True, at_start=False),
                DiskMount(id="rec_disk", fs_uuid="1111-2222"),
                NfsMount(id="rec_nas", host="nas.local", export="/export/music"),
            ],
        ),
    )

    await box.manager.config_changed()
    assert box.remembered.read_text() == "9999-0000\nAB12-CD34 rw\n"

    box.config = StorageConfig(automount_usb=False)
    await box.manager.config_changed()
    assert box.remembered.read_text() == ""


async def test_only_what_kalinka_mounted_can_be_ejected(tmp_path):
    box = _Box(tmp_path)
    await box.manager.refresh()

    assert box.manager.eject("3A1F-9C2B")
    assert box.request("3A1F-9C2B")["eject"] is True
    assert not box.manager.eject("internal")
    assert not box.manager.eject("aaaa-bbbb")
    assert not box.manager.eject("nope")


async def test_a_kept_usb_drive_is_ejected_off_its_bus_and_a_disk_only_unmounted(tmp_path):
    box = _Box(
        tmp_path,
        config=StorageConfig(
            mounts=[
                DiskMount(id="3A1F-9C2B", fs_uuid="3A1F-9C2B", usb=True),
                DiskMount(id="rec_disk", fs_uuid="1111-2222"),
            ]
        ),
        mountinfo=MOUNTINFO + "\n60 1 8:33 / /media/kalinka/rec_disk ro - ext4 /dev/sdc1 ro",
    )
    await box.manager.refresh()

    assert box.manager.eject("3A1F-9C2B") and box.manager.eject("rec_disk")

    assert box.request("3A1F-9C2B")["eject"] is True
    assert box.request("rec_disk")["eject"] is False


async def test_a_kept_disk_in_a_usb_enclosure_is_ejected_off_its_bus(tmp_path):
    """udev says ata for it, as for a disk built in."""
    box = _Box(
        tmp_path,
        config=StorageConfig(mounts=[DiskMount(id="1111-2222", fs_uuid="1111-2222", usb=True)]),
        mountinfo=MOUNTINFO + "\n60 1 8:33 / /media/kalinka/1111-2222 ro - ext4 /dev/sdc1 ro",
    )
    enclosure = tmp_path / "sys/devices/pci0/usb2/2-1/block/sdc/sdc1"
    enclosure.mkdir(parents=True)
    (tmp_path / "sysdev").mkdir()
    (tmp_path / "sysdev" / "8:33").symlink_to(enclosure)
    await box.manager.refresh()

    assert box.manager.eject("1111-2222")

    assert box.request("1111-2222")["eject"] is True


async def test_unmounting_leaves_the_disk_powered(tmp_path):
    box = _Box(tmp_path)
    await box.manager.refresh()

    assert box.manager.unmount("3A1F-9C2B")
    assert box.request("3A1F-9C2B") == {"id": "3A1F-9C2B", "action": "unmount", "eject": False}
    assert not box.manager.unmount("aaaa-bbbb") and not box.manager.unmount("internal")


def test_filesystems_nothing_mounted_are_offered_with_their_size(tmp_path):
    box = _Box(tmp_path)
    (tmp_path / "sysdev" / "8:33").mkdir(parents=True)
    (tmp_path / "sysdev" / "8:33" / "size").write_text("1953525168\n")

    (spare,) = box.manager.unmounted_filesystems()

    assert (spare.uuid, spare.label, spare.usb, spare.size_bytes) == ("1111-2222", "Spare", False, 1_000_204_886_016)


def test_with_automount_off_a_usb_drive_is_offered_too(tmp_path):
    box = _Box(tmp_path)
    box.config = box.config.model_copy(update={"automount_usb": False})

    offered = [(fs.uuid, fs.usb) for fs in box.manager.unmounted_filesystems()]

    assert offered == [("1111-2222", False), ("9999-0000", True)]


def test_a_disk_in_a_usb_enclosure_is_a_usb_drive(tmp_path):
    """udev says ata for it; the rule that mounts drives goes by the bus."""
    box = _Box(tmp_path)
    box.config = box.config.model_copy(update={"automount_usb": False})
    enclosure = tmp_path / "sys/devices/pci0/usb2/2-1/block/sdc/sdc1"
    enclosure.mkdir(parents=True)
    (tmp_path / "sysdev").mkdir()
    (tmp_path / "sysdev" / "8:33").symlink_to(enclosure)

    offered = {fs.uuid: fs.usb for fs in box.manager.unmounted_filesystems()}

    assert offered["1111-2222"] is True


def test_a_filesystem_kalinka_mounted_is_not_offered_again(tmp_path):
    box = _Box(tmp_path, mountinfo=MOUNTINFO + "\n60 1 8:33 / /media/kalinka/rec_disk ro - ext4 /dev/sdc1 ro")

    assert box.manager.unmounted_filesystems() == []


def test_the_disk_picker_leaves_out_what_fstab_places(tmp_path):
    box = _Box(tmp_path)
    (tmp_path / "fstab").write_text('UUID="1111-2222" /srv/spare ext4 noauto 0 0\n')

    assert box.manager.unmounted_filesystems() == []


def test_the_disk_picker_leaves_out_the_disk_the_system_uses(tmp_path):
    """Spare (8:33) shares a disk with Archive, which the system mounted."""
    box = _Box(tmp_path)
    disk = tmp_path / "sys/block/sdb"
    links = tmp_path / "sysdev"
    links.mkdir()
    for numbers, part in (("8:17", "sdb1"), ("8:33", "sdb3")):
        (disk / part).mkdir(parents=True)
        (disk / part / "partition").write_text("1")
        (links / numbers).symlink_to(disk / part)

    assert box.manager.unmounted_filesystems() == []


async def test_a_clone_mounted_elsewhere_first_leaves_kalinka_its_id(tmp_path):
    """The desktop mounted a clone of SANDISK before Kalinka mounted it."""
    clone = "40 1 8:65 / /media/me/SANDISK ro - vfat /dev/sde1 ro"
    box = _Box(tmp_path, mountinfo=clone + "\n" + MOUNTINFO)
    (tmp_path / "udev" / "b8:65").write_text(
        "E:ID_FS_LABEL=SANDISK\nE:ID_FS_UUID=3A1F-9C2B\nE:ID_FS_TYPE=vfat\nE:ID_FS_USAGE=filesystem\nE:ID_BUS=usb\n"
    )

    await box.manager.refresh()

    ours = box.manager.volume("3A1F-9C2B")
    assert ours.mount_point == "/media/kalinka/3A1F-9C2B"
    assert box.manager.volume("3A1F-9C2B-sde1").mount_point == "/media/me/SANDISK"
    assert box.manager.eject("3A1F-9C2B")


async def test_free_space_moving_is_no_news(tmp_path):
    box = _Box(tmp_path)
    await box.manager.refresh()
    box.space = (31_000_000_000, 11_000_000_000)

    await box.manager.refresh()

    assert len(box.events) == 1
    assert box.manager.volume("internal").free_bytes == 11_000_000_000


async def test_a_settings_change_reaches_the_listeners_with_no_volume_changed(tmp_path):
    """Switching Drives off changes no volume, but what the server offers."""
    box = _Box(tmp_path, config=StorageConfig())
    await box.manager.refresh()
    told = []

    async def listener():
        told.append(True)

    box.manager.after_change(listener)
    await box.manager.config_changed()

    assert told == [True] and len(box.events) == 1


async def test_a_settings_change_that_moves_a_volume_tells_the_listeners_once(tmp_path):
    box = _Box(tmp_path, config=StorageConfig())
    told = []

    async def listener():
        told.append(True)

    box.manager.after_change(listener)
    await box.manager.config_changed()

    assert told == [True]


def test_exports_from_one_nfs_filesystem_have_distinct_mounts(tmp_path):
    table = MOUNTINFO + "\n55 1 0:60 /export/jazz /media/kalinka/nfs-123456789abc ro - nfs4 nas.local:/export/jazz ro"
    exports = [v for v in _Box(tmp_path, mountinfo=table).manager.snapshot() if v.fs_type == "nfs4"]
    assert {v.id for v in exports} == {"rec_nas", "nfs-123456789abc"}
