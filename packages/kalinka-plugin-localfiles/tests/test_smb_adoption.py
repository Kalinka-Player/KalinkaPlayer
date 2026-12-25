"""Hand a mounted selection to the native client without saving the mount path."""

import pytest

from kalinka_plugin_sdk.storage import StorageLocation
from kalinka_plugin_localfiles.config_model import SmbLocation, SmbSource
from kalinka_plugin_localfiles.storage import adoption
from kalinka_plugin_localfiles.storage.adoption import SmbFolder
from samba_container import ACCOUNT, only_when_enabled, samba

LOCATION = StorageLocation(volume_id="share", path="/media/kalinka/share/Jazz", subpath="Jazz")


@pytest.mark.asyncio
async def test_only_an_exact_source_can_be_removed():
    root = SmbSource(id="music", location=SmbLocation(host="nas", path="Music"))

    def selected(path):
        return SmbFolder("nas", 445, path, [root], False)

    source = selected("Music")
    status = await source.location_status(LOCATION)
    assert status.holds and status.removable and not status.library_empty
    assert (await source.release_location(LOCATION)).remove == "music"
    child = selected("Music/Jazz")
    assert (await child.location_status(LOCATION)).holds
    assert await child.release_location(LOCATION) is None
    assert not (await selected("Music2").location_status(LOCATION)).holds
    assert not (await SmbFolder("nas", 1445, "Music", [root], False).location_status(LOCATION)).holds


@only_when_enabled
@pytest.mark.asyncio
async def test_adoption_checks_directory_access_over_native_smb(tmp_path):
    music = tmp_path / "music"
    (music / "Jazz").mkdir(parents=True)
    with samba(music) as server:

        def folder(path):
            return SmbFolder("127.0.0.1", server.port, path, [], True)

        for name, login in (("music", ACCOUNT), ("public", dict(username="", password=""))):
            path = f"{name}/Jazz"
            change = await folder(path).adopt_smb(**login)
            assert change is not None
            assert change.add["location"] == {"host": "127.0.0.1", "port": server.port, "path": path}
            assert change.add["authentication"]["mode"] == ("account" if login["username"] else "guest")
        assert await folder("music/Jazz").adopt_smb("", "") is None
        assert await folder("music/Missing").adopt_smb(**ACCOUNT) is None


@pytest.mark.asyncio
async def test_credential_is_private_in_a_proposed_change(monkeypatch):
    monkeypatch.setattr(adoption, "_readable", lambda _: True)
    folder = SmbFolder("nas", 445, "Music", [], True)
    change = await folder.adopt_smb(**ACCOUNT)
    assert change.add["authentication"]["password"] == ACCOUNT["password"]
    assert ACCOUNT["password"] not in repr(change)
    assert ACCOUNT["password"] not in str(change)
