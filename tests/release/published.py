"""What is out already: packages and images of published releases, verified."""

from __future__ import annotations

import logging
import subprocess
import tempfile
from pathlib import Path

from trains import PLAYER_REPO

logger = logging.getLogger(__name__)


def download_release(repo: str, tag: str, target: Path, *patterns: str) -> None:
    """Put the files of a release that match any of ``patterns`` into
    ``target``. Only whole files whose checksum is right ever appear there."""
    target.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="download-", dir=target) as directory:
        wanted = [argument for pattern in (*patterns, "SHA256SUMS") for argument in ("--pattern", pattern)]
        subprocess.run(["gh", "release", "download", tag, "--repo", repo, "--dir", directory, *wanted], check=True)
        subprocess.run(["sha256sum", "--check", "--quiet", "--ignore-missing", "SHA256SUMS"], check=True, cwd=directory)
        files = [file for file in Path(directory).iterdir() if file.name != "SHA256SUMS"]
        if not files:
            raise RuntimeError(f"{tag} has none of {', '.join(patterns)}")
        for file in files:
            file.rename(target / file.name)


def published_image(tag: str, cache: Path, target: str) -> Path:
    """An image of a published image release, unpacked, downloaded once.
    ``target`` is what its file is named after, such as ``rpi5-arm64``."""
    directory = cache / tag
    unpacked = next(directory.glob(f"*-{target}.img"), None)
    if unpacked is not None:
        return unpacked
    logger.info("downloading %s for %s", tag, target)
    download_release(PLAYER_REPO, tag, directory, f"*-{target}.img.xz")
    archive = next(directory.glob(f"*-{target}.img.xz"))
    image = unpack(archive)
    archive.unlink()
    return image


def unpack(archive: Path) -> Path:
    """Unpack an image beside its ``.xz``, with holes where it is empty."""
    part = archive.with_suffix(".part")
    with part.open("wb") as out:
        subprocess.run(["xz", "-dc", "-T0", str(archive)], check=True, stdout=out)
    subprocess.run(["fallocate", "--dig-holes", str(part)], check=False)
    return part.rename(archive.with_suffix(""))
