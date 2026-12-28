"""GitHub, kalinkaplayer.com and MusicBrainz as a streamer sees them, the
moment the candidate has been released.

A streamer under test resolves those names to this server. It hands on what
the real sites say, with the candidate's releases put first once they are
:meth:`published <ReleaseHost.publish>`: so the box is offered the update,
fetches the installer and picks its packages exactly as every user's will,
and nobody else is offered anything. The copy of MusicBrainz it offers is the
test's own, and musicbrainz.org is down.
"""

from __future__ import annotations

import hashlib
import http.client
import http.server
import io
import json
import logging
import re
import shutil
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from email.message import Message
from pathlib import Path
from typing import Iterator, Optional
from urllib.parse import unquote, urlsplit
from xml.sax.saxutils import escape

from candidate import Candidate, CandidateRelease
from machine import Machine
from musicbrainz import SNAPSHOT_REPO, MusicBrainzCopy
from trains import PLAYER_REPO

logger = logging.getLogger(__name__)

#: Down for as long as a box is sent here, as it often is: what the box looks up has to come from its own copy.
MUSICBRAINZ = "musicbrainz.org"
HOSTS = ("github.com", "api.github.com", "raw.githubusercontent.com", "kalinkaplayer.com", MUSICBRAINZ)
_INSTALLERS = {"/install.sh": "install-release.sh", "/install-renderer.sh": "install-renderer.sh"}
_CERTIFICATE_DAYS = "30"
# Python has refused a certificate without its authority's identifier since 3.13.
_EXTENSIONS = (
    "basicConstraints=critical,CA:FALSE\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid\n"
    "subjectAltName=" + ",".join(f"DNS:{host}" for host in HOSTS) + "\n"
)
_LONGEST_RUN_S = 2 * 86400
_CHUNK = 1 << 20
_FRESH_FOR_S = 600.0
BOX_AUTHORITY = "/usr/local/share/ca-certificates/kalinka-release-test.crt"
_BOX_HOSTS_MARK = "# kalinka-release-test"
_BOX_DROP_IN = "/etc/systemd/system/kalinka.service.d/kalinka-release-test.conf"


class Certificates:
    """A certificate authority of this run's own, and one certificate for every host."""

    def __init__(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.authority = directory / "ca.crt"
        self.certificate = directory / "hosts.crt"
        self.key = directory / "hosts.key"
        self._names = directory / "hosts.ext"
        if not self._lasts():
            self._create(directory)

    def _lasts(self) -> bool:
        """Whether there is a certificate for every host, good for longer than a run takes."""
        if not self.certificate.exists() or self._names.read_text() != _EXTENSIONS:
            return False
        return subprocess.run(
            ["openssl", "x509", "-checkend", str(_LONGEST_RUN_S), "-noout", "-in", str(self.certificate)],
            capture_output=True,
        ).returncode == 0

    def _create(self, directory: Path) -> None:
        authority_key, request = directory / "ca.key", directory / "hosts.csr"
        self._names.write_text(_EXTENSIONS)
        new_key = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes"]
        for command in (
            ["req", "-x509", *new_key, "-days", _CERTIFICATE_DAYS, "-subj", "/CN=Kalinka release test",
             "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign",
             "-keyout", str(authority_key), "-out", str(self.authority)],
            ["req", *new_key, "-subj", "/CN=github.com", "-keyout", str(self.key), "-out", str(request)],
            ["x509", "-req", "-in", str(request), "-CA", str(self.authority), "-CAkey", str(authority_key),
             "-days", _CERTIFICATE_DAYS, "-extfile", str(self._names), "-out", str(self.certificate)],
        ):
            subprocess.run(["openssl", *command], check=True, capture_output=True)


class Upstream:
    """The real sites, asked once in a while; release assets are kept for good."""

    def __init__(self, cache: Path) -> None:
        self._cache = cache
        self._recent: dict[str, tuple[float, bytes]] = {}
        self._lock = threading.Lock()

    def text(self, url: str) -> bytes:
        with self._lock:
            asked, body = self._recent.get(url, (0.0, b""))
            if body and time.monotonic() - asked < _FRESH_FOR_S:
                return body
            with urllib.request.urlopen(_request(url), timeout=60) as response:
                body = response.read()
            self._recent[url] = (time.monotonic(), body)
            return body

    def asset(self, url: str) -> Path:
        """A release asset, whose bytes GitHub never changes under one address."""
        path = self._cache / hashlib.sha256(url.encode()).hexdigest()[:16] / url.rsplit("/", 1)[1]
        with self._lock:
            if not path.exists():
                path.parent.mkdir(parents=True, exist_ok=True)
                part = path.with_name(path.name + ".part")
                with urllib.request.urlopen(_request(url), timeout=120) as response, part.open("wb") as out:
                    shutil.copyfileobj(response, out, _CHUNK)
                part.replace(path)
        return path


def _request(url: str) -> urllib.request.Request:
    return urllib.request.Request(url, headers={"User-Agent": "kalinka-release-test"})


def release_document(release: CandidateRelease) -> dict:
    """The release as GitHub's API describes one."""
    download = f"https://github.com/{release.repo}/releases/download/{release.tag}"
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "tag_name": release.tag,
        "name": f"Candidate {release.tag}",
        "html_url": f"https://github.com/{release.repo}/releases/tag/{release.tag}",
        "draft": False,
        "prerelease": False,
        "created_at": now,
        "published_at": now,
        "body": f"Candidate build of {release.train} {release.version}.",
        "assets": [
            {
                "name": asset.name,
                "size": asset.size,
                "digest": f"sha256:{asset.sha256}",
                "state": "uploaded",
                "browser_download_url": f"{download}/{asset.name}",
            }
            for asset in release.assets
        ],
    }


def feed_with(releases: list[CandidateRelease], feed: str) -> str:
    """``feed``, GitHub's releases.atom, with ``releases`` as its newest entries."""
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    entries = "".join(
        "  <entry>\n"
        f"    <id>tag:github.com,2008:Repository/0/{escape(release.tag)}</id>\n"
        f"    <updated>{now}</updated>\n"
        f'    <link rel="alternate" type="text/html" href="https://github.com/{release.repo}/releases/tag/{release.tag}"/>\n'
        f"    <title>Candidate {escape(release.tag)}</title>\n"
        f'    <content type="html">&lt;p&gt;Candidate build of {escape(release.train)} {release.version}.&lt;/p&gt;</content>\n'
        "    <author><name>kalinka-release-test</name></author>\n"
        "  </entry>\n"
        for release in releases
    )
    at = feed.find("<entry>")
    if at < 0:
        at = feed.index("</feed>")
    line = feed.rfind("\n", 0, at) + 1
    return feed[:line] + entries + feed[line:]


def pinned_launcher(launcher: str, tag: str, commit: str, installer: bytes) -> str:
    """The website's published launcher, promoted to ``commit`` as
    tools/pin_installers.py in the website's repository promotes it."""
    text, commits = re.subn(rf"(?<={re.escape(PLAYER_REPO)}/)[0-9a-f]{{40}}(?=/scripts)", commit, launcher)
    text, sums = re.subn(r"(?<=echo ')[0-9a-f]{64}(?=  install\.sh')", hashlib.sha256(installer).hexdigest(), text)
    if (commits, sums) != (1, 1):
        raise ValueError("the website's launcher is not laid out as this test knows it")
    return re.sub(r"kalinka-v\d+\.\d+\.\d+", tag, text)


class ReleaseHost:
    """The HTTPS server standing in for :data:`HOSTS`, on a port of this computer.

    @param checkout Where the candidate's source is, for the installer scripts
        the website and the tags would serve.
    @param promote_installer Whether the website serves the candidate's
        installer. Until someone promotes it after a release, users upgrade
        with the one published before.
    @param musicbrainz The copy of MusicBrainz a streamer finds published.
    """

    def __init__(self, candidate: Candidate, checkout: Path, state: Path, cache: Path, *,
                 musicbrainz: MusicBrainzCopy, promote_installer: bool = True) -> None:
        self.candidate = candidate
        self.musicbrainz = musicbrainz
        self.certificates = Certificates(state / "certificates")
        self.log = state / "release-host.jsonl"
        self._checkout = checkout
        self._upstream = Upstream(cache)
        self._promote_installer = promote_installer
        self._published = False
        self._log_lock = threading.Lock()
        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._server.daemon_threads = True
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.certificates.certificate, self.certificates.key)
        self._server.socket = context.wrap_socket(self._server.socket, server_side=True, do_handshake_on_connect=False)
        self.port: int = self._server.server_address[1]

    def __enter__(self) -> "ReleaseHost":
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc_info) -> None:
        self._server.shutdown()
        self._server.server_close()

    def publish(self) -> None:
        """Release the candidate, as far as the boxes sent here can tell."""
        self._published = True

    def requests(self) -> list[dict]:
        """Everything asked of this host and those before it in the same
        folder, oldest first, and who answered it."""
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    @contextmanager
    def answering(self, machine: Machine) -> Iterator[None]:
        """Send the box here for the length of the block, and back to the real
        sites after it, also when the way here was only half laid."""
        try:
            self.take_over(machine)
            yield
        finally:
            self.hand_back(machine)

    def take_over(self, machine: Machine) -> None:
        """Send the box here for every one of :data:`HOSTS`."""
        machine.write(BOX_AUTHORITY, self.certificates.authority.read_bytes())
        # httpx brings its own list of authorities unless it is told of another.
        machine.write(_BOX_DROP_IN, b"[Service]\nEnvironment=SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt\n")
        hosts = "".join(f"{address} {' '.join(HOSTS)} {_BOX_HOSTS_MARK}\n" for address in ("127.0.0.1", "::1"))
        machine.run("update-ca-certificates && systemctl daemon-reload")
        machine.run(f"sed -i '/{_BOX_HOSTS_MARK}/d' /etc/hosts && cat >> /etc/hosts", input=hosts.encode())
        machine.open_tunnel(443, self.port)
        # Core reads its environment, and the feeds, as it starts.
        machine.run("systemctl restart kalinka.service", timeout=900)
        machine.wait_for_server()

    def hand_back(self, machine: Machine) -> None:
        """Let the box find the real sites again, as before :meth:`take_over`."""
        machine.run(
            f"sed -i '/{_BOX_HOSTS_MARK}/d' /etc/hosts; rm -f {BOX_AUTHORITY} {_BOX_DROP_IN};"
            " update-ca-certificates --fresh; systemctl daemon-reload", check=False,
        )

    def _releases(self, repo: str) -> list[CandidateRelease]:
        return [r for r in self.candidate.releases if r.repo == repo] if self._published else []

    def _candidate_asset(self, repo: str, tag: str, name: str) -> Optional[Path]:
        for release in self._releases(repo):
            if release.tag == tag and any(asset.name == name for asset in release.assets):
                return self.candidate.asset_path(release, name)
        return None

    def _source_file(self, repo: str, ref: str, path: str) -> Optional[bytes]:
        commit = self.candidate.commits.get(repo)
        if ref != commit and ref not in {release.tag for release in self._releases(repo)}:
            return None
        result = subprocess.run(["git", "-C", str(self._checkout), "show", f"{commit}:{path}"], capture_output=True)
        return result.stdout if result.returncode == 0 else None

    def answer(self, host: str, target: str) -> tuple[bytes | Path, str, str]:
        """What ``host`` says to a GET of ``target``: the body, its type, and
        whether it is the ``candidate``'s, the ``test``'s own or what the
        ``published`` site says."""
        url = f"https://{host}{target}"
        parts = [unquote(part) for part in urlsplit(target).path.split("/")[1:]]
        repo = "/".join(parts[:2])
        if host == MUSICBRAINZ:
            raise urllib.error.HTTPError(url, 503, "Service Unavailable", Message(), io.BytesIO(b"down for the test"))
        if host == "github.com" and repo == SNAPSHOT_REPO:
            return self.musicbrainz.file(parts[-1]), "application/octet-stream", "test"
        if host == "github.com" and parts[2:] == ["releases.atom"]:
            feed = self._upstream.text(url).decode()
            releases = self._releases(repo)
            return feed_with(releases, feed).encode(), "application/atom+xml", _origin(releases)
        if host == "github.com" and parts[2:4] == ["releases", "download"] and len(parts) == 6:
            own = self._candidate_asset(repo, parts[4], parts[5])
            return own or self._upstream.asset(url), "application/octet-stream", _origin(own)
        if host == "api.github.com" and parts[:1] == ["repos"] and parts[3:4] == ["releases"]:
            return self._api(url, "/".join(parts[1:3]), parts[4:])
        if host == "raw.githubusercontent.com" and len(parts) > 3:
            own_file = self._source_file(repo, parts[2], "/".join(parts[3:]))
            if own_file is not None:
                return own_file, "text/plain", "candidate"
        if host == "kalinkaplayer.com" and self._published and self._promote_installer:
            script = _INSTALLERS.get(urlsplit(target).path)
            if script is not None:
                return self._launcher(url, script), "text/plain", "candidate"
        return self._upstream.text(url), "application/octet-stream", "published"

    def _launcher(self, url: str, script: str) -> bytes:
        commit = self.candidate.commits[PLAYER_REPO]
        bundle = self.candidate.release("bundle")
        tag = bundle.tag if bundle else f"commit {commit[:8]}"
        installer = self._source_file(PLAYER_REPO, commit, f"scripts/{script}")
        if installer is None:
            raise FileNotFoundError(f"the candidate has no scripts/{script}")
        return pinned_launcher(self._upstream.text(url).decode(), tag, commit, installer).encode()

    def _api(self, url: str, repo: str, rest: list[str]) -> tuple[bytes, str, str]:
        releases = self._releases(repo)
        if not rest:
            documents = [release_document(release) for release in releases]
            published = json.loads(self._upstream.text(url))
            return json.dumps(documents + published).encode(), "application/json", _origin(releases)
        if rest[0] == "tags" and len(rest) == 2:
            for release in releases:
                if release.tag == rest[1]:
                    return json.dumps(release_document(release)).encode(), "application/json", "candidate"
        if rest == ["latest"]:
            for release in releases:
                if release.train in ("bundle", "web"):
                    return json.dumps(release_document(release)).encode(), "application/json", "candidate"
        return self._upstream.text(url), "application/json", "published"

    def _record(self, method: str, host: str, target: str, status: int, origin: str) -> None:
        entry = {"time": datetime.now().isoformat(timespec="seconds"), "method": method, "host": host,
                 # Without its query, which could name a token.
                 "path": urlsplit(target).path, "status": status, "from": origin}
        with self._log_lock, self.log.open("a") as log:
            log.write(json.dumps(entry) + "\n")

    def _handler(self) -> type[http.server.BaseHTTPRequestHandler]:
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:
                self._respond(send_body=True)

            def do_HEAD(self) -> None:
                self._respond(send_body=False)

            def _respond(self, send_body: bool) -> None:
                host = (self.headers.get("Host") or "").split(":")[0].lower()
                origin = "test" if host == MUSICBRAINZ else "published"
                try:
                    if host not in HOSTS:
                        raise FileNotFoundError(f"this host does not stand in for {host!r}")
                    body, content_type, origin = outer.answer(host, self.path)
                    status = 200
                except urllib.error.HTTPError as error:
                    body, content_type, status = error.read(), "text/plain", error.code
                except FileNotFoundError as error:
                    body, content_type, status = str(error).encode(), "text/plain", 404
                except (OSError, http.client.HTTPException, ValueError) as error:
                    logger.warning("could not answer %s for %s: %r", self.path, host, error)
                    body, content_type, status = repr(error).encode(), "text/plain", 502
                outer._record(self.command, host, self.path, status, origin)
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                size = body.stat().st_size if isinstance(body, Path) else len(body)
                self.send_header("Content-Length", str(size))
                self.end_headers()
                if not send_body:
                    return
                if isinstance(body, Path):
                    with body.open("rb") as file:
                        shutil.copyfileobj(file, self.wfile, _CHUNK)
                else:
                    self.wfile.write(body)

            def log_message(self, format: str, *args) -> None:
                logger.debug(format, *args)

        return Handler


def _origin(own: object) -> str:
    return "candidate" if own else "published"
