"""Device approval with fake AcoustID responses and no network access."""

import asyncio
from datetime import datetime, timedelta, timezone
from threading import Event
from unittest.mock import AsyncMock, Mock, call

import pytest
import requests

from kalinka_plugin_localfiles import acoustid_link, config_model
from kalinka_plugin_localfiles.acoustid_link import ACCOUNT, USER_KEY, AcoustIDAccount
from kalinka_plugin_localfiles.config_model import (
    AcoustIDAction,
    AcoustIDConfig,
    LocalFilesConfig,
)
from kalinka_plugin_localfiles.enricher.acoustid_plugin import AcoustIdPlugin
from kalinka_plugin_localfiles.enricher.enricher import MetadataEnricher
from kalinka_plugin_localfiles.module_setup import KalinkaPluginLocalFiles

APP = "application-do-not-log"
USER = "approved-do-not-log"
OLD = "existing-do-not-log"
CODE = "ABCD-1234"
CONNECT = AcoustIDAction.CONNECT


def _response(status_code=200, **body):
    return Mock(
        status_code=status_code, json=Mock(return_value={"status": "ok", **body})
    )


def _link(seconds=600, code=CODE, key=USER):
    expires = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    return _response(
        user={
            "apikey": key,
            "link": {
                "url": f"https://acoustid.org/link?code={code}",
                "code": code,
                "expires": expires.isoformat(),
            },
        }
    )


def _state(state):
    return _response(key={"state": state})


@pytest.fixture
def post(monkeypatch, caplog):
    caplog.set_level("DEBUG", logger="acoustid_link")
    send = Mock()
    monkeypatch.setattr(acoustid_link.requests, "post", send)
    monkeypatch.setattr(acoustid_link, "_POLL_SECONDS", 0.01)
    monkeypatch.setattr(config_model, "_APPLICATION_KEY", APP)
    yield send
    records = caplog.get_records("call")
    assert not any(r.exc_info for r in records if r.name == "acoustid_link")
    logged = "\n".join(f"{record.getMessage()} {record.args!r}" for record in records)
    for secret in (APP, USER, OLD, CODE, "acoustid.org/link"):
        assert secret not in logged


def _account(settings, changed):
    def save(updates):
        for path, value in updates.items():
            setattr(settings, path.rsplit(".", 1)[1], value)

    return AcoustIDAccount(settings, save, changed)


@pytest.fixture
def timer(monkeypatch):
    clock = Mock(return_value=100.0)
    monkeypatch.setattr(acoustid_link, "monotonic", clock)
    return clock


@pytest.fixture
def wall_clock(monkeypatch):
    clock = Mock()
    clock.now.return_value = datetime.now(timezone.utc)
    monkeypatch.setattr(acoustid_link, "datetime", clock)
    return clock.now


@pytest.mark.asyncio
async def test_no_request_on_start_or_validation_and_no_key_needed_from_listener(post):
    config = LocalFilesConfig()
    keys = config.enricher.plugins.acoustid
    await _account(keys, Mock()).apply(AcoustIDAction.NONE)
    keys.account = CONNECT
    issues = await KalinkaPluginLocalFiles().validate_config(
        config, frozenset({ACCOUNT})
    )
    assert not issues
    assert keys.application_key == APP and not keys.lookup_key
    post.assert_not_called()


@pytest.mark.asyncio
async def test_source_build_checks_the_application_key_before_saving(
    monkeypatch, post, caplog
):
    monkeypatch.setattr(config_model, "_APPLICATION_KEY", "")
    config = LocalFilesConfig()
    keys = config.enricher.plugins.acoustid
    keys.account = CONNECT
    plugin = KalinkaPluginLocalFiles()
    (issue,) = await plugin.validate_config(config, frozenset({ACCOUNT}))
    assert issue.path == ACCOUNT
    assert "AcoustID connect refused during validation" in caplog.text
    keys.api_key = "custom"
    assert not await plugin.validate_config(config, frozenset({ACCOUNT}))
    post.assert_not_called()


@pytest.mark.asyncio
async def test_connection_needs_durable_storage_before_requesting_a_key(post):
    account = AcoustIDAccount(AcoustIDConfig(), None, Mock())
    await account.apply(CONNECT)
    assert "Update Kalinka Server" in account.message
    post.assert_not_called()


@pytest.mark.asyncio
async def test_link_request_and_persistence_are_timed_separately(post, timer, caplog):
    def respond(*args, **kwargs):
        timer.return_value += 0.125
        return _link()

    def save(changes):
        timer.return_value += 0.75

    post.side_effect = respond
    account = AcoustIDAccount(AcoustIDConfig(), save, Mock())
    await account.apply(CONNECT)
    await account.close()
    assert "request_link HTTP 200 in 125.0 ms" in caplog.text
    assert "save pending link took 750.0 ms" in caplog.text
    assert "link ready for display after 875.0 ms" in caplog.text


@pytest.mark.asyncio
async def test_failed_request_timing_excludes_clearing_an_old_link(post, timer, caplog):
    keys = AcoustIDConfig(pending_link="invalid")

    def save(changes):
        timer.return_value += 8
        keys.pending_link = changes[acoustid_link.PENDING]

    def respond(*args, **kwargs):
        timer.return_value += 0.02
        return _response(429)

    post.side_effect = respond
    await AcoustIDAccount(keys, save, Mock()).apply(CONNECT)
    assert "clear invalid or expired link took 8000.0 ms" in caplog.text
    assert "request failed after 20.0 ms (request_link HTTP 429" in caplog.text


@pytest.mark.asyncio
async def test_approval_timing_excludes_the_final_write(post, timer, caplog):
    def respond(url, **kwargs):
        if url.endswith("request_link"):
            return _link()
        timer.return_value += 0.125
        return _state("approved")

    def save(changes):
        if USER_KEY in changes:
            timer.return_value += 9

    post.side_effect = respond
    account = AcoustIDAccount(AcoustIDConfig(), save, Mock())
    await account.apply(CONNECT)
    await asyncio.wait_for(account._task, 2)
    assert "save approved account took 9000.0 ms" in caplog.text
    assert "connected after 125.0 ms waiting for approval" in caplog.text


@pytest.mark.asyncio
async def test_a_link_that_expires_during_save_is_never_offered(
    post, wall_clock, caplog
):
    post.return_value = _link(seconds=5)
    keys = AcoustIDConfig()

    def save(changes):
        keys.pending_link = changes[acoustid_link.PENDING]
        wall_clock.return_value += timedelta(seconds=10)

    account = AcoustIDAccount(keys, save, Mock())
    await account.apply(CONNECT)
    assert not keys.pending_link and account._task is None
    assert "expired" in account.message and CODE not in account.message
    assert "link expired during save" in caplog.text
    assert "ready for display" not in caplog.text


@pytest.mark.asyncio
async def test_no_retry_promised_when_expiry_is_sooner(
    post, wall_clock, monkeypatch, caplog
):
    monkeypatch.setattr(acoustid_link, "_POLL_SECONDS", 5)

    async def advance(seconds):
        wall_clock.return_value += timedelta(seconds=seconds)

    monkeypatch.setattr(acoustid_link, "asyncio", Mock(wraps=asyncio, sleep=advance))
    post.side_effect = [_link(seconds=12), _response(429)]
    account = _account(AcoustIDConfig(), Mock())
    await account.apply(CONNECT)
    await asyncio.wait_for(account._task, 2)
    assert post.call_count == 2
    assert "link expires before the next retry" in caplog.text
    assert "retry in" not in caplog.text
    assert "expired" in account.message


@pytest.mark.asyncio
async def test_link_deadline_does_not_report_a_late_success(post, monkeypatch, caplog):
    release = Event()
    returned = Event()

    def stalled(*args, **kwargs):
        release.wait(timeout=2)
        returned.set()
        return _link()

    post.side_effect = stalled
    monkeypatch.setattr(acoustid_link, "_REQUEST_TIMEOUT", 0.01)
    account = _account(AcoustIDConfig(), Mock())
    try:
        await account.apply(CONNECT)
    finally:
        release.set()
    assert await asyncio.to_thread(returned.wait, 2)
    assert "took too long" in account.message
    assert "request_link timed out after" in caplog.text
    assert "HTTP 200" not in caplog.text
    assert "link ready" not in caplog.text
    assert account._task is None


@pytest.mark.asyncio
async def test_pending_survives_restart_and_approval_switches_the_lookup_key(
    post, caplog
):
    post.side_effect = [
        _link(),
        _state("pending"),
        requests.Timeout(USER),
        _state("approved"),
        _response(results=[]),
    ]
    config = LocalFilesConfig()
    keys = config.enricher.plugins.acoustid
    changed = Mock()
    account = _account(keys, changed)
    with caplog.at_level("DEBUG"):
        await account.apply(CONNECT)
        assert USER in keys.pending_link and not keys.user_key
        assert f"https://acoustid.org/link?code={CODE}" in account.message
        assert account.message.endswith(f"\n`{CODE}`")
        for secret in (USER, APP):
            assert secret not in account.message + repr(keys) + config.model_dump_json()
        await account.close()
        account = _account(keys, changed)
        await account.apply(AcoustIDAction.NONE)
        await asyncio.wait_for(account._task, 2)
        assert keys.user_key == USER and not keys.pending_link
        assert not account.message
        changed.assert_called_once_with()
        AcoustIdPlugin(config, Mock())._lookup_fingerprint("fingerprint", 123)

    start, *checks, lookup = post.call_args_list
    assert "resuming pending link" in caplog.text
    assert "check 1 returned pending in" in caplog.text
    assert "check 2 failed after" in caplog.text
    assert "check 3 returned approved in" in caplog.text
    assert "save approved account took" in caplog.text
    assert "connected after" in caplog.text
    assert start.args == ("https://api.acoustid.org/v2/user/request_link",)
    assert start.kwargs["headers"] == {"Acoustid-App-Key": APP}
    assert len(checks) == 3
    for check in checks:
        assert check.args == ("https://api.acoustid.org/v2/user/link_status",)
    assert lookup.args == ("https://api.acoustid.org/v2/lookup",)
    for request in [*checks, lookup]:
        assert request.kwargs["headers"] == {
            "Acoustid-App-Key": APP,
            "Acoustid-User-Key": USER,
        }
    for request in post.call_args_list:
        assert not request.kwargs["allow_redirects"] and request.kwargs["timeout"]
        for secret in (APP, USER):
            assert (
                secret
                not in str(request.args) + str(request.kwargs["data"]) + caplog.text
            )


@pytest.mark.asyncio
async def test_back_off_on_failures_until_a_status_check_succeeds(
    post, monkeypatch, caplog
):
    sleep = AsyncMock()
    monkeypatch.setattr(acoustid_link, "asyncio", Mock(wraps=asyncio, sleep=sleep))
    monkeypatch.setattr(acoustid_link, "_POLL_SECONDS", 5)
    post.side_effect = [
        _link(),
        _response(429),
        requests.Timeout(),
        _state("pending"),
        _state("approved"),
    ]
    keys = AcoustIDConfig()
    account = _account(keys, Mock())
    await account.apply(CONNECT)
    await asyncio.wait_for(account._task, 2)
    assert sleep.await_args_list == [call(5), call(10), call(20), call(5)]
    assert keys.user_key == USER
    assert "link_status HTTP 429" in caplog.text
    assert "rate limited), retry in 10 s" in caplog.text
    assert "retry in 20 s" in caplog.text


@pytest.mark.asyncio
async def test_invalid_approval_state_is_never_logged_and_pending_is_quiet(
    post, caplog
):
    post.side_effect = [
        _link(),
        _state(f"{USER} {CODE}"),
        _state("pending"),
        _state("pending"),
        _state("approved"),
    ]
    account = _account(AcoustIDConfig(), Mock())
    with caplog.at_level("INFO", logger="acoustid_link"):
        await account.apply(CONNECT)
        await asyncio.wait_for(account._task, 2)
    assert "invalid approval state" in caplog.text
    assert "check 2 returned pending" in caplog.text
    assert "check 3" not in caplog.text
    assert "check 4 returned approved" in caplog.text


@pytest.mark.asyncio
async def test_manual_user_key_change_cancels_the_pending_link(post):
    post.return_value = _link()
    config = LocalFilesConfig()
    keys = config.enricher.plugins.acoustid
    plugin = KalinkaPluginLocalFiles()
    plugin._context = Mock(config=config)
    plugin._acoustid = _account(keys, Mock())
    await plugin._acoustid.apply(CONNECT)
    assert keys.pending_link
    keys.user_key = OLD
    assert not await plugin.config_changed(frozenset({USER_KEY}))
    assert keys.user_key == OLD and not keys.pending_link
    assert plugin._acoustid._task is None
    post.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["declined", "expired", "revoked", "unknown"])
async def test_failed_reconnect_keeps_the_previous_account(post, state, caplog):
    post.side_effect = [_link(), _state(state)]
    keys = AcoustIDConfig(api_key="custom", user_key=OLD)
    changed = Mock()
    account = _account(keys, changed)
    await account.apply(CONNECT)
    await account.apply(CONNECT)
    await asyncio.wait_for(account._task, 2)
    assert post.call_count == 2
    assert post.call_args.kwargs["headers"]["Acoustid-App-Key"] == "custom"
    assert (
        keys.user_key == OLD and keys.lookup_key == "custom" and not keys.pending_link
    )
    assert "Switch account" in account.message
    assert CODE not in account.message
    assert f"approval {state} after" in caplog.text
    changed.assert_not_called()


@pytest.mark.asyncio
async def test_expiry_stops_polling_without_a_final_request(post, monkeypatch):
    monkeypatch.setattr(acoustid_link, "_POLL_SECONDS", 1)
    post.return_value = _link(seconds=0.4)
    keys = AcoustIDConfig()
    account = _account(keys, Mock())
    await account.apply(CONNECT)
    await asyncio.wait_for(account._task, 2)
    post.assert_called_once()
    assert not keys.pending_link and not keys.user_key
    assert "expired" in account.message


@pytest.mark.asyncio
@pytest.mark.parametrize("action", [AcoustIDAction.CANCEL, AcoustIDAction.DISCONNECT])
async def test_a_saved_action_awaiting_restart_already_blocks_approval(post, action):
    post.side_effect = [_link(), _state("approved")]
    keys = AcoustIDConfig(user_key=OLD)
    changed = Mock()
    account = _account(keys, changed)
    await account.apply(CONNECT)
    keys.account = action
    await asyncio.wait_for(account._task, 2)
    assert keys.user_key == OLD
    changed.assert_not_called()
    await account.apply(action)
    assert not keys.pending_link
    assert keys.user_key == (OLD if action == AcoustIDAction.CANCEL else "")


@pytest.mark.asyncio
async def test_cancel_after_approval_shows_the_connected_account(post):
    post.side_effect = [_link(), _state("approved")]
    keys = AcoustIDConfig(user_key=OLD)
    changed = Mock()
    account = _account(keys, changed)
    await account.apply(CONNECT)
    await asyncio.wait_for(account._task, 2)
    await account.apply(AcoustIDAction.CANCEL)
    changed.assert_called_once_with()
    assert keys.user_key == USER and not account.message
    assert [o.label for o in account.actions()] == ["Switch account", "Disconnect"]


@pytest.mark.asyncio
async def test_cancel_and_disconnect_stop_polling(post):
    post.return_value = _link()
    keys = AcoustIDConfig(user_key=OLD)
    changed = Mock()
    account = _account(keys, changed)
    await account.apply(CONNECT)
    await account.apply(AcoustIDAction.CANCEL)
    assert keys.user_key == OLD and not keys.pending_link
    await account.apply(CONNECT)
    await account.apply(AcoustIDAction.DISCONNECT)
    assert not keys.user_key and not keys.pending_link and not keys.lookup_key
    assert account._task is None and post.call_count == 2
    changed.assert_called_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure,reason",
    [
        (requests.ConnectionError(f"{APP} {USER} {CODE}"), "connection failure"),
        (requests.exceptions.SSLError(CODE), "TLS failure"),
        (requests.Timeout(CODE), "network timeout"),
        (requests.RequestException(USER), "transport failure"),
        (_response(CODE), "invalid HTTP status"),
        (
            _response(status="error", error={"code": 4, "message": APP}),
            "application rejected",
        ),
        (_response(429), "rate limited"),
        (_response(503, error={"message": CODE}), "HTTP 503"),
        (
            Mock(status_code=200, json=Mock(side_effect=ValueError(CODE))),
            "invalid JSON",
        ),
        (_response(user={"apikey": USER, "link": {}}), "invalid link"),
        (_link(code="link](https://other.invalid)"), "invalid link"),
        (_link(key=USER + "\n"), "invalid link"),
        (_link(seconds=-1), "link already expired"),
    ],
)
async def test_failed_requests_never_expose_credentials_or_start_polling(
    post, failure, reason, caplog
):
    post.side_effect = [failure]
    keys = AcoustIDConfig()
    account = _account(keys, Mock())
    with caplog.at_level("DEBUG"):
        await account.apply(CONNECT)
    assert account.message and not account._task
    assert reason in caplog.text
    assert "failed after" in caplog.text
    assert not keys.pending_link and not keys.user_key
    for secret in (APP, USER, "other.invalid"):
        assert secret not in account.message + caplog.text


@pytest.mark.asyncio
async def test_a_link_is_only_offered_after_it_was_saved(post, caplog):
    post.return_value = _link()
    account = AcoustIDAccount(AcoustIDConfig(), Mock(side_effect=OSError(USER)), Mock())
    await account.apply(CONNECT)
    assert "save" in account.message
    assert USER not in account.message and CODE not in account.message
    assert account._task is None
    assert "save pending link failed after" in caplog.text
    assert "link ready" not in caplog.text


@pytest.mark.asyncio
async def test_failed_approval_write_is_distinct_from_request_failure(post, caplog):
    post.side_effect = [_link(), _state("approved")]
    keys = AcoustIDConfig(user_key=OLD)
    account = _account(keys, Mock())
    await account.apply(CONNECT)
    account._save = Mock(side_effect=OSError(f"{CODE} {USER}"))
    await asyncio.wait_for(account._task, 2)
    assert "returned approved" in caplog.text
    assert "save approved account failed after" in caplog.text
    assert "connected after" not in caplog.text
    assert keys.user_key == OLD


@pytest.mark.asyncio
async def test_disconnect_stops_legacy_lookups_and_preserves_the_application(post):
    config = LocalFilesConfig()
    keys = config.enricher.plugins.acoustid
    keys.api_key = "custom"
    assert keys.lookup_key == "custom"
    active = AcoustIdPlugin(config, Mock())
    await _account(keys, Mock()).apply(AcoustIDAction.DISCONNECT)
    assert active._lookup_fingerprint("fingerprint", 123) is None
    post.assert_not_called()
    restored = AcoustIDConfig.model_validate_json(keys.model_dump_json())
    assert not restored.lookup_key and restored.application_key == "custom"


@pytest.mark.asyncio
async def test_approval_and_disconnect_reconfigure_only_acoustid(post):
    config = LocalFilesConfig()
    keys = config.enricher.plugins.acoustid
    enricher = MetadataEnricher(config, AsyncMock())
    original = enricher.plugins.copy()
    assert not any(isinstance(p, AcoustIdPlugin) for p in original)
    keys.user_key = USER
    await enricher.refresh_acoustid()
    (active,) = [p for p in enricher.plugins if isinstance(p, AcoustIdPlugin)]
    assert active.user_key == USER
    assert enricher.plugins.index(active) < len(original)
    assert USER not in enricher.compute_fingerprint()
    active.storage = Mock()
    keys.user_key = ""
    assert active._lookup_fingerprint("fingerprint", 123) is None
    post.assert_not_called()
    await enricher.refresh_acoustid()
    active.storage.close.assert_called_once_with()
    assert enricher.plugins == original
