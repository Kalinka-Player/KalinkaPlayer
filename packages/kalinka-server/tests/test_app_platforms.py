"""Every doc that lists the Kalinka app's platforms lists the same ones.

docs/installation.md once offered the app for Android, Windows and Linux while
the README and the app's own page offered macOS too, so a Mac owner reading
the guide found no app. The app's platforms are the `###` sections under
`## Install` in KalinkaAI's README, less Browser, which the docs name apart,
and less any bracketed qualifier such as "(beta)".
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
APP = re.compile(r"\bKalinka (?:Music )?app\b", re.I)


def _platform_lists(names=PLATFORMS, root=REPO):
    for pattern in DOCS:
        for path in sorted(root.glob(pattern)):
            lines = path.read_text().splitlines()
            for number, line in enumerate(lines, 1):
                if not APP.search(line):
                    continue
                named = tuple(
                    p for p in names if re.search(rf"\b{re.escape(p)}\b", line)
                )
                if len(named) > 1:
                    yield f"{path.relative_to(root)}:{number}", named


def _install_sections(readme):
    readme = re.sub(r"^(`{3,}|~{3,}).*?^\1", "", readme, flags=re.M | re.S)
    install =re.search(r"^## Install\n(.*?)(?=^## |\Z)", readme, re.M | re.S)
    assert install, "the app's README has no `## Install` section"
    sections = re.findall(r"^### (.+?)(?:\s*\(.*\))?\s*$", install.group(1), re.M)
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
    names = tuple(dict.fromkeys((*PLATFORMS, *platforms)))
    lacking = "; ".join(_lists_other_than(platforms, _platform_lists(names)))
    assert not lacking, f"the app installs on {', '.join(platforms)}: {lacking}"


def test_a_list_names_the_app_any_way_and_any_platform_the_readme_has(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "about.md").write_text(
        "- **Kalinka Music App** — a client for Android and Linux desktop.\n"
        "Get the Kalinka app for Android, Linux or ChromeOS.\n"
    )

    found = list(_platform_lists((*PLATFORMS, "ChromeOS"), tmp_path))

    assert found == [
        ("docs/about.md:1", ("Android", "Linux")),
        ("docs/about.md:2", ("Android", "Linux", "ChromeOS")),
    ]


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


def test_a_platform_is_its_heading_less_qualifiers_and_code_blocks():
    readme = (
        "## Install\n\n### Android\n\n```sh\n### adb install\n## not a heading\n"
        "```\n\n### macOS (beta)\n\n~~~\n### Windows\n~~~\n\n### Linux\n\n"
        "## Getting started\n"
    )

    assert _install_sections(readme) == ["Android", "macOS", "Linux"]
