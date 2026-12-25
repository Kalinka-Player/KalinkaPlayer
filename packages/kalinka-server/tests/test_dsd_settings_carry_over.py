"""DSD conversion chosen on a renderer goes on applying once the Core converts."""

import asyncio

import pytest
from kalinka_plugin_sdk.direct_playback import OutputCapabilities
from kalinka_server.dsd_settings_carry_over import DsdSettingsCarryOver
from kalinka_server.local_renderer_settings import LocalRendererSettings
from kalinka_server.renderer_capabilities import RendererCapabilities
from kalinka_server.renderer_core_settings import CoreRendererSettings
from kalinka_server.renderer_prefs import RendererPreferences, RendererSettingsCopy
from kalinka_server.renderer_registry import RendererRegistry, RendererUnavailable
from kalinka_server.transcoder_section import TranscoderSection
from kalinka_server.transcoding_settings import (
    DsdFilter,
    DsdGain,
    DsdPcmRate,
    TranscodeFormat,
    TranscodeMode,
    TranscodingSettings,
)

RENDERER = "rid"
CHOSEN = {
    "output.dsd_mode": "auto",
    "output.dsd_pcm_rate": "2x",
    "output.dsd_filter": "wide",
    "output.dsd_gain_db": "6",
}
DEFAULTS = {
    "output.dsd_mode": "auto",
    "output.dsd_pcm_rate": "auto",
    "output.dsd_filter": "auto",
    "output.dsd_gain_db": "safe",
}
CARRIED = TranscodingSettings(
    dsd_pcm_rate=DsdPcmRate.x2, dsd_filter=DsdFilter.wide, dsd_gain_db=DsdGain.full
)


class Renderer:
    """Its settings page, and how often it was read."""

    def __init__(self):
        self.values = dict(CHOSEN)
        self.reads = 0
        self.failure = None

    async def read(self, renderer_id):
        self.reads += 1
        if self.failure is not None:
            raise self.failure
        fields = [
            {"path": p, "value": v, "default": DEFAULTS.get(p)}
            for p, v in self.values.items()
        ]
        return {"sections": [{"path": "dsd", "fields": fields}]}


@pytest.fixture
def path(tmp_path):
    return str(tmp_path / "renderers.json")


@pytest.fixture
def prefs(path):
    return RendererPreferences(path)


@pytest.fixture
def registry(prefs):
    return RendererRegistry(prefs=prefs)


@pytest.fixture
def renderer():
    return Renderer()


@pytest.fixture
def changes():
    return []


@pytest.fixture
def carry_over(registry, prefs, renderer, changes):
    return DsdSettingsCarryOver(registry, prefs, renderer.read, changes.append)


def _register(registry, dsd_rates=(), local=False):
    registry.register(
        renderer_id=RENDERER,
        instance_id="inst",
        friendly_name="DAC",
        software_version="1",
        kind="native",
        platform={},
        session=object(),
        local=local,
        capabilities=RendererCapabilities(OutputCapabilities(), dsd_rates=dsd_rates),
    )


async def _connect(registry, carry_over, dsd_rates=(), after=None):
    _register(registry, dsd_rates)
    carry_over.ready(RENDERER, after)
    await asyncio.sleep(0.01)


async def test_what_was_chosen_on_the_renderer_applies_here_from_then_on(
    registry, prefs, path, carry_over, changes
):
    await _connect(registry, carry_over)
    assert RendererPreferences(path).transcoding(RENDERER) == CARRIED
    assert prefs.transcoding(RENDERER).in_effect == CARRIED, "in Automatic too"
    assert changes == [RENDERER]


async def test_it_happens_once(registry, prefs, renderer, carry_over, changes):
    await _connect(registry, carry_over)
    prefs.set_transcoding(RENDERER, TranscodingSettings())
    await _connect(registry, carry_over)
    assert prefs.transcoding(RENDERER) == TranscodingSettings()
    assert renderer.reads == 1
    assert changes == [RENDERER]


async def test_untouched_settings_leave_no_trace(
    registry, prefs, renderer, carry_over, changes
):
    renderer.values.update(
        {
            "output.dsd_pcm_rate": "auto",
            "output.dsd_filter": "auto",
            "output.dsd_gain_db": "safe",
        }
    )
    await _connect(registry, carry_over)
    assert changes == []
    assert prefs.to_dict()["renderers"] == {}


async def test_a_reconnect_does_not_undo_a_change_made_meanwhile(
    registry, prefs, renderer, carry_over
):
    answers = [asyncio.Event(), asyncio.Event()]
    read = renderer.read

    async def slow_read(renderer_id):
        await answers[renderer.reads].wait()
        return await read(renderer_id)

    carry_over._read = slow_read
    await _connect(registry, carry_over)
    await _connect(registry, carry_over)
    answers[0].set()
    await asyncio.sleep(0.01)
    prefs.set_transcoding(RENDERER, TranscodingSettings())
    answers[1].set()
    await asyncio.sleep(0.01)
    assert prefs.transcoding(RENDERER) == TranscodingSettings()


async def test_a_choice_already_made_here_stands(registry, prefs, carry_over, changes):
    ours = TranscodingSettings(mode=TranscodeMode.enabled, dsd_filter=DsdFilter.cut50k)
    prefs.set_transcoding(RENDERER, ours)
    await _connect(registry, carry_over)
    assert prefs.transcoding(RENDERER) == ours
    assert changes == []


async def test_the_other_settings_chosen_here_are_kept(registry, prefs, carry_over):
    prefs.set_transcoding(RENDERER, TranscodingSettings(mode=TranscodeMode.disabled))
    await _connect(registry, carry_over)
    assert prefs.transcoding(RENDERER).mode is TranscodeMode.disabled
    assert prefs.transcoding(RENDERER).dsd == CARRIED.dsd


async def test_a_renderer_that_converts_dsd_itself_is_not_asked(
    registry, prefs, renderer, carry_over
):
    await _connect(registry, carry_over, dsd_rates=None)
    assert renderer.reads == 0
    await _connect(registry, carry_over)
    assert prefs.transcoding(RENDERER) == CARRIED, "once it has been upgraded"


@pytest.mark.parametrize("failure", [RendererUnavailable("gone"), TimeoutError()])
async def test_one_that_did_not_answer_is_asked_again(
    registry, prefs, renderer, carry_over, failure
):
    renderer.failure = failure
    await _connect(registry, carry_over)
    assert prefs.transcoding(RENDERER) == TranscodingSettings()
    renderer.failure = None
    await _connect(registry, carry_over)
    assert prefs.transcoding(RENDERER) == CARRIED


async def test_settings_being_restored_to_it_are_waited_for(
    registry, prefs, renderer, carry_over
):
    renderer.values = {}
    restored = asyncio.Event()

    async def restore():
        await restored.wait()
        renderer.values = dict(CHOSEN)

    await _connect(registry, carry_over, after=asyncio.create_task(restore()))
    assert renderer.reads == 0
    restored.set()
    await asyncio.sleep(0.01)
    assert prefs.transcoding(RENDERER) == CARRIED


@pytest.fixture
async def reinstalled(registry, prefs, renderer, carry_over):
    """Connects a renderer that a reinstall put in place of the old one, to a
    Core whose preferences came from a backup."""
    renderer.values = dict(DEFAULTS)
    core = CoreRendererSettings(
        prefs,
        lambda: [],
        None,
        sections=[
            TranscoderSection(prefs, lambda: True, lambda _: None, lambda _: True)
        ],
    )

    async def read(renderer_id):
        return core.merge_into(await renderer.read(renderer_id), renderer_id)

    async def write(renderer_id, changes):
        ours, theirs = core.split(changes)
        renderer.values.update(theirs)
        outcomes = await core.apply(renderer_id, ours)
        applied = [
            {"path": path, "applied": True, "value": value}
            for path, value in theirs.items()
        ]
        return {"outcomes": outcomes + applied}

    local = LocalRendererSettings(registry, prefs, read, write)

    async def connect():
        _register(registry, local=True)
        carry_over.ready(RENDERER, after=local.ready(RENDERER))
        await asyncio.sleep(0.05)

    yield connect
    await local.shutdown()


async def test_a_backup_with_the_renderers_own_dsd_settings_restores_them_here(
    prefs, reinstalled
):
    prefs.set_local_renderer(RendererSettingsCopy("old", tuple(CHOSEN.items())))
    await reinstalled()
    assert prefs.transcoding(RENDERER) == CARRIED


async def test_a_backup_with_our_settings_restores_them_to_the_new_renderer(
    prefs, reinstalled
):
    settings = TranscodingSettings(
        mode=TranscodeMode.enabled,
        format=TranscodeFormat.flac,
        dsd_filter=DsdFilter.cut50k,
    )
    saved = settings.to_saved().items()
    prefs.set_local_renderer(
        RendererSettingsCopy(
            "old", tuple((f"core.transcoder.{name}", value) for name, value in saved)
        )
    )
    await reinstalled()
    assert prefs.transcoding(RENDERER) == settings
