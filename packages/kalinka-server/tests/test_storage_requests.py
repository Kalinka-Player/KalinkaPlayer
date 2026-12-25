"""Requests to the root helper, and reading its answers back."""

import asyncio
import json
import os
import struct
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from kalinka_server.storage import requests as requests_mod
from kalinka_server.storage.requests import MountRequests
from kalinka_server.storage.smb import ShareRequest


def _requests(tmp_path):
    (tmp_path / "req").mkdir()
    (tmp_path / "res").mkdir()
    return MountRequests(str(tmp_path / "req"), str(tmp_path / "res"))


def _asked(tmp_path):
    return [json.loads(p.read_text()) for p in sorted((tmp_path / "req").iterdir())]


def test_each_request_is_a_file_of_its_own_in_the_order_asked(tmp_path):
    requests = _requests(tmp_path)
    requests.unmount("rec_nas")
    requests.mount("rec_nas", "nfs4", "nas:/music", ["ro"])

    names = sorted(p.name for p in (tmp_path / "req").iterdir())
    asked = _asked(tmp_path)
    assert [a["action"] for a in asked] == ["unmount", "mount"]
    assert names == [f"{a['seq']}.rec_nas.json" for a in asked]
    assert asked[1]["source"] == "nas:/music"


def _answer(tmp_path, seq, ok=True, error=None):
    (tmp_path / "res/rec_nas.json").write_text(json.dumps({"ok": ok, "error": error, "seq": seq, "at": 1.0}))


def test_an_answer_to_an_earlier_request_does_not_count(tmp_path):
    requests = _requests(tmp_path)
    requests.unmount("rec_nas")
    first = _asked(tmp_path)[0]["seq"]
    requests.mount("rec_nas", "nfs4", "nas:/music", ["ro"])
    _answer(tmp_path, first, ok=False, error="old")

    assert requests.pending("rec_nas")
    assert requests.outcome("rec_nas") is None


def test_the_answer_to_the_request_is_read(tmp_path):
    requests = _requests(tmp_path)
    requests.unmount("rec_nas")
    _answer(tmp_path, _asked(tmp_path)[0]["seq"])

    assert not requests.pending("rec_nas")
    assert requests.outcome("rec_nas").ok


def test_the_helper_is_busy_while_any_request_is_out(tmp_path):
    requests = _requests(tmp_path)
    assert not requests.busy()

    requests.mount("rec_nas", "nfs4", "nas:/music", ["ro"])
    requests.unmount("rec_b")
    _answer(tmp_path, _asked(tmp_path)[0]["seq"])
    assert requests.busy()

    (tmp_path / "res/rec_b.json").write_text(json.dumps({"ok": True, "seq": _asked(tmp_path)[1]["seq"], "at": 1.0}))
    assert not requests.busy()


def test_a_request_stays_queued_until_the_helper_takes_it_answered_or_not(tmp_path, monkeypatch):
    requests = _requests(tmp_path)
    assert not requests.queued("rec_nas")
    requests.mount("rec_nas", "nfs4", "nas:/music", ["ro"])
    monkeypatch.setattr(requests_mod, "ANSWER_TIMEOUT_S", 0.0)

    assert requests.queued("rec_nas") and not requests.pending("rec_nas")

    (path,) = (tmp_path / "req").iterdir()
    path.unlink()
    assert not requests.queued("rec_nas")


def test_a_request_nobody_answers_times_out(tmp_path, monkeypatch):
    requests = _requests(tmp_path)
    requests.unmount("rec_nas")
    monkeypatch.setattr(requests_mod, "ANSWER_TIMEOUT_S", 0.0)

    assert not requests.pending("rec_nas")
    assert requests.outcome("rec_nas").error == "The mount helper did not answer"


def test_a_request_queued_behind_a_slow_one_waits_its_turn(tmp_path, monkeypatch):
    requests = _requests(tmp_path)
    monkeypatch.setattr(requests_mod, "ANSWER_TIMEOUT_S", 0.2)
    requests.mount("rec_b", "nfs4", "nas:/b", ["ro"])
    time.sleep(0.3)
    assert not requests.pending("rec_b")

    # The helper answered another request just now, so this one is next.
    os.utime(tmp_path / "res")
    assert requests.pending("rec_b")
    assert requests.outcome("rec_b") is None


def test_only_a_directory_the_helper_watches_takes_requests(tmp_path):
    assert _requests(tmp_path).available()
    assert not MountRequests(str(tmp_path / "missing"), str(tmp_path / "res")).available()


def test_a_request_that_could_not_be_written_is_answered_as_failed(tmp_path):
    requests = MountRequests(str(tmp_path / "missing"), str(tmp_path / "res"))

    with pytest.raises(OSError):
        requests.mount("rec_nas", "nfs4", "nas:/music", ["ro"])

    assert not requests.pending("rec_nas")
    assert (requests.outcome("rec_nas").ok, requests.outcome("rec_nas").error) == (False, requests_mod.UNSENT)


def test_a_later_request_written_is_not_answered_by_one_that_was_not(tmp_path):
    requests = MountRequests(str(tmp_path / "req"), str(tmp_path / "res"))
    with pytest.raises(OSError):
        requests.mount("rec_nas", "nfs4", "nas:/music", ["ro"])
    (tmp_path / "req").mkdir()
    (tmp_path / "res").mkdir()

    requests.mount("rec_nas", "nfs4", "nas:/music", ["ro"])

    assert requests.pending("rec_nas")
    _answer(tmp_path, _asked(tmp_path)[0]["seq"])
    assert requests.outcome("rec_nas").ok


async def test_smb_login_can_only_be_collected_once_by_root_and_never_appears_in_a_request(monkeypatch):
    key = "smb-" + "a" * 32
    login = ShareRequest(host="nas", mode="account", path="Music", username="listener", password="private-test-value")
    with tempfile.TemporaryDirectory() as directory:
        requests = _requests(Path(directory))
        socket = Path(directory) / "req" / f".{key}.sock"

        async def collect(uid):
            monkeypatch.setattr(requests_mod, "struct", SimpleNamespace(calcsize=struct.calcsize, unpack=lambda *_: (5, uid, 0)))
            reader, writer = await asyncio.open_unix_connection(socket)
            try:
                return await reader.read()
            finally:
                writer.close()
                await writer.wait_closed()

        async with requests.mount_smb(key, login):
            request, = socket.parent.glob("*.json")
            assert json.loads(request.read_text())["source"] == "//nas/Music"
            for secret in ("listener", "private-test-value"):
                assert secret not in request.read_text() and secret not in repr(login)
            assert await collect(1000) == b""
            assert await collect(0) == b"username=listener\npassword=private-test-value\n"
            assert await collect(0) == b""
        assert not socket.exists()


def test_one_use_requests_can_be_retired_without_unlinking_the_helpers_queue(tmp_path):
    requests = _requests(tmp_path)
    key = "smb-" + "a" * 32
    requests.unmount(key)
    assert requests.busy()
    requests.forget(key)
    assert not requests.busy()
    assert _asked(tmp_path)[0]["action"] == "unmount"
