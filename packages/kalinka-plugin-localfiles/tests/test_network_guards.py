"""The suite's own guards: a MusicBrainz request or any network beyond
loopback fails the test that made it, by name, while loopback servers keep
working. Each test here takes its own refusals back once it has checked them."""

import errno
import re
import socket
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
    still reaches the test, after one request rather than eight retries."""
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


def test_a_connection_beyond_loopback_is_refused(network_refusals):
    with socket.socket() as sock, pytest.raises(OSError) as refused:
        sock.connect(("192.0.2.1", 80))

    assert refused.value.errno == errno.ENETUNREACH
    assert network_refusals == ["connection to ('192.0.2.1', 80)"]
    network_refusals.clear()


def test_a_datagram_beyond_loopback_is_refused(network_refusals):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        with pytest.raises(OSError):
            sock.sendto(b"", ("192.0.2.255", 137))

    assert network_refusals == ["datagram to ('192.0.2.255', 137)"]
    network_refusals.clear()


def test_a_lookup_beyond_loopback_is_refused(network_refusals):
    with pytest.raises(socket.gaierror):
        socket.getaddrinfo("musicbrainz.org", 443)

    assert network_refusals == ["lookup of musicbrainz.org"]
    network_refusals.clear()


def test_loopback_still_connects(network_refusals):
    with socket.create_server(("127.0.0.1", 0)) as server:
        with socket.create_connection(server.getsockname()):
            server.accept()[0].close()

    assert network_refusals == []
