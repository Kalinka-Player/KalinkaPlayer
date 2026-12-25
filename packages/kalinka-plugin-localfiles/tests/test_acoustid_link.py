"""Device approval with fake AcoustID responses and no network access."""

import asyncio
from datetime import datetime, timedelta, timezone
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
def post(monkeypatch):
    send = Mock()
    monkeypatch.setattr(acoustid_link.requests, "post", send)
    monkeypatch.setattr(acoustid_link, "_POLL_SECONDS", 0.01)
    monkeypatch.setattr(config_model, "_APPLICATION_KEY", APP)
    return send


def _account(settings, changed):
    def save(updates):
        for path, value in updates.items():
            setattr(settings, path.rsplit(".", 1)[1], value)

    return AcoustIDAccount(settings, save, changed)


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
async def test_source_build_checks_the_application_key_before_saving(monkeypatch, post):
    monkeypatch.setattr(config_model, "_APPLICATION_KEY", "")
    config = LocalFilesConfig()
    keys = config.enricher.plugins.acoustid
    keys.account = CONNECT
    plugin = KalinkaPluginLocalFiles()
    (issue,) = await plugin.validate_config(config, frozenset({ACCOUNT}))
    assert issue.path == ACCOUNT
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
async def test_back_off_on_failures_until_a_status_check_succeeds(post, monkeypatch):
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
async def test_failed_reconnect_keeps_the_previous_account(post, state):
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
    "failure",
    [
        requests.ConnectionError(APP),
        _response(status="error", error={"code": 4, "message": APP}),
        _response(429),
        _response(user={"apikey": USER, "link": {}}),
        _link(code="link](https://other.invalid)"),
        _link(key=USER + "\n"),
        _link(seconds=-1),
    ],
)
async def test_failed_requests_never_expose_credentials_or_start_polling(
    post, failure, caplog
):
    post.side_effect = [failure]
    keys = AcoustIDConfig()
    account = _account(keys, Mock())
    with caplog.at_level("DEBUG"):
        await account.apply(CONNECT)
    assert account.message and not account._task
    assert not keys.pending_link and not keys.user_key
    for secret in (APP, USER, "other.invalid"):
        assert secret not in account.message + caplog.text


@pytest.mark.asyncio
async def test_a_link_is_only_offered_after_it_was_saved(post):
    post.return_value = _link()
    account = AcoustIDAccount(AcoustIDConfig(), Mock(side_effect=OSError(USER)), Mock())
    await account.apply(CONNECT)
    assert "save" in account.message
    assert USER not in account.message and CODE not in account.message
    assert account._task is None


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
