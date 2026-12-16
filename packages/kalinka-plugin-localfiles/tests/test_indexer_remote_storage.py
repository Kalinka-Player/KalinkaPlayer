#!/usr/bin/env python3
"""Indexing a library the indexer cannot reach through the filesystem.

The storage here is an in-memory one behind a scheme of its own, so nothing
in the module has ever heard of it. That is the point: what these tests prove
is that the indexer no longer knows where files live. Everything it does with
one — walk to it, measure it, read its tags, find the cue sheet and the
sleeve beside it, recognise it after a rename, serve it — has to work through
storage that is not the local filesystem and is not SMB either.

Change notification is deliberately absent, because most protocols cannot do
it and the library has to be correct without it.
"""

import io
import itertools
import logging
import time
from dataclasses import dataclass
from typing import BinaryIO, Optional

import numpy as np
import pytest
import pytest_asyncio
import soundfile as sf
from mutagen.flac import FLAC, Picture
from PIL import Image

from kalinka_plugin_localfiles.config_model import LocalFilesConfig
from kalinka_plugin_localfiles.db_schema import init_db
from kalinka_plugin_localfiles.indexer.indexer import (
    TAG_READ_AHEAD_BYTES,
    SPOT_CHECKED_FOLDERS,
    FileIndexer,
)
from kalinka_plugin_localfiles.indexer.indexer_db import AsyncIndexerDb
from kalinka_plugin_localfiles.indexer.source_retries import SourceRetries
from kalinka_plugin_localfiles.localfiles import LocalFilesInputModule
from kalinka_plugin_localfiles.input_module_db import LocalFilesInputModuleDb
from kalinka_plugin_localfiles.storage import (
    DirEntry,
    FileIdentity,
    FileStat,
    FileStorage,
    RootStatus,
    StorageResolver,
    is_within,
    scheme_of,
)

SCHEME = "vault"
ROOT = f"{SCHEME}://box/music"


@dataclass
class _Node:
    data: bytes
    mtime_ns: int
    inode: str


class VaultStorage(FileStorage):
    """An in-memory library reachable only through this object."""

    def __init__(self, spill_dir=None):
        super().__init__(spill_dir=spill_dir)
        self.nodes: dict[str, _Node] = {}
        self.available = True
        self.identify = True
        #: Whether listings carry each file's size and mtime, as a share's do.
        self.listing_measures = False
        self._inodes = itertools.count(1)
        self.trips: list[tuple[str, str]] = []
        #: ``read_ahead_bytes`` of each open, in order.
        self.opens: list[Optional[int]] = []
        #: ``(operation, path)`` pairs that fail as a share does mid-drop.
        self.failing: dict[tuple[str, str], OSError] = {}


    def add(self, path: str, data: bytes) -> str:
        self.nodes[path] = _Node(
            data=data, mtime_ns=time.time_ns(), inode=str(next(self._inodes))
        )
        return path

    def remove(self, path: str) -> None:
        del self.nodes[path]

    def rename(self, old: str, new: str) -> None:
        """A move that keeps the file's identity, as a real one does."""
        self.nodes[new] = self.nodes.pop(old)


    @property
    def scheme(self) -> str:
        return SCHEME

    def handles(self, path: str) -> bool:
        return scheme_of(path) == SCHEME

    def canonical(self, path: str) -> str:
        return path.rstrip("/")

    def contains(self, path: str, roots) -> bool:
        return any(is_within(path, root) for root in roots)

    def listdir(self, path: str) -> list[DirEntry]:
        self.trips.append(("listdir", path))
        self._require_online()
        self._fail_if_asked("listdir", path)
        prefix = path.rstrip("/") + "/"
        children: dict[str, bool] = {}
        for key in self.nodes:
            if not key.startswith(prefix):
                continue
            name, separator, _ = key[len(prefix):].partition("/")
            children[name] = bool(separator)
        if not children and path not in self._directories():
            raise FileNotFoundError(f"no such directory: {path}")
        return [
            self._entry(name, prefix + name, is_dir)
            for name, is_dir in sorted(children.items())
        ]

    def _entry(self, name: str, path: str, is_dir: bool) -> DirEntry:
        if is_dir or not self.listing_measures:
            return DirEntry(name=name, path=path, is_dir=is_dir)
        node = self.nodes[path]
        return DirEntry(
            name=name,
            path=path,
            is_dir=False,
            size=len(node.data),
            mtime_ns=node.mtime_ns,
        )

    def stat(self, path: str) -> FileStat:
        self.trips.append(("stat", path))
        self._require_online()
        self._fail_if_asked("stat", path)
        node = self.nodes.get(path)
        if node is None:
            if path in self._directories():
                return FileStat(size=0, mtime_ns=0, is_dir=True)
            raise FileNotFoundError(f"no such path: {path}")
        identity = (
            FileIdentity(device="vault", inode=node.inode)
            if self.identify
            else None
        )
        return FileStat(
            size=len(node.data),
            mtime_ns=node.mtime_ns,
            is_dir=False,
            identity=identity,
        )

    def open(self, path: str, *, read_ahead_bytes: Optional[int] = None) -> BinaryIO:
        self.trips.append(("open", path))
        self.opens.append(read_ahead_bytes)
        self._require_online()
        self._fail_if_asked("open", path)
        node = self.nodes.get(path)
        if node is None:
            raise FileNotFoundError(f"no such file: {path}")
        return io.BytesIO(node.data)

    def probe_root_blocking(self, root: str) -> RootStatus:
        self.trips.append(("probe", root))
        if not self.available:
            return self.unavailable(root, "the vault is offline")
        return RootStatus(
            root=root,
            available=True,
            reason="",
            fs_type=SCHEME,
            is_network=True,
            is_autofs=False,
            identity="vault box",
        )

    def local_path(self, path: str) -> Optional[str]:
        return None


    def _require_online(self) -> None:
        if not self.available:
            raise OSError("the vault is offline")

    def _fail_if_asked(self, operation: str, path: str) -> None:
        error = self.failing.get((operation, path))
        if error is not None:
            raise error

    def _directories(self) -> set[str]:
        dirs = {ROOT}
        for key in self.nodes:
            parts = key[len(ROOT) + 1:].split("/")[:-1]
            for depth in range(len(parts)):
                dirs.add("/".join([ROOT, *parts[: depth + 1]]))
        return dirs


def _flac(tmp_path, tags, cover=None) -> bytes:
    scratch = tmp_path / "scratch.flac"
    sf.write(str(scratch), np.zeros(4410, dtype="float32"), 44100, format="FLAC")
    audio = FLAC(str(scratch))
    for key, value in tags.items():
        audio[key] = value
    if cover is not None:
        picture = Picture()
        picture.type = 3
        picture.mime = "image/png"
        picture.data = cover
        audio.add_picture(picture)
    audio.save()
    data = scratch.read_bytes()
    scratch.unlink()
    return data


def _png(colour=(120, 30, 200), size=(1000, 1000)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, colour).save(buffer, format="PNG")
    return buffer.getvalue()


@pytest_asyncio.fixture
async def library(tmp_path):
    vault = VaultStorage(spill_dir=str(tmp_path / "spill"))
    config = LocalFilesConfig(
        music_folders=[ROOT],
        db_path=str(tmp_path / "localfiles.db"),
        artwork_path=str(tmp_path / "artwork"),
        quiescence_seconds=0,
    )
    await init_db(config.db_path)
    indexer = FileIndexer(
        config, AsyncIndexerDb(config), storage=StorageResolver([vault])
    )
    return indexer, vault, config


class TestScanning:
    @pytest.mark.asyncio
    async def test_the_library_is_indexed_from_its_tags(self, library, tmp_path):
        indexer, vault, _ = library
        vault.add(
            f"{ROOT}/Roxy Music/Avalon/01 More Than This.flac",
            _flac(tmp_path, {"title": "More Than This", "artist": "Roxy Music",
                             "album": "Avalon", "tracknumber": "1"}),
        )
        vault.add(
            f"{ROOT}/Roxy Music/Avalon/02 Avalon.flac",
            _flac(tmp_path, {"title": "Avalon", "artist": "Roxy Music",
                             "album": "Avalon", "tracknumber": "2"}),
        )

        await indexer.run_scan()

        tracks = await indexer.db_manager.get_all_tracks()
        assert sorted(t["title"] for t in tracks) == ["Avalon", "More Than This"]
        assert {t["file_path"] for t in tracks} == set(vault.nodes)

    @pytest.mark.asyncio
    async def test_the_walk_reaches_every_depth(self, library, tmp_path):
        indexer, vault, _ = library
        data = _flac(tmp_path, {"title": "Deep", "artist": "A", "album": "B"})
        vault.add(f"{ROOT}/a/b/c/d/deep.flac", data)
        vault.add(f"{ROOT}/shallow.flac", data)

        listed = await indexer._audio_files_by_folder([ROOT])
        await indexer.run_scan()

        assert len(listed[ROOT]) == 2
        assert len(await indexer.db_manager.get_all_tracks()) == 2

    @pytest.mark.asyncio
    async def test_the_library_is_walked_once_per_scan(self, library, tmp_path):
        """Every directory in the walk is a round trip, so walking once to
        count the work and again to do it would pay for the whole library
        twice — and the count is what the progress bar is made of."""
        indexer, vault, _ = library
        data = _flac(tmp_path, {"title": "T", "artist": "A", "album": "B"})
        for folder in ("Avalon", "Manifesto", "Siren"):
            vault.add(f"{ROOT}/{folder}/01 track.flac", data)

        walks = []
        walk = indexer._iter_audio_files
        indexer._iter_audio_files = (
            lambda folder, images=None: walks.append(folder) or walk(folder, images)
        )

        await indexer.run_scan()

        assert walks == [ROOT]
        progress = await indexer.db_manager.get_scan_progress()
        assert (progress["total"], progress["processed"]) == (3, 3)

    @pytest.mark.asyncio
    async def test_files_of_other_kinds_are_left_alone(self, library, tmp_path):
        indexer, vault, _ = library
        vault.add(f"{ROOT}/a.flac", _flac(tmp_path, {"title": "A"}))
        vault.add(f"{ROOT}/notes.txt", b"not music")
        vault.add(f"{ROOT}/cover.jpg", _png())

        await indexer.run_scan()

        assert len(await indexer.db_manager.get_all_tracks()) == 1

    @pytest.mark.asyncio
    async def test_an_offline_vault_is_not_a_purge(self, library, tmp_path):
        """The one behaviour a share must never lose: going away is not the
        same as being emptied."""
        indexer, vault, _ = library
        vault.add(f"{ROOT}/a.flac", _flac(tmp_path, {"title": "A"}))
        await indexer.run_scan()
        assert len(await indexer.db_manager.get_all_tracks()) == 1

        vault.available = False
        await indexer.run_scan()

        assert len(await indexer.db_manager.get_all_tracks()) == 1

    @pytest.mark.asyncio
    async def test_a_deleted_file_is_purged_while_the_vault_answers(
        self, library, tmp_path
    ):
        indexer, vault, _ = library
        vault.add(f"{ROOT}/a.flac", _flac(tmp_path, {"title": "A"}))
        vault.add(f"{ROOT}/b.flac", _flac(tmp_path, {"title": "B"}))
        await indexer.run_scan()

        vault.remove(f"{ROOT}/a.flac")
        await indexer.run_scan()

        titles = [t["title"] for t in await indexer.db_manager.get_all_tracks()]
        assert titles == ["B"]


def _audio_trips(vault, *operations):
    return sorted(
        path
        for operation, path in vault.trips
        if operation in operations and path.endswith(".flac")
    )


class TestARescanOfAnUnchangedLibrary:
    """The scheduled scan's usual case. Over a share every question is a
    round trip, so what the walk's listings already answered is not asked
    again, file by file."""

    @pytest.mark.asyncio
    async def test_files_listed_as_indexed_are_not_measured(self, library, tmp_path):
        indexer, vault, _ = library
        vault.listing_measures = True
        for n in (1, 2, 3):
            vault.add(f"{ROOT}/Avalon/0{n}.flac", _flac(tmp_path, {"title": f"T{n}"}))
        await indexer.run_scan()
        vault.trips.clear()

        await indexer.run_scan()

        assert _audio_trips(vault, "stat", "open") == []
        assert len(await indexer.db_manager.get_all_tracks()) == 3

    @pytest.mark.asyncio
    async def test_a_file_retagged_at_the_same_size_is_read_again(
        self, library, tmp_path
    ):
        """The size alone would miss it; the listed mtime does not."""
        indexer, vault, _ = library
        vault.listing_measures = True
        path = vault.add(f"{ROOT}/a.flac", _flac(tmp_path, {"title": "Avalon"}))
        await indexer.run_scan()

        retagged = _flac(tmp_path, {"title": "Avalan"})
        assert len(retagged) == len(vault.nodes[path].data)
        vault.nodes[path].data = retagged
        vault.nodes[path].mtime_ns += 5_000_000_000
        await indexer.run_scan()

        [track] = await indexer.db_manager.get_all_tracks()
        assert track["title"] == "Avalan"

    @pytest.mark.asyncio
    async def test_a_listing_of_names_alone_leaves_one_check_per_file(
        self, library, tmp_path
    ):
        """A local folder lists names only, so each file is measured by the
        per-file check — once, because the cleanup takes the walk's word
        that a listed file is there."""
        indexer, vault, _ = library
        paths = [
            vault.add(f"{ROOT}/0{n}.flac", _flac(tmp_path, {"title": f"T{n}"}))
            for n in (1, 2)
        ]
        await indexer.run_scan()
        vault.trips.clear()

        await indexer.run_scan()

        assert _audio_trips(vault, "stat") == sorted(paths)

    @pytest.mark.asyncio
    async def test_a_track_in_a_folder_that_would_not_list_is_kept(
        self, library, tmp_path
    ):
        """Missing from the walk is not missing from the share: a folder the
        walk could not list says nothing about the files in it."""
        indexer, vault, _ = library
        vault.listing_measures = True
        vault.add(f"{ROOT}/a/x.flac", _flac(tmp_path, {"title": "X"}))
        vault.add(f"{ROOT}/b/y.flac", _flac(tmp_path, {"title": "Y"}))
        await indexer.run_scan()

        vault.failing[("listdir", f"{ROOT}/a")] = OSError("the folder did not answer")
        await indexer.run_scan()

        titles = sorted(t["title"] for t in await indexer.db_manager.get_all_tracks())
        assert titles == ["X", "Y"]

    @pytest.mark.asyncio
    async def test_a_listed_file_that_is_not_there_is_dropped(
        self, library, tmp_path
    ):
        """A link whose target was deleted is still listed. Taking the walk's
        word for it would keep its track forever."""
        indexer, vault, _ = library
        path = vault.add(f"{ROOT}/a.flac", _flac(tmp_path, {"title": "A"}))
        await indexer.run_scan()

        vault.failing[("stat", path)] = FileNotFoundError("dangling link")
        await indexer.run_scan()

        assert await indexer.db_manager.get_all_tracks() == []


class TestTheDatabaseConnection:
    """Indexing a new file makes more than a dozen database calls, and
    opening a connection for each cost more than the rest of the work."""

    @pytest.mark.asyncio
    async def test_a_scan_opens_one(self, library, tmp_path, opened):
        indexer, vault, _ = library
        for n in (1, 2, 3):
            vault.add(f"{ROOT}/Avalon/0{n}.flac", _flac(tmp_path, {"title": f"T{n}"}))

        await indexer.run_scan()

        assert len(opened) == 1
        assert len(await indexer.db_manager.get_all_tracks()) == 3

    @pytest.mark.asyncio
    async def test_a_batch_of_changes_opens_one(
        self, library, tmp_path, opened
    ):
        indexer, vault, _ = library
        await indexer.run_scan()
        path = vault.add(f"{ROOT}/new.flac", _flac(tmp_path, {"title": "New"}))
        opened.clear()

        await indexer.handle_incremental_changes({("file_closed", path)})

        assert len(opened) == 1


class TestWhatIsReadBesideTheAudio:
    @pytest.mark.asyncio
    async def test_a_cue_sheet_fills_a_tagless_rip(self, library, tmp_path):
        indexer, vault, _ = library
        vault.add(f"{ROOT}/rip/album.flac", _flac(tmp_path, {}))
        vault.add(
            f"{ROOT}/rip/album.cue",
            b'PERFORMER "Roxy Music"\nTITLE "Avalon"\n'
            b'FILE "album.flac" WAVE\n  TRACK 01 AUDIO\n'
            b'    TITLE "More Than This"\n    INDEX 01 00:00:00\n',
        )

        await indexer.run_scan()

        [track] = await indexer.db_manager.get_all_tracks()
        assert track["title"] == "More Than This"

    @pytest.mark.asyncio
    async def test_a_sleeve_in_the_folder_becomes_the_cover(
        self, library, tmp_path
    ):
        indexer, vault, config = library
        vault.add(
            f"{ROOT}/Avalon/01 track.flac",
            _flac(tmp_path, {"title": "T", "artist": "Roxy Music",
                             "album": "Avalon"}),
        )
        vault.add(f"{ROOT}/Avalon/cover.png", _png())

        await indexer.run_scan()

        [track] = await indexer.db_manager.get_all_tracks()
        album = await indexer.db_manager.get_album_by_id(track["album_id"])
        assert album["image_url"] == f"{album['id']}.jpg"
        assert (
            indexer.artwork_path / "album" / f"{album['id']}_large.jpg"
        ).exists()

    @pytest.mark.asyncio
    async def test_an_embedded_cover_is_read_from_the_stream(
        self, library, tmp_path
    ):
        indexer, vault, _ = library
        vault.add(
            f"{ROOT}/single.flac",
            _flac(tmp_path, {"title": "Bee Moved"}, cover=_png((250, 200, 20))),
        )

        changes = await indexer.process_file(f"{ROOT}/single.flac")
        await indexer.resolve_artwork([ROOT])

        track_id = changes["tracks"]
        track = await indexer.db_manager.get_track_by_id(track_id)
        assert track["image_url"] == f"{track_id}.jpg"


class TestIdentity:
    @pytest.mark.asyncio
    async def test_a_renamed_file_keeps_its_place_in_the_library(
        self, library, tmp_path
    ):
        indexer, vault, _ = library
        old = vault.add(
            f"{ROOT}/01 old name.flac",
            _flac(tmp_path, {"title": "T", "artist": "A", "album": "B"}),
        )
        changes = await indexer.process_file(old)
        track_id = changes["tracks"]

        new = f"{ROOT}/01 new name.flac"
        vault.rename(old, new)
        await indexer.process_file(new)

        track = await indexer.db_manager.get_track_by_id(track_id)
        assert track is not None
        assert track["file_path"] == new

    @pytest.mark.asyncio
    async def test_storage_that_will_not_identify_a_file_still_indexes(
        self, library, tmp_path
    ):
        """Without an identity a rename reads as a new file, which costs
        continuity and nothing else."""
        indexer, vault, _ = library
        vault.identify = False
        old = vault.add(
            f"{ROOT}/01 old.flac",
            _flac(tmp_path, {"title": "T", "artist": "A", "album": "B"}),
        )
        first = await indexer.process_file(old)

        new = f"{ROOT}/01 new.flac"
        vault.rename(old, new)
        second = await indexer.process_file(new)

        assert first["tracks"] != second["tracks"]
        assert (await indexer.db_manager.get_track_by_id(second["tracks"]))


class TestChangeNotification:
    def test_the_vault_cannot_report_changes(self, library):
        _, vault, _ = library
        assert vault.watcher() is None

    @pytest.mark.asyncio
    async def test_the_watcher_worker_gives_up_rather_than_idling(
        self, library, monkeypatch
    ):
        """With nothing watchable configured there is no loop worth running,
        and the periodic scan is what picks new files up."""
        import kalinka_plugin_localfiles.indexer.indexer as indexer_mod

        _, vault, config = library
        monkeypatch.setattr(
            indexer_mod, "build_resolver", lambda _config: StorageResolver([vault])
        )

        await indexer_mod._file_watcher_worker(config)


def _module_over(config, vault) -> LocalFilesInputModule:
    """The input module reading through the vault and nothing else."""
    resolver = StorageResolver([vault])
    module = LocalFilesInputModule(
        config, LocalFilesInputModuleDb(config), storage_source=lambda: resolver
    )
    module._music_folders = [ROOT]
    return module


class TestServingATrack:
    @pytest.mark.asyncio
    async def test_the_server_is_handed_a_stream_and_a_length(
        self, library, tmp_path
    ):
        """There is no file to name, so the module offers the bytes instead —
        with the length, because a renderer seeks by byte range."""
        indexer, vault, config = library
        data = _flac(tmp_path, {"title": "T", "artist": "A", "album": "B"})
        path = vault.add(f"{ROOT}/01 track.flac", data)
        changes = await indexer.process_file(path)

        module = _module_over(config, vault)

        info = await module.get_content_info(changes["tracks"])

        assert info.local_path is None
        assert info.size == len(data)
        assert info.mime_type.startswith("audio/")
        with info.reader() as stream:
            assert stream.read() == data

    @pytest.mark.asyncio
    async def test_serving_costs_one_measurement_and_the_open(
        self, library, tmp_path
    ):
        """A renderer seeks by asking for byte ranges, so this runs per
        request. Establishing that the file is there, how long it is and
        whether it can be read is one round trip, not three: the open the
        server makes next is what answers the last of them."""
        indexer, vault, config = library
        path = vault.add(
            f"{ROOT}/01 track.flac",
            _flac(tmp_path, {"title": "T", "artist": "A", "album": "B"}),
        )
        changes = await indexer.process_file(path)
        module = _module_over(config, vault)

        vault.trips.clear()
        info = await module.get_content_info(changes["tracks"])

        assert [kind for kind, _ in vault.trips] == ["probe", "stat"]
        assert info.size is not None
        with info.reader():
            pass

    @pytest.mark.asyncio
    async def test_only_the_served_stream_goes_without_read_ahead(
        self, library, tmp_path
    ):
        """The server reads a range in chunks capped at what is left of it, so
        read-ahead under the stream only fetches bytes it throws away: over
        SMB, 1 MiB for every 384,000-byte range a renderer asks for. Tag
        reads seek about a file and keep a read-ahead of their own."""
        indexer, vault, config = library
        path = vault.add(
            f"{ROOT}/01 track.flac",
            _flac(tmp_path, {"title": "T", "artist": "A", "album": "B"}),
        )
        changes = await indexer.process_file(path)
        assert vault.opens == [TAG_READ_AHEAD_BYTES]

        module = _module_over(config, vault)
        info = await module.get_content_info(changes["tracks"])
        vault.opens.clear()
        with info.reader():
            pass

        assert vault.opens == [0]

    @pytest.mark.asyncio
    async def test_a_track_that_went_away_is_absent(self, library, tmp_path):
        """The measurement is the existence check too, so a deleted file has
        to still read as absent rather than as a broken stream."""
        indexer, vault, config = library
        path = vault.add(
            f"{ROOT}/01 track.flac",
            _flac(tmp_path, {"title": "T", "artist": "A", "album": "B"}),
        )
        changes = await indexer.process_file(path)
        module = _module_over(config, vault)
        vault.remove(path)

        assert await module.get_content_info(changes["tracks"]) is None

    @pytest.mark.asyncio
    async def test_a_track_outside_the_folders_is_absent(self, library, tmp_path):
        """The boundary check is the one thing the measurement does not
        replace: a folder can leave the configuration between queueing a
        track and serving it."""
        indexer, vault, config = library
        path = vault.add(
            f"{ROOT}/01 track.flac",
            _flac(tmp_path, {"title": "T", "artist": "A", "album": "B"}),
        )
        changes = await indexer.process_file(path)
        module = _module_over(config, vault)
        module._music_folders = [f"{SCHEME}://box/elsewhere"]

        assert await module.get_content_info(changes["tracks"]) is None

    @pytest.mark.asyncio
    async def test_an_offline_vault_refuses_to_serve(self, library, tmp_path):
        indexer, vault, config = library
        path = vault.add(
            f"{ROOT}/01 track.flac",
            _flac(tmp_path, {"title": "T", "artist": "A", "album": "B"}),
        )
        changes = await indexer.process_file(path)

        module = _module_over(config, vault)
        vault.available = False

        from kalinka_plugin_sdk.inputmodule import SourceUnavailableError

        [info] = await module.get_track_info([changes["tracks"]])
        with pytest.raises(SourceUnavailableError):
            await info.source_retriever()


class TestHousekeepingFolders:
    """What a NAS, a desktop or a filesystem keeps for itself is not the
    library, however much of it is named like music."""

    @pytest.mark.asyncio
    async def test_bins_snapshots_and_forks_are_not_indexed(self, library, tmp_path):
        indexer, vault, _ = library
        data = _flac(tmp_path, {"title": "Aria", "artist": "Bach", "album": "Goldberg"})
        vault.add(f"{ROOT}/Bach/Goldberg/01 Aria.flac", data)
        for junk in (
            "#recycle/Goldberg/01 Aria.flac",
            "#snapshot/GMT+01_2026-09-01/Bach/Goldberg/01 Aria.flac",
            "@Recycle/01 Aria.flac",
            "$RECYCLE.BIN/S-1-5-21/$R8ABC12.flac",
            ".Trash-1000/files/01 Aria.flac",
            ".snapshot/hourly.0/Bach/Goldberg/01 Aria.flac",
            "Bach/Goldberg/@eaDir/01 Aria.flac/SYNOINDEX_MEDIA_INFO.flac",
            "Bach/Goldberg/._01 Aria.flac",
        ):
            vault.add(f"{ROOT}/{junk}", data)

        await indexer.run_scan()

        paths = [t["file_path"] for t in await indexer.db_manager.get_all_tracks()]
        assert paths == [f"{ROOT}/Bach/Goldberg/01 Aria.flac"]

    @pytest.mark.asyncio
    async def test_a_bin_is_not_even_walked(self, library, tmp_path):
        """A Synology folder of artwork carries an ``@eaDir`` beside it, which
        multiplied the listings a rescan costs a NAS by twelve."""
        indexer, vault, _ = library
        data = _flac(tmp_path, {"title": "A"})
        vault.add(f"{ROOT}/a.flac", data)
        vault.add(f"{ROOT}/#recycle/deep/down/b.flac", data)

        await indexer.run_scan()

        listed = [path for op, path in vault.trips if op == "listdir"]
        assert not any("#recycle" in path for path in listed)

    @pytest.mark.asyncio
    async def test_an_album_deleted_into_the_bin_leaves_the_library(
        self, library, tmp_path
    ):
        """A NAS deletes by moving the file into its bin, keeping its
        identity — which move detection would otherwise follow there."""
        indexer, vault, _ = library
        track = f"{ROOT}/Bach/Goldberg/01 Aria.flac"
        vault.add(track, _flac(tmp_path, {"title": "Aria"}))
        await indexer.run_scan()

        vault.rename(track, f"{ROOT}/#recycle/Goldberg/01 Aria.flac")
        await indexer.run_scan()

        assert await indexer.db_manager.get_all_tracks() == []

    @pytest.mark.asyncio
    async def test_junk_indexed_before_is_removed_by_the_next_scan(
        self, library, tmp_path, monkeypatch
    ):
        indexer, vault, _ = library
        vault.add(f"{ROOT}/a.flac", _flac(tmp_path, {"title": "A"}))
        vault.add(f"{ROOT}/#recycle/b.flac", _flac(tmp_path, {"title": "B"}))
        import kalinka_plugin_localfiles.indexer.indexer as indexer_module

        with monkeypatch.context() as earlier:
            earlier.setattr(indexer_module, "is_housekeeping_dir", lambda name: False)
            earlier.setattr(indexer_module, "in_housekeeping", lambda *a, **k: False)
            await indexer.run_scan()
        assert len(await indexer.db_manager.get_all_tracks()) == 2

        await indexer.run_scan()

        titles = [t["title"] for t in await indexer.db_manager.get_all_tracks()]
        assert titles == ["A"]


class TestReadingThroughOutages:
    """A share that drops for a moment is not a broken file, and one that
    goes away for good is not an emptied library."""

    @pytest.mark.asyncio
    async def test_a_dropped_read_is_tried_again_on_the_next_scan(
        self, library, tmp_path
    ):
        """Recorded as a broken file, it stayed out of the library until the
        file itself changed."""
        indexer, vault, _ = library
        track = vault.add(f"{ROOT}/a.flac", _flac(tmp_path, {"title": "A"}))
        vault.failing[("open", track)] = ConnectionResetError("the NAS restarted")

        await indexer.run_scan()
        assert await indexer.db_manager.get_all_tracks() == []
        assert await indexer.db_manager.get_failure(track) is None

        del vault.failing[("open", track)]
        await indexer.run_scan()

        assert [t["title"] for t in await indexer.db_manager.get_all_tracks()] == ["A"]

    @pytest.mark.asyncio
    async def test_a_file_that_will_not_parse_is_still_parked(
        self, library, tmp_path
    ):
        indexer, vault, _ = library
        track = vault.add(f"{ROOT}/broken.flac", b"not audio at all")

        await indexer.run_scan()

        assert await indexer.db_manager.get_failure(track) is not None

    @pytest.mark.asyncio
    async def test_a_vault_that_goes_away_mid_scan_stops_the_scan(
        self, library, tmp_path
    ):
        """Each file after it would otherwise pay for a connection that does
        not come — fifteen seconds apiece on a share."""
        indexer, vault, _ = library
        data = _flac(tmp_path, {"title": "T"})
        paths = [vault.add(f"{ROOT}/{n:02d}.flac", data) for n in range(6)]
        read = indexer._read_file
        processed = []

        async def then_switch_off(path, **kwargs):
            processed.append(path)
            if len(processed) == 2:
                vault.available = False
            return await read(path, **kwargs)

        indexer._read_file = then_switch_off
        await indexer.run_scan()

        assert len(processed) == 2
        vault.available = True
        indexer._read_file = read
        await indexer.run_scan()
        assert len(await indexer.db_manager.get_all_tracks()) == len(paths)

    @pytest.mark.asyncio
    async def test_a_file_that_cannot_be_measured_is_not_purged(
        self, library, tmp_path
    ):
        """Only a file the storage says is not there is gone. Deleting on any
        failure lost a track, and all that was learnt about it, to one
        dropped packet during the sweep."""
        indexer, vault, _ = library
        track = vault.add(f"{ROOT}/a.flac", _flac(tmp_path, {"title": "A"}))
        await indexer.run_scan()
        vault.failing[("stat", track)] = TimeoutError("no answer in time")

        await indexer.cleanup_stale_tracks()

        assert len(await indexer.db_manager.get_all_tracks()) == 1


class TestIncrementalRemoteChanges:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("detection", ["full_scan", "deletion_cleanup"])
    async def test_outage_without_a_write_event_still_owes_a_recovery_scan(
        self, library, tmp_path, monkeypatch, detection
    ):
        indexer, vault, config = library
        config.daily_rescan = False
        now = [0.0]
        indexer._source_retries = SourceRetries(clock=lambda: now[0])
        data = _flac(tmp_path, {"title": "A"})
        old = vault.add(f"{ROOT}/old.flac", data)
        await indexer.run_scan()
        # The in-memory storage has no automount to wait for.
        monkeypatch.setattr(vault, "await_root_available", vault.probe_root)
        vault.available = False
        if detection == "full_scan":
            await indexer.run_scan()
        else:
            await indexer.handle_incremental_changes({("path_removed", old)})
        assert ROOT in indexer._source_retries
        assert len(await indexer.db_manager.get_all_tracks()) == 1
        assert indexer.deferred_retry_in() == 30
        now[0] += 5
        await indexer._probe_music_roots([ROOT])
        assert indexer.deferred_retry_in() == 25  # Observation does not reset backoff.
        vault.trips.clear()
        await indexer.handle_incremental_changes({("path_removed", old)})
        await indexer.retry_deferred_files()
        assert not vault.trips

        vault.remove(old)
        new = vault.add(f"{ROOT}/Unreported/new.flac", data)
        vault.available = True
        now[0] += 30
        await indexer.retry_deferred_files()
        assert [row["file_path"] for row in await indexer.db_manager.get_all_tracks()] == [new]
        assert ROOT not in indexer._source_retries

    @pytest.mark.asyncio
    @pytest.mark.parametrize("manual_scan", [False, True])
    async def test_unavailable_source_backs_off_once_for_all_files_and_rescans_on_recovery(
        self, library, tmp_path, caplog, manual_scan
    ):
        indexer, vault, config = library
        config.daily_rescan = False
        now = [0.0]
        indexer._source_retries = SourceRetries(clock=lambda: now[0])
        old = _flac(tmp_path, {"title": "Old"})
        new = _flac(tmp_path, {"title": "New"})
        assert len(old) == len(new)
        changed = vault.add(f"{ROOT}/a.flac", old)
        deleted = vault.add(f"{ROOT}/b.flac", old)
        await indexer.run_scan()
        vault.available = False
        vault.trips.clear()
        caplog.clear()
        with caplog.at_level(logging.INFO):
            await indexer.handle_incremental_changes({
                ("file_closed", changed), ("file_closed", deleted),
            })
            assert len(vault.trips) == 2
            assert vault.trips[0] in [("stat", changed), ("stat", deleted)]
            assert vault.trips[1] == ("probe", ROOT)
            assert indexer.deferred_retry_in() == 30
            assert not indexer._deferred_files
            vault.trips.clear()
            for _ in range(20):
                await indexer.handle_incremental_changes({("file_closed", changed)})
                await indexer.retry_deferred_files()
            assert not vault.trips
            assert len(await indexer.db_manager.get_all_tracks()) == 2
            for expected in (60, 120, 240, 300, 300):
                now[0] += indexer.deferred_retry_in()
                vault.trips.clear()
                await indexer.retry_deferred_files()
                assert vault.trips == [("probe", ROOT)]
                assert indexer.deferred_retry_in() == expected
            assert len([r for r in caplog.records if r.levelno >= logging.WARNING]) == 1

        # No notification announces these additions/deletions. A same-size,
        # timestamp-preserving edit still needs the remembered write event.
        vault.nodes[changed].data = new
        vault.remove(deleted)
        added = vault.add(f"{ROOT}/Unreported Album/new.flac", old)
        vault.available = True
        now[0] += indexer.deferred_retry_in()
        vault.trips.clear()
        if manual_scan:
            await indexer.run_scan()  # An explicit scan can discover recovery early.
        await indexer.retry_deferred_files()
        tracks = {row["file_path"]: row for row in await indexer.db_manager.get_all_tracks()}
        assert set(tracks) == {changed, added}
        assert tracks[changed]["title"] == "New"
        assert ("listdir", ROOT) in vault.trips
        assert ROOT not in indexer._source_retries
        vault.trips.clear()
        await indexer.retry_deferred_files()
        assert not vault.trips  # Recovery owes exactly one full source scan.

    @pytest.mark.asyncio
    async def test_pending_upload_absorbs_chunk_events_without_restarting_its_timer(
        self, library, tmp_path, caplog
    ):
        indexer, vault, _ = library
        track = vault.add(f"{ROOT}/upload.flac", _flac(tmp_path, {"title": "Upload"}))
        vault.failing[("open", track)] = PermissionError("still uploading")
        await indexer.handle_incremental_changes({("file_closed", track)})
        deadline = indexer._deferred_files[track]
        assert ROOT not in indexer._source_retries  # A readable root is not an outage.
        vault.trips.clear()
        caplog.clear()
        with caplog.at_level(logging.INFO):
            for _ in range(100):
                await indexer.handle_incremental_changes({("file_closed", track)})
        assert not vault.trips  # No stat, read, cleanup or root probe per chunk.
        assert not caplog.records
        assert indexer._deferred_files[track] == deadline
        del vault.failing[("open", track)]
        indexer._deferred_files[track] = 0
        await indexer.retry_deferred_files()
        assert (await indexer.db_manager.get_all_tracks())[0]["file_path"] == track
        assert track not in indexer._deferred_files

    @pytest.mark.asyncio
    async def test_growing_upload_keeps_one_check_even_when_a_directory_scan_arrives(
        self, library, tmp_path, monkeypatch
    ):
        import kalinka_plugin_localfiles.indexer.indexer as module

        indexer, vault, config = library
        config.quiescence_seconds = 5
        track = vault.add(f"{ROOT}/upload.flac", _flac(tmp_path, {"title": "Upload"}))
        original = vault.nodes[track].data

        async def next_chunk(delay):
            vault.nodes[track].data += b"another chunk"
            vault.nodes[track].mtime_ns += 1000000000

        with monkeypatch.context() as patch:
            patch.setattr(module.asyncio, "sleep", next_chunk)
            await indexer.handle_incremental_changes({("file_closed", track)})
        deadline = indexer._deferred_files[track]
        vault.trips.clear()
        for _ in range(100):
            await indexer.handle_incremental_changes({("file_closed", track)})
        assert not vault.trips
        await indexer.handle_incremental_changes({("dir_added", ROOT)})
        assert not _audio_trips(vault, "open")
        assert indexer._deferred_files[track] == deadline
        assert not await indexer.db_manager.get_all_tracks()
        config.quiescence_seconds = 0
        vault.nodes[track].data = original
        indexer._deferred_files[track] = 0
        await indexer.retry_deferred_files()
        assert (await indexer.db_manager.get_all_tracks())[0]["file_path"] == track

    @pytest.mark.asyncio
    async def test_outage_does_not_block_a_healthy_nested_source(self, library, tmp_path):
        indexer, vault, _ = library
        nested = ROOT + "/Other source"
        healthy = VaultStorage()
        indexer.music_folders = [ROOT, nested]
        indexer.storage = StorageResolver([vault], roots={ROOT: vault, nested: healthy})
        indexer.artwork_resolver.storage = indexer.storage
        data = _flac(tmp_path, {"title": "A"})
        unavailable = vault.add(f"{ROOT}/a.flac", data)
        available = healthy.add(f"{nested}/b.flac", data)
        vault.available = False
        await indexer.handle_incremental_changes({
            ("file_closed", unavailable), ("file_closed", available),
        })
        assert [row["file_path"] for row in await indexer.db_manager.get_all_tracks()] == [available]
        assert ROOT in indexer._source_retries
        assert nested not in indexer._source_retries
        assert vault.trips == [("stat", unavailable), ("probe", ROOT)]

    @pytest.mark.asyncio
    async def test_removing_a_directory_checks_few_tracks_beyond_it(self, library, tmp_path):
        """Beyond its descendants, one track in each of a few other folders,
        to see that the rest of the source is still there."""
        indexer, vault, _ = library
        removed = vault.add(f"{ROOT}/Album/a.flac", _flac(tmp_path, {"title": "A"}))
        kept = [
            vault.add(f"{ROOT}/Album {n:02}/{side}.flac", _flac(tmp_path, {"title": f"{n}{side}"}))
            for n in range(12)
            for side in "bc"
        ]
        await indexer.run_scan()
        vault.remove(removed)
        vault.trips.clear()

        await indexer.handle_incremental_changes({("path_removed", f"{ROOT}/Album")})

        assert sorted(t["file_path"] for t in await indexer.db_manager.get_all_tracks()) == kept
        asked = set(_audio_trips(vault, "stat", "open")) & set(kept)
        assert len(asked) <= SPOT_CHECKED_FOLDERS
        assert len({path.rsplit("/", 1)[0] for path in asked}) == len(asked)
        assert not set(_audio_trips(vault, "open")) & set(kept)

    @pytest.mark.asyncio
    async def test_an_offline_notification_does_not_delete_tracks(self, library, tmp_path):
        indexer, vault, _ = library
        track = vault.add(f"{ROOT}/a.flac", _flac(tmp_path, {"title": "A"}))
        await indexer.run_scan()
        vault.available = False

        await indexer.handle_incremental_changes({("path_removed", track)})

        assert [t["file_path"] for t in await indexer.db_manager.get_all_tracks()] == [track]

    @pytest.mark.asyncio
    async def test_rename_keeps_identity_before_scoped_cleanup(self, library, tmp_path):
        indexer, vault, _ = library
        old = vault.add(f"{ROOT}/Before/a.flac", _flac(tmp_path, {"title": "A"}))
        await indexer.run_scan()
        before = (await indexer.db_manager.get_all_tracks())[0]
        new = f"{ROOT}/After/a.flac"
        vault.rename(old, new)

        await indexer.handle_incremental_changes({
            ("path_removed", f"{ROOT}/Before"), ("dir_added", f"{ROOT}/After"),
        })

        after = (await indexer.db_manager.get_all_tracks())[0]
        assert after["file_path"] == new
        assert after["id"] == before["id"]

    @pytest.mark.asyncio
    async def test_write_notification_overrides_unchanged_size_and_timestamp(self, library, tmp_path):
        indexer, vault, _ = library
        old = _flac(tmp_path, {"title": "Old"})
        new = _flac(tmp_path, {"title": "New"})
        assert len(old) == len(new)
        track = vault.add(f"{ROOT}/a.flac", old)
        await indexer.run_scan()
        vault.nodes[track].data = new

        await indexer.handle_incremental_changes({("file_closed", track)})

        assert (await indexer.db_manager.get_all_tracks())[0]["title"] == "New"

    @pytest.mark.asyncio
    async def test_locked_upload_is_retried_without_another_notification(self, library, tmp_path):
        indexer, vault, _ = library
        track = vault.add(f"{ROOT}/a.flac", _flac(tmp_path, {"title": "A"}))
        vault.failing[("open", track)] = PermissionError("writer holds the file")
        await indexer.handle_incremental_changes({("file_closed", track)})
        assert not await indexer.db_manager.get_all_tracks()
        assert track in indexer._deferred_files

        del vault.failing[("open", track)]
        indexer._deferred_files[track] = 0
        await indexer.retry_deferred_files()

        assert (await indexer.db_manager.get_all_tracks())[0]["file_path"] == track

    @pytest.mark.asyncio
    async def test_write_and_rename_in_one_batch_keep_the_original_identity(self, library, tmp_path):
        indexer, vault, _ = library
        old = vault.add(f"{ROOT}/old.flac", _flac(tmp_path, {"title": "Old"}))
        await indexer.run_scan()
        before = (await indexer.db_manager.get_all_tracks())[0]
        new = f"{ROOT}/new.flac"
        vault.rename(old, new)
        vault.nodes[new].data = _flac(tmp_path, {"title": "New"})

        await indexer.handle_incremental_changes({
            ("path_removed", old), ("file_moved", new), ("file_closed", new),
        })

        after, = await indexer.db_manager.get_all_tracks()
        assert after["id"] == before["id"]
        assert after["title"] == "New"
        assert after["file_path"] == new
