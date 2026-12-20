"""The album cover decision, from what the index knows about its tracks."""

import pytest

from kalinka_plugin_localfiles.indexer.artwork_choice import (
    Member,
    album_folders,
    embedded_choices,
    track_variants,
)

A = "0f0f0f0f0f0f0f0f"
A_REENCODED = "0f0f0f0f0f0f0f0e"
B = "f0f0f0f0f0f0f0f0"


def _member(n, phash, art_type=3, disc=None):
    return Member(f"t{n}", f"/m/Album/{n:02}.flac", disc, n, phash, art_type)


def test_one_cover_re_encoded_per_track_still_counts_once():
    choices = embedded_choices(
        [_member(1, B), _member(2, B), _member(3, A), _member(4, A_REENCODED),
         _member(5, A)]
    )
    assert [c.phash for c in choices] == [A, B]
    assert len(choices[0].members) == 3


def test_a_tie_goes_to_the_earliest_track():
    choices = embedded_choices([_member(2, A), _member(1, B, disc=1)])
    assert choices[0].phash == B


def test_a_front_cover_outranks_more_untyped_pictures():
    choices = embedded_choices(
        [_member(1, A, art_type=0), _member(2, A, art_type=0), _member(3, B)]
    )
    assert choices[0].phash == B


def test_a_folder_shared_by_two_albums_is_neither_ones():
    owned = album_folders(
        [("a", "/m/Mixed/A.flac"), ("b", "/m/Mixed/B.flac"),
         ("c", "/m/Album/CD1/01.flac"), ("c", "/m/Album/CD2/01.flac")],
        ["/m"],
    )
    assert owned["a"].roots == [] and owned["b"].roots == []
    assert owned["c"].folders == ["/m/Album"]
    assert owned["c"].discs == ["/m/Album/CD1", "/m/Album/CD2"]


def test_named_discs_share_parent_artwork_only_after_grouping():
    first, second = "/m/Box/Disc 1 Studio", "/m/Box/Disc 2 Live"
    separate = album_folders([("a", first + "/1.flac"), ("b", second + "/1.flac")], ["/m"])
    assert separate["a"].roots == [first]
    assert separate["b"].roots == [second]

    grouped = album_folders([("a", first + "/1.flac"), ("a", second + "/1.flac")], ["/m"])
    assert grouped["a"].roots == ["/m/Box", first, second]

    mixed = album_folders(
        [("a", first + "/1.flac"), ("a", second + "/1.flac"),
         ("b", "/m/Box/Disc 3 Another album/1.flac")],
        ["/m"],
    )
    assert mixed["a"].roots == [first, second]


@pytest.mark.parametrize("own", [
    ["/m/Album/1.flac"],
    ["/m/Album/CD1/1.flac", "/m/Album/CD2/1.flac"],
])
def test_another_albums_named_disc_leaves_an_album_its_folder(own):
    owned = album_folders(
        [("a", path) for path in own] + [("b", "/m/Album/Disc 3 Bonus/1.flac")],
        ["/m"],
    )
    assert owned["a"].folders == ["/m/Album"]
    assert owned["b"].roots == ["/m/Album/Disc 3 Bonus"]


def test_a_track_variant_needs_an_album_cover_to_differ_from():
    assert track_variants([_member(1, A), _member(2, B)], None, "embedded_art") == []


def test_re_encodes_of_one_different_cover_share_a_copy():
    groups = track_variants(
        [_member(1, A), _member(2, B), _member(3, "f0f0f0f0f0f0f0f1")],
        A,
        "embedded_art",
    )
    assert [[m.track_id for m in group] for group in groups] == [["t2", "t3"]]
