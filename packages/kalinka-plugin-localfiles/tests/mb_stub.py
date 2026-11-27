"""A MusicBrainz plugin with no network, no config file and no database."""

from unittest.mock import MagicMock

from kalinka_plugin_localfiles.enricher.musicbrainz_plugin import MusicBrainzPlugin


def async_returning(value):
    """Build an ``AsyncMock``-style coroutine that returns ``value``,
    so we can wire a fake db_manager method onto a MagicMock-backed
    plugin instance. ``MagicMock`` doesn't natively know how to be
    awaited."""

    async def _coro(*_a, **_kw):
        return value

    return _coro


def make_mb_plugin():
    """Build a MusicBrainzPlugin without touching network/config."""
    config = MagicMock()
    config.enricher.plugins.musicbrainz.artist_threshold = 70
    config.enricher.plugins.musicbrainz.album_threshold = 70
    config.enricher.plugins.musicbrainz.track_threshold = 70
    config.enricher.plugins.musicbrainz.string_similarity = 0.6
    config.enricher.plugins.musicbrainz.debug_matching = False
    config.enricher.plugins.user_agent = "test/1.0 (test@example.com)"
    config.legacy_tag_encoding = ""
    plugin = MusicBrainzPlugin(config, db_manager=MagicMock())
    # Phase 3 stage-B reads the local tracklist and records candidates; default
    # to "no local tracks", so alignment contributes a 0 bonus and these tests
    # keep exercising the pre-alignment scoring in isolation.
    plugin.db_manager.get_album_tracks_for_alignment = async_returning([])
    plugin.db_manager.save_release_candidates = async_returning(None)
    plugin.db_manager.get_accepted_release_candidate = async_returning(None)
    return plugin
