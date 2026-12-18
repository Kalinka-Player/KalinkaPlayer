"""A query reaches CLAP in one letter case, however it was typed."""

from unittest.mock import Mock

import pytest

from kalinka_plugin_localfiles.config_model import LocalFilesConfig
from kalinka_plugin_localfiles.searcher.searcher import SearchWorker, clap_query
from kalinka_plugin_localfiles.searcher.searcher_db import AsyncSearcherDb


@pytest.mark.parametrize(
    "typed, encoded",
    [
        ("sad music", "Sad music"),
        ("Sad music", "Sad music"),
        ("  slow sad songs about lost love ", "Slow sad songs about lost love"),
        ("music like EDM and AC/DC", "Music like EDM and AC/DC"),
        ("70s rock", "70s rock"),
        ("", ""),
    ],
)
def test_clap_query_is_trimmed_with_a_capital_first_letter(typed, encoded):
    assert clap_query(typed) == encoded


@pytest.mark.asyncio
async def test_phone_and_keyboard_spellings_ask_clap_the_same_thing():
    worker = SearchWorker(LocalFilesConfig(), Mock(spec=AsyncSearcherDb))
    worker._embedder = Mock()
    sent: list[str] = []

    def encode(text: str) -> bytes:
        sent.append(text)
        return b"blob"

    worker._encode_query_text = encode
    for typed in ("dark and aggressive", "Dark and aggressive"):
        assert await worker._encode_query_blob(typed) == b"blob"

    assert sent == ["Dark and aggressive"] * 2
