"""Migration and recovery of credentials across upgrades and restarts."""

import base64
import json
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from kalinka_server import device_secrets
from kalinka_server.config_overrides import load_overrides, save_overrides
from kalinka_server.device_secrets import DeviceKeyError, ENVELOPE, key_path

SAVED = {
    "base_config.server.port": 9001,
    "base_config.server.manage_box": True,
    "input_modules.localfiles.music_sources": [
        {
            "kind": "smb",
            "id": "source1",
            "location": {"host": "nas.local", "path": "music"},
            "authentication": {
                "mode": "account",
                "username": "listener",
                "password": "private-smb",
            },
        }
    ],
    "input_modules.jamendo.client_id": "private-client-id",
    "devices.absent.custom": "private-extension",
    "base_config.legacy": [{"api_key": "private-key"}],
}


def test_migration_hides_all_plugin_data_and_keeps_supervisor_settings(
    tmp_path, caplog
):
    config = tmp_path / "etc/kalinka/kalinka_conf.cfg"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps(SAVED))
    assert load_overrides(str(config)) == SAVED
    key = key_path(config)
    assert key == tmp_path / "var/lib/kalinka/private/config.key"
    assert (
        stat.S_IMODE(key.stat().st_mode) == stat.S_IMODE(config.stat().st_mode) == 0o600
    )
    assert stat.S_IMODE(key.parent.stat().st_mode) == 0o700
    assert key.stat().st_size == 32
    raw = config.read_text()
    assert "private-" not in raw + caplog.text
    assert "nas.local" not in raw
    assert set(json.loads(raw)) == {
        "base_config.server.port",
        "base_config.server.manage_box",
        ENVELOPE,
    }
    assert load_overrides(str(config)) == SAVED
    assert config.read_text() == raw
    save_overrides(str(config), SAVED)
    assert raw != config.read_text()
    assert load_overrides(str(config)) == SAVED
    save_overrides(str(config), {})
    assert json.loads(config.read_bytes()) == {}


@pytest.mark.parametrize(
    "damage", ["missing", "wrong", "short", "readable", "link", "tamper", "version"]
)
def test_unlock_failure_does_not_overwrite_saved_state(tmp_path, damage, caplog):
    config = tmp_path / "overrides"
    save_overrides(str(config), SAVED)
    key = key_path(config)
    if damage == "missing":
        key.unlink()
    elif damage == "wrong":
        key.write_bytes(os.urandom(32))
    elif damage == "short":
        key.write_bytes(b"x")
    elif damage == "readable":
        key.chmod(0o644)
    elif damage == "link":
        key.rename(tmp_path / "moved")
        key.symlink_to(tmp_path / "moved")
    else:
        data = json.loads(config.read_bytes())
        if damage == "tamper":
            value = bytearray(base64.b64decode(data[ENVELOPE]["sealed"]))
            value[-1] ^= 1
            data[ENVELOPE]["sealed"] = base64.b64encode(value).decode()
        else:
            data[ENVELOPE]["version"] = 2
        config.write_text(json.dumps(data))
    before = config.read_bytes()
    with pytest.raises(DeviceKeyError) as error:
        load_overrides(str(config))
    with pytest.raises(DeviceKeyError):
        save_overrides(str(config), {})
    assert before == config.read_bytes()
    assert "private-" not in str(error.value) + caplog.text
    if damage == "missing":
        assert not key.exists()


def test_failed_migration_keeps_original_until_atomic_publication(
    tmp_path, monkeypatch
):
    config = tmp_path / "overrides"
    config.write_text(json.dumps(SAVED))

    def fail(source, target):
        assert "private-" not in Path(source).read_text()
        raise OSError("No space")

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail)
        with pytest.raises(OSError):
            load_overrides(str(config))
    assert json.loads(config.read_bytes()) == SAVED
    assert not list(tmp_path.glob(".overrides-*"))
    assert load_overrides(str(config)) == SAVED


def test_concurrent_first_use_keeps_one_device_key(tmp_path):
    config = tmp_path / "overrides"
    with ThreadPoolExecutor(6) as pool:
        sealed = list(
            pool.map(
                lambda _: device_secrets.seal(config, SAVED, create=True), range(12)
            )
        )
    for record in sealed:
        assert device_secrets.unseal(config, record) == (SAVED, False)


def test_migration_refuses_to_replace_a_symlink(tmp_path):
    target = tmp_path / "original"
    target.write_text(json.dumps(SAVED))
    config = tmp_path / "overrides"
    config.symlink_to(target)
    with pytest.raises(OSError):
        load_overrides(str(config))
    assert config.is_symlink()
    assert json.loads(target.read_text()) == SAVED


def test_public_settings_need_no_key_and_remain_editable(tmp_path):
    config = tmp_path / "overrides.json"
    public = {"base_config.server.port": 9001}
    save_overrides(str(config), public)
    assert load_overrides(str(config)) == public
    assert not key_path(config).exists()

    save_overrides(str(config), SAVED)
    raw = json.loads(config.read_bytes())
    raw["base_config.server.port"] = 8000
    config.write_text(json.dumps(raw))
    assert load_overrides(str(config)) == {**SAVED, "base_config.server.port": 8000}


def test_separate_installations_cannot_read_each_others_settings(tmp_path):
    first, second = (tmp_path / box / "etc/kalinka/kalinka_conf.cfg" for box in ("a", "b"))
    for config in first, second:
        save_overrides(str(config), SAVED)
    assert key_path(first).read_bytes() != key_path(second).read_bytes()
    second.write_bytes(first.read_bytes())
    with pytest.raises(DeviceKeyError):
        load_overrides(str(second))
    assert load_overrides(str(first)) == SAVED


@pytest.mark.parametrize("damage", ["directory", "symlink", "empty", "permissions"])
def test_migration_preserves_plaintext_when_key_is_unsafe(tmp_path, damage):
    config = tmp_path / "settings"
    config.write_text(json.dumps(SAVED))
    key = key_path(config)
    if damage == "symlink":
        actual = tmp_path / "elsewhere"
        actual.mkdir(mode=0o700)
        key.parent.symlink_to(actual)
    elif damage == "directory":
        key.parent.mkdir()
        key.parent.chmod(0o755)
    else:
        key.parent.mkdir(mode=0o700)
        key.write_bytes(b"" if damage == "empty" else os.urandom(32))
        key.chmod(0o600 if damage == "empty" else 0o640)
    before = config.read_bytes()
    with pytest.raises(DeviceKeyError):
        load_overrides(str(config))
    assert config.read_bytes() == before
    if damage == "symlink":
        assert not list(actual.iterdir())


def test_a_legacy_addition_cannot_override_an_encrypted_record(tmp_path):
    config = tmp_path / "settings"
    save_overrides(str(config), SAVED)
    raw = json.loads(config.read_bytes())
    raw["input_modules.localfiles.music_sources"] = []
    config.write_text(json.dumps(raw))
    with pytest.raises(DeviceKeyError):
        load_overrides(str(config))
    assert json.loads(config.read_bytes()) == raw


def test_adding_a_new_plaintext_plugin_migrates_just_once(tmp_path):
    config = tmp_path / "settings"
    save_overrides(str(config), SAVED)
    key = key_path(config).read_bytes()
    extra = {"input_modules.uninstalled.option": "legacy-value"}
    config.write_text(json.dumps(json.loads(config.read_bytes()) | extra))
    assert load_overrides(str(config)) == SAVED | extra
    migrated = config.read_bytes()
    assert b"legacy-value" not in migrated
    assert load_overrides(str(config)) == SAVED | extra
    assert config.read_bytes() == migrated
    assert key_path(config).read_bytes() == key


def test_a_directory_sync_failure_after_rename_keeps_the_committed_state(
    tmp_path, monkeypatch, caplog
):
    from kalinka_server import config_overrides

    def fail(path):
        raise OSError("sync failed")

    config = tmp_path / "settings"
    monkeypatch.setattr(config_overrides, "sync_directory", fail)
    save_overrides(str(config), SAVED)
    assert load_overrides(str(config)) == SAVED
    assert "could not be synced" in caplog.text
