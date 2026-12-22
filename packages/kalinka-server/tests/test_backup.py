"""A portable archive rekeys only the settings and never transplants an identity."""

import io
import json
import os
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from kalinka_server.backup import archive
from kalinka_server.backup.archive import BackupError, Reader
from kalinka_server.backup.storage import Installation
from kalinka_server.collections.store import CollectionStore
from kalinka_server.config_overrides import load_overrides, save_overrides
from kalinka_server.device_secrets import key_path
from kalinka_server.dsp_profiles import DspProfiles, RewImport

KEY = os.urandom(32)
SETTINGS = {
    "base_config.server.service_name": "Sea room",
    "input_modules.localfiles.music_sources": [
        {
            "id": "nas",
            "kind": "smb",
            "location": {"host": "music.local", "path": "albums"},
            "authentication": {"username": "listener", "password": "nas-secret"},
        }
    ],
}


def install(root):
    box = Installation(root)
    box.config.parent.mkdir(parents=True)
    box.state.mkdir(parents=True)
    return box


def create(box):
    output = io.BytesIO()
    with box.exclusive():
        box.create(output, KEY)
    return output.getvalue()


def restore(box, data, key=KEY):
    with box.exclusive():
        box.restore(Reader(io.BytesIO(data), key))


def suggestion_scores(box):
    """Smart Search suggestions as tested against the library now in ``box``."""
    scores = box.state / "server/ai_suggestions.json"
    scores.parent.mkdir(exist_ok=True)
    scores.write_text('{"scores": {"cozy evening jazz": 0.9}}')
    return scores


@pytest.fixture
def source(tmp_path):
    box = install(tmp_path / "old")
    save_overrides(str(box.config), SETTINGS)
    (box.state / "server_id").write_text("original-device")
    (box.state / "pending_installs.json").write_text("ignore")
    (box.state / "renderers.json").write_text(
        '{"renderers":{"amp":{"replaygain":"track"}}}'
    )
    (box.state / "kalinka_state.json").write_text(
        json.dumps(
            {
                "track_list": [],
                "playback_state": {},
                "playback_mode": {
                    "shuffle": False,
                    "repeat_single": False,
                    "repeat_all": False,
                },
            }
        )
    )
    return box


async def test_restore_after_reflash_preserves_playlists_library_dsp_and_identity(
    source, tmp_path
):
    from kalinka_plugin_localfiles.db_schema import init_db

    db = CollectionStore(str(source.state / "collections.db"))
    await db.open()
    await db.close()
    with closing(sqlite3.connect(source.state / "collections.db")) as conn, conn:
        conn.execute("INSERT INTO collections VALUES ('id', 'My jazz', '', 1, 2)")
    profiles = DspProfiles(source.state)
    profiles.publish(
        RewImport(name="Studio", shared="Filter 1: ON PK Fc 500 Hz Gain -3 dB Q 1")
    )
    await init_db(str(source.state / "localfiles.db"))
    with closing(sqlite3.connect(source.state / "localfiles.db")) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("INSERT INTO favorites VALUES ('track','precious',1)")
        conn.commit()
        assert (source.state / "localfiles.db-wal").stat().st_size > 0
        data = create(source)
    assert data != create(source)
    for item in (
        b"nas-secret",
        b"My jazz",
        b"music.local",
        b"renderers.json",
        KEY,
        key_path(source.config).read_bytes(),
    ):
        assert item not in data
    manifest = Reader(io.BytesIO(data), KEY).verify()
    assert set(manifest.files) == set(archive.LIMITS)
    new = install(tmp_path / "new")
    (new.state / "server_id").write_text("new-device")
    (new.state / "collections.db-wal").write_bytes(b"stale")
    restore(new, data)
    assert (new.state / "server_id").read_text() == "new-device"
    assert not (new.state / "pending_installs.json").exists()
    assert not (new.state / "collections.db-wal").exists()
    assert load_overrides(str(new.config)) == SETTINGS
    assert b"nas-secret" not in new.config.read_bytes()
    assert key_path(source.config).read_bytes() != key_path(new.config).read_bytes()
    assert new.config.read_bytes() != source.config.read_bytes()
    assert DspProfiles(new.state).options() == profiles.options()
    with closing(sqlite3.connect(new.state / "localfiles.db")) as conn:
        assert conn.execute("SELECT item_id FROM favorites").fetchone() == ("precious",)
    with closing(sqlite3.connect(new.state / "collections.db")) as conn:
        assert conn.execute("SELECT name FROM collections").fetchone() == ("My jazz",)
    for name in ("kalinka_state.json", "renderers.json"):
        assert (new.state / name).read_bytes() == (source.state / name).read_bytes()
        assert stat.S_IMODE((new.state / name).stat().st_mode) == 0o600


def test_existing_device_keeps_its_key_and_clears_stale_state(source, tmp_path):
    new = install(tmp_path / "new")
    save_overrides(str(new.config), {"devices.old.value": "other"})
    key = key_path(new.config).read_bytes()
    (new.state / "collections.db").write_bytes(b"old")
    restore(new, create(source))
    assert load_overrides(str(new.config)) == SETTINGS
    assert key_path(new.config).read_bytes() == key
    assert not (new.state / "collections.db").exists()


def test_legacy_source_can_be_backed_up_without_rewriting_it(source):
    source.config.write_text(json.dumps(SETTINGS))
    key_path(source.config).unlink()
    data = create(source)
    assert json.loads(source.config.read_bytes()) == SETTINGS
    assert not key_path(source.config).exists()
    restore(source, data)
    assert b"nas-secret" not in source.config.read_bytes()
    assert load_overrides(str(source.config)) == SETTINGS


def test_corruption_and_wrong_key_leave_destination_untouched(source, tmp_path):
    data = create(source)
    box = install(tmp_path / "target")
    box.config.write_text('{"base_config.server.port": 8123}')
    before = box.config.read_bytes()
    for payload, key in (
        (data, os.urandom(32)),
        (data + b"x", KEY),
        (data[:-1], KEY),
        (data[:8] + b"\x10" + data[9:], KEY),
        (data[:-1] + bytes([data[-1] ^ 1]), KEY),
    ):
        with pytest.raises(BackupError):
            restore(box, payload, key)
        assert box.config.read_bytes() == before
        assert list(box.state.iterdir()) == []


def test_full_restore_drops_suggestions_tested_against_the_old_library(
    source, tmp_path, monkeypatch
):
    from kalinka_server.config_model import SearchConfig
    from kalinka_server.suggestions import SuggestionEngine

    box = install(tmp_path / "target")
    scores = suggestion_scores(box)
    unrelated = scores.with_name("unrelated.json")
    unrelated.write_text("keep")
    monkeypatch.setenv("KALINKA_PREFIX", str(box.root))
    assert Path(SuggestionEngine(lambda: None, SearchConfig())._cache_path) == scores

    restore(box, create(source))

    assert not scores.exists()
    assert unrelated.read_text() == "keep"


def test_restore_does_not_follow_a_link_to_remove_suggestions(source, tmp_path):
    box = install(tmp_path / "target")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "ai_suggestions.json").write_text("not Kalinka's")
    (box.state / "server").symlink_to(elsewhere, target_is_directory=True)

    restore(box, create(source))

    assert (elsewhere / "ai_suggestions.json").read_text() == "not Kalinka's"
    assert load_overrides(str(box.config)) == SETTINGS


@pytest.mark.parametrize("stray", ["server", "server/ai_suggestions.json"])
def test_restore_goes_ahead_where_no_suggestions_could_be_saved(
    source, tmp_path, stray
):
    """A file where the directory belongs, or a directory where the file does."""
    box = install(tmp_path / "target")
    blocked = box.state / stray
    blocked.parent.mkdir(exist_ok=True)
    if stray == "server":
        blocked.write_text("in the way")
    else:
        blocked.mkdir()

    restore(box, create(source))

    assert load_overrides(str(box.config)) == SETTINGS
    assert blocked.exists()


def test_a_refused_backup_leaves_the_suggestions_tested(source, tmp_path):
    box = install(tmp_path / "target")
    scores = suggestion_scores(box)
    with pytest.raises(BackupError):
        restore(box, create(source), os.urandom(32))
    assert scores.exists()


def test_rolled_back_restore_leaves_no_suggestions_from_either_library(
    source, tmp_path, monkeypatch
):
    data = create(source)
    box = install(tmp_path / "target")
    box.config.write_text("{}")
    (box.state / "renderers.json").write_text("original")
    scores = suggestion_scores(box)
    real = os.replace

    def fail(src, dst):
        if Path(dst) == box.config:
            raise OSError("interrupted while switching settings")
        real(src, dst)

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError):
        restore(box, data)
    assert (box.state / "renderers.json").read_text() == "original"
    assert not scores.exists()


def test_failed_switch_rolls_back_every_original_and_sidecar(
    source, tmp_path, monkeypatch
):
    data = create(source)
    box = install(tmp_path / "target")
    box.config.write_text("{}")
    (box.state / "renderers.json").write_text("original")
    (box.state / "collections.db-wal").write_bytes(b"old")
    real = os.replace

    def fail(src, dst):
        if Path(dst).name == "collections.db-wal.old":
            raise OSError("out of space")
        real(src, dst)

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError):
        restore(box, data)
    assert box.config.read_text() == "{}"
    assert not (box.state / "kalinka_state.json").exists()
    assert (box.state / "renderers.json").read_text() == "original"
    assert (box.state / "collections.db-wal").read_bytes() == b"old"
    assert not (box.state / ".kalinka-restore").exists()


def test_power_loss_recovered_before_core_opens_files(source, tmp_path):
    data = tmp_path / "backup"
    data.write_bytes(create(source))
    box = install(tmp_path / "target")
    box.config.write_text("{}")
    program = """
import os, sys
from pathlib import Path
from kalinka_server.backup.archive import Reader
from kalinka_server.backup.storage import Installation
box = Installation(Path(sys.argv[1]))
real = os.replace
def interrupt(src, dst):
    real(src, dst)
    if Path(dst).name == 'kalinka_state.json':
        os._exit(42)
os.replace = interrupt
with box.exclusive():
    box.restore(Reader(open(sys.argv[2], 'rb'), sys.stdin.buffer.read()))
"""
    result = subprocess.run(
        [sys.executable, "-c", program, str(box.root), str(data)],
        input=KEY,
    )
    assert result.returncode == 42
    assert (box.state / "kalinka_state.json").exists()
    with box.exclusive():
        assert box.config.read_text() == "{}"
        assert not (box.state / "kalinka_state.json").exists()


def test_unknown_files_and_invalid_databases_are_refused(source, tmp_path):
    with pytest.raises(BackupError):
        archive.write(
            io.BytesIO(),
            KEY,
            {"kalinka_conf.cfg": io.BytesIO(b"{}"), "../x": io.BytesIO(b"x")},
        )
    out = io.BytesIO()
    archive.write(
        out,
        KEY,
        {"kalinka_conf.cfg": io.BytesIO(b"{}"), "collections.db": io.BytesIO(b"fake")},
    )
    before = source.config.read_bytes()
    with pytest.raises(sqlite3.DatabaseError):
        restore(source, out.getvalue())
    assert source.config.read_bytes() == before


def test_symlink_and_another_active_writer_are_refused(source):
    (source.state / "collections.db").symlink_to(source.config)
    with pytest.raises(BackupError):
        create(source)
    with source.exclusive(), pytest.raises(BackupError):
        create(source)


def test_reordered_chunks_are_detected():
    out = io.BytesIO()
    archive.write(
        out,
        KEY,
        {
            "kalinka_conf.cfg": io.BytesIO(b"{}"),
            "localfiles.db": io.BytesIO(b"a" * archive._CHUNK + b"b" * archive._CHUNK),
        },
    )
    data = out.getvalue()
    size = 4 + len(archive.zlib.compress(b"a" * archive._CHUNK, level=1)) + archive._TAG
    swapped = data[: -2 * size] + data[-size:] + data[-2 * size : -size]
    with pytest.raises(BackupError):
        Reader(io.BytesIO(swapped), KEY).verify()


def test_recovery_never_removes_unrelated_files(source):
    scratch = source.state / ".kalinka-restore"
    scratch.mkdir()
    unrelated = scratch / "family"
    unrelated.write_bytes(b"keep")
    with pytest.raises(BackupError):
        create(source)
    assert unrelated.read_bytes() == b"keep"


def test_supervisor_worker_recovers_broken_settings_without_device_key(source):
    from kalinka_server.backup.__main__ import run

    out = io.BytesIO()
    assert run("create", source, io.BytesIO(KEY), out) == 0
    data = out.getvalue()
    original = key_path(source.config).read_bytes()
    key_path(source.config).unlink()

    preview = io.BytesIO()
    assert run("verify", source, io.BytesIO(KEY + data), preview) == 0
    info = json.loads(preview.getvalue())
    assert set(info) == {"name", "created", "version", "mode", "expanded", "images"}
    assert info["name"] == "Sea room"
    assert not key_path(source.config).exists()

    for content in (source.config.read_bytes(), b"{broken"):
        source.config.write_bytes(content)
        failed = io.BytesIO()
        assert run("create", source, io.BytesIO(KEY), failed) == 3
        assert not failed.getvalue()
        assert source.config.read_bytes() == content

    reply = io.BytesIO()
    assert run("restore", source, io.BytesIO(KEY + data), reply) == 0
    assert not reply.getvalue()
    assert load_overrides(str(source.config)) == SETTINGS
    assert key_path(source.config).read_bytes() != original


@pytest.mark.parametrize(
    "name, damage",
    [
        ("kalinka_state.json", b"corrupt"),
        ("renderers.json", b"corrupt"),
        ("localfiles.db", b"corrupt"),
        ("localfiles.db", b""),
    ],
)
def test_damaged_state_can_be_recovered_without_a_safety_copy(source, name, damage):
    from kalinka_server.backup.__main__ import run

    good = create(source)
    path = source.state / name
    original = path.read_bytes() if path.exists() else None
    path.write_bytes(damage)
    out = io.BytesIO()
    assert run("create", source, io.BytesIO(KEY), out) == 3
    assert not out.getvalue() and path.read_bytes() == damage
    assert run("restore", source, io.BytesIO(KEY + good), out) == 0
    assert (path.read_bytes() if path.exists() else None) == original


def test_unknown_database_schema_blocks_replacement(source):
    from kalinka_server.backup.__main__ import run

    with closing(sqlite3.connect(source.state / "localfiles.db")) as db:
        db.execute("CREATE TABLE newer_library (id INTEGER PRIMARY KEY)")
    with pytest.raises(BackupError, match="Unsupported database schema"):
        run("create", source, io.BytesIO(KEY), io.BytesIO())


def test_operational_failures_do_not_allow_skipping_the_safety_copy(
    source, monkeypatch
):
    from kalinka_server.backup.__main__ import run

    def locked(path):
        raise sqlite3.OperationalError("Database locked")

    (source.state / "localfiles.db").write_bytes(b"locked")
    monkeypatch.setattr("kalinka_server.backup.storage._connect", locked)
    with pytest.raises(sqlite3.OperationalError):
        run("create", source, io.BytesIO(KEY), io.BytesIO())


def test_worker_rejects_corrupt_input_without_leaking_settings(source, monkeypatch):
    data = create(source)
    monkeypatch.setenv("KALINKA_PREFIX", str(source.root))
    before = source.config.read_bytes()
    for command in ("verify", "restore"):
        result = subprocess.run(
            [sys.executable, "-m", "kalinka_server.backup", command],
            input=KEY + data[:-1],
            capture_output=True,
        )
        assert result.returncode == 2
        assert not result.stdout and not result.stderr
        assert source.config.read_bytes() == before


@pytest.mark.parametrize(
    "setting",
    ["input_modules.localfiles.db_path", "input_modules.localfiles.artwork_path"],
)
def test_custom_library_location_requires_manual_migration(source, setting):
    from kalinka_server.backup.__main__ import run

    save_overrides(str(source.config), {setting: "/custom"})
    with pytest.raises(BackupError, match="custom"):
        create(source)
    out = io.BytesIO()
    assert run("create", source, io.BytesIO(KEY), out) == 4
    assert not out.getvalue()
    assert run("settings", source, io.BytesIO(KEY), out) == 0


def test_default_library_location_spelled_differently_is_not_custom(source):
    from kalinka_server.backup.__main__ import run

    save_overrides(
        str(source.config),
        {
            "input_modules.localfiles.db_path": f"{source.state}//localfiles.db",
            "input_modules.localfiles.artwork_path": f"{source.cache}/artwork/",
        },
    )
    out = io.BytesIO()
    assert run("create", source, io.BytesIO(KEY), out) == 0
    assert out.getvalue()


def test_full_recovery_compression_progress_and_cached_artwork(source, tmp_path):
    files = {
        "artwork/album/cover_large.jpg": os.urandom(1024),
        "artwork/artist/enriched_thumbnail.jpg": os.urandom(321),
        "artwork/folder/123/collage.jpg": os.urandom(800),
        "catalog_art/index.json": b'{"art": true}',
        "catalog_art/123-thumb.jpg": os.urandom(40),
        "drives-art/abc.jpg": os.urandom(530),
    }
    for name, data in files.items():
        p = source.cache / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    (source.cache / "private").write_text("skip")
    (source.state / "renderers.json").write_text(
        json.dumps({"renderers": {"x": "A" * (archive._CHUNK * 3)}})
    )
    estimate = source.estimate()
    assert estimate["artwork"] == sum(map(len, files.values()))
    out = io.BytesIO()
    steps = []
    with source.exclusive():
        m = source.create(out, KEY, progress=steps.append)
    assert steps == sorted(set(steps)) and steps[-1] == 100 and len(steps) > 2
    encoded = out.getvalue()
    assert len(encoded) < 100000 and m.total > archive._CHUNK * 3
    assert m.mode == "full" and m.images == len(files)
    assert b"enriched_thumbnail" not in encoded
    box = install(tmp_path / "new")
    (box.cache / "artwork").mkdir(parents=True)
    stale = box.cache / "artwork/stale.jpg"
    stale.write_bytes(b"old")
    (box.cache / "unrelated").write_text("keep")
    with pytest.raises(BackupError):
        restore(box, encoded[:-1])
    assert stale.read_bytes() == b"old"
    restore(box, encoded)
    assert not stale.exists()
    assert (box.cache / "unrelated").read_text() == "keep"
    assert not (box.cache / "private").exists()
    for name, data in files.items():
        assert (box.cache / name).read_bytes() == data


def test_settings_only_leaves_database_queue_renderer_and_artwork_untouched(
    source, tmp_path
):
    (source.state / "localfiles.db").write_bytes(b"even if the index is unreadable")
    out = io.BytesIO()
    with source.exclusive():
        m = source.create(out, KEY, "settings")
    assert m.mode == "settings" and list(m.files) == ["kalinka_conf.cfg"]
    box = install(tmp_path / "new")
    (box.cache / "artwork").mkdir(parents=True)
    files = [
        suggestion_scores(box),
        box.cache / "artwork/artist.jpg",
        box.state / "localfiles.db",
        box.state / "localfiles.db-wal",
        box.state / "renderers.json",
        box.state / "kalinka_state.json",
        box.state / "collections.db",
        box.state / "dsp-profiles.db",
    ]
    for p in files:
        p.write_bytes(b"keep")
    restore(box, out.getvalue())
    assert load_overrides(str(box.config)) == SETTINGS
    assert all(p.read_bytes() == b"keep" for p in files)


def test_failed_switch_rolls_back_artwork_directories(source, tmp_path, monkeypatch):
    (source.cache / "artwork").mkdir(parents=True)
    (source.cache / "artwork/new.jpg").write_bytes(b"new")
    encoded = create(source)
    target = install(tmp_path / "dest")
    (target.cache / "artwork").mkdir(parents=True)
    (target.cache / "artwork/old.jpg").write_bytes(b"old")
    real = os.replace

    def fail(src, dst):
        if Path(dst) == target.config:
            raise OSError("interrupted while switching settings")
        real(src, dst)

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError):
        restore(target, encoded)
    assert (target.cache / "artwork/old.jpg").read_bytes() == b"old"
    assert not (target.cache / "artwork/new.jpg").exists()
    assert not (target.cache / "catalog_art").exists()


def test_artwork_bounds_and_traversal(source):
    for name in [
        "../secret.jpg",
        "artwork/../evil.jpg",
        "/etc/file.jpg",
        "drives-art/a\\b.jpg",
        "unrelated/x.jpg",
        "artwork/key",
    ]:
        assert not archive.artwork_name(name)
    (source.cache / "artwork").mkdir(parents=True)
    (source.cache / "artwork/redirect.jpg").symlink_to(source.config)
    with pytest.raises(BackupError):
        create(source)
    with pytest.raises(BackupError):
        archive._unpack(archive.zlib.compress(bytes(100000)), 200)


def test_v1_legacy_archive_does_not_clear_existing_artwork(tmp_path):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.hashes import SHA256
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    import struct

    header = b"KALINKA\x00\x01" + os.urandom(24)
    cipher = AESGCM(
        HKDF(
            algorithm=SHA256(), length=32, salt=header[9:], info=b"kalinka:backup:v1"
        ).derive(KEY)
    )
    data = json.dumps(SETTINGS).encode()
    manifest = json.dumps(
        dict(
            name="Old",
            server="4.3.0",
            created="2026-02-02T10:30:00+00:00",
            files={"kalinka_conf.cfg": len(data)},
        )
    ).encode()

    def seal(i, value):
        return cipher.encrypt(header[-8:] + struct.pack(">I", i), value, header)

    payload = seal(0, manifest)
    encoded = header + struct.pack(">I", len(payload)) + payload + seal(1, data)
    dest = install(tmp_path / "new")
    (dest.cache / "artwork").mkdir(parents=True)
    (dest.cache / "artwork/old.jpg").write_bytes(b"keep")
    scores = suggestion_scores(dest)
    restore(dest, encoded)
    assert load_overrides(str(dest.config)) == SETTINGS
    assert (dest.cache / "artwork/old.jpg").read_bytes() == b"keep"
    # It replaces the library all the same.
    assert not scores.exists()
