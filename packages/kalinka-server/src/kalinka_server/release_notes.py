"""What the latest releases say about themselves, kept on this machine.

The hourly release check hands over each releases feed it reads. Only when a
feed differs from the one the stored notes were taken at are the releases read
from the GitHub API, which gives their notes as Markdown. An edit to published
notes changes the feed too, so it is picked up like a new release.

Each component keeps its latest minor release and that release's patches, and
every earlier release on the page with an announcement, for a listener who
skipped it. They are served from disk, so they can be read offline and with the
release check switched off.

An announcement is the first ``> [!IMPORTANT]`` callout of the notes. A link at
its end is where it leads: see RELEASING.md.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
from itertools import chain
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx
from packaging.version import Version

logger = logging.getLogger(__name__.split(".")[-1])

_TAG_RE = re.compile(
    r"(kalinka-v|kalinka-renderer-v|kalinka-transcoder-v|kalinka-supervisor-v|v)"
    r"(\d+\.\d+\.\d+)"
)
_COMPONENTS = {
    "kalinka-v": "server",
    "kalinka-renderer-v": "renderer",
    "kalinka-transcoder-v": "transcoder",
    "kalinka-supervisor-v": "supervisor",
    "v": "app",
}
# Where the release workflows' install steps and commit lists begin.
_BOILERPLATE_RE = re.compile(
    r"^(?:#+ (?:Install(?:ation| / upgrade)?|What's Changed)[ \t]*$"
    r"|<details>|\*\*Full Changelog"
    r"|Network audio renderer for the Kalinka|Independent Kalinka supervisor:"
    r"|Converts tracks for the Kalinka server)",
    re.MULTILINE,
)
_ANNOUNCEMENT_RE = re.compile(
    r"^> *\[!IMPORTANT\][ \t]*\n((?:>.*(?:\n|\Z))+)", re.MULTILINE | re.IGNORECASE
)
_QUOTE_RE = re.compile(r"^>[ \t]?(?:\[!\w+\][ \t]*$)?", re.MULTILINE)
_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")
_LAST_LINK_RE = re.compile(_LINK_RE.pattern + r"\.?\s*\Z")
_APP_LINK_RE = re.compile(r"\[([^\]]+)\]\(kalinka:[^)\s]*\)")
_PAGE_SIZE = 50

Note = dict[str, Any]


def _authored(body: str) -> str:
    """The part of a release's description written for its readers."""
    body = body.replace("\r\n", "\n")
    return _BOILERPLATE_RE.split(body, maxsplit=1)[0].strip()


def written_notes(body: str) -> str:
    """The Markdown to read: callouts are plain paragraphs, and a link only
    the app can follow is its label."""
    return _APP_LINK_RE.sub(r"\1", _QUOTE_RE.sub("", _authored(body))).strip()


def announcement(body: str) -> dict[str, str | None] | None:
    """What a release asks to be put in front of the listener, if anything."""
    callout = _ANNOUNCEMENT_RE.search(_authored(body))
    if callout is None:
        return None
    text = " ".join(_QUOTE_RE.sub("", callout[1]).split())
    action = link = None
    if last := _LAST_LINK_RE.search(text):
        action, link = last[1], last[2]
        text = text[: last.start()].rstrip()
    text = _LINK_RE.sub(r"\1", text)
    return {"text": text, "action": action, "link": link} if text else None


def kept_releases(releases: list[dict[str, Any]]) -> dict[str, list[Note]]:
    """Each component's latest minor release and its patches, and the earlier
    releases with an announcement, newest first."""
    found: dict[str, list[Note]] = {}
    for release in releases:
        tag = _TAG_RE.fullmatch(release["tag_name"])
        if tag is None or release["draft"] or release["prerelease"]:
            continue
        component = _COMPONENTS[tag[1]]
        body = release["body"] or ""
        found.setdefault(component, []).append(
            {
                "component": component,
                "version": tag[2],
                "published_at": release["published_at"],
                "url": release["html_url"],
                "notes": written_notes(body),
                "announcement": announcement(body),
            }
        )
    for component, notes in found.items():
        notes.sort(key=lambda note: Version(note["version"]), reverse=True)
        series = Version(notes[0]["version"]).release[:2]
        found[component] = [
            note
            for note in notes
            if note["announcement"] or Version(note["version"]).release[:2] == series
        ]
    return found


async def fetch_releases(repo: str) -> list[dict[str, Any]]:
    """The newest releases of ``repo``. Raises ``httpx.HTTPError``."""
    async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
        response = await client.get(
            f"https://api.github.com/repos/{repo}/releases",
            params={"per_page": _PAGE_SIZE},
            headers={"Accept": "application/vnd.github+json"},
        )
        response.raise_for_status()
        return response.json()


class ReleaseNotes:
    """The stored notes, and what keeps them current."""

    def __init__(
        self,
        path: Path,
        # Late-bound, so fetch_releases can be replaced after import.
        fetch: Callable[[str], Awaitable[list[dict[str, Any]]]] = (
            lambda repo: fetch_releases(repo)
        ),
    ) -> None:
        self._path = path
        self._fetch = fetch
        self._feeds: dict[str, str] = {}
        self._notes: dict[str, list[Note]] = {}
        self._load()

    def all(self) -> list[Note]:
        """Every note kept, the most recently published first."""
        return sorted(
            chain.from_iterable(self._notes.values()),
            key=lambda note: note["published_at"],
            reverse=True,
        )

    async def follow(self, repo: str, feed: str) -> None:
        """Bring ``repo``'s notes up to date with its releases feed.

        Never raises: a failure leaves the stored notes as they are, and the
        next check tries again. A component with no release on the page read
        keeps the notes it has.
        """
        digest = hashlib.sha256(feed.encode()).hexdigest()
        if self._feeds.get(repo) == digest:
            return
        try:
            latest = kept_releases(await self._fetch(repo))
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
            logger.warning("Release notes lookup failed: %s", e)
            return
        self._notes.update(latest)
        self._feeds[repo] = digest
        try:
            self._save()
        except OSError as e:
            logger.warning("Cannot store release notes: %s", e)

    def _load(self) -> None:
        try:
            stored = json.loads(self._path.read_text(encoding="utf-8"))
            self._feeds, self._notes = dict(stored["feeds"]), dict(stored["notes"])
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError) as e:
            logger.warning("Cannot read stored release notes: %s", e)

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=".release-notes-", dir=self._path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump({"feeds": self._feeds, "notes": self._notes}, file)
            os.replace(name, self._path)
        except OSError:
            Path(name).unlink(missing_ok=True)
            raise
