"""The DASH manifests played, and the ones refused, as the native renderer's are."""

import pytest
from kalinka_server.dash_manifest import UnsupportedManifest, parse

from tests.dash_store import FIXTURES

URL = "https://store.test/a/b/manifest.mpd"

HEAD = '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" '


def _mpd(
    body: str = "",
    *,
    duration: str = "PT8S",
    template: str = 'timescale="1000" initialization="init.mp4" media="$Number$.mp4"',
    timeline: str = '<S d="4000" r="1"/>',
    representation: str = 'id="r1" codecs="flac" bandwidth="900000"',
    period: str = "",
) -> bytes:
    return (
        f'{HEAD}mediaPresentationDuration="{duration}">{body}<Period {period}>'
        f"<AdaptationSet><Representation {representation}>"
        f"<SegmentTemplate {template}><SegmentTimeline>{timeline}</SegmentTimeline>"
        "</SegmentTemplate></Representation></AdaptationSet></Period></MPD>"
    ).encode()


def test_the_renderers_flac_fixture_reads_as_it_plays():
    manifest = parse((FIXTURES / "16" / "manifest.mpd").read_bytes(), URL)
    assert manifest.codec == "flac"
    assert manifest.timescale == 44100
    assert manifest.initialization == "https://store.test/a/b/init-stream0.m4s"
    assert [segment.url.rsplit("/", 1)[1] for segment in manifest.segments] == [
        f"chunk-stream0-0000{n}.m4s" for n in (1, 2, 3, 4)
    ]
    assert [segment.duration for segment in manifest.segments] == [
        13824,
        13824,
        13824,
        13653,
    ]


def test_the_renderers_aac_fixture_names_its_codec_as_a_track_source_does():
    manifest = parse((FIXTURES / "aac" / "manifest.mpd").read_bytes(), URL)
    assert manifest.codec == "aac"
    assert len(manifest.segments) == 5


def test_a_repeated_timeline_entry_counts_every_segment():
    manifest = parse(_mpd(), URL)
    assert [segment.url for segment in manifest.segments] == [
        "https://store.test/a/b/1.mp4",
        "https://store.test/a/b/2.mp4",
    ]


def test_an_open_repeat_runs_to_the_end_of_the_presentation():
    manifest = parse(_mpd(timeline='<S d="2000" r="-1"/>'), URL)
    assert len(manifest.segments) == 4


def test_identifiers_are_filled_in_and_padded():
    manifest = parse(
        _mpd(
            template='timescale="1000" startNumber="7" '
            'initialization="$RepresentationID$/$Bandwidth$/init$$.mp4" '
            'media="$RepresentationID$/$Time$-$Number%05d$.mp4"'
        ),
        URL,
    )
    assert manifest.initialization == "https://store.test/a/b/r1/900000/init$.mp4"
    assert manifest.segments[1].url == "https://store.test/a/b/r1/4000-00008.mp4"


def test_a_base_url_moves_the_media_somewhere_else():
    manifest = parse(_mpd("<BaseURL>https://cdn.test/x/</BaseURL>"), URL)
    assert manifest.segments[0].url == "https://cdn.test/x/1.mp4"


def test_absolute_links_need_no_manifest_address():
    manifest = parse(
        _mpd(
            template='timescale="1000" initialization="https://cdn.test/i.mp4?s=1" '
            'media="https://cdn.test/$Number$.mp4?s=1"'
        )
    )
    assert manifest.segments[0].url == "https://cdn.test/1.mp4?s=1"


def test_the_richest_playable_representation_is_chosen():
    data = (
        f'{HEAD}mediaPresentationDuration="PT4S"><Period><AdaptationSet>'
        '<SegmentTemplate timescale="1" initialization="$RepresentationID$.mp4" '
        'media="$RepresentationID$-$Number$.mp4"><SegmentTimeline><S d="4"/>'
        "</SegmentTimeline></SegmentTemplate>"
        '<Representation id="opus" codecs="opus" bandwidth="999999"/>'
        '<Representation id="aac" codecs="mp4a.40.2" bandwidth="320000"/>'
        '<Representation id="flac" codecs="flac" bandwidth="900000"/>'
        '<Representation id="he" codecs="mp4a.40.5" bandwidth="96000"/>'
        "</AdaptationSet></Period></MPD>"
    ).encode()
    manifest = parse(data, URL)
    assert manifest.codec == "flac"
    assert manifest.initialization.endswith("/flac.mp4")


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"<MPD/>",
        b'<!DOCTYPE x><MPD xmlns="urn:mpeg:dash:schema:mpd:2011"/>',
        b'<?xml version="1.0" encoding="shift_jis"?>' + _mpd(),
        b'<?xml version="1.0" encoding="no-such"?>' + _mpd(),
        _mpd().replace(b'type="static"', b'type="dynamic"'),
        _mpd(duration="8 seconds"),
        _mpd(period='start="PT5S"'),
        _mpd(timeline='<S t="100" d="4000" r="1"/>'),
        _mpd(timeline='<S d="4000"/>'),
        _mpd(template='timescale="1000" media="$Number$.mp4"'),
        _mpd(template='timescale="1000" initialization="i.mp4" media="$Nope$.mp4"'),
        _mpd(template='timescale="1000" initialization="i.mp4" media="$Number.mp4"'),
        _mpd(
            template='timescale="1000" presentationTimeOffset="5" '
            'initialization="i.mp4" media="$Number$.mp4"'
        ),
    ],
)
def test_a_manifest_outside_the_profile_is_refused(data):
    with pytest.raises(UnsupportedManifest):
        parse(data, URL)


def test_an_encrypted_presentation_is_refused_by_name():
    with pytest.raises(UnsupportedManifest, match="Encrypted"):
        parse(_mpd("<ContentProtection/>"), URL)


def test_a_presentation_with_no_playable_codec_is_refused_by_name():
    with pytest.raises(UnsupportedManifest, match="FLAC and AAC"):
        parse(_mpd(representation='id="r" codecs="opus"'), URL)


def test_media_that_is_not_fetched_over_http_is_refused():
    with pytest.raises(UnsupportedManifest, match="HTTP"):
        parse(_mpd("<BaseURL>file:///etc/</BaseURL>"), URL)


@pytest.mark.parametrize(
    "base",
    ["http://[half/", "http://host:port/", "http://host/a b/", "http:///nowhere/"],
)
def test_a_link_no_client_could_ask_for_is_refused(base):
    with pytest.raises(UnsupportedManifest, match="HTTP"):
        parse(_mpd(f"<BaseURL>{base}</BaseURL>"), URL)


def test_relative_links_with_nowhere_to_be_relative_to_are_refused():
    with pytest.raises(UnsupportedManifest, match="HTTP"):
        parse(_mpd())
