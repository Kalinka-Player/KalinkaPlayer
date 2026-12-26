"""The release trains one upgrade brings to a streamer, and what the next
release of each would be: the ones whose code has moved since their last tag."""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional

PLAYER_REPO = "Kalinka-Player/KalinkaPlayer"
APP_REPO = "Kalinka-Player/KalinkaAI"

_VERSION = re.compile(r"\d+\.\d+\.\d+")

#: Paths no package carries, so a change there alone calls for no release.
_NOT_SHIPPED = (
    ":(exclude,glob)**/tests/**",
    ":(exclude,glob)**/test/**",
    ":(exclude,glob)**/*.md",
)


@dataclass(frozen=True)
class Train:
    """One line of releases: a tag family, and the source its packages carry."""

    name: str
    repo: str
    tag_prefix: str
    paths: tuple[str, ...]
    #: The package that carries the train's version.
    package: str
    #: What the first release of a train with no tag yet is called.
    first_version: str = "0.1.0"

    def tag(self, version: str) -> str:
        return f"{self.tag_prefix}{version}"


BUNDLE = Train(
    "bundle",
    PLAYER_REPO,
    "kalinka-v",
    ("packages/kalinka-server", "packages/kalinka-plugin-*", "constraints.txt", "scripts/install-supervisor.sh"),
    "kalinka-server",
)
RENDERER = Train(
    "renderer",
    PLAYER_REPO,
    "kalinka-renderer-v",
    ("packages/kalinka-renderer", "scripts/native_package.sh"),
    "kalinka-renderer",
)
TRANSCODER = Train(
    "transcoder",
    PLAYER_REPO,
    "kalinka-transcoder-v",
    # Compiled from the renderer's audio code as well as its own.
    ("packages/kalinka-transcoder", "packages/kalinka-renderer", "scripts/native_package.sh"),
    "kalinka-transcoder",
)
SUPERVISOR = Train(
    "supervisor",
    PLAYER_REPO,
    "kalinka-supervisor-v",
    ("packages/kalinka-supervisor",),
    "kalinka-supervisor",
)
WEB = Train(
    "web",
    APP_REPO,
    "v",
    ("lib", "web", "assets", "packages", "packaging/web", "pubspec.yaml", "pubspec.lock",
     "scripts/build_web_deb.sh", "scripts/gen_file_wasm.sh", "scripts/file_decoder.c"),
    "kalinka-web",
)

TRAINS = (BUNDLE, RENDERER, TRANSCODER, SUPERVISOR, WEB)


@dataclass(frozen=True)
class NextRelease:
    train: Train
    version: str
    #: The version users have now; None before the train's first release.
    published: Optional[str]

    @property
    def tag(self) -> str:
        return self.train.tag(self.version)


def git(checkout: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(checkout), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def version_key(version: str) -> tuple[int, ...]:
    """Orders released versions."""
    return tuple(int(part) for part in version.split("."))


def next_minor(version: str) -> str:
    major, minor, _ = version.split(".")
    return f"{major}.{int(minor) + 1}.0"


def published_version(train: Train, checkout: Path, ref: str) -> Optional[str]:
    """The newest release of ``train`` among the tags ``ref`` descends from."""
    tags = git(
        checkout, "tag", "--merged", ref, "--sort=-version:refname", "--list", f"{train.tag_prefix}*"
    )
    versions = (tag.removeprefix(train.tag_prefix) for tag in tags.splitlines())
    return next((version for version in versions if _VERSION.fullmatch(version)), None)


def has_moved(train: Train, checkout: Path, ref: str, published: str) -> bool:
    changed = git(
        checkout, "diff", "--name-only", train.tag(published), ref, "--", *train.paths, *_NOT_SHIPPED
    )
    return bool(changed)


def next_release(
    train: Train, checkout: Path, ref: str, chosen: Optional[str] = None
) -> Optional[NextRelease]:
    """The release ``ref`` would make of ``train``, or None when nothing in it
    has changed. ``chosen`` names the version and makes one regardless."""
    published = published_version(train, checkout, ref)
    if chosen is not None:
        if not _VERSION.fullmatch(chosen):
            raise ValueError(f"{train.name}: {chosen!r} is not a release version such as 5.28.0")
        return NextRelease(train, chosen, published)
    if published is None:
        return NextRelease(train, train.first_version, None)
    if not has_moved(train, checkout, ref, published):
        return None
    return NextRelease(train, next_minor(published), published)


def plan(
    checkouts: Mapping[str, tuple[Path, str]],
    chosen: Mapping[str, str],
    skipped: frozenset[str] = frozenset(),
) -> list[NextRelease]:
    """What to build, from each repository's checkout and ref. A train whose
    repository has no checkout here keeps the release users have."""
    releases = []
    for train in TRAINS:
        if train.name in skipped or train.repo not in checkouts:
            continue
        release = next_release(train, *checkouts[train.repo], chosen.get(train.name))
        if release is not None:
            releases.append(release)
    return releases


def unchanged(checkouts: Mapping[str, tuple[Path, str]], planned: list[NextRelease]) -> dict[str, str]:
    """The version users keep, by train, of every train here that is not in ``planned``."""
    replaced = {release.train.name for release in planned}
    kept = {train.name: published_version(train, *checkouts[train.repo])
            for train in TRAINS if train.repo in checkouts and train.name not in replaced}
    return {name: version for name, version in kept.items() if version is not None}
