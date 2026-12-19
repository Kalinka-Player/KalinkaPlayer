#!/usr/bin/env python3
"""Wikidata artist images.

Regression cover for a shipped defect: the module called
``raise_if_service_unavailable`` without importing it, so every artist image
lookup died on a NameError that the plugin's own ``except Exception`` turned
into a quiet "no image". It stayed invisible for the whole library because
Deezer runs next and papered over most of it — every artist Deezer also
lacked, such as Виктор Цой, simply had no picture. These tests reach the
throttle path, which cannot be reached at all unless the name resolves.

The artist is looked up on Wikidata itself — by the MusicBrainz id it carries,
or by an exact name — rather than through MusicBrainz's link to it: when
MusicBrainz sheds load, that link was the reason most artists got no picture.
"""

import io

import pytest
from PIL import Image

from kalinka_plugin_localfiles.config_model import LocalFilesConfig
from kalinka_plugin_localfiles.enricher.enricher_plugin import (
    EntityEnrichmentError,
    TransientEnrichmentError,
)
from kalinka_plugin_localfiles.enricher.folder_artist_plugin import FOLDER_IMAGE_SUFFIX
from kalinka_plugin_localfiles.enricher.wikidata_plugin import (
    NAME_MATCH_SUFFIX,
    WikidataPlugin,
)

ARTIST = {"id": "artist_1", "name": "Виктор Цой", "mbid": "mbid-tsoi"}

TSOI = "Q487125"


def _found(*qids, total=None):
    """A Wikidata search answering with ``qids``, of ``total`` found."""
    return {
        "query": {
            "searchinfo": {"totalhits": len(qids) if total is None else total},
            "search": [{"title": q} for q in qids],
        }
    }


def _item(qid, *, labels=None, aliases=None):
    return qid, {
        "id": qid,
        "labels": {lang: {"value": v} for lang, v in (labels or {}).items()},
        "aliases": {
            lang: [{"value": v} for v in values]
            for lang, values in (aliases or {}).items()
        },
    }


def _claims(image="Tsoi.jpg"):
    """An item's image claim, or none."""
    if not image:
        return {"claims": {}}
    return {"claims": {"P18": [{"mainsnak": {"datavalue": {"value": image}}}]}}


def _entities(*items):
    return {"entities": dict(items)}


_TSOI_ITEM = _item(TSOI, labels={"en": "Viktor Tsoi", "ru": "Виктор Цой"})

_COMMONS = {
    "query": {
        "pages": {
            "1": {
                "imageinfo": [
                    {
                        "url": "https://upload.example/Tsoi.jpg",
                        "thumburl": "https://upload.example/960px-Tsoi.jpg",
                    }
                ]
            }
        }
    }
}


def _jpeg_bytes():
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), (90, 120, 160)).save(buffer, "JPEG")
    return buffer.getvalue()


class FakeResponse:
    def __init__(self, status_code, payload=None, content=b""):
        self.status_code = status_code
        self._payload = payload or {}
        self.content = content

    def json(self):
        return self._payload


class FakeClient:
    def __init__(self, *responses):
        self._responses = list(responses)
        self.requested = []
        self.params = []

    async def get(self, url, params=None):
        self.requested.append(url)
        self.params.append(params or {})
        return self._responses.pop(0) if self._responses else FakeResponse(404)

    @property
    def searches(self):
        return [p["srsearch"] for p in self.params if "srsearch" in p]


def _found_by_mbid():
    """Wikidata finding the artist's item, Commons resolving its image, and
    the image itself."""
    return (
        FakeResponse(200, _found(TSOI)),
        FakeResponse(200, _claims()),
        FakeResponse(200, _COMMONS),
        FakeResponse(200, content=_jpeg_bytes()),
    )


def _plugin(tmp_path) -> WikidataPlugin:
    config = LocalFilesConfig(
        db_path=str(tmp_path / "db.sqlite"),
        artwork_path=str(tmp_path / "artwork"),
    )
    return WikidataPlugin(config, db_manager=None)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 500, 503])
async def test_a_throttled_wikidata_is_transient(tmp_path, status):
    """The whole point of the missing import: an outage must stay pending
    rather than be recorded as "this artist has no picture"."""
    p = _plugin(tmp_path)
    p.async_client = FakeClient(FakeResponse(status))

    with pytest.raises(TransientEnrichmentError):
        await p.enrich_artist(dict(ARTIST))


class TestByMusicBrainzId:
    @pytest.mark.asyncio
    async def test_the_item_carrying_the_id_gives_the_picture(self, tmp_path):
        p = _plugin(tmp_path)
        p.async_client = FakeClient(*_found_by_mbid())

        assert await p.enrich_artist(dict(ARTIST)) == {
            "updates": {"image_url": "artist_1"}
        }
        assert p.async_client.searches == ["haswbstatement:P434=mbid-tsoi"]
        assert (tmp_path / "artwork" / "artist" / "artist_1_large.jpg").exists()

    @pytest.mark.asyncio
    async def test_musicbrainz_is_not_asked_for_the_link(self, tmp_path, monkeypatch):
        """MusicBrainz is the service that sheds load; the id is enough."""
        import musicbrainzngs

        def refuse(*a, **kw):
            raise AssertionError("MusicBrainz was asked")

        monkeypatch.setattr(musicbrainzngs, "get_artist_by_id", refuse)
        p = _plugin(tmp_path)
        p.async_client = FakeClient(*_found_by_mbid())

        assert await p.enrich_artist(dict(ARTIST)) is not None

    @pytest.mark.asyncio
    async def test_the_id_its_tags_agree_on_is_used_without_a_match(self, tmp_path):
        """While MusicBrainz is down nothing sets ``mbid``, but the files'
        own tags may name the artist."""
        p = _plugin(tmp_path)
        p.async_client = FakeClient(*_found_by_mbid())
        artist = {"id": "artist_1", "name": "Виктор Цой", "tag_artist_id": "mbid-tag"}

        assert await p.enrich_artist(artist) is not None
        assert p.async_client.searches == ["haswbstatement:P434=mbid-tag"]

    @pytest.mark.asyncio
    async def test_commons_is_asked_for_a_reduced_copy(self, tmp_path):
        p = _plugin(tmp_path)
        p.async_client = FakeClient(*_found_by_mbid())

        await p.enrich_artist(dict(ARTIST))

        commons = p.async_client.params[2]
        assert commons["iiurlwidth"] == 960
        assert p.async_client.requested[3] == "https://upload.example/960px-Tsoi.jpg"

    @pytest.mark.asyncio
    async def test_an_id_wikidata_does_not_know_is_a_quiet_no(self, tmp_path):
        p = _plugin(tmp_path)
        p.async_client = FakeClient(FakeResponse(200, _found()))

        assert await p.enrich_artist(dict(ARTIST)) is None
        assert len(p.async_client.requested) == 1

    @pytest.mark.asyncio
    async def test_of_two_items_for_one_id_the_one_with_a_picture_is_taken(
        self, tmp_path
    ):
        """A duplicate awaiting a merge, the stub without a picture."""
        p = _plugin(tmp_path)
        p.async_client = FakeClient(
            FakeResponse(200, _found("Q1", TSOI)),
            FakeResponse(200, _claims(None)),
            FakeResponse(200, _claims()),
            FakeResponse(200, _COMMONS),
            FakeResponse(200, content=_jpeg_bytes()),
        )

        assert await p.enrich_artist(dict(ARTIST)) is not None

    @pytest.mark.asyncio
    async def test_two_items_with_pictures_for_one_id_are_declined(self, tmp_path):
        p = _plugin(tmp_path)
        p.async_client = FakeClient(
            FakeResponse(200, _found("Q1", TSOI)),
            FakeResponse(200, _claims("Other.jpg")),
            FakeResponse(200, _claims()),
        )

        assert await p.enrich_artist(dict(ARTIST)) is None
        assert len(p.async_client.requested) == 3


class TestByName:
    """Without any MusicBrainz id, only a name every candidate is checked
    against exactly, and only among items that are musicians."""

    NAMELESS = {"id": "artist_1", "name": "Виктор Цой"}

    @pytest.mark.asyncio
    async def test_the_only_musician_of_that_name_gives_the_picture(self, tmp_path):
        p = _plugin(tmp_path)
        p.async_client = FakeClient(
            FakeResponse(200, _found(TSOI, "Q2")),
            FakeResponse(
                200,
                _entities(_TSOI_ITEM, _item("Q2", labels={"ru": "Кино"})),
            ),
            FakeResponse(200, _claims()),
            FakeResponse(200, _COMMONS),
            FakeResponse(200, content=_jpeg_bytes()),
        )

        assert await p.enrich_artist(dict(self.NAMELESS)) == {
            "updates": {"image_url": f"artist_1{NAME_MATCH_SUFFIX}"}
        }
        assert p.async_client.searches == ['inlabel:"Виктор Цой" haswbstatement:P434']
        assert p.async_client.params[1]["props"] == "labels|aliases"
        assert p.async_client.params[2]["entity"] == TSOI

    @pytest.mark.asyncio
    async def test_an_alias_in_any_language_counts(self, tmp_path):
        p = _plugin(tmp_path)
        p.async_client = FakeClient(
            FakeResponse(200, _found(TSOI)),
            FakeResponse(
                200,
                _entities(_item(TSOI, labels={"en": "Viktor Tsoi"},
                                aliases={"de": ["Wiktor Zoi"]})),
            ),
            FakeResponse(200, _claims()),
            FakeResponse(200, _COMMONS),
            FakeResponse(200, content=_jpeg_bytes()),
        )

        artist = {"id": "artist_1", "name": "Wiktor Zoi"}
        assert await p.enrich_artist(artist) is not None

    @pytest.mark.asyncio
    async def test_a_shared_name_is_declined(self, tmp_path):
        """Two Cartels: one is the library's, and a name cannot say which."""
        p = _plugin(tmp_path)
        p.async_client = FakeClient(
            FakeResponse(200, _found("Q1", "Q2")),
            FakeResponse(
                200,
                _entities(
                    _item("Q1", labels={"en": "Cartel"}),
                    _item("Q2", labels={"en": "Cartel"}),
                ),
            ),
        )

        assert await p.enrich_artist({"id": "artist_1", "name": "Cartel"}) is None
        assert len(p.async_client.requested) == 2

    @pytest.mark.asyncio
    async def test_a_search_hit_of_another_name_is_not_taken(self, tmp_path):
        p = _plugin(tmp_path)
        p.async_client = FakeClient(
            FakeResponse(200, _found("Q2")),
            FakeResponse(200, _entities(_item("Q2", labels={"ru": "Кино"}))),
        )

        assert await p.enrich_artist(dict(self.NAMELESS)) is None

    @pytest.mark.asyncio
    async def test_quotes_in_a_name_cannot_break_the_phrase(self, tmp_path):
        p = _plugin(tmp_path)
        p.async_client = FakeClient(FakeResponse(200, _found()))

        await p.enrich_artist({"id": "artist_1", "name": 'The "Real" Thing'})

        assert p.async_client.searches == [
            'inlabel:"The  Real  Thing" haswbstatement:P434'
        ]

    @pytest.mark.asyncio
    async def test_a_name_too_many_items_carry_is_declined(self, tmp_path):
        """Uniqueness cannot be seen in a page of results that is not all of
        them: the namesake may be on the next."""
        p = _plugin(tmp_path)
        p.async_client = FakeClient(
            FakeResponse(200, _found(*[f"Q{i}" for i in range(50)], total=51))
        )

        assert await p.enrich_artist({"id": "artist_1", "name": "Nirvana"}) is None
        assert len(p.async_client.requested) == 1


class TestAPictureMatchedByName:
    """Found while the artist had no id. Every candidate a name search reads
    carries one, so once the artist's own id names no item, the namesake was
    somebody else: a local band called Kino is not the Soviet one."""

    @pytest.mark.asyncio
    async def test_it_gives_way_when_the_artists_id_names_no_item(self, tmp_path):
        p = _plugin(tmp_path)
        p.async_client = FakeClient(FakeResponse(200, _found()))
        artist = dict(ARTIST, image_url=f"artist_1{NAME_MATCH_SUFFIX}")

        assert await p.enrich_artist(artist) == {"updates": {"image_url": None}}

    @pytest.mark.asyncio
    async def test_it_is_replaced_by_the_picture_the_id_finds(self, tmp_path):
        p = _plugin(tmp_path)
        p.async_client = FakeClient(*_found_by_mbid())
        artist = dict(ARTIST, image_url=f"artist_1{NAME_MATCH_SUFFIX}")

        assert await p.enrich_artist(artist) == {"updates": {"image_url": "artist_1"}}

    @pytest.mark.asyncio
    async def test_a_picture_found_by_id_is_not_cleared(self, tmp_path):
        p = _plugin(tmp_path)
        p.async_client = FakeClient(FakeResponse(200, _found()))

        assert await p.enrich_artist(dict(ARTIST, image_url="artist_1")) is None


@pytest.mark.asyncio
async def test_a_picture_from_the_artists_folder_is_left_alone(tmp_path):
    p = _plugin(tmp_path)
    p.async_client = FakeClient()
    artist = dict(ARTIST, image_url=f"artist_1{FOLDER_IMAGE_SUFFIX}")

    assert await p.enrich_artist(artist) is None
    assert p.async_client.requested == []


@pytest.mark.asyncio
async def test_an_artist_wikidata_has_no_picture_of_is_a_quiet_no(tmp_path):
    p = _plugin(tmp_path)
    p.async_client = FakeClient(
        FakeResponse(200, _found(TSOI)),
        FakeResponse(200, _claims(None)),
    )

    assert await p.enrich_artist(dict(ARTIST)) is None


class TestFailureIsNotAnAnswer:
    """The defect underneath the missing import: a plugin that *fails* and a
    plugin that has *nothing* both returned None, so the chain could not tell
    them apart. It moved on to the next source, which guessed from a name,
    and closed the row — leaving a stranger's photograph on an artist until
    something re-opened it. A failure now keeps the row pending instead.
    """

    @pytest.mark.asyncio
    async def test_a_bug_in_the_lookup_is_not_reported_as_no_picture(
        self, tmp_path
    ):
        """The shipped NameError, in the shape it actually had."""
        p = _plugin(tmp_path)

        def explode(*a, **kw):
            raise NameError("name 'raise_if_service_unavailable' is not defined")

        p.async_client = FakeClient()
        p.async_client.get = explode

        with pytest.raises(EntityEnrichmentError):
            await p.enrich_artist(dict(ARTIST))

    @pytest.mark.asyncio
    async def test_an_image_commons_will_not_resolve_keeps_the_row_pending(
        self, tmp_path
    ):
        p = _plugin(tmp_path)
        p.async_client = FakeClient(
            FakeResponse(200, _found(TSOI)),
            FakeResponse(200, _claims()),     # Wikidata names a file
            FakeResponse(404),                # Commons will not resolve it
        )

        with pytest.raises(EntityEnrichmentError):
            await p.enrich_artist(dict(ARTIST))

    @pytest.mark.asyncio
    async def test_a_download_that_fails_keeps_the_row_pending(
        self, tmp_path
    ):
        p = _plugin(tmp_path)
        p.async_client = FakeClient(
            FakeResponse(200, _found(TSOI)),
            FakeResponse(200, _claims()),
            FakeResponse(200, _COMMONS),
            FakeResponse(403),                # the image itself is refused
        )

        with pytest.raises(EntityEnrichmentError):
            await p.enrich_artist(dict(ARTIST))

    @pytest.mark.asyncio
    async def test_an_image_that_will_not_decode_keeps_the_row_pending(
        self, tmp_path
    ):
        """Claiming image_url for bytes that were never stored would leave the
        row pointing at a file that does not exist."""
        p = _plugin(tmp_path)
        p.async_client = FakeClient(
            FakeResponse(200, _found(TSOI)),
            FakeResponse(200, _claims()),
            FakeResponse(200, _COMMONS),
            FakeResponse(200, content=b"not an image"),
        )

        with pytest.raises(EntityEnrichmentError):
            await p.enrich_artist(dict(ARTIST))

    @pytest.mark.asyncio
    async def test_having_no_picture_is_still_a_plain_answer(
        self, tmp_path
    ):
        """Only failures defer. A source that genuinely has nothing must stay
        a quiet no, or the next source would never get its turn."""
        p = _plugin(tmp_path)
        p.async_client = FakeClient(
            FakeResponse(200, _found(TSOI)),
            FakeResponse(200, _claims(None)),
        )

        assert await p.enrich_artist(dict(ARTIST)) is None
