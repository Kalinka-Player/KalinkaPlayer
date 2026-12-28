"""S: every setting the owner changed is still what they chose, or became what
the release says it becomes."""

from __future__ import annotations

import pytest

import owner
from compare import changed_settings
from streamer import Streamer
from subject import RESTORED, UPGRADED, Subject

kept = pytest.mark.stages(UPGRADED, RESTORED)

_ACOUSTID = "input_modules.localfiles.enricher.plugins.acoustid"
_CONNECT = "Connect to AcoustID"
#: A restore never sets how loud the new amplifier may play.
_NOT_RESTORED = {"output.session_start_volume_ceiling_percent"}
_SERVER_CONVERTS_DSD_SINCE = "5.28.0"


@pytest.fixture(scope="module")
def renderer_settings(subject: Subject, streamer: Streamer) -> dict[str, str]:
    return streamer.renderer_settings(streamer.await_own_renderer()["renderer_id"])


@pytest.mark.item("S1", "Every setting that was changed is as it was left, passwords included")
@kept
def test_the_saved_settings_are_the_same(subject: Subject):
    before, after = subject.before["settings"], subject.after["settings"]
    assert set(owner.SETTINGS) <= set(before)
    if subject.stage == UPGRADED:
        assert not changed_settings(before, after)
    else:
        # Credentials are compared by a hash that differs between boxes; S2 uses them.
        plain = {path: value for path, value in before.items() if "secret:" not in repr(value)}
        assert not changed_settings(plain, after)


@pytest.mark.item("S1", "Every setting that was changed is as it was left, passwords included")
@kept
@pytest.mark.parametrize("path", owner.SETTINGS)
def test_the_server_uses_the_setting(streamer: Streamer, path: str):
    assert streamer.settings()[path] == owner.SETTINGS[path]


@pytest.mark.item("S2", "The network share's saved password still opens it")
@kept
def test_the_share_still_opens(subject: Subject, streamer: Streamer):
    track = subject.belongings.track_ids["Contrapunctus 1"]
    content = streamer.raw("GET", streamer.content_url(track), headers={"Range": "bytes=0-65535"})
    assert content.status_code == 206 and len(content.content) == 65536


@pytest.mark.item("S3", "The streamer keeps its identity and its name")
@kept
def test_the_streamer_is_the_same_one(subject: Subject, streamer: Streamer):
    name = streamer.get("/server/name")
    if subject.stage == UPGRADED:
        assert name["server_id"] == subject.belongings.server_id
        assert streamer.own_renderer()["renderer_id"] == subject.belongings.renderer_id
    else:
        assert name["server_id"] != subject.belongings.server_id
    assert streamer.settings()["base_config.server.service_name"] == owner.SETTINGS["base_config.server.service_name"]


@pytest.mark.item("S4", "The renderer's settings are as they were left")
@kept
@pytest.mark.parametrize("path", owner.RENDERER_SETTINGS)
def test_the_renderer_keeps_its_settings(subject: Subject, renderer_settings: dict[str, str], path: str):
    if subject.stage == RESTORED and path in _NOT_RESTORED:
        pytest.skip("a restore leaves this to be chosen again, for the new amplifier's sake")
    assert renderer_settings[path] == owner.RENDERER_SETTINGS[path]


@pytest.mark.item("S5", "The DSD settings the renderer had became the server's")
@kept
@pytest.mark.since(_SERVER_CONVERTS_DSD_SINCE)
def test_the_dsd_settings_carry_over(renderer_settings: dict[str, str]):
    carried = {path: renderer_settings.get(path.replace("output.", "core.transcoder.")) for path in owner.DSD_SETTINGS}
    assert carried == owner.DSD_SETTINGS


@pytest.mark.item("S6", "The equaliser still has its curve, and it is on")
@kept
def test_the_equaliser_is_kept(subject: Subject, streamer: Streamer, renderer_settings: dict[str, str]):
    assert renderer_settings["dsp.enabled"] == "true"
    assert renderer_settings["dsp.profile"] == subject.belongings.eq_profile
    assert owner.eq_profiles(streamer)[owner.EQ_NAME] == subject.belongings.eq_profile


@pytest.mark.item("S7", "An AcoustID key entered before accounts existed is still there")
@kept
def test_the_old_acoustid_key_is_kept(subject: Subject):
    assert subject.after["settings"].get(f"{_ACOUSTID}.api_key"), "the key is not saved any more"


@pytest.mark.item("S9", "AcoustID offers to connect an account, and can with the build's own application key")
@pytest.mark.since("5.28.0")
def test_acoustid_can_connect_an_account(subject: Subject, streamer: Streamer):
    if not subject.candidate.acoustid_key:
        pytest.skip("this candidate was built without AcoustID's application key")
    offered = streamer.get("/server/config")["enum_options"][f"{_ACOUSTID}.account"]
    assert _CONNECT in [option["label"] for option in offered]
    # A key the owner entered would do in place of the build's own. Judging the change asks AcoustID nothing.
    assert not streamer.objections({f"{_ACOUSTID}.api_key": "", f"{_ACOUSTID}.account": _CONNECT})


@pytest.mark.item("S8", "A setting saved now is used, and is still there after the server restarts")
def test_a_setting_can_still_be_saved(subject: Subject, streamer: Streamer):
    path = "base_config.queue.tracks_per_source"
    original = streamer.settings()[path]
    try:
        streamer.change_settings({path: 7})
        subject.machine.run("systemctl restart kalinka.service", timeout=900)
        subject.machine.wait_for_server()
        assert streamer.settings()[path] == 7
    finally:
        streamer.change_settings({path: original})
        streamer.await_own_renderer()
