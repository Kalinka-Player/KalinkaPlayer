"""Every doc that lists the Kalinka app's platforms lists the same ones.

docs/installation.md once offered the app for Android, Windows and Linux while
the README and the app's own page offered macOS too, so a Mac owner reading
the guide found no app. The app's platforms are the `###` sections under
`## Install` in KalinkaAI's README, less Browser, which the docs name apart.
`make test-app-platforms` fetches that README and sets KALINKA_APP_README to
it, so the docs are checked against it too.
"""

import os
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
DOCS = ("*.md", "docs/*.md", "packages/*/*.md")
PLATFORMS = ("Android", "iOS", "Windows", "macOS", "Linux")
APP_README = os.environ.get("KALINKA_APP_README")


def _platform_lists():
    for pattern in DOCS:
        for path in sorted(REPO.glob(pattern)):
            lines = path.read_text().splitlines()
            for number, line in enumerate(lines, 1):
                if "Kalinka app" not in line:
                    continue
                named = tuple(p for p in PLATFORMS if re.search(rf"\b{p}\b", line))
                if len(named) > 1:
                    yield f"{path.relative_to(REPO)}:{number}", named


def _install_sections(readme):
    install = re.search(r"^## Install\n(.*?)(?=^## |\Z)", readme, re.M | re.S)
    assert install, "the app's README has no `## Install` section"
    sections = re.findall(r"^### (.+?)\s*$", install.group(1), re.M)
    return [section for section in sections if section != "Browser"]


def _lists_other_than(platforms, lists):
    return [
        f"{place} lists {', '.join(named)}"
        for place, named in lists
        if set(named) != set(platforms)
    ]


def test_every_doc_lists_the_same_app_platforms():
    places_by_list = {}
    for place, named in _platform_lists():
        places_by_list.setdefault(", ".join(named), []).append(place)
    assert places_by_list, "no doc lists the Kalinka app's platforms any more"
    assert len(places_by_list) == 1, "; ".join(
        f"{platforms} in {', '.join(places)}"
        for platforms, places in sorted(places_by_list.items())
    )


@pytest.mark.skipif(not APP_README, reason="KALINKA_APP_README is not set")
def test_the_docs_list_every_platform_the_app_installs_on():
    platforms = _install_sections(Path(APP_README).read_text())
    lacking = "; ".join(_lists_other_than(platforms, _platform_lists()))
    assert not lacking, f"the app installs on {', '.join(platforms)}: {lacking}"


def test_a_platform_added_to_the_app_shows_every_list_that_lacks_it():
    readme = (
        "## Install\n\n### Android\n\n### iOS\n\n### Windows\n\n### Linux\n\n"
        "### macOS\n\n### Browser\n\n## Getting started\n\n### Next steps\n"
    )
    lists = [
        ("guide.md:7", ("Android", "Windows", "macOS", "Linux")),
        ("README.md:44", ("Android", "iOS", "Windows", "macOS", "Linux")),
    ]
    platforms = _install_sections(readme)

    assert platforms == ["Android", "iOS", "Windows", "Linux", "macOS"]
    assert _lists_other_than(platforms, lists) == [
        "guide.md:7 lists Android, Windows, macOS, Linux"
    ]
