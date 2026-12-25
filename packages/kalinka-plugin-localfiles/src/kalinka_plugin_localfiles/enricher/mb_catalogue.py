"""Where the MusicBrainz plugin gets its answers.

Every source answers in the shapes musicbrainzngs parses the web service's
replies into, so the matching code does not know which one it is talking to.
"""

from __future__ import annotations

import abc
import asyncio
from concurrent.futures import ThreadPoolExecutor
from typing import Awaitable, Callable, Dict

import musicbrainzngs

from .enricher_plugin import EntityEnrichmentError, EntityOutageError
from .mb_client import mb_call
from .mb_mirror import MusicBrainzMirror, is_unreadable
from .service_backoff import ServiceBackoff

#: The web service's name in the enricher's back-off.
WEB_SERVICE = "musicbrainz.org"

_RELEASE_INCLUDES = ["recordings", "artist-credits", "tags", "release-groups"]


class MusicBrainzCatalogue(abc.ABC):
    """A source of MusicBrainz data.

    A lookup by id raises ``musicbrainzngs.ResponseError`` when there is no
    such entity. Any call raises ``musicbrainzngs.NetworkError`` when the
    source cannot be reached.
    """

    #: Releases worth reading in full to tell an album's candidates apart.
    releases_to_compare: int

    def signature(self) -> Dict:
        """What the enrichment fingerprint records of this source, so rows the
        web service had no answer for re-open once another one is there."""
        return {}

    @abc.abstractmethod
    async def search_artists(self, name: str) -> Dict:
        """``{"artist-list": [...]}``, best first, each with ``ext:score``."""

    @abc.abstractmethod
    async def get_artist(self, mbid: str) -> Dict:
        """``{"artist": {...}}`` with its aliases."""

    @abc.abstractmethod
    async def search_releases(self, title: str, artist: str) -> Dict:
        """``{"release-list": [...]}``, best first, each with ``ext:score``."""

    @abc.abstractmethod
    async def get_release(self, mbid: str) -> Dict:
        """``{"release": {...}}`` with its tracklist and release group."""

    @abc.abstractmethod
    async def search_recordings(self, title: str, artist: str, release: str) -> Dict:
        """``{"recording-list": [...]}``, best first, each with ``ext:score``."""


class WebCatalogue(MusicBrainzCatalogue):
    """The MusicBrainz web service, one paced request a call."""

    releases_to_compare = 3

    async def search_artists(self, name: str) -> Dict:
        return await mb_call(musicbrainzngs.search_artists, name, strict=True, limit=20)

    async def get_artist(self, mbid: str) -> Dict:
        return await mb_call(
            musicbrainzngs.get_artist_by_id, mbid, includes=["aliases"]
        )

    async def search_releases(self, title: str, artist: str) -> Dict:
        return await mb_call(
            musicbrainzngs.search_releases,
            title,
            artistname=artist,
            strict=True,
            limit=20,
        )

    async def get_release(self, mbid: str) -> Dict:
        return await mb_call(
            musicbrainzngs.get_release_by_id, mbid, includes=_RELEASE_INCLUDES
        )

    async def search_recordings(self, title: str, artist: str, release: str) -> Dict:
        return await mb_call(
            musicbrainzngs.search_recordings,
            title,
            artistname=artist,
            release=release,
            strict=True,
            limit=20,
        )


class LocalCatalogue(MusicBrainzCatalogue):
    """A copy of MusicBrainz on this machine.

    Names are looked up in the copy alone. An id it lacks, of an entry merged
    or added since it was made, is asked of ``web``. While that cannot be
    reached only the rows naming such an id wait: the plugin keeps its turn,
    as the copy answers for all the others.

    @param backoff The enricher's, so that it wakes for the rows that wait.
    @param on_failure Told once, on the event loop, when the copy cannot be
        read any more.
    """

    #: Reading a release takes milliseconds here, and seconds on the web.
    releases_to_compare = 20

    def __init__(
        self,
        mirror: MusicBrainzMirror,
        web: MusicBrainzCatalogue,
        backoff: ServiceBackoff,
        on_failure: Callable[[Exception], None],
    ) -> None:
        self.version = mirror.version
        self._mirror = mirror
        self._web = web
        self._backoff = backoff
        self._on_failure = on_failure
        # Told already, or of no interest any more.
        self._failed = False
        # The mirror answers one thread at a time.
        self._reader = ThreadPoolExecutor(1, thread_name_prefix="musicbrainz-local")

    def signature(self) -> Dict:
        return {"catalogue": "local", "version": self.version}

    def close(self) -> None:
        """Let go of the copy's file once what was asked is answered."""
        self._failed = True
        self._reader.submit(self._mirror.close)
        self._reader.shutdown(wait=False)

    async def search_artists(self, name: str) -> Dict:
        return {"artist-list": await self._read(self._mirror.search_artists, name)}

    async def get_artist(self, mbid: str) -> Dict:
        artist = await self._read(self._mirror.artist, mbid)
        if artist is None:
            return await self._ask_web(self._web.get_artist, mbid)
        return {"artist": artist}

    async def search_releases(self, title: str, artist: str) -> Dict:
        return {
            "release-list": await self._read(
                self._mirror.search_releases, title, artist
            )
        }

    async def get_release(self, mbid: str) -> Dict:
        release = await self._read(self._mirror.release, mbid)
        if release is None:
            return await self._ask_web(self._web.get_release, mbid)
        return {"release": release}

    async def search_recordings(self, title: str, artist: str, release: str) -> Dict:
        return {
            "recording-list": await self._read(
                self._mirror.search_recordings, title, artist, release
            )
        }

    async def _read(self, read: Callable, *args):
        try:
            return await asyncio.get_running_loop().run_in_executor(
                self._reader, read, *args
            )
        except Exception as e:
            if is_unreadable(e) and not self._failed:
                self._failed = True
                self._on_failure(e)
            raise EntityEnrichmentError(
                f"the local MusicBrainz copy could not be read: {e}"
            ) from e

    async def _ask_web(
        self, lookup: Callable[[str], Awaitable[Dict]], mbid: str
    ) -> Dict:
        if self._backoff.is_cooling(WEB_SERVICE):
            raise EntityOutageError(
                WEB_SERVICE, f"{mbid} is not in the local MusicBrainz copy"
            )
        try:
            answer = await lookup(mbid)
        except musicbrainzngs.NetworkError as e:
            self._backoff.record_failure(WEB_SERVICE)
            raise EntityOutageError(
                WEB_SERVICE, f"{mbid} is not in the local MusicBrainz copy: {e}"
            ) from e
        except musicbrainzngs.ResponseError:
            self._backoff.record_success(WEB_SERVICE)
            raise
        self._backoff.record_success(WEB_SERVICE)
        return answer
