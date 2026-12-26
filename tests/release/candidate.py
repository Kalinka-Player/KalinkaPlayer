"""Builds the packages the next release would publish, under the versions it
would publish them as, from throwaway clones: nothing is tagged or pushed.

A build from an untagged commit calls itself a dev version, which the release
installer refuses, so the clones are tagged and the checkouts are not.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable, Mapping, Optional

from published import download_release
from trains import (
    APP_REPO, BUNDLE, PLAYER_REPO, RENDERER, SUPERVISOR, TRAINS, TRANSCODER, WEB, NextRelease, git, unchanged,
)

logger = logging.getLogger(__name__)

HERE = Path(__file__).resolve().parent
MANIFEST = "candidate.json"
PACKAGES = "packages"
_ACOUSTID_KEY_FILE = "packages/kalinka-plugin-localfiles/src/kalinka_plugin_localfiles/acoustid-app-key"


@dataclass(frozen=True)
class Asset:
    name: str
    size: int
    sha256: str


@dataclass(frozen=True)
class CandidateRelease:
    """One would-be GitHub release."""

    train: str
    repo: str
    tag: str
    version: str
    published: Optional[str]
    assets: tuple[Asset, ...]


@dataclass(frozen=True)
class Candidate:
    """Every would-be release of a run, with the packages in ``directory``."""

    directory: Path
    arch: str
    commits: Mapping[str, str]
    acoustid_key: bool
    releases: tuple[CandidateRelease, ...]
    #: The version users keep, by train, of what has not changed.
    unchanged: Mapping[str, str]

    @property
    def packages(self) -> Path:
        """One folder with the package of every component a box gets: the
        candidate's, and the published one of what has not changed."""
        return self.directory / PACKAGES

    def release(self, train: str) -> Optional[CandidateRelease]:
        return next((r for r in self.releases if r.train == train), None)

    def asset_path(self, release: CandidateRelease, name: str) -> Path:
        return self.directory / release.train / name

    def package_versions(self) -> dict[str, str]:
        """Version by package name, over every package built."""
        return {
            package: version
            for release in self.releases
            for asset in release.assets
            if asset.name.endswith(".deb")
            for package, version in [package_and_version(asset.name)]
        }

    def save(self) -> None:
        document = {
            "arch": self.arch,
            "commits": dict(self.commits),
            "acoustid_key": self.acoustid_key,
            "releases": [asdict(release) for release in self.releases],
            "unchanged": dict(self.unchanged),
        }
        (self.directory / MANIFEST).write_text(json.dumps(document, indent=2) + "\n")

    @classmethod
    def load(cls, directory: Path) -> "Candidate":
        document = json.loads((directory / MANIFEST).read_text())
        return cls(
            directory=directory,
            arch=document["arch"],
            commits=document["commits"],
            acoustid_key=document["acoustid_key"],
            releases=tuple(
                CandidateRelease(**{**r, "assets": tuple(Asset(**a) for a in r["assets"])})
                for r in document["releases"]
            ),
            unchanged=document["unchanged"],
        )


def package_and_version(name: str) -> tuple[str, str]:
    """A deb's package and version, from either way this project names one:
    ``kalinka-server_5.28.0_all.deb`` or ``kalinka-renderer-0.24.0.debian-13.amd64.deb``."""
    if "_" in name:
        package, version, _ = name.split("_", 2)
        return package, version
    match = re.fullmatch(r"([a-z-]+)-(\d+\.\d+\.\d+)\..+\.deb", name)
    if match is None:
        raise ValueError(f"cannot tell the package and version of {name}")
    return match.group(1), match.group(2)


def describe(path: Path) -> Asset:
    with path.open("rb") as file:
        digest = hashlib.file_digest(file, "sha256").hexdigest()
    return Asset(path.name, path.stat().st_size, digest)


def write_checksums(directory: Path) -> None:
    lines = [f"{describe(deb).sha256}  ./{deb.name}\n" for deb in sorted(directory.glob("*.deb"))]
    (directory / "SHA256SUMS").write_text("".join(lines))


def require_version(release: NextRelease, assets: Iterable[Asset]) -> None:
    """Fail unless the train's package was built under the release's version."""
    built = dict(package_and_version(asset.name) for asset in assets if asset.name.endswith(".deb"))
    version = built.get(release.train.package)
    if version != release.version:
        raise RuntimeError(f"{release.tag} built {release.train.package} {version or 'not at all'}")


def half_of(cpus: Iterable[int]) -> str:
    """Half of these CPUs, at least one, as taskset lists them."""
    allowed = sorted(cpus)
    return ",".join(map(str, allowed[: max(1, len(allowed) // 2)]))


class Builder:
    """Builds one set of releases for ``arch`` below ``work``. All of it shares
    half of the CPUs, which leaves the computer usable meanwhile."""

    def __init__(self, work: Path, arch: str, acoustid_key: Optional[Path]) -> None:
        self._work = work
        self._arch = arch
        self._acoustid_key = acoustid_key
        self._logs = work / "logs"
        self._limited = ["taskset", "--cpu-list", half_of(os.sched_getaffinity(0))]

    def build(self, releases: list[NextRelease], checkouts: Mapping[str, tuple[Path, str]]) -> Candidate:
        out = self._work / "candidate"
        shutil.rmtree(out, ignore_errors=True)
        self._logs.mkdir(parents=True, exist_ok=True)
        by_name = {release.train.name: release for release in releases}
        if by_name.keys() & {BUNDLE.name, RENDERER.name, TRANSCODER.name}:
            self._build_image()
        for release in releases:
            (out / release.train.name).mkdir(parents=True)
        kept = unchanged(checkouts, releases)
        self._fetch_published(kept, out / PACKAGES)

        builders = {
            BUNDLE.name: self._bundle,
            RENDERER.name: self._renderer,
            TRANSCODER.name: self._transcoder,
            SUPERVISOR.name: self._supervisor,
            WEB.name: self._web,
        }

        def run(release: NextRelease) -> CandidateRelease:
            checkout, ref = checkouts[release.train.repo]
            clone = self._clone(checkout, ref, release)
            logger.info("building %s", release.tag)
            directory = out / release.train.name
            builders[release.train.name](clone, release.version, directory)
            write_checksums(directory)
            assets = tuple(describe(path) for path in sorted(directory.iterdir()))
            require_version(release, assets)
            logger.info("built %s", release.tag)
            return CandidateRelease(
                release.train.name, release.train.repo, release.tag, release.version,
                release.published, assets,
            )

        with ThreadPoolExecutor() as pool:
            built = tuple(pool.map(run, releases))
        candidate = Candidate(
            directory=out,
            arch=self._arch,
            commits={
                repo: git(checkout, "rev-parse", f"{ref}^{{commit}}")
                for repo, (checkout, ref) in checkouts.items()
            },
            acoustid_key=self._acoustid_key is not None and BUNDLE.name in by_name,
            releases=built,
            unchanged=kept,
        )
        for release in releases:
            _collect(out / release.train.name, candidate.packages)
        candidate.save()
        return candidate

    def _fetch_published(self, kept: Mapping[str, str], packages: Path) -> None:
        packages.mkdir(parents=True)
        for train in TRAINS:
            if train.name in kept:
                download_release(train.repo, train.tag(kept[train.name]), packages,
                                 "*_all.deb", f"*_{self._arch}.deb", f"*.debian-13.{self._arch}.deb")

    @property
    def _builder_image(self) -> str:
        return f"localhost/kalinka-release-build:{self._arch}"

    def _build_image(self) -> None:
        self._run(
            "builder-image",
            ["podman", "build", "--platform", f"linux/{self._arch}", "-t", self._builder_image,
             str(HERE / "packaging")],
        )

    def _clone(self, checkout: Path, ref: str, release: NextRelease) -> Path:
        clone = self._work / "src" / release.train.name
        shutil.rmtree(clone, ignore_errors=True)
        clone.parent.mkdir(parents=True, exist_ok=True)
        git(checkout, "clone", "--quiet", "--no-checkout", str(checkout), str(clone))
        git(clone, "checkout", "--quiet", "--detach", git(checkout, "rev-parse", f"{ref}^{{commit}}"))
        # Of two tags on one commit, git describe may name the release before.
        for earlier in git(clone, "tag", "--points-at", "HEAD", "--list", release.train.tag("*")).splitlines():
            git(clone, "tag", "--delete", earlier)
        git(clone, "-c", "tag.gpgSign=false", "tag", "--force", release.tag)
        return clone

    def _in_container(self, name: str, clone: Path, env: Mapping[str, str], *targets: str) -> None:
        settings = [argument for key, value in env.items() for argument in ("-e", f"{key}={value}")]
        self._run(
            name,
            ["podman", "run", "--rm", "--platform", f"linux/{self._arch}", *settings,
             # Inside, as podman does not hand its own limit on.
             "-v", f"{clone}:/src:z", "-w", "/src", self._builder_image, *self._limited, "make", *targets],
        )

    def _bundle(self, clone: Path, version: str, out: Path) -> None:
        if self._acoustid_key is not None:
            key = clone / _ACOUSTID_KEY_FILE
            shutil.copyfile(self._acoustid_key, key)
            key.chmod(0o600)
        self._in_container("bundle", clone, {}, "kalinka-server-deb", "kalinka-plugins-deb", "copy-debs")
        _collect(clone / "debs", out)

    def _renderer(self, clone: Path, version: str, out: Path) -> None:
        self._in_container("renderer", clone, {"RENDERER_VERSION": version}, "renderer-deb")
        _collect(clone / "packages/kalinka-renderer", out)

    def _transcoder(self, clone: Path, version: str, out: Path) -> None:
        self._in_container("transcoder", clone, {"TRANSCODER_VERSION": version}, "transcoder-deb")
        _collect(clone / "packages/kalinka-transcoder", out)

    def _supervisor(self, clone: Path, version: str, out: Path) -> None:
        self._run(
            "supervisor",
            [*self._limited, "make", "-C", str(clone), "supervisor-deb"],
            env={"VERSION": version, "GOARCH": self._arch, "OUT_DIR": str(out)},
        )

    def _web(self, clone: Path, version: str, out: Path) -> None:
        pubspec = clone / "pubspec.yaml"
        text, count = re.subn(r"(?m)^version: *[\d.]+", f"version: {version}", pubspec.read_text())
        if count != 1:
            raise RuntimeError("pubspec.yaml names no single version")
        pubspec.write_text(text)
        self._run("web", [*self._limited, str(clone / "scripts/build_web_deb.sh")], cwd=clone)
        _collect(clone / "build/deb", out)

    def _run(
        self, name: str, command: list[str], env: Optional[Mapping[str, str]] = None,
        cwd: Optional[Path] = None,
    ) -> None:
        log = self._logs / f"build-{name}.log"
        with log.open("wb") as output:
            result = subprocess.run(
                command, stdout=output, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                env={**os.environ, **(env or {})}, cwd=cwd,
            )
        if result.returncode != 0:
            tail = "\n".join(log.read_text(errors="replace").splitlines()[-25:])
            raise RuntimeError(f"building {name} failed; see {log}\n{tail}")


def _collect(source: Path, out: Path) -> None:
    for deb in source.glob("*.deb"):
        shutil.copyfile(deb, out / deb.name)


def find_checkouts(player: Path, player_ref: str, app: Optional[Path], app_ref: str) -> dict[str, tuple[Path, str]]:
    checkouts = {PLAYER_REPO: (player, player_ref)}
    if app is not None:
        checkouts[APP_REPO] = (app, app_ref)
    return checkouts
