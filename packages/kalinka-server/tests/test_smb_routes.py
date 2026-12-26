"""SMB sign-in, browsing, and the encrypted storage adoption path."""

import asyncio
import logging
import socket
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from kalinka_plugin_localfiles.module_setup import KalinkaPluginLocalFiles
from kalinka_plugin_localfiles.storage import adoption
from kalinka_plugin_sdk import ModuleHealthState, ModuleState
from kalinka_plugin_sdk.inputmodule import InputModule
from kalinka_plugin_sdk.mounts import Mount
from kalinka_plugin_sdk.storage import LocationStatus, StorageLocation
from kalinka_server import server
from kalinka_server.config_model import KalinkaConfig
from kalinka_server.config_overrides import load_overrides
from kalinka_server.drives import ids
from kalinka_server.player_setup import modules
from kalinka_server.storage import manager, smb_routes
from kalinka_server.storage.nfs_discovery import Announcement
from kalinka_server.storage.requests import MountRequests, RequestOutcome
from kalinka_server.storage.smb import ShareRequest, SmbSession
from tests.app_harness import isolate_app, running

SECRET = "private-test-value"
ACCOUNT = dict(host="nas", path="Music", mode="account", username="listener", password=SECRET)
SOURCES = "input_modules.localfiles.music_sources"
SMB = "/server/storage/smb"
NAS_IP = "192.0.2.8"


class _Module(InputModule):
    def module_name(self):
        return "localfiles"


class _Library(KalinkaPluginLocalFiles):
    """The real adopter without indexing workers or any network traffic."""

    async def setup(self, context):
        self._context = context

    async def get_state(self):
        return ModuleState(state=ModuleHealthState.READY)

    async def _music_folder_statuses(self):
        return []

    async def validate_config(self, *args, **kwargs):
        return []

    def get_interface(self):
        return _Module()

    async def shutdown(self):
        self._live_resolvers.close()


class _Mounts(MountRequests):
    """A helper that updates the server's mount table synchronously."""

    def __init__(self, root):
        super().__init__(str(root), str(root))
        self.root = root
        self.mounted = {}
        self.failed = False

    def available(self):
        return True

    @asynccontextmanager
    async def mount_smb(self, key, login):
        if not self.failed:
            self.mount(key, "cifs", login.source, [])
        yield

    def mount(self, key, fstype, source, options):
        point = self.root / key
        (point / "Jazz").mkdir(parents=True, exist_ok=True)
        self.mounted[key] = Mount(str(point), fstype, source)

    def unmount(self, volume_id, eject=False):
        self.mounted.pop(volume_id, None)

    def outcome(self, key):
        return RequestOutcome(not self.failed, None, 0)


@pytest.fixture
async def client(tmp_path, monkeypatch):
    isolate_app(monkeypatch, tmp_path)
    monkeypatch.setattr(modules, "_scan_entry_points", lambda: iter([("localfiles", _Library)]))
    monkeypatch.setattr(adoption, "_readable", lambda _: True)
    monkeypatch.setattr(manager, "_MEDIA_ROOTS", (str(tmp_path),))
    app = await server.create_app(str(tmp_path / "overrides.json"), KalinkaConfig(), {})
    mounts = _Mounts(tmp_path / "volumes")
    storage = app.state.storage
    storage._media_root = str(mounts.root)
    storage._requests = mounts
    storage._mountinfo = lambda: list(mounts.mounted.values())
    app.state.nfs_discovery.exports = lambda: []
    app.state.nfs_discovery.smb_hosts = lambda: {NAS_IP: Announcement("nas.local", "NAS", (NAS_IP,))}
    lookup = AsyncMock(return_value=[
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:db8::8", 445, 0, 0)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (NAS_IP, 445)),
    ])
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    async with running(app) as client:
        client.lookup = lookup
        client.mounts = mounts
        client.storage = storage
        client.io = app.state.drive_io
        yield client


def _jazz(client, key):
    return {"entity_id": ids.folder_id(str(client.mounts.root / key / "Jazz")).to_string}


async def test_smb_sign_in_and_adoption_through_the_running_server(client, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    assert (await client.get("/server/version")).json()["storage"]["smb"]
    assert (await client.get(SMB)).json() == {"hosts": {NAS_IP: "NAS"}, "connected": []}
    signed_in = await client.post(f"{SMB}/connect", json=ACCOUNT)
    assert signed_in.status_code == 200 and SECRET not in signed_in.text
    root = signed_in.json()
    assert root["icon"] == "network_share"
    assert root["catalog"]["on_storage"] and root["can_add"]
    (key,) = client.mounts.mounted
    assert root["id"] == ids.volume_id(key).to_string
    assert (await client.post(f"{SMB}/connect", json=ACCOUNT)).json() == root
    assert (await client.post(f"{SMB}/connect", json=ACCOUNT | {"host": NAS_IP})).json() == root
    assert len(client.mounts.mounted) == 1
    assert (await client.post(f"{SMB}/connect", json=ACCOUNT | {"username": "other"})).status_code == 409
    items = (await client.get("/browse/kalinka:drives:catalog:root")).json()["items"]
    assert any(item["id"] == root["id"] for item in items)

    file = tmp_path / "overrides.json"
    assert SOURCES not in load_overrides(str(file))
    target = _jazz(client, key)
    result = await client.post("/server/storage/adopt", json=target)
    assert result.status_code == 200 and SECRET not in result.text
    assert SECRET not in file.read_text()
    saved = load_overrides(str(file))[SOURCES][-1]
    assert saved["kind"] == "smb"
    assert saved["location"] == {"host": NAS_IP, "port": 445, "path": "Music/Jazz"}
    assert saved["authentication"]["password"] == SECRET
    config = await client.get("/server/config")
    assert SECRET not in config.text and SECRET not in caplog.text
    assert any(key.endswith(".authentication.password") for key in config.json()["secrets_set"])
    status = (await client.get("/server/storage/location", params=target)).json()
    assert status["library"]["holds"] and status["library"]["removable"]
    assert status["smb"] and status["volume_id"] == key and status["subpath"] == "Jazz"
    assert (await client.post("/server/storage/adopt", json=target)).is_success
    assert len([r for r in load_overrides(str(file))[SOURCES] if r["kind"] == "smb"]) == 1
    assert (await client.post("/server/storage/release", json=target)).is_success
    assert all(r["kind"] != "smb" for r in load_overrides(str(file)).get(SOURCES, []))


@pytest.mark.parametrize("saved_host", [NAS_IP, "nas.local"])
async def test_discovery_recognizes_an_existing_library_root_and_its_subfolders(client, tmp_path, saved_host):
    record = {
        "kind": "smb",
        "location": {"host": saved_host, "path": "Music"},
        "authentication": {"mode": "guest"},
    }
    config = (await client.get("/server/config")).json()
    response = await client.put("/server/config", json={
        "schema_version": config["schema_version"], "changes": {SOURCES: [record]},
    })
    assert response.is_success
    file = str(tmp_path / "overrides.json")
    before = load_overrides(file)[SOURCES]
    hosts = (await client.get(SMB)).json()["hosts"]
    opened = await client.post(f"{SMB}/connect", json=ACCOUNT | {"host": next(iter(hosts))})
    assert opened.is_success
    client.lookup.assert_not_awaited()
    (key,) = client.mounts.mounted
    root = {"entity_id": opened.json()["id"]}
    for target, exact in [(root, True), (_jazz(client, key), False)]:
        status = (await client.get("/server/storage/location", params=target)).json()["library"]
        assert status["holds"] and status["removable"] is exact
        assert (await client.post("/server/storage/adopt", json=target)).is_success
    assert load_overrides(file)[SOURCES] == before
    assert (await client.post("/server/storage/release", json=root)).is_success
    assert not load_overrides(file).get(SOURCES)


async def test_mount_and_native_client_use_one_address_even_if_dns_changes(client, tmp_path, monkeypatch):
    probe = Mock(return_value=True)
    monkeypatch.setattr(adoption, "_readable", probe)
    login = ACCOUNT | {"host": "nas.local", "port": 1445}
    assert (await client.post(f"{SMB}/connect", json=login)).is_success
    (key,) = client.mounts.mounted
    assert client.mounts.mounted[key].source == f"//{NAS_IP}/Music"
    assert client.storage.volume(key).device == f"//{NAS_IP}/Music"
    assert (await client.get(SMB)).json()["connected"] == [f"smb://{NAS_IP}:1445/Music"]
    client.lookup.side_effect = socket.gaierror()
    assert (await client.post("/server/storage/adopt", json=_jazz(client, key))).is_success
    location = {"host": NAS_IP, "port": 1445, "path": "Music/Jazz"}
    assert probe.call_args.args[0].location.model_dump() == location
    saved = load_overrides(str(tmp_path / "overrides.json"))[SOURCES][-1]
    assert saved["location"] == location
    client.lookup.assert_awaited_once_with("nas.local", 1445, type=socket.SOCK_STREAM)


async def test_manual_ipv6_only_name_uses_the_same_numeric_address_in_the_library(client, tmp_path):
    client.lookup.return_value = [
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("fe80::8", 445, 0, 2)),
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:db8::8", 445, 0, 0)),
    ]
    opened = await client.post(f"{SMB}/connect", json={"host": "nas.local", "path": "Music", "mode": "guest"})
    assert opened.is_success
    assert (await client.get(SMB)).json()["connected"] == ["smb://[2001:db8::8]/Music"]
    assert (await client.post("/server/storage/adopt", json={"entity_id": opened.json()["id"]})).is_success
    source = load_overrides(str(tmp_path / "overrides.json"))[SOURCES][-1]
    assert source["location"]["host"] == "2001:db8::8"


async def test_no_address_means_no_mount_or_library_source(client, tmp_path):
    client.lookup.side_effect = socket.gaierror()
    answer = await client.post(f"{SMB}/connect", json=ACCOUNT)
    assert answer.status_code == 503 and SECRET not in answer.text
    assert not client.mounts.mounted and not client.storage.connected_smb()
    assert SOURCES not in load_overrides(str(tmp_path / "overrides.json"))


async def test_failed_and_malformed_sign_ins_never_echo_or_register_credentials(client, caplog):
    caplog.set_level(logging.DEBUG)
    client.mounts.failed = True
    for change in (
        {"host": "user:pass@nas"},
        {"path": "Music\\..\\Other"},
        {"mode": "guest"},
        {"password": SECRET + "\n"},
        {"port": 0},
        {"username": ""},
    ):
        answer = await client.post(f"{SMB}/connect", json=ACCOUNT | change)
        assert answer.status_code == 422 and SECRET not in answer.text
    plain = await client.post(f"{SMB}/connect", json=ACCOUNT, headers={"Content-Type": "text/plain"})
    assert plain.status_code == 415 and SECRET not in plain.text
    assert not client.mounts.mounted
    answer = await client.post(f"{SMB}/connect", json=ACCOUNT)
    assert answer.status_code == 403 and SECRET not in answer.text
    assert not (await client.get(SMB)).json()["connected"]
    assert SECRET not in caplog.text


async def test_list_shares_uses_standard_input_and_only_offers_disks(client, monkeypatch):
    def listing(args, **kwargs):
        assert SECRET not in repr(args) and SECRET.encode() in kwargs["input"]
        return SimpleNamespace(returncode=0, stdout=b"Disk|Music|\nIPC|IPC$|\nDisk|admin$|\nPrinter|X|\n")

    monkeypatch.setattr(smb_routes.subprocess, "run", listing)
    answer = await client.post(f"{SMB}/list", json=ACCOUNT)
    assert answer.json() == {"shares": ["Music"]}


async def test_a_server_without_share_listing_can_still_open_a_known_folder(client, monkeypatch):
    monkeypatch.setattr(smb_routes, "_list_shares", Mock(side_effect=FileNotFoundError()))
    answer = await client.post(f"{SMB}/list", json=ACCOUNT)
    assert answer.status_code == 503 and SECRET not in answer.text
    assert (await client.post(f"{SMB}/connect", json=ACCOUNT)).is_success


async def test_guest_and_account_are_bound_to_separate_mounts_across_reload(client, tmp_path):
    guest = {"host": "nas", "path": "Public", "mode": "guest"}
    for login in (guest, ACCOUNT):
        assert (await client.post(f"{SMB}/connect", json=login)).is_success
    public, private = client.mounts.mounted
    for key in (private, public):
        assert (await client.post("/server/storage/adopt", json=_jazz(client, key))).is_success
    overrides = load_overrides(str(tmp_path / "overrides.json"))
    assert not overrides.get("base_config.storage.mounts")
    account, guest = [s for s in overrides[SOURCES] if s["kind"] == "smb"]
    assert guest["authentication"] == {"mode": "guest"}
    assert account["authentication"]["password"] == SECRET
    client.mounts.mounted.clear()
    await client.storage.refresh()
    assert not (await client.get(SMB)).json()["connected"]


async def test_native_probe_failure_preserves_the_mount_and_does_not_save(client, tmp_path, monkeypatch):
    monkeypatch.setattr(adoption, "_readable", Mock(side_effect=PermissionError(SECRET)))
    assert (await client.post(f"{SMB}/connect", json=ACCOUNT)).is_success
    (key,) = client.mounts.mounted
    answer = await client.post("/server/storage/adopt", json=_jazz(client, key))
    assert answer.status_code == 422 and SECRET not in answer.text
    assert SOURCES not in load_overrides(str(tmp_path / "overrides.json"))
    assert (await client.get(SMB)).json()["connected"] == [f"smb://{NAS_IP}/Music"]


@pytest.mark.parametrize("startup", [True, False])
async def test_nfs_is_saved_with_the_library_and_remounted_only_when_selected(client, tmp_path, startup):
    share = {"host": "nas", "export": "/music"}
    opened = await client.post("/server/storage/shares/open", json=share)
    assert opened.is_success
    (key,) = client.mounts.mounted
    overrides_file = str(tmp_path / "overrides.json")
    assert not load_overrides(overrides_file).get("base_config.storage.mounts")
    target = _jazz(client, key)
    assert (await client.get("/server/storage/location", params=target)).json()["mount_at_start"]
    result = await client.post("/server/storage/adopt", json=target | {"mount_at_start": startup})
    assert result.is_success
    saved = load_overrides(overrides_file)
    (mount,) = saved["base_config.storage.mounts"]
    assert mount["id"] == key and mount["at_start"] == startup and mount["read_only"]
    assert saved[SOURCES][-1]["kind"] == "local"
    assert saved[SOURCES][-1]["location"]["path"] == str(client.mounts.root / key / "Jazz")
    client.mounts.mounted.clear()
    client.storage._mount_at_start()
    assert (key in client.mounts.mounted) == startup


async def test_a_temporary_sign_in_cannot_be_saved_as_a_local_folder_or_startup_mount(client):
    assert (await client.post(f"{SMB}/connect", json=ACCOUNT)).is_success
    (key,) = client.mounts.mounted
    point = str(client.mounts.root / key)
    assert point not in (await client.get("/server/storage/folders")).text
    assert (await client.get("/server/storage/folders", params={"path": point})).status_code == 404
    devices = (await client.get("/server/storage/devices")).json()["devices"]
    row = next(d for d in devices if d["id"] == key)
    assert row["can_unmount"] and not row["can_edit"] and not row["can_set_at_start"]
    endpoint = f"/server/storage/devices/{key}"
    assert (await client.put(endpoint, json={"at_start": True})).status_code == 409
    assert (await client.post(f"{endpoint}/unmount")).is_success
    assert not (await client.get(SMB)).json()["connected"]
    assert (await client.post("/server/storage/adopt", json=_jazz(client, key))).status_code == 404


async def test_a_sign_in_is_never_offered_to_another_module_or_outside_its_mount(client):
    assert (await client.post(f"{SMB}/connect", json=ACCOUNT)).is_success
    (key,) = client.mounts.mounted
    location = StorageLocation(volume_id=key, path=str(client.mounts.root / key))
    for wrong in ({"path": "/tmp"}, {"subpath": "../Other"}, {"subpath": "Jazz"}):
        assert await client.storage.location_status(location.model_copy(update=wrong)) is None
    other = Mock()
    client.storage._adopters = lambda: [manager.Adopter("other", "Other", other)]
    assert await client.storage.location_status(location) is None
    other.smb_folder.assert_not_called()
    other.location_status.assert_not_called()


async def test_an_unknown_mount_outcome_discards_the_sign_in_and_requests_cleanup(client, monkeypatch):
    async def timeout(key, wait):
        await client.storage.refresh()
        return None

    monkeypatch.setattr(client.storage, "answer", timeout)
    answer = await client.post(f"{SMB}/connect", json=ACCOUNT)
    assert answer.status_code == 503 and SECRET not in answer.text
    assert not (await client.get(SMB)).json()["connected"]
    assert not client.mounts.mounted


async def test_core_shutdown_drops_only_its_temporary_smb_mounts(client):
    assert (await client.post(f"{SMB}/connect", json=ACCOUNT)).is_success
    share = {"host": "nas", "export": "/music"}
    assert (await client.post("/server/storage/shares/open", json=share)).is_success
    await client.storage.stop()
    assert [m.fs_type for m in client.mounts.mounted.values()] == ["nfs4"]
    assert not client.storage.connected_smb()


async def test_custom_smb_ports_are_distinct_and_survive_the_handoff(client, tmp_path):
    client.lookup.side_effect = AssertionError("literal addresses do not need DNS")
    login = ACCOUNT | {"host": "[::1]", "port": 1445, "path": "Music/Jazz"}
    opened = await client.post(f"{SMB}/connect", json=login)
    assert opened.is_success
    assert (await client.get(SMB)).json()["connected"] == ["smb://[::1]:1445/Music/Jazz"]
    assert (await client.post("/server/storage/adopt", json={"entity_id": opened.json()["id"]})).is_success
    source = load_overrides(str(tmp_path / "overrides.json"))[SOURCES][-1]
    assert source["location"] == {"host": "::1", "port": 1445, "path": "Music/Jazz"}


async def test_only_adoption_supplies_the_mount_login(client):
    library = SimpleNamespace(smb_folder=Mock())
    folder = library.smb_folder.return_value
    folder.location_status = AsyncMock(return_value=LocationStatus(holds=False))
    folder.adopt_smb = AsyncMock(return_value=None)
    client.storage._adopters = lambda: [manager.Adopter("localfiles", "My Library", library)]
    assert (await client.post(f"{SMB}/connect", json=ACCOUNT)).is_success
    (key,) = client.mounts.mounted
    target = _jazz(client, key)
    assert (await client.get("/server/storage/location", params=target)).is_success
    library.smb_folder.assert_any_call(NAS_IP, 445, "Music/Jazz")
    folder.adopt_smb.assert_not_called()
    assert (await client.post("/server/storage/adopt", json=target)).status_code == 422
    folder.adopt_smb.assert_awaited_once_with(ACCOUNT["username"], SECRET)


async def test_cancel_after_helper_success_before_refresh_still_unmounts(client, monkeypatch):
    async def cancel(key, wait):
        assert key in client.mounts.mounted and not client.storage.volume(key)
        assert not client.mounts.queued(key)
        raise asyncio.CancelledError()

    monkeypatch.setattr(client.storage, "answer", cancel)
    with pytest.raises(asyncio.CancelledError):
        await client.storage.open_smb(await SmbSession.resolve(ShareRequest(**ACCOUNT)), 1)
    assert not client.mounts.mounted and not client.storage.connected_smb()


async def test_core_hides_and_cleans_only_its_orphaned_cifs_mounts(client, monkeypatch):
    key = "smb-" + "a" * 32
    client.mounts.mount(key, "cifs", "//nas/Private", [])
    client.mounts.mount("system", "cifs", "//nas/Archive", [])
    unmount = Mock()
    monkeypatch.setattr(client.mounts, "unmount", unmount)
    for _ in range(2):
        await client.storage.refresh()
        assert client.storage.volume(key) is None
        assert client.storage.volume("system") is not None
        assert (await client.post("/server/storage/adopt", json=_jazz(client, key))).status_code == 404
    unmount.assert_called_once_with(key)


async def test_disconnecting_shares_retires_their_io_workers(client):
    for _ in range(3):
        assert (await client.post(f"{SMB}/connect", json=ACCOUNT)).is_success
        (key,) = client.mounts.mounted
        path = str(client.mounts.root / key)
        pool = client.io.pool_for(path)
        assert await asyncio.wrap_future(pool.submit(lambda: True))
        assert (await client.post(f"/server/storage/devices/{key}/unmount")).is_success
        assert key not in client.io._pools
        with pytest.raises(RuntimeError):
            pool.submit(lambda: True)


@pytest.mark.parametrize("changes,remount", [({}, False), ({"version": "3"}, True), ({"read_only": False}, True)])
async def test_first_nfs_save_keeps_the_export_and_applies_mount_options(
    client, tmp_path, changes, remount, monkeypatch
):
    share = {"host": "nas", "export": "/music"}
    assert (await client.post("/server/storage/shares/open", json=share)).is_success
    (key,) = client.mounts.mounted
    mount = Mock(wraps=client.mounts.mount)
    monkeypatch.setattr(client.mounts, "mount", mount)
    assert (await client.put(f"/server/storage/devices/{key}", json=changes)).is_success
    (record,) = load_overrides(str(tmp_path / "overrides.json"))["base_config.storage.mounts"]
    assert record["at_start"] and record["id"] == key
    if remount:
        assert mount.call_count == 1
        options = mount.call_args.args[-1]
        assert ("rw" if changes.get("read_only") is False else "ro") in options
        assert "vers=" + changes.get("version", "4") in options
    else:
        mount.assert_not_called()
