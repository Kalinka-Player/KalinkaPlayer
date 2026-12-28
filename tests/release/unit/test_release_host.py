"""What a streamer is told about releases, before and after the candidate is out."""

from __future__ import annotations

import hashlib
import json
import ssl
import subprocess
import urllib.error
import urllib.request
import xml.etree.ElementTree as ElementTree
from pathlib import Path

import pytest

import release_host
from candidate import Asset, Candidate, CandidateRelease
from musicbrainz import SNAPSHOT_REPO, MusicBrainzCopy
from release_host import Certificates, ReleaseHost, feed_with, pinned_launcher
from trains import PLAYER_REPO

_FEED = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Releases</title>
  <entry>
    <id>tag:github.com,2008:Repository/1/kalinka-v5.27.0</id>
    <title>5.27.0</title>
  </entry>
</feed>
"""
_LAUNCHER = f"""# kalinka-v5.27.0
base=https://raw.githubusercontent.com/{PLAYER_REPO}/{'a' * 40}/scripts
echo '{'b' * 64}  install.sh' | sha256sum --check
"""
_ATOM = {"a": "http://www.w3.org/2005/Atom"}


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    root = tmp_path / "checkout"
    (root / "scripts").mkdir(parents=True)
    (root / "scripts/install-release.sh").write_text("echo new installer\n")
    (root / "scripts/install-renderer.sh").write_text("echo new renderer installer\n")
    for command in (["init"], ["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@example.org", "commit", "-m", "x"]):
        subprocess.run(["git", "-C", str(root), *command], check=True, capture_output=True)
    return root


@pytest.fixture
def candidate(tmp_path: Path, checkout: Path) -> Candidate:
    package = tmp_path / "candidate/bundle/kalinka-server_5.28.0_all.deb"
    package.parent.mkdir(parents=True)
    package.write_bytes(b"new package")
    commit = subprocess.run(["git", "-C", str(checkout), "rev-parse", "HEAD"], check=True, capture_output=True,
                            text=True).stdout.strip()
    release = CandidateRelease("bundle", PLAYER_REPO, "kalinka-v5.28.0", "5.28.0", "5.27.0",
                               (Asset(package.name, 11, hashlib.sha256(b"new package").hexdigest()),))
    return Candidate(tmp_path / "candidate", "amd64", {PLAYER_REPO: commit}, False, (release,), {})


@pytest.fixture
def host(tmp_path: Path, checkout: Path, candidate: Candidate, monkeypatch) -> ReleaseHost:
    """A release host whose real sites are these answers."""
    said = {
        f"https://github.com/{PLAYER_REPO}/releases.atom": _FEED.encode(),
        f"https://github.com/{PLAYER_REPO}/releases.atom?token=hidden": _FEED.encode(),
        f"https://api.github.com/repos/{PLAYER_REPO}/releases?per_page=100": b'[{"tag_name": "kalinka-v5.27.0"}]',
        "https://kalinkaplayer.com/install.sh": _LAUNCHER.encode(),
    }
    monkeypatch.setattr(release_host.Upstream, "text", lambda self, url: said[url])
    copy = tmp_path / "musicbrainz"
    copy.mkdir()
    (copy / "manifest.json").write_text("{}")
    (copy / "p0").write_bytes(b"part")
    return ReleaseHost(candidate, checkout, tmp_path / "state", tmp_path / "cache",
                       musicbrainz=MusicBrainzCopy(copy, {}, {}, {}))


def _titles(feed: bytes) -> list[str]:
    return [entry.findtext("a:title", namespaces=_ATOM) for entry in ElementTree.fromstring(feed).findall("a:entry", _ATOM)]


def test_nothing_is_offered_before_the_candidate_is_published(host: ReleaseHost):
    feed, _, origin = host.answer("github.com", f"/{PLAYER_REPO}/releases.atom")
    assert (_titles(feed), origin) == (["5.27.0"], "published")


def test_the_published_candidate_leads_the_feed_and_the_api(host: ReleaseHost):
    host.publish()
    feed, _, origin = host.answer("github.com", f"/{PLAYER_REPO}/releases.atom")
    assert (_titles(feed), origin) == (["Candidate kalinka-v5.28.0", "5.27.0"], "candidate")
    releases, _, _ = host.answer("api.github.com", f"/repos/{PLAYER_REPO}/releases?per_page=100")
    first, second = json.loads(releases)
    assert (first["tag_name"], second["tag_name"]) == ("kalinka-v5.28.0", "kalinka-v5.27.0")
    assert first["assets"][0]["digest"] == "sha256:" + hashlib.sha256(b"new package").hexdigest()


def test_a_candidates_package_is_served_from_this_computer(host: ReleaseHost):
    host.publish()
    path, _, origin = host.answer(
        "github.com", f"/{PLAYER_REPO}/releases/download/kalinka-v5.28.0/kalinka-server_5.28.0_all.deb")
    assert (path.read_bytes(), origin) == (b"new package", "candidate")


def test_the_website_serves_the_candidates_installer_once_it_is_promoted(host: ReleaseHost, checkout: Path):
    host.publish()
    launcher, _, _ = host.answer("kalinkaplayer.com", "/install.sh")
    text = launcher.decode()
    installer = (checkout / "scripts/install-release.sh").read_bytes()
    assert hashlib.sha256(installer).hexdigest() in text and host.candidate.commits[PLAYER_REPO] in text
    script, _, _ = host.answer("raw.githubusercontent.com",
                               f"/{PLAYER_REPO}/{host.candidate.commits[PLAYER_REPO]}/scripts/install-release.sh")
    assert script == installer


def test_the_copy_of_musicbrainz_is_the_tests_own(host: ReleaseHost):
    latest = f"/{SNAPSHOT_REPO}/releases/latest/download"
    manifest, _, origin = host.answer("github.com", f"{latest}/manifest-v1.json")
    assert (manifest.read_text(), origin) == ("{}", "test")
    part, _, _ = host.answer("github.com", f"/{SNAPSHOT_REPO}/releases/download/2000-01-01/p0")
    assert part.read_bytes() == b"part"
    for other in ("p1", "..%2Fstate"):
        with pytest.raises(FileNotFoundError):
            host.answer("github.com", f"{latest}/{other}")


def test_musicbrainz_itself_is_down(host: ReleaseHost):
    with pytest.raises(urllib.error.HTTPError) as refused:
        host.answer("musicbrainz.org", "/ws/2/artist?query=anyone")
    assert refused.value.code == 503


def test_a_launcher_laid_out_otherwise_is_refused():
    with pytest.raises(ValueError):
        pinned_launcher("curl something else", "kalinka-v5.28.0", "c" * 40, b"")


def test_a_feed_with_no_release_yet_takes_the_candidate():
    empty = '<feed xmlns="http://www.w3.org/2005/Atom">\n</feed>\n'
    release = CandidateRelease("web", "Kalinka-Player/KalinkaAI", "v0.35.0", "0.35.0", None, ())
    assert _titles(feed_with([release], empty).encode()) == ["Candidate v0.35.0"]


def test_it_answers_over_https_and_records_what_was_asked(host: ReleaseHost):
    context = ssl.create_default_context(cafile=str(host.certificates.authority))
    # The certificate names github.com, not this computer.
    context.check_hostname = False
    request = urllib.request.Request(f"https://127.0.0.1:{host.port}/{PLAYER_REPO}/releases.atom?token=hidden",
                                     headers={"Host": "github.com"})
    with host, urllib.request.urlopen(request, context=context) as response:
        assert _titles(response.read()) == ["5.27.0"]
    assert host.requests()[-1]["path"] == f"/{PLAYER_REPO}/releases.atom"
    assert "hidden" not in host.log.read_text()


class _BoxWithoutServer:
    """A box that takes every command but whose server never comes back."""

    def __init__(self) -> None:
        self.commands: list[str] = []

    def write(self, path: str, content: bytes) -> None:
        self.commands.append(f"write {path}")

    def run(self, command: str, **_) -> str:
        self.commands.append(command)
        return ""

    def open_tunnel(self, box_port: int, local_port: int) -> None:
        pass

    def wait_for_server(self) -> str:
        raise TimeoutError("timed out waiting for the server to answer")


def test_a_box_that_was_only_half_sent_here_is_handed_back(host: ReleaseHost):
    box = _BoxWithoutServer()
    with pytest.raises(TimeoutError):
        with host.answering(box):
            pytest.fail("the box was not ready")
    assert "/etc/hosts" in box.commands[-1] and f"rm -f {release_host.BOX_AUTHORITY}" in box.commands[-1]


def test_certificates_about_to_expire_are_made_again(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(release_host, "_CERTIFICATE_DAYS", "1")
    expiring = Certificates(tmp_path).certificate.read_bytes()
    monkeypatch.undo()
    renewed = Certificates(tmp_path).certificate.read_bytes()
    assert renewed != expiring
    assert Certificates(tmp_path).certificate.read_bytes() == renewed


def test_certificates_that_lack_a_host_are_made_again(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(release_host, "_EXTENSIONS", "subjectAltName=DNS:github.com\n")
    fewer = Certificates(tmp_path).certificate.read_bytes()
    monkeypatch.undo()
    assert Certificates(tmp_path).certificate.read_bytes() != fewer
