#!/usr/bin/env python3
"""A named disc folder names a disc, not an album (kalinka-training#2).

"U2/Achtung Baby/Disc 2 Uber Remixes (Remastered 2021)/03 - Evening Song.flac"
came back as artist "Achtung Baby", album "Disc 2 Uber Remixes" and no disc:
the view stopped one folder short of the artist, and the model has never seen
a disc folder with a subtitle. These run the production parser on the bundled
weights, so they cover the view, the model and the folder's number together.

Every name is fictional except the reported path; the four-disc release has
the reported shape.
"""

import pytest

from kalinka_plugin_localfiles.filename_model import parse_music_path

ROOT = "/music"
RELEASE = (
    "Halden Ferry/Halden Ferry - Lantern Year (30th Anniversary Edition, "
    "Remastered) (2021) [24 Bit Hi-Res] FLAC"
)
DISCS = [
    (1, "Disc 1 Lantern Year (Remastered 2018)"),
    (2, "Disc 2 Night Remixes (Remastered 2021)"),
    (3, "Disc 3 Day Remixes (Remastered 2021)"),
    (4, "Disc 4 B-Sides And Other Stuff (Remastered 2021)"),
]
TRACKS = [
    (1, "01 - Morning Song.flac", "Morning Song"),
    (2, "02 - Halden Ferry - Night Song.flac", "Night Song"),
    (3, "03. Evening Song.flac", "Evening Song"),
]


def parse(relative):
    return parse_music_path(f"{ROOT}/{relative}", ROOT)


def fields(metadata):
    return (
        metadata.artist,
        metadata.album,
        metadata.disc_number,
        metadata.track_number,
        metadata.title,
    )


def test_the_reported_path():
    result = parse(
        "U2/Achtung Baby/Disc 2 Uber Remixes (Remastered 2021)/03 - Evening Song.flac"
    )
    assert fields(result) == ("U2", "Achtung Baby", 2, 3, "Evening Song")
    # "Remastered 2021" dates that disc's remaster, not the album.
    assert result.year is None


@pytest.mark.parametrize("disc,folder", DISCS, ids=[f"disc {n}" for n, _ in DISCS])
@pytest.mark.parametrize(
    "track,filename,title", TRACKS, ids=["numbered", "with artist", "dotted"]
)
def test_every_disc_of_a_box_names_one_release(disc, folder, track, filename, title):
    """Each disc has its own subtitle, and the track numbers restart."""
    result = parse(f"{RELEASE}/{folder}/{filename}")
    assert fields(result) == ("Halden Ferry", "Lantern Year", disc, track, title)
    assert result.year == 2021


def test_a_separate_edition_has_no_disc():
    """A sibling folder of the box, and a release of its own: nothing in its
    path makes it a disc of anything."""
    result = parse(
        "Halden Ferry/Halden Ferry - Lantern Year  (Deluxe Version)/05 - Noon Song.flac"
    )
    assert fields(result) == ("Halden Ferry", "Lantern Year", None, 5, "Noon Song")


@pytest.mark.parametrize(
    "folder,disc",
    [
        ("CD2 - Bonus Tracks", 2),
        ("Disc 3 - Live at Calder Hall [1994]", 3),
        ("CD 1", 1),
        ("disc_04", 4),
    ],
)
def test_other_ways_of_naming_a_disc_folder(folder, disc):
    result = parse(f"Halden Ferry/Lantern Year/{folder}/04 Harbour Lights.flac")
    assert fields(result) == ("Halden Ferry", "Lantern Year", disc, 4, "Harbour Lights")


def test_a_bare_disc_folder_still_shows_the_model_its_album_folder_in_context():
    """Alone, "Lantern Year (2CD)" reads as no album at all; the "CD 2" the
    model trained beside keeps it readable, so a bare disc folder stays."""
    result = parse("Halden Ferry/Lantern Year (2CD)/CD 2/03 - Evening Song.flac")
    assert fields(result) == ("Halden Ferry", "Lantern Year", 2, 3, "Evening Song")


def test_a_compilation_directly_in_the_root_is_named_by_its_own_folder():
    result = parse(
        "VA - Harbour Nights/Disc 2 - The Darker Side/12 Wren Castell - Low Tide.mp3"
    )
    assert (result.album, result.disc_number, result.track_number) == (
        "Harbour Nights",
        2,
        12,
    )


def test_a_disc_the_filename_states_wins_over_the_folder():
    result = parse(
        "Halden Ferry/Lantern Year/Disc 2 Night Remixes/3-01 Evening Song.mp3"
    )
    assert fields(result) == ("Halden Ferry", "Lantern Year", 3, 1, "Evening Song")


def test_a_marker_inside_the_album_folder_is_still_the_models_to_read():
    result = parse("Halden Ferry/Lantern Year (Disc 2)/03 - Evening Song.flac")
    assert fields(result) == ("Halden Ferry", "Lantern Year", 2, 3, "Evening Song")


def test_an_album_title_that_opens_like_a_disc_word_is_no_disc():
    result = parse("Halden Ferry/Disco 3 (Japan Edition)/01 - Morning Song.flac")
    assert result.disc_number is None
    assert result.artist == "Halden Ferry"
