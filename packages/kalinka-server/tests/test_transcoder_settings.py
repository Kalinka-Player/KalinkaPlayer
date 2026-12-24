"""The transcoder's settings: every choice has a name on the page."""

from kalinka_server.config_model import KalinkaConfig, TranscoderConfig
from kalinka_server.config_schema_processor import build_presentation
from kalinka_server.options_registry import OptionsRegistry
from kalinka_server.transcoder_settings import register_transcoder_options


async def test_every_choice_is_named():
    registry = OptionsRegistry()
    register_transcoder_options(registry)
    for name, field in TranscoderConfig.model_fields.items():
        options = await registry.resolve(f"base_config.transcoder.{name}")
        assert [o.value for o in options] == [c.value for c in field.annotation]
        assert all(o.label for o in options)


def test_they_are_a_section_of_the_general_page():
    schema = build_presentation(KalinkaConfig(), {}, {})
    (section,) = [
        section
        for page in schema.pages
        for section in page.sections
        if section.id == "base_config.transcoder"
    ]
    assert section.title == "Transcoder"
    assert [f.label for f in section.fields] == [
        "Resample to",
        "Format",
        "DSD to PCM rate",
        "DSD to PCM filter",
        "DSD to PCM level",
    ]
