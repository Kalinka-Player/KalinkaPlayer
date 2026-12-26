#!/usr/bin/env python3
"""End-to-end: a tagless single-file CD rip with a sibling .cue is indexed with
the artist/album/year taken from the cue (not the mangled folder name), and the
parsed tracklist is stored as evidence.
"""

import aiosqlite
import contextlib
import errno
import hashlib
import json
import logging
import numpy as np
import pytest
import pytest_asyncio
import soundfile as sf

from kalinka_plugin_localfiles.config_model import LocalFilesConfig
from kalinka_plugin_localfiles.db_schema import init_db
from kalinka_plugin_localfiles.indexer.indexer import FileIndexer
from kalinka_plugin_localfiles.indexer.indexer_db import AsyncIndexerDb
from kalinka_plugin_localfiles.storage.local import LocalStorage

CUE = """REM GENRE "Synth-pop"
REM DATE "1982"
PERFORMER "Roxy Music"
TITLE "Avalon"
FILE "1982 - Roxy Music - Avalon.flac" WAVE
  TRACK 01 AUDIO
    TITLE "More Than This"
    INDEX 01 00:00:00
  TRACK 02 AUDIO
    TITLE "Avalon"
    INDEX 01 04:30:00
"""


@pytest_asyncio.fixture
async def indexer(tmp_path):
    music = tmp_path / "music"
    music.mkdir()
    config = LocalFilesConfig(
        music_folders=[str(music)],
        db_path=str(tmp_path / "localfiles.db"),
        artwork_path=str(tmp_path / "artwork"),
        quiescence_seconds=0,
    )
    await init_db(config.db_path)
    return FileIndexer(config, AsyncIndexerDb(config)), music, config


async def _row(config, sql, params=()):
    async with aiosqlite.connect(config.db_path) as conn:
        conn.row_factory = aiosqlite.Row
        r = await (await conn.execute(sql, params)).fetchone()
        return dict(r) if r else None


@pytest.mark.asyncio
async def test_cue_supplies_artist_album_for_tagless_rip(indexer):
    fi, music, config = indexer
    folder = music / "1982 - Roxy Music - Avalon (EG, UK)"
    folder.mkdir(parents=True)
    flac = folder / "1982 - Roxy Music - Avalon.flac"
    # A tagless FLAC — everything must come from the cue, not the folder name.
    sf.write(str(flac), np.zeros(2205, dtype="float32"), 44100, format="FLAC")
    (folder / "1982 - Roxy Music - Avalon.cue").write_bytes(CUE.encode("utf-16"))

    await fi.process_file(str(flac))

    row = await _row(
        config,
        """SELECT ar.name AS artist, al.title AS album, al.year AS year,
                  t.id AS tid
           FROM tracks t
           JOIN artists ar ON t.artist_id = ar.id
           JOIN albums al ON t.album_id = al.id""",
    )
    assert row["artist"] == "Roxy Music"   # not "1982"
    assert row["album"] == "Avalon"        # not "Roxy Music - Avalon"
    assert row["year"] == 1982

    ev = await _row(
        config,
        "SELECT cue_sheet, cue_tracks FROM track_evidence WHERE track_id=?",
        (row["tid"],),
    )
    assert ev["cue_sheet"].endswith("Avalon.cue")
    cue = json.loads(ev["cue_tracks"])
    assert cue["album"] == "Avalon"
    assert [t["title"] for t in cue["tracks"]] == ["More Than This", "Avalon"]

    # The cue-derived album title must survive a folder-first recluster pass,
    # which otherwise renames the album from the folder ("...Avalon (EG, UK)").
    await fi.recluster()
    after = await _row(
        config, "SELECT title FROM albums WHERE id=?", (
            (await _row(config, "SELECT album_id FROM tracks WHERE id=?", (row["tid"],)))[
                "album_id"
            ],
        )
    )
    assert after["title"] == "Avalon"


MULTI_FILE_CUE = """PERFORMER "Roxy Music"
TITLE "Avalon"
FILE "01 - More Than This.flac" WAVE
  TRACK 01 AUDIO
    TITLE "More Than This"
    INDEX 01 00:00:00
FILE "02 - The Space Between.flac" WAVE
  TRACK 02 AUDIO
    TITLE "The Space Between"
    INDEX 01 00:00:00
"""


def _per_track_rip(music, sheet, names):
    folder = music / "Roxy Music - Avalon"
    folder.mkdir(parents=True)
    for name in names:
        sf.write(str(folder / name), np.zeros(2205, dtype="float32"), 44100,
                 format="FLAC")
    cue = folder / "album.cue"
    cue.write_bytes(sheet.encode("utf-8"))
    return [str(folder / name) for name in names], cue


async def _titles_by_number(config):
    async with aiosqlite.connect(config.db_path) as conn:
        cur = await conn.execute("SELECT track_number, title FROM tracks")
        return dict(await cur.fetchall())


@pytest.mark.asyncio
async def test_multi_file_cue_uses_per_track_title_and_number(indexer):
    # A cue with a FLAC per track: each file must get its own title + number,
    # not the disc title (the whole-disc-blob case is the other test).
    fi, music, config = indexer
    paths, _ = _per_track_rip(
        music, MULTI_FILE_CUE,
        ("01 - More Than This.flac", "02 - The Space Between.flac"),
    )

    for path in paths:
        await fi.process_file(path)

    assert await _titles_by_number(config) == {1: "More Than This", 2: "The Space Between"}


GAPS_APPENDED_CUE = """PERFORMER "Roxy Music"
TITLE "Avalon"
FILE "01 - More Than This.flac" WAVE
  TRACK 01 AUDIO
    TITLE "More Than This"
    INDEX 01 00:00:00
  TRACK 02 AUDIO
    TITLE "The Space Between"
    INDEX 00 00:00:02
FILE "02 - The Space Between.flac" WAVE
    INDEX 01 00:00:00
  TRACK 03 AUDIO
    TITLE "Avalon"
    INDEX 00 00:00:03
FILE "03 - Avalon.flac" WAVE
    INDEX 01 00:00:00
"""
GAPS_APPENDED_NAMES = (
    "01 - More Than This.flac",
    "02 - The Space Between.flac",
    "03 - Avalon.flac",
)
GAPS_APPENDED_TITLES = {1: "More Than This", 2: "The Space Between", 3: "Avalon"}


@pytest.mark.asyncio
async def test_gaps_appended_per_track_cue_is_not_split(indexer, caplog):
    # EAC's default cue for a FLAC per track keeps each gap at the end of the
    # previous file. Every file is still one whole track, with its own title
    # and number, and none of them is an image to split.
    fi, music, config = indexer
    paths, _ = _per_track_rip(music, GAPS_APPENDED_CUE, GAPS_APPENDED_NAMES)

    with caplog.at_level(logging.WARNING):
        for path in paths:
            await fi.process_file(path)

    assert "Cannot split cue image" not in caplog.text
    assert await _titles_by_number(config) == GAPS_APPENDED_TITLES


@pytest.mark.asyncio
async def test_rows_an_older_cue_reader_wrote_are_read_again(indexer):
    # The reader before version 2 gave these untagged files the disc title,
    # under a signature of the cue's path and digest alone.
    fi, music, config = indexer
    paths, cue = _per_track_rip(music, GAPS_APPENDED_CUE, GAPS_APPENDED_NAMES)
    for path in paths:
        await fi.process_file(path)
    older = f"{cue}|{hashlib.sha256(cue.read_bytes()).hexdigest()}"
    async with aiosqlite.connect(config.db_path) as conn:
        await conn.execute("UPDATE tracks SET title = 'Avalon', cue_signature = ?", (older,))
        await conn.commit()

    await fi.run_scan()

    assert await _titles_by_number(config) == GAPS_APPENDED_TITLES


@pytest.mark.asyncio
async def test_a_track_split_from_its_file_is_read_whole_once_its_gap_opens_it(indexer):
    # The cue edit stands in for an upgrade re-reading a file an older reader
    # split at INDEX 01: it becomes one whole track, with no segment left over.
    fi, music, config = indexer
    track = 'FILE "01 - More Than This.flac" WAVE\n  TRACK 01 AUDIO\n'
    (path,), cue = _per_track_rip(
        music, track + "    INDEX 01 00:00:02\n", ("01 - More Than This.flac",)
    )
    await fi.process_file(path)
    split = await _row(config, "SELECT count(*) AS n, max(cue_segment) AS segment FROM tracks")
    assert split["n"] == 1 and split["segment"] is not None

    cue.write_text(track + "    INDEX 00 00:00:00\n    INDEX 01 00:00:02\n")
    await fi.run_scan()

    whole = await _row(config, "SELECT count(*) AS n, max(cue_segment) AS segment FROM tracks")
    assert whole == {"n": 1, "segment": None}


@pytest.mark.asyncio
async def test_embedded_tags_win_over_cue(indexer):
    fi, music, config = indexer
    folder = music / "Album"
    folder.mkdir(parents=True)
    flac = folder / "track.flac"
    sf.write(str(flac), np.zeros(2205, dtype="float32"), 44100, format="FLAC")
    # Give the FLAC real tags; the cue must not override them.
    from mutagen.flac import FLAC

    a = FLAC(str(flac))
    a["artist"] = "Real Artist"
    a["album"] = "Real Album"
    a.save()
    (folder / "track.cue").write_bytes(CUE.encode("utf-8"))

    await fi.process_file(str(flac))
    row = await _row(
        config,
        """SELECT ar.name AS artist, al.title AS album
           FROM tracks t JOIN artists ar ON t.artist_id=ar.id
           JOIN albums al ON t.album_id=al.id""",
    )
    assert row["artist"] == "Real Artist"
    assert row["album"] == "Real Album"


def _cue(title, performer, file_name):
    return (
        f'PERFORMER "{performer}"\nTITLE "{title}"\nFILE "{file_name}" WAVE\n'
        '  TRACK 01 AUDIO\n    TITLE "One"\n    INDEX 01 00:00:00\n'
        '  TRACK 02 AUDIO\n    TITLE "Two"\n    INDEX 01 00:00:30\n'
    )


async def _grouped_rips(fi, config, folder, titles):
    """Index one untagged whole-disc rip per cue title, regroup, and return
    each rip's album id."""
    folder.mkdir(exist_ok=True)
    for title in titles:
        flac = folder / f"{title}.flac"
        sf.write(str(flac), np.zeros(2205, dtype="float32"), 44100, format="FLAC")
        (folder / f"{title}.cue").write_text(_cue(title, "Roxy Music", flac.name))
        await fi.process_file(str(flac))
    await fi._group_albums()
    async with aiosqlite.connect(config.db_path) as conn:
        rows = await (
            await conn.execute("SELECT album_id FROM tracks ORDER BY file_path")
        ).fetchall()
    return [album for (album,) in rows]


@pytest.mark.asyncio
async def test_untagged_cue_albums_sharing_a_folder_stay_apart(indexer):
    fi, music, config = indexer
    albums = await _grouped_rips(
        fi, config, music / "Rips", ["Avalon", "Flesh and Blood"]
    )
    assert len(set(albums)) == 2


@pytest.mark.parametrize(
    "titles",
    [
        ["Mellon Collie - Disc One", "Mellon Collie - Disc Two"],
        ["Mellon Collie CD-1", "Mellon Collie CD-2"],
        ["Mellon Collie [CD 1 of 2]", "Mellon Collie [CD 2 of 2]"],
    ],
)
@pytest.mark.asyncio
async def test_the_discs_of_one_set_stay_together(indexer, titles):
    fi, music, config = indexer
    albums = await _grouped_rips(fi, config, music / "Mellon Collie", titles)
    assert len(set(albums)) == 1
    title = await _row(config, "SELECT title FROM albums WHERE id = ?", (albums[0],))
    assert title["title"] == "Mellon Collie"


@pytest.mark.asyncio
async def test_the_discs_of_one_set_stay_together_at_the_library_root(indexer):
    fi, music, config = indexer
    albums = await _grouped_rips(
        fi, config, music, ["Mellon Collie - Disc One", "Mellon Collie - Disc Two"]
    )
    assert len(set(albums)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix,kind", [("bin", "BINARY"), ("flac", "WAVE")])
async def test_album_playback_and_clap_use_identical_track_windows(indexer, suffix, kind, monkeypatch):
    import io
    from kalinka_plugin_localfiles.embedder.embedder import EmbeddingWorker
    from kalinka_plugin_localfiles.embedder.embedder_db import AsyncEmbedderDb
    from kalinka_plugin_localfiles.input_module_db import LocalFilesInputModuleDb
    from kalinka_plugin_localfiles.localfiles import LocalFilesInputModule

    fi, music, config = indexer
    image = music / f"Disc.{suffix}"
    cue = music / "Album.cue"
    # Both tracks end on fractional seconds. The pregap belongs to track 1.
    samples = np.arange(183 * 588 * 2, dtype="<i2").reshape(-1, 2)
    if suffix == "bin":
        image.write_bytes(samples.tobytes())
    else:
        sf.write(image, samples, 44100)
        # An already-indexed whole-disc rip must split on an ordinary scan.
        await fi.process_file(str(image))
    cue.write_text(
        f'PERFORMER "Band"\nTITLE "Disc"\nFILE "{image.name}" {kind}\n'
        'TRACK 01 AUDIO\nTITLE "First"\nINDEX 01 00:00:00\n'
        'TRACK 02 AUDIO\nTITLE "Second"\nPERFORMER "Guest"\n'
        'INDEX 00 00:01:00\nINDEX 01 00:01:03\n'
    )
    await fi.run_scan()
    db = LocalFilesInputModuleDb(config)
    album_id = (await fi.db_manager.get_all_tracks())[0]["album_id"]
    tracks, count = db.get_album_tracks(album_id)
    assert count == 2
    assert [(t["title"], t["artist_name"], t["duration"]) for t in tracks] == [
        ("First", "Band", 1), ("Second", "Guest", 1)
    ]
    ids = [t["id"] for t in tracks]
    assert len(set(ids)) == 2
    module = LocalFilesInputModule(config, db, storage_source=lambda: fi.storage)
    module._music_folders = [str(music)]
    infos = await module.get_track_info(ids)
    assert [i.metadata.title for i in infos] == ["First", "Second"]
    sources = [await i.source_retriever() for i in infos]
    assert [s.format for s in sources] == ["audio/wav"] * 2
    left, right = [s.disc_image for s in sources]
    assert left.asset == right.asset
    assert left.sample_rate_hz == right.sample_rate_hz == 44100
    assert left.start_frame == 0
    assert left.end_frame == right.start_frame == 78 * 588
    assert right.end_frame == len(samples)
    disc = await module.get_content_info(left.asset.asset_id)
    assert disc.mime_type == left.format == right.format
    if suffix == "flac":
        assert disc.mime_type == "audio/flac"
        assert str(disc.local_path) == str(image)
    else:
        assert disc.mime_type == "audio/wav"

    storage = fi.storage.for_path(str(image))
    opens, seeks = [], []

    class Counted(io.BytesIO):
        def seek(self, pos, whence=0):
            seeks.append(pos)
            return super().seek(pos, whence)

    def open_disc(path, **kwargs):
        assert path == str(image)
        opens.append(path)
        return Counted(image.read_bytes())

    monkeypatch.setattr(storage, "open", open_disc)
    audio = []
    for track in tracks:
        seeks_before = len(seeks)
        content = await module.get_content_info(track["id"])
        with content.reader() as reader:
            data = reader.read()
            assert len(data) == content.size and reader.read() == b""
        if audio:
            assert len(seeks) == seeks_before
        with sf.SoundFile(io.BytesIO(data)) as wav:
            audio.append(wav.read(dtype="int16").tobytes())
    split = 78 * 588
    assert audio == [samples[:split].tobytes(), samples[split:].tobytes()]
    assert opens == [str(image)]
    if suffix == "bin":
        assert seeks == []

    # The next track can be prefetched while the first response is still open.
    first, second = [await module.get_content_info(track_id) for track_id in ids]
    with first.reader() as a, second.reader() as b:
        a.seek(44)
        b.seek(44)
        assert a.read(17) == audio[0][:17]
        assert b.read(19) == audio[1][:19]
        assert a.read() == audio[0][17:]
        assert b.read() == audio[1][19:]
    assert opens == [str(image)]

    # Arbitrary HTTP byte ranges and direct entry into the second track.
    content = await module.get_content_info(ids[1])
    with content.reader() as reader:
        reader.seek(45)
        assert reader.read(7) == audio[1][1:8]
        reader.seek(-3, 2)
        assert reader.read(20) == audio[1][-3:]

    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from kalinka_server.content_route import register_content_route

    app = FastAPI()
    register_content_route(app, lambda name: module)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://player") as client:
        response = await client.get(f"/content/localfiles/{ids[1]}", headers={"Range": "bytes=45-51"})
        assert response.status_code == 206
        assert response.content == audio[1][1:8]
        response = await client.get(f"/content/localfiles/{left.asset.asset_id}")
        assert response.status_code == 200
        if suffix == "bin":
            assert response.content[:4] == b"RIFF"
            assert response.content[44:] == image.read_bytes()
        else:
            assert response.content == image.read_bytes()

    class Encoder:
        def get_audio_embedding(self, stream, _name):
            with sf.SoundFile(stream) as wav:
                received.append(wav.read(dtype="int16").tobytes())
            return np.ones(512, dtype="float32")

    received = []
    embed_db = AsyncEmbedderDb(config)
    await embed_db.schedule_new_jobs(1)
    worker = EmbeddingWorker(config, embed_db)
    worker._clap = Encoder()
    worker._audio_available = True
    worker.storage = fi.storage
    assert await worker._process_clap_batch()
    assert sorted(received) == sorted(audio)
    count = await _row(config, "SELECT count(*) AS n FROM tracks WHERE embedding_clap_audio IS NOT NULL")
    assert count["n"] == 2
    monkeypatch.undo()
    # An audio write at unchanged boundaries makes both audio jobs due again.
    await fi.process_file(str(image), force=True)
    assert await embed_db.schedule_new_jobs(1) >= 2
    queued = await embed_db.claim_batch("clap_audio", 10)
    assert {job["entity_id"] for job in queued} == set(ids)
    fi.storage.close()


@pytest.mark.asyncio
async def test_cue_edits_and_removal_reconcile_the_image(indexer):
    fi, music, config = indexer
    image = music / "Disc.bin"
    image.write_bytes(bytes(200 * 2352))
    cue = music / "Album.cue"
    original = _cue("Album", "Band", image.name).replace("WAVE", "BINARY")
    cue.write_text(original)
    await fi.process_file(str(image))
    before = await fi.db_manager.get_all_tracks()
    assert len(before) == 2
    from kalinka_plugin_localfiles.embedder.embedder_db import AsyncEmbedderDb
    jobs = AsyncEmbedderDb(config)
    await jobs.schedule_new_jobs(1)
    claims = await jobs.claim_batch("clap_audio", 2)
    assert len(claims) == 2
    cue.write_text(original.replace('"Two"', '"Renamed"'))
    await fi.handle_incremental_changes({("file_closed", str(cue))})
    after = await fi.db_manager.get_all_tracks()
    assert {t["id"] for t in after} == {t["id"] for t in before}
    assert {t["title"] for t in after} == {"One", "Renamed"}
    cue.write_text(original.replace("00:00:30", "00:00:31"))
    await fi.run_scan()
    adjusted = await fi.db_manager.get_all_tracks()
    assert {t["id"] for t in adjusted} == {t["id"] for t in before}
    for job in claims:
        assert not await jobs.complete_clap_job(job["id"], job["entity_id"], b"stale", 1)
    assert await jobs.schedule_new_jobs(1) >= 2
    cue.unlink()
    await fi.handle_incremental_changes({("path_removed", str(cue))})
    assert await fi.db_manager.get_all_tracks() == []


@pytest.mark.asyncio
async def test_mixed_mode_bin_excludes_data_and_its_pregap(indexer):
    from kalinka_plugin_localfiles.cue_audio import CueSegment, CueWave, open_pcm
    from kalinka_plugin_localfiles.input_module_db import LocalFilesInputModuleDb
    from kalinka_plugin_localfiles.localfiles import LocalFilesInputModule

    fi, music, config = indexer
    image = music / "mixed.bin"
    image.write_bytes(b"A" * 2352 + b"D" * (2 * 2352) + b"B" * 2352)
    (music / "mixed.cue").write_text(
        'FILE "mixed.bin" BINARY\n'
        'TRACK 01 AUDIO\nINDEX 01 00:00:00\n'
        'TRACK 02 MODE1/2352\nINDEX 00 00:00:01\nINDEX 01 00:00:02\n'
        'TRACK 03 AUDIO\nINDEX 01 00:00:03\n'
    )
    await fi.process_file(str(image))
    rows = sorted(await fi.db_manager.get_all_tracks(), key=lambda row: row["track_number"])
    assert [r["track_number"] for r in rows] == [1, 3]
    db = LocalFilesInputModuleDb(config)
    module = LocalFilesInputModule(config, db, storage_source=lambda: fi.storage)
    module._music_folders = [str(music)]
    assert (await module.get_track_source(rows[0]["id"])).disc_image is None
    assert await module.get_content_info("image_" + rows[0]["cue_file_id"]) is None
    storage = fi.storage.for_path(str(image))
    for row, sample in zip(rows, [b"A", b"B"]):
        with CueWave(CueSegment.decode(row["cue_segment"]), open_pcm(storage, str(image))) as stream:
            stream.seek(44)
            assert stream.read() == sample * 2352


@pytest.mark.asyncio
async def test_returning_cue_image_restores_only_unchanged_audio_windows(indexer):
    from kalinka_plugin_localfiles.embedder.embedder_db import AsyncEmbedderDb

    fi, music, config = indexer
    image = music / "Disc.bin"
    image.write_bytes(bytes(200 * 2352))
    cue = music / "Disc.cue"
    original = _cue("Album", "Band", image.name).replace("WAVE", "BINARY")
    original += 'TRACK 03 AUDIO\nTITLE "Three"\nINDEX 01 00:01:00\n'
    cue.write_text(original)
    await fi.process_file(str(image))
    db = AsyncEmbedderDb(config)
    await db.schedule_new_jobs(1)
    for job in await db.claim_batch("clap_audio", 3):
        assert await db.complete_clap_job(job["id"], job["entity_id"], b"audio", 1)
    cue.unlink()
    await fi.process_file(str(image))
    cue.write_text(original.replace("00:00:30", "00:00:31"))
    await fi.process_file(str(image))
    assert await db.restore_snapshot(1) == 1
    tracks = sorted(await fi.db_manager.get_all_tracks(), key=lambda r: r["track_number"])
    assert [r["embedding_clap_audio"] for r in tracks] == [None, None, b"audio"]


@pytest.mark.asyncio
async def test_sidecar_symlink_outside_music_folder_is_ignored(indexer):
    fi, music, config = indexer
    image = music / "Disc.bin"
    image.write_bytes(bytes(200 * 2352))
    target = music.parent / "outside.cue"
    target.write_text(_cue("Album", "Band", image.name).replace("WAVE", "BINARY"))
    (music / "Disc.cue").symlink_to(target)
    await fi.process_file(str(image))
    assert await fi.db_manager.get_all_tracks() == []


@contextlib.contextmanager
def _cue_sheets_refused(monkeypatch):
    open_local = LocalStorage.open

    def refuse_cue(self, path, **kwargs):
        if path.endswith(".cue"):
            raise PermissionError(errno.EACCES, "Permission denied", path)
        return open_local(self, path, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(LocalStorage, "open", refuse_cue)
        yield


def _two_track_image(music, suffix):
    image = music / f"Disc.{suffix}"
    if suffix == "bin":
        image.write_bytes(bytes(200 * 2352))
    else:
        sf.write(str(image), np.zeros(44100, dtype="float32"), 44100, format="FLAC")
    kind = "BINARY" if suffix == "bin" else "WAVE"
    (music / "Disc.cue").write_text(_cue("Album", "Band", image.name).replace("WAVE", kind))
    return image


@pytest.mark.asyncio
async def test_an_image_plays_whole_while_its_cue_is_refused(indexer, monkeypatch):
    fi, music, config = indexer
    image = _two_track_image(music, "flac")

    with _cue_sheets_refused(monkeypatch):
        await fi.process_file(str(image))
    whole = await _row(config, "SELECT count(*) AS n, max(cue_segment) AS segment FROM tracks")
    assert whole == {"n": 1, "segment": None}

    await fi.run_scan()

    assert sorted(t["title"] for t in await fi.db_manager.get_all_tracks()) == ["One", "Two"]


@pytest.mark.parametrize("suffix", ["flac", "bin"])
@pytest.mark.asyncio
async def test_a_split_image_keeps_its_tracks_while_its_cue_is_refused(indexer, monkeypatch, suffix):
    fi, music, config = indexer
    image = _two_track_image(music, suffix)
    await fi.process_file(str(image))
    split = {t["id"]: t["title"] for t in await fi.db_manager.get_all_tracks()}
    assert sorted(split.values()) == ["One", "Two"]

    with _cue_sheets_refused(monkeypatch):
        await fi.run_scan()

    assert {t["id"]: t["title"] for t in await fi.db_manager.get_all_tracks()} == split


@pytest.mark.parametrize(("suffix", "subtype", "precision"), [("flac", "PCM_24", 24), ("wav", "PCM_32", 32)])
@pytest.mark.asyncio
async def test_high_resolution_cue_serves_source_precision(indexer, suffix, subtype, precision):
    import struct
    from kalinka_plugin_localfiles.input_module_db import LocalFilesInputModuleDb
    from kalinka_plugin_localfiles.localfiles import LocalFilesInputModule

    fi, music, config = indexer
    image = music / f"Disc.{suffix}"
    rate = 192000
    rng = np.random.default_rng(19)
    samples = rng.integers(-(2**31), 2**31, (rate, 2), dtype=np.int32)
    if precision == 24:
        samples &= -256
    sf.write(image, samples, rate, subtype=subtype)
    (music / "Disc.cue").write_text(_cue("Album", "Band", image.name))
    await fi.process_file(str(image))
    db = LocalFilesInputModuleDb(config)
    module = LocalFilesInputModule(config, db, storage_source=lambda: fi.storage)
    module._music_folders = [str(music)]
    tracks = sorted(await fi.db_manager.get_all_tracks(), key=lambda r: r["track_number"])
    boundary = rate * 30 // 75
    assert len(tracks) == 2
    source = await module.get_track_source(tracks[1]["id"])
    assert source.disc_image.start_frame == boundary
    assert source.disc_image.end_frame == rate
    assert source.disc_image.sample_rate_hz == rate
    disc = await module.get_content_info(source.disc_image.asset.asset_id)
    assert str(disc.local_path) == str(image)
    for track, reference in zip(tracks, [samples[:boundary], samples[boundary:]]):
        width = precision // 8
        expected = reference.astype("<i4").view("u1").reshape(-1, 4)[:, -width:].tobytes()
        content = await module.get_content_info(track["id"])
        with content.reader() as wav:
            prefix = wav.read(20)
            fmt = wav.read(struct.unpack_from("<I", prefix, 16)[0])
            # Chromium rejects 24 valid bits in a 32-bit WAV container.
            assert struct.unpack("<HHIIHH", fmt) == (
                1, 2, rate, rate * 2 * width, 2 * width, precision
            )
            assert wav.read(8) == struct.pack("<4sI", b"data", len(expected))
            data_offset = wav.tell()
            assert content.size == data_offset + len(expected)
            assert struct.unpack_from("<I", prefix, 4)[0] == content.size - 8
            assert wav.read(1) + wav.read(7) + wav.read() == expected
            wav.seek(data_offset - 2)
            assert wav.read(7) == struct.pack("<I", len(expected))[-2:] + expected[:5]
            wav.seek(data_offset + 101)
            assert wav.read(17) == expected[101:118]
            wav.seek(-5, 2)
            assert wav.read(10) == expected[-5:]
            assert wav.read() == b""
    fi.storage.close()
