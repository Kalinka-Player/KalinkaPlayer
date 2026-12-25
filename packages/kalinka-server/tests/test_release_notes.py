"""The release notes the server keeps for the app to read."""

import asyncio
import json

import httpx
import pytest

from kalinka_server import release_notes, server, update_check
from kalinka_server.config_model import KalinkaConfig
from kalinka_server.release_notes import (
    ReleaseNotes,
    announcement,
    kept_releases,
    written_notes,
)
from tests.app_harness import isolate_app, running

REPO = "Kalinka-Player/KalinkaPlayer"


def _release(tag, body="Notes.", *, day=1, **changes):
    return {
        "tag_name": tag,
        "body": body,
        "draft": False,
        "prerelease": False,
        "published_at": f"2026-12-{day:02}T10:00:00Z",
        "html_url": f"https://github.com/{REPO}/releases/tag/{tag}",
        **changes,
    }


class _GitHub:
    def __init__(self, *releases):
        self.releases = list(releases)
        self.error = None
        self.asked = 0

    async def __call__(self, repo):
        self.asked += 1
        if self.error is not None:
            raise self.error
        return self.releases


def _versions(notes, component="server"):
    return [n["version"] for n in notes.all() if n["component"] == component]


@pytest.mark.parametrize(
    "tail",
    [
        "## Install\n\nRun this.",
        "## Install / upgrade\n\nRun this.",
        "## Installation\n\n### Android",
        "## What's Changed\n* A pull request",
        "<details>\n<summary>Full commit log</summary>",
        "**Full Changelog**: https://example.org",
        "Network audio renderer for the Kalinka Music Player: runs on a\nbox.",
        "Independent Kalinka supervisor: BLE box setup.",
        "Converts tracks for the Kalinka server on the same machine.",
    ],
)
def test_install_steps_and_commit_lists_are_left_out(tail):
    kept = "Summary.\n\n## Fixes\n\n- **Installs** on a fresh image."
    assert written_notes(f"{kept}\n\n{tail}") == kept
    assert written_notes(f"{kept}\n\n{tail}".replace("\n", "\r\n")) == kept
    assert written_notes(tail) == ""


def test_a_written_heading_about_installing_is_kept():
    body = "## Installing plugins is faster\n\nYes.\n\n> [!IMPORTANT]\n> Restart."
    assert written_notes(body).startswith("## Installing plugins is faster")
    assert announcement(body)["text"] == "Restart."


def test_only_the_latest_minor_release_and_its_patches_are_kept():
    found = kept_releases(
        [
            _release("kalinka-renderer-v0.23.1"),
            _release("kalinka-v5.9.2"),
            _release("kalinka-v5.10.0"),
            _release("kalinka-v5.10.10"),
            _release("kalinka-v5.10.9"),
            _release("kalinka-v5.11.0", prerelease=True),
            _release("kalinka-image-v4.7.0"),
            _release("clap-onnx-v4-pi4"),
            _release("kalinka-supervisor-v0.12.0", body=None),
            _release("kalinka-transcoder-v0.1.0"),
            _release("v0.34.1"),
        ]
    )
    assert {c: [n["version"] for n in notes] for c, notes in found.items()} == {
        "server": ["5.10.10", "5.10.9", "5.10.0"],
        "renderer": ["0.23.1"],
        "supervisor": ["0.12.0"],
        "transcoder": ["0.1.0"],
        "app": ["0.34.1"],
    }
    assert found["supervisor"][0]["notes"] == ""


_CALLOUT = """Summary.

> [!IMPORTANT]
> AcoustID needs **your own**
> account, see [its site](https://acoustid.org). [Connect My Library](kalinka:settings/sources/localfiles)

## Fixes

> [!NOTE]
> A note."""


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_the_important_callout_is_the_announcement(newline):
    body = _CALLOUT.replace("\n", newline)
    assert announcement(body) == {
        "text": "AcoustID needs **your own** account, see its site.",
        "action": "Connect My Library",
        "link": "kalinka:settings/sources/localfiles",
    }
    assert written_notes(body) == (
        "Summary.\n\n\nAcoustID needs **your own**\naccount, see "
        "[its site](https://acoustid.org). Connect My Library\n\n"
        "## Fixes\n\n\nA note."
    )


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("> [!IMPORTANT]\n> Restart.", ("Restart.", None, None)),
        ("> [!important]\n> Restart.", ("Restart.", None, None)),
        (
            "> [!IMPORTANT]\n> Read [the guide](https://a.org) first.",
            ("Read the guide first.", None, None),
        ),
        (
            "> [!IMPORTANT]\n> One.\n>\n> Two. [Go](https://a.org).\n\nRest.",
            ("One. Two.", "Go", "https://a.org"),
        ),
        (
            "> [!IMPORTANT]\n> First.\n\n> [!IMPORTANT]\n> Second.",
            ("First.", None, None),
        ),
    ],
)
def test_an_announcement_leads_where_its_last_link_does(body, expected):
    assert tuple(announcement(body).values()) == expected


@pytest.mark.parametrize(
    "body",
    [
        "",
        "It is important to restart.",
        "> [!NOTE]\n> Restart.",
        "> [!IMPORTANT]",
        "> [!IMPORTANT]\n> [Only a link](https://a.org)",
        "Summary.\n\n## Install\n\n> [!IMPORTANT]\n> Verify the download.",
    ],
)
def test_other_notes_announce_nothing(body):
    assert announcement(body) is None


def test_an_earlier_release_with_an_announcement_is_kept():
    found = kept_releases(
        [
            _release("kalinka-v5.30.0"),
            _release("kalinka-v5.29.0"),
            _release("kalinka-v5.28.0", "> [!IMPORTANT]\n> Restart."),
        ]
    )
    assert [n["version"] for n in found["server"]] == ["5.30.0", "5.28.0"]


async def test_github_is_read_again_only_when_the_feed_changes(tmp_path):
    github = _GitHub(_release("kalinka-v5.27.0"))
    path = tmp_path / "cache" / "notes.json"
    await ReleaseNotes(path, github).follow(REPO, "feed 1")

    restarted = ReleaseNotes(path, github)
    assert _versions(restarted) == ["5.27.0"]
    await restarted.follow(REPO, "feed 1")
    assert github.asked == 1

    github.releases.insert(0, _release("kalinka-v5.27.1", day=2))
    await restarted.follow(REPO, "feed 2")
    assert _versions(restarted) == ["5.27.1", "5.27.0"]


async def test_a_failed_read_keeps_the_notes_and_is_tried_again(tmp_path):
    github = _GitHub(_release("kalinka-v5.27.0"))
    notes = ReleaseNotes(tmp_path / "notes.json", github)
    await notes.follow(REPO, "feed 1")

    for error in (httpx.ConnectError("offline"), ValueError("not JSON")):
        github.error = error
        await notes.follow(REPO, "feed 2")
        assert _versions(notes) == ["5.27.0"]

    github.error = None
    github.releases = [_release("kalinka-v5.28.0")]
    await notes.follow(REPO, "feed 2")
    assert _versions(notes) == ["5.28.0"]


async def test_a_component_off_the_page_keeps_its_notes(tmp_path):
    github = _GitHub(_release("kalinka-supervisor-v0.12.0"))
    notes = ReleaseNotes(tmp_path / "notes.json", github)
    await notes.follow(REPO, "feed 1")
    github.releases = [_release("kalinka-v5.28.0", day=2)]
    await notes.follow(REPO, "feed 2")
    assert [n["component"] for n in notes.all()] == ["server", "supervisor"]


@pytest.mark.parametrize("stored", ["{", "[]", '{"feeds": 1, "notes": {}}'])
async def test_an_unreadable_copy_is_fetched_again(tmp_path, stored):
    path = tmp_path / "notes.json"
    path.write_text(stored)
    notes = ReleaseNotes(path, _GitHub(_release("kalinka-v5.27.0")))
    assert notes.all() == []
    await notes.follow(REPO, "feed 1")
    assert _versions(notes) == ["5.27.0"]


async def test_a_full_disk_still_serves_what_was_read(tmp_path):
    (tmp_path / "file").write_text("")
    notes = ReleaseNotes(
        tmp_path / "file" / "notes.json", _GitHub(_release("kalinka-v5.27.0"))
    )
    await notes.follow(REPO, "feed 1")
    assert _versions(notes) == ["5.27.0"]


async def test_the_app_reads_what_the_release_check_stored(monkeypatch, tmp_path):
    isolate_app(monkeypatch, tmp_path)
    monkeypatch.setattr(update_check, "checker", update_check.UpdateChecker())
    monkeypatch.setattr(update_check, "_DPKG_STATUS", str(tmp_path / "dpkg-status"))

    async def fetch_feed(repo):
        return "<feed/>"

    monkeypatch.setattr(update_check, "_fetch_feed", fetch_feed)
    monkeypatch.setattr(
        release_notes, "fetch_releases", _GitHub(_release("kalinka-v5.27.0"))
    )
    app = await server.create_app(
        str(tmp_path / "overrides.json"), KalinkaConfig(), {}
    )
    async with running(app) as client:
        async with asyncio.timeout(2):
            while not (
                releases := (await client.get("/server/release_notes")).json()[
                    "releases"
                ]
            ):
                await asyncio.sleep(0.01)
    assert releases == [
        {
            "component": "server",
            "version": "5.27.0",
            "published_at": "2026-12-01T10:00:00Z",
            "url": f"https://github.com/{REPO}/releases/tag/kalinka-v5.27.0",
            "notes": "Notes.",
            "announcement": None,
        }
    ]
    stored = tmp_path / "var/cache/kalinka/release_notes.json"
    assert json.loads(stored.read_text())["notes"]["server"] == releases
