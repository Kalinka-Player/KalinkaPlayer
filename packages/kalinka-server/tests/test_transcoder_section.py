"""The Transcoder section of a renderer's settings page."""

from dataclasses import replace

import pytest
from kalinka_server.renderer_core_settings import CoreRendererSettings
from kalinka_server.renderer_prefs import RendererPreferences
from kalinka_server.transcoder_section import MODE_PATH, SECTION_PATH, TranscoderSection
from kalinka_server.transcoding_settings import (
    DsdFilter,
    TranscodeFormat,
    TranscodeMode,
    TranscodeRate,
    TranscodingSettings,
)

RENDERER = "rid"
FORMAT_PATH = f"{SECTION_PATH}.format"


@pytest.fixture
def path(tmp_path):
    return str(tmp_path / "renderers.json")


@pytest.fixture
def prefs(path):
    return RendererPreferences(path)


@pytest.fixture
def changes():
    return []


@pytest.fixture
def section(prefs, changes):
    return TranscoderSection(prefs, lambda: True, changes.append)


def _fields(section, renderer_id=RENDERER):
    return {f["path"]: f for f in section.section(renderer_id)["fields"]}


def test_every_setting_and_choice_is_named_and_explained(section):
    fields = _fields(section)
    assert list(fields) == [
        f"{SECTION_PATH}.{name}" for name in TranscodingSettings.choices()
    ]
    for name, choices in TranscodingSettings.choices().items():
        field = fields[f"{SECTION_PATH}.{name}"]
        assert [o["value"] for o in field["options"]] == [c.value for c in choices]
        assert all(o["label"] for o in field["options"])
        assert field["value"] == field["default"]
        assert field["title"] and field["description"] and field["help_details"]


def test_automatic_leaves_only_dsd_to_choose(section):
    fields = _fields(section)
    assert fields.pop(MODE_PATH)["value"] == "automatic"
    for path, field in fields.items():
        modes = ["enabled", "automatic"] if "dsd" in path else ["enabled"]
        assert field["active_when"] == {"path": MODE_PATH, "values": modes}


def test_it_says_when_no_transcoder_is_running(prefs):
    missing = TranscoderSection(prefs, lambda: False, lambda _: None)
    assert "not running" in _fields(missing)[MODE_PATH]["description"]


def test_the_dsd_settings_are_a_group_of_their_own(section):
    headed = {
        path: f["heading"] for path, f in _fields(section).items() if "heading" in f
    }
    assert headed == {f"{SECTION_PATH}.dsd_pcm_rate": "DSD"}


async def test_a_change_is_kept_for_that_renderer_alone(section, prefs, path, changes):
    outcomes = await section.apply(
        RENDERER, {MODE_PATH: "enabled", FORMAT_PATH: "vorbis"}
    )
    assert [(o["applied"], o["value"]) for o in outcomes] == [
        (True, "enabled"),
        (True, "vorbis"),
    ]
    assert changes == [RENDERER]
    kept = RendererPreferences(path)
    assert kept.transcoding(RENDERER) == TranscodingSettings(
        mode=TranscodeMode.enabled, format=TranscodeFormat.vorbis
    )
    assert kept.transcoding("other") == TranscodingSettings()

    await section.apply(RENDERER, {MODE_PATH: "enabled"})
    assert changes == [RENDERER]
    await section.apply(RENDERER, {MODE_PATH: "automatic", FORMAT_PATH: "wav"})
    assert RendererPreferences(path).to_dict()["renderers"] == {}


async def test_what_is_not_a_choice_is_refused(section, prefs, changes):
    (outcome,) = await section.apply(RENDERER, {FORMAT_PATH: "mp3"})
    assert (outcome["applied"], outcome["value"]) == (False, "wav")
    assert outcome["error"]
    assert changes == []


def test_a_saved_value_no_longer_offered_falls_back():
    settings = TranscodingSettings.from_saved(
        {"mode": "enabled", "format": "opus", "sample_rate": "48000", "x": 1}
    )
    assert settings == TranscodingSettings(
        mode=TranscodeMode.enabled, sample_rate=TranscodeRate.r48000
    )


def test_format_and_rate_have_no_effect_until_enabled():
    chosen = TranscodingSettings(
        format=TranscodeFormat.flac,
        sample_rate=TranscodeRate.r44100,
        dsd_filter=DsdFilter.wide,
    )
    assert chosen.in_effect == TranscodingSettings(dsd_filter=DsdFilter.wide)
    enabled = replace(chosen, mode=TranscodeMode.enabled)
    assert enabled.in_effect == enabled


def test_a_renderer_shows_its_dsd_conversion_settings_only_while_they_count(prefs):
    leaves_dsd = {"new": True, "old": False}
    running = True
    section = TranscoderSection(
        prefs, lambda: running, print, leaves_dsd.__getitem__
    )
    settings = CoreRendererSettings(prefs, lambda: [], sections=[section])

    def shown(renderer_id):
        names = ("dsd_mode", "dsd_pcm_rate", "dsd_filter", "dsd_gain_db")
        fields = [{"path": f"output.{name}", "value": ""} for name in names]
        page = settings.merge_into({"sections": [{"fields": fields}]}, renderer_id)
        return [f["path"] for f in page["sections"][0]["fields"]]

    assert shown("new") == ["output.dsd_mode"]
    assert len(shown("old")) == 4
    prefs.set_transcoding("new", TranscodingSettings(mode=TranscodeMode.disabled))
    assert len(shown("new")) == 4
    prefs.set_transcoding("new", TranscodingSettings(mode=TranscodeMode.enabled))
    assert shown("new") == ["output.dsd_mode"]
    running = False
    assert len(shown("new")) == 4


async def test_it_rides_the_renderers_page_after_the_cores_own(section, prefs):
    settings = CoreRendererSettings(prefs, lambda: [], sections=[section])
    merged = settings.merge_into({"sections": [{"path": "output"}]}, RENDERER)
    assert [s["path"] for s in merged["sections"]] == [
        "output",
        "core.output",
        SECTION_PATH,
    ]
    ours, theirs = settings.split({MODE_PATH: "disabled", "output.device": "x"})
    assert (ours, theirs) == ({MODE_PATH: "disabled"}, {"output.device": "x"})
    (outcome,) = await settings.apply(RENDERER, ours)
    assert outcome["applied"]
    assert prefs.transcoding(RENDERER).mode is TranscodeMode.disabled
