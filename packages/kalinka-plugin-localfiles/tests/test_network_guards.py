"""The network guard's MusicBrainz half (tests/support/network_guard.py), which
only this package's dependencies reach: a musicbrainzngs request fails the test
that sent it, by name. Each test here takes its own refusals back once it has
checked them."""

import re
import urllib.request

import musicbrainzngs.musicbrainz
import pytest

from mb_stub import async_returning, make_mb_plugin

RECORDINGS_URL = "https://musicbrainz.org/ws/2/recording/"
SEARCH_URL = f"{RECORDINGS_URL}?query=In+the+Flesh"


def test_a_musicbrainz_read_fails_naming_the_test(request, musicbrainz_refusals):
    with pytest.raises(pytest.fail.Exception) as failure:
        musicbrainzngs.musicbrainz._safe_read(None, urllib.request.Request(SEARCH_URL))

    assert failure.value.msg == (
        f"{request.node.nodeid} sent an unpatched MusicBrainz request:"
        f" GET {SEARCH_URL}"
    )
    assert musicbrainz_refusals == [f"GET {SEARCH_URL}"]
    musicbrainz_refusals.clear()


@pytest.mark.asyncio
async def test_an_unstubbed_search_fails_at_its_first_request(
    request, musicbrainz_refusals
):
    """The plugin catches Exception around the search; the guard's failure
    still reaches the test, at its first request."""
    plugin = make_mb_plugin()
    plugin.db_manager.get_album_by_id = async_returning(
        {"id": "a", "title": "The Wall"}
    )
    plugin.db_manager.get_artist_by_id = async_returning(
        {"id": "ar", "name": "Pink Floyd"}
    )

    with pytest.raises(pytest.fail.Exception, match=re.escape(request.node.nodeid)):
        await plugin.enrich_track(
            {
                "id": "t",
                "title": "In the Flesh",
                "duration": 180,
                "album_id": "a",
                "artist_id": "ar",
            }
        )

    assert len(musicbrainz_refusals) == 1
    assert musicbrainz_refusals[0].startswith(f"GET {RECORDINGS_URL}")
    musicbrainz_refusals.clear()
