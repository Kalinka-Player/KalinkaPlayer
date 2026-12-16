#!/usr/bin/env python3
"""Rate Kalinka's Smart Search results by hand and compare them across releases.

Needs only Python 3.9 or newer and a computer on the same network as Kalinka.
It reads from the server and nothing else: the play queue, the library and
the settings are left alone, and nothing is sent anywhere.

    python smart_search_review.py run --server http://kalinka.local:8000
    python smart_search_review.py report review-20261216-140301.csv

README.md beside this file walks through a review.
"""

from __future__ import annotations

import argparse
import csv
import dataclasses
import http.client
import io
import json
import math
import os
import socket
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

TOOL_VERSION = 1
DEFAULT_PORT = 8000
DEFAULT_K = 10
DEFAULT_SOURCE = "localfiles"
DEFAULT_TIMEOUT_S = 60.0
JUDGMENTS_FILE = "judgments.json"

#: A rating at or above this counts as relevant for precision, hit rate and MRR.
RELEVANT_FROM = 1
TOP_RATING = 2

OK = "ok"
EMPTY = "empty"
HTTP_ERROR = "http_error"
TIMEOUT = "timeout"
UNREACHABLE = "unreachable"
BAD_RESPONSE = "bad_response"
ANSWERED = (OK, EMPTY)

RESULT = "result"
NO_RESULTS = "no results"
FAILED = "failed"
MISSING = "missing"

EXPECTED = "expected"

COLUMNS = (
    "query_id", "query", "rank", "rating", "comment", "title", "artist",
    "album", "track_id", "kind", "note", "source",
)
REQUIRED_COLUMNS = ("query_id", "query", "rank", "rating", "track_id", "kind")
#: A spreadsheet takes a cell starting with one of these for a formula.
FORMULA_START = ("=", "+", "-", "@")
SAVE_SHEET_AS = (
    "In Excel save it as \"CSV UTF-8 (Comma delimited)\"; in LibreOffice tick "
    "\"Edit filter settings\" and pick \"Unicode (UTF-8)\"."
)

EXAMPLE_QUERIES = (
    "calm piano for reading",
    "upbeat music for a morning run",
    "melancholic music for a rainy day",
    "relaxing ambient for falling asleep",
    "energetic rock with heavy guitars",
    "jazz for a dinner party",
    "sad love songs",
    "epic orchestral film music",
    "happy summer pop",
    "dark electronic music",
    "acoustic guitar and vocals",
    "music to focus on work",
    "80s synth pop",
    "dance music for a party",
    "choir and sacred music",
)


class ReviewError(Exception):
    """A problem the tester has to fix before the command can do its work."""


def server_base(server: str) -> str:
    """The base URL of a server as a tester may type it: ``kalinka.local``,
    ``192.168.1.20:8000`` and ``http://kalinka.local:8000/`` all work."""
    text = server.strip().rstrip("/")
    if not text:
        raise ReviewError("No server address given")
    if "://" not in text:
        parsed = urllib.parse.urlsplit("http://" + text)
        try:
            port = parsed.port
        except ValueError as e:
            raise ReviewError(f"Not a server address: {server}") from e
        netloc = parsed.netloc if port else f"{parsed.netloc}:{DEFAULT_PORT}"
        text = f"http://{netloc}{parsed.path}"
    return text


def search_url(base: str, query: str, source: str) -> str:
    return f"{base}/ai_search?" + urllib.parse.urlencode(
        {"query": query, "sources": source}
    )


def entity_type(entity_id: str) -> str:
    parts = entity_id.strip().split(":", 3)
    return parts[2] if len(parts) == 4 and parts[0] == "kalinka" else ""


def local_track_id(track_id: str) -> str:
    """``kalinka:localfiles:track:track_abc`` -> ``track_abc``, the id a
    source keeps in its own database. Anything else comes back trimmed."""
    text = track_id.strip()
    parts = text.split(":", 3)
    return parts[3] if len(parts) == 4 and parts[0] == "kalinka" else text


def entity_track_id(track_id: str, source: str) -> str:
    """The full entity id of a track, given that or a source's own id."""
    text = track_id.strip()
    if not text or entity_type(text):
        return text
    return f"kalinka:{source}:track:{text}"


@dataclass(frozen=True)
class RankedTrack:
    """One track of a search answer, at the rank the server gave it."""

    rank: int
    track_id: str
    title: str
    artist: str
    album: str


def _is_track(entry: object) -> bool:
    return isinstance(entry, dict) and bool(
        entry.get("track") or entity_type(str(entry.get("id") or "")) == "track"
    )


def _ranked_track(rank: int, entry: dict) -> RankedTrack:
    track = entry.get("track") or {}
    track_id = str(entry.get("id") or track.get("id") or "").strip()
    if not track_id:
        raise ValueError(f"the track at rank {rank} has no id")
    performer = track.get("performer") or {}
    album = track.get("album") or {}
    return RankedTrack(
        rank=rank,
        track_id=track_id,
        title=str(track.get("title") or entry.get("name") or ""),
        artist=str(performer.get("name") or entry.get("subname") or ""),
        album=str(album.get("title") or ""),
    )


def ranked_tracks(payload: object) -> List[RankedTrack]:
    """Every track in an ``/ai_search`` answer, in the server's order.

    A source answers with suggestion cards whose sections are its tracks.
    The cards' names are presentation and are not relied on. Raises
    ValueError when the payload is not a BrowseItemList.
    """
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        raise ValueError("the answer is not a list of browse items")
    found: List[RankedTrack] = []
    for item in payload["items"]:
        if not isinstance(item, dict):
            raise ValueError("the answer holds an item that is not an object")
        entries = [item] if _is_track(item) else (item.get("sections") or [])
        for entry in entries:
            if _is_track(entry):
                found.append(_ranked_track(len(found) + 1, entry))
    return found


@dataclass
class SearchAnswer:
    """What one query got back: ranked tracks, or the reason there are none.

    ``outcome`` is ``ok`` or ``empty`` for an answer, and ``http_error``,
    ``timeout``, ``unreachable`` or ``bad_response`` for a failure.
    """

    query: str
    outcome: str
    tracks: List[RankedTrack]
    latency_ms: float
    error: str = ""


def _failure(exc: BaseException, timeout: float) -> Tuple[str, str]:
    if isinstance(exc, urllib.error.HTTPError):
        return HTTP_ERROR, f"HTTP {exc.code} {exc.reason}".strip()
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if isinstance(reason, (socket.timeout, TimeoutError)):
        return TIMEOUT, f"no answer within {timeout:g} s"
    if isinstance(exc, urllib.error.URLError) or isinstance(reason, OSError):
        return UNREACHABLE, str(reason) or type(reason).__name__
    return BAD_RESPONSE, str(exc) or type(exc).__name__


_REQUEST_ERRORS = (OSError, ValueError, http.client.HTTPException)


def search_settings(values: Dict[str, object], source: str) -> Dict[str, object]:
    """The server's search settings out of ``/server/config`` values.

    Only numbers and switches are kept, so no path, address or credential
    can reach a run's record.
    """
    shown_as = {
        "base_config.search.": "search.",
        f"input_modules.{source}.ai_search": "ai_search",
    }
    kept: Dict[str, object] = {}
    for path, value in values.items():
        if not isinstance(value, (bool, int, float)):
            continue
        for prefix, shown in shown_as.items():
            if path.startswith(prefix):
                kept[shown + path[len(prefix):]] = value
    return dict(sorted(kept.items()))


class SearchClient:
    """Read-only client for one Kalinka server's public HTTP API.

    It sends GET requests only, and straight to the server: a proxy set up
    for the internet is not used for a box on the local network. A failed
    search is returned as an outcome, never raised, so that a run records
    it beside the answers.
    """

    def __init__(self, server: str, timeout: float = DEFAULT_TIMEOUT_S) -> None:
        self.base = server_base(server)
        self._timeout = timeout
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def search(self, query: str, source: str) -> SearchAnswer:
        started = time.perf_counter()
        try:
            tracks = ranked_tracks(self._get(search_url(self.base, query, source)))
            outcome, error = (OK if tracks else EMPTY), ""
        except _REQUEST_ERRORS as e:
            tracks = []
            outcome, error = _failure(e, self._timeout)
        latency_ms = (time.perf_counter() - started) * 1000
        return SearchAnswer(query, outcome, tracks, latency_ms, error)

    def server_info(self, source: str) -> Dict[str, object]:
        """The server's version and search settings, as far as it tells them."""
        info: Dict[str, object] = {
            "server_version": None, "api_version": None, "settings": {}, "notes": [],
        }
        try:
            version = self._get_object("/server/version")
            info["server_version"] = version.get("server_version")
            info["api_version"] = version.get("api_version")
        except _REQUEST_ERRORS as e:
            info["notes"].append(f"version unavailable: {_failure(e, self._timeout)[1]}")
        try:
            values = self._get_object("/server/config").get("values") or {}
            info["settings"] = search_settings(values, source)
        except _REQUEST_ERRORS as e:
            info["notes"].append(f"settings unavailable: {_failure(e, self._timeout)[1]}")
        return info

    def _get_object(self, path: str) -> dict:
        answer = self._get(self.base + path)
        if not isinstance(answer, dict):
            raise ValueError(f"{path} did not answer with an object")
        return answer

    def _get(self, url: str) -> object:
        request = urllib.request.Request(
            url,
            headers={
                "Accept": "application/json",
                "User-Agent": f"smart-search-review/{TOOL_VERSION}",
            },
        )
        with self._opener.open(request, timeout=self._timeout) as response:
            return json.loads(response.read().decode("utf-8"))


@dataclass(frozen=True)
class Scores:
    """One ranking's scores at a cutoff K.

    ``ndcg`` is None when nothing relevant is known for the query, where it
    has no meaning.
    """

    precision: float
    hit: float
    reciprocal_rank: float
    ndcg: Optional[float]


def precision_at_k(gains: Sequence[int], k: int) -> float:
    """Relevant results in the first K over K: a list shorter than K is
    penalised for the slots it left empty."""
    return sum(1 for gain in gains[:k] if gain >= RELEVANT_FROM) / k if k else 0.0


def reciprocal_rank(gains: Sequence[int], k: int) -> float:
    for rank, gain in enumerate(gains[:k], start=1):
        if gain >= RELEVANT_FROM:
            return 1.0 / rank
    return 0.0


def dcg(gains: Iterable[int]) -> float:
    return sum((2 ** gain - 1) / math.log2(rank + 1) for rank, gain in enumerate(gains, start=1))


def ndcg_at_k(gains: Sequence[int], ideal_pool: Sequence[int], k: int) -> Optional[float]:
    """Graded nDCG@K, ``(2^gain - 1)`` discounted by ``log2(rank + 1)``.

    ``ideal_pool`` holds the gain of every track known to suit the query,
    returned or not; its best K make the ideal ranking.
    """
    ideal = dcg(sorted(ideal_pool, reverse=True)[:k])
    return dcg(gains[:k]) / ideal if ideal > 0 else None


def score_ranking(gains: Sequence[int], ideal_pool: Sequence[int], k: int) -> Scores:
    return Scores(
        precision=precision_at_k(gains, k),
        hit=1.0 if any(gain >= RELEVANT_FROM for gain in gains[:k]) else 0.0,
        reciprocal_rank=reciprocal_rank(gains, k),
        ndcg=ndcg_at_k(gains, ideal_pool, k),
    )


def mean(values: Iterable[Optional[float]]) -> Optional[float]:
    present = [value for value in values if value is not None]
    return sum(present) / len(present) if present else None


def percentile(values: Sequence[float], share: float) -> Optional[float]:
    """Nearest-rank percentile; None for no values."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(share * len(ordered)) - 1)]


def query_key(query: str) -> str:
    """The same query however its spacing or letter case was typed."""
    return " ".join(query.split()).casefold()


def read_text(path: Path, how_to_save: str) -> str:
    """A text file as Windows tools also save it: UTF-8 with or without a
    BOM, or UTF-16 with one, which is what PowerShell 5.1's ``>`` writes."""
    try:
        data = path.read_bytes()
    except OSError as e:
        raise ReviewError(f"Cannot read {path}: {e.strerror}") from e
    encoding = "utf-16" if data[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig"
    try:
        return data.decode(encoding)
    except UnicodeDecodeError as e:
        raise ReviewError(f"{path.name} is not UTF-8 text. {how_to_save}") from e


def read_queries(path: Path) -> List[str]:
    """One query per line; blank lines and lines starting with ``#`` are
    skipped, and a repeated query is asked once."""
    lines = read_text(path, "Save it as UTF-8.").splitlines()
    queries: List[str] = []
    seen = set()
    for line in lines:
        text = " ".join(line.split())
        if not text or text.startswith("#") or query_key(text) in seen:
            continue
        seen.add(query_key(text))
        queries.append(text)
    if not queries:
        raise ReviewError(f"{path.name} holds no queries")
    return queries


def _metadata_key(title: str, artist: str, album: str) -> str:
    return "meta:" + "|".join(query_key(part) for part in (title, artist, album))


def metadata_fits(candidates: Iterable, title: str, artist: str, album: str) -> list:
    """The tracks (anything with a title, artist and album) a track named
    only by its metadata could be: every field it names matches, ignoring
    case and spacing."""
    def same(wanted: str, got: str) -> bool:
        return not wanted or query_key(wanted) == query_key(got)

    return [c for c in candidates
            if same(title, c.title) and same(artist, c.artist) and same(album, c.album)]


@dataclass
class Judgment:
    """A tester's rating of one track for one query, from one source.

    ``origin`` is ``result`` when the track was rated where a search
    returned it, and ``expected`` when the tester named it as missing.
    An expected track named without an id is keyed by its metadata.
    """

    source: str
    query: str
    track_id: str
    rating: int
    title: str = ""
    artist: str = ""
    album: str = ""
    comment: str = ""
    origin: str = RESULT
    run: str = ""

    @property
    def key(self) -> Tuple[str, str, str]:
        track = self.track_id or _metadata_key(self.title, self.artist, self.album)
        return self.source, query_key(self.query), track


class Judgments:
    """Every rating kept so far, keyed by source, query and track.

    A later rating of the same track for the same query replaces the
    earlier one; nothing is ever dropped.
    """

    def __init__(self, judgments: Iterable[Judgment] = ()) -> None:
        self._by_key: Dict[Tuple[str, str, str], Judgment] = {}
        for judgment in judgments:
            self._by_key[judgment.key] = judgment

    @classmethod
    def load(cls, path: Path) -> "Judgments":
        if not path.exists():
            return cls()
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
            return cls(Judgment(**record) for record in document["judgments"])
        except (ValueError, KeyError, TypeError) as e:
            raise ReviewError(f"{path.name} is not a judgments file this tool wrote") from e

    def save(self, path: Path) -> None:
        records = sorted(
            (vars(judgment) for judgment in self._by_key.values()),
            key=lambda r: (r["source"], query_key(r["query"]), r["track_id"], r["title"]),
        )
        document = {"format": "kalinka-search-judgments", "version": TOOL_VERSION,
                    "judgments": records}
        _write_atomically(path, json.dumps(document, indent=2, ensure_ascii=False) + "\n")

    def __len__(self) -> int:
        return len(self._by_key)

    def get(self, source: str, query: str, track_id: str) -> Optional[Judgment]:
        return self._by_key.get((source, query_key(query), track_id))

    def for_query(self, source: str, query: str) -> List[Judgment]:
        wanted = (source, query_key(query))
        return [j for key, j in self._by_key.items() if key[:2] == wanted]

    def settle_expected(self, source: str, query: str, returned: Sequence) -> None:
        """Move each expected track kept by its metadata onto the one track in
        ``returned`` it fits, so that no track is judged twice once a search
        returns it. A rating already kept for that track wins."""
        for judgment in self.for_query(source, query):
            if judgment.track_id or judgment.origin != EXPECTED:
                continue
            fits = metadata_fits(returned, judgment.title, judgment.artist, judgment.album)
            if len(fits) == 1:
                del self._by_key[judgment.key]
                moved = dataclasses.replace(judgment, track_id=fits[0].track_id)
                self._by_key.setdefault(moved.key, moved)

    def record(self, judgment: Judgment, overwrite: bool = True) -> str:
        """Keep a judgment; ``added``, ``changed`` or ``same`` says what it did."""
        earlier = self._by_key.get(judgment.key)
        if earlier is None:
            self._by_key[judgment.key] = judgment
            return "added"
        if not overwrite:
            return "same"
        if earlier.rating != judgment.rating:
            self._by_key[judgment.key] = judgment
            return "changed"
        if judgment.comment:
            earlier.comment = judgment.comment
        return "same"


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _write_atomically(path: Path, text: str, encoding: str = "utf-8") -> None:
    partial = path.with_name(path.name + ".partial")
    with partial.open("w", encoding=encoding, newline="") as handle:
        handle.write(text)
    os.replace(partial, path)


def sheet_rows(
    answers: Sequence[SearchAnswer], source: str, k: int, judgments: Judgments
) -> List[Dict[str, object]]:
    """The rows a tester rates: each query's first K tracks, with an earlier
    rating filled in where the same track was rated for the same query.

    An expected track kept by its metadata that one of the tracks fits is
    settled onto that track in ``judgments`` first.
    """
    rows: List[Dict[str, object]] = []
    width = len(str(len(answers)))
    for number, answer in enumerate(answers, start=1):
        base = {"query_id": f"q{number:0{width}d}", "query": answer.query, "source": source}
        if answer.outcome not in ANSWERED:
            rows.append({**base, "kind": FAILED, "note": answer.error or answer.outcome})
            continue
        if not answer.tracks:
            rows.append({**base, "kind": NO_RESULTS, "note": "the server returned no tracks"})
        first: Dict[str, RankedTrack] = {}
        for track in answer.tracks[:k]:
            first.setdefault(track.track_id, track)
        judgments.settle_expected(source, answer.query, list(first.values()))
        for track in answer.tracks[:k]:
            row = {**base, "kind": RESULT, "rank": track.rank, "track_id": track.track_id,
                   "title": track.title, "artist": track.artist, "album": track.album}
            if first[track.track_id] is not track:
                row["note"] = f"same track as rank {first[track.track_id].rank}"
            else:
                earlier = judgments.get(source, answer.query, track.track_id)
                if earlier:
                    row.update(rating=earlier.rating, comment=earlier.comment,
                               note="rated before" if earlier.origin == RESULT
                               else "expected earlier, now returned")
                else:
                    row["note"] = "new: please rate"
            rows.append(row)
        for expected in judgments.for_query(source, answer.query):
            if expected.origin == EXPECTED and expected.track_id not in first:
                fits = [] if expected.track_id else metadata_fits(
                    first.values(), expected.title, expected.artist, expected.album)
                rows.append({**base, "kind": MISSING, "track_id": expected.track_id,
                             "title": expected.title, "artist": expected.artist,
                             "album": expected.album, "rating": expected.rating,
                             "comment": expected.comment,
                             "note": "expected earlier; fits several results, add its track_id"
                             if fits else "expected earlier, not in these results"})
        rows.append({**base, "kind": MISSING,
                     "note": "optional: a track you expected but did not get"})
    return rows


def _to_cell(value: object) -> object:
    """Text a spreadsheet would run as a formula, kept as text by a leading
    apostrophe: a track's tags are not the tester's to vouch for."""
    if isinstance(value, str) and value.startswith(FORMULA_START):
        return "'" + value
    return value


def _from_cell(value: str) -> str:
    return value[1:] if value.startswith("'") and value[1:].startswith(FORMULA_START) else value


def write_sheet(path: Path, rows: Sequence[Dict[str, object]]) -> None:
    """A CSV both Excel and LibreOffice open as UTF-8, thanks to its BOM."""
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=COLUMNS)
        writer.writeheader()
        for row in rows:
            writer.writerow({column: _to_cell(row.get(column, "")) for column in COLUMNS})


@dataclass
class SheetResult:
    """A rated (or not yet rated) track the search returned."""

    rank: int
    track_id: str
    title: str
    artist: str
    album: str
    rating: Optional[int]
    comment: str
    repeat_of: Optional[int] = None


@dataclass
class SheetExpected:
    """A track the tester expected for a query; ``row`` is its line in the file."""

    row: int
    track_id: str
    title: str
    artist: str
    album: str
    rating: int
    comment: str


@dataclass
class SheetQuery:
    """One query of a review sheet: its outcome, results and expected tracks."""

    query_id: str
    query: str
    source: str
    kind: str = RESULT
    error: str = ""
    results: List[SheetResult] = field(default_factory=list)
    expected: List[SheetExpected] = field(default_factory=list)


def parse_rating(text: str) -> Tuple[Optional[int], Optional[str]]:
    """A rating cell as 0, 1 or 2; blank is None. The second value names
    what is wrong with a cell that is neither."""
    value = text.strip()
    if not value:
        return None, None
    try:
        number = float(value.replace(",", "."))
    except ValueError:
        number = math.nan
    if number not in (0, 1, 2):
        return None, f"rating {value!r} is not 0, 1 or 2"
    return int(number), None


def _delimiter(header: str) -> str:
    """A spreadsheet may save the sheet with ``;`` or tabs, as some locales do."""
    for delimiter in (",", ";", "\t"):
        names = [name.strip() for name in next(csv.reader([header], delimiter=delimiter), [])]
        if all(column in names for column in REQUIRED_COLUMNS):
            return delimiter
    raise ReviewError(
        "The first line of the file is not the review's header: it needs the "
        "columns " + ", ".join(REQUIRED_COLUMNS)
    )


def read_sheet(path: Path, default_source: str = DEFAULT_SOURCE) -> Tuple[List[SheetQuery], List[str]]:
    """The queries of a review sheet as a tester left it, and every problem
    found in it. A problem never stops the read: the row it is in is left
    out, or its rating left blank, and the problem is reported."""
    text = read_text(path, SAVE_SHEET_AS)
    header = io.StringIO(text, newline="").readline()
    if not header.strip():
        raise ReviewError(f"{path.name} is empty")
    reader = csv.DictReader(io.StringIO(text, newline=""), delimiter=_delimiter(header))
    queries: Dict[str, SheetQuery] = {}
    problems: List[str] = []
    for row in reader:
        cells = {(name or "").strip(): _from_cell(value.strip()) for name, value in row.items()
                 if isinstance(value, str)}
        line = reader.line_num
        if not any(cells.values()):
            continue
        query_id = cells.get("query_id", "")
        if not query_id:
            problems.append(f"line {line}: no query_id, row left out")
            continue
        query = queries.setdefault(
            query_id,
            SheetQuery(query_id, cells.get("query", ""), cells.get("source") or default_source),
        )
        kind = cells.get("kind", "").casefold()
        rating, wrong = parse_rating(cells.get("rating", ""))
        if kind == RESULT:
            if wrong:
                problems.append(f"line {line}: {wrong}, left unrated")
            _read_result(query, cells, rating, line, problems)
        elif kind in (NO_RESULTS, FAILED):
            query.kind = kind
            query.error = cells.get("note", "") if kind == FAILED else ""
            if rating is not None or wrong:
                problems.append(f"line {line}: a rating on a '{kind}' row is ignored")
        elif kind == MISSING:
            _read_expected(query, cells, rating, wrong, line, problems)
        else:
            problems.append(f"line {line}: unknown kind {cells.get('kind', '')!r}, row left out")
    for query in queries.values():
        _mark_repeats(query, problems)
        if query.results:
            query.kind = RESULT
    return list(queries.values()), problems


def _read_result(query: SheetQuery, cells: Dict[str, str], rating: Optional[int],
                 line: int, problems: List[str]) -> None:
    try:
        rank = int(cells.get("rank", ""))
    except ValueError:
        problems.append(f"line {line}: rank {cells.get('rank', '')!r} is not a number, row left out")
        return
    track_id = entity_track_id(cells.get("track_id", ""), query.source)
    if not track_id:
        problems.append(f"line {line}: a result without a track_id, row left out")
        return
    if any(result.rank == rank for result in query.results):
        problems.append(f"line {line}: rank {rank} appears twice for {query.query_id}, row left out")
        return
    query.results.append(SheetResult(
        rank=rank, track_id=track_id, title=cells.get("title", ""),
        artist=cells.get("artist", ""), album=cells.get("album", ""),
        rating=rating, comment=cells.get("comment", ""),
    ))


def _mark_repeats(query: SheetQuery, problems: List[str]) -> None:
    """Put the results in rank order and mark a track returned again as a
    repeat of its best rank, whichever order the spreadsheet left the rows
    in. A rating given only on a repeat moves to the first."""
    query.results.sort(key=lambda result: result.rank)
    first: Dict[str, SheetResult] = {}
    for result in query.results:
        earlier = first.setdefault(result.track_id, result)
        if earlier is result:
            continue
        result.repeat_of = earlier.rank
        if result.rating is not None:
            if earlier.rating is None:
                earlier.rating = result.rating
            elif result.rating != earlier.rating:
                problems.append(f"{query.query_id}: the track at rank {earlier.rank} is rated "
                                f"{earlier.rating} there and {result.rating} at rank "
                                f"{result.rank}; {earlier.rating} counts")
        result.rating = None


def _read_expected(query: SheetQuery, cells: Dict[str, str], rating: Optional[int],
                   wrong: Optional[str], line: int, problems: List[str]) -> None:
    named = {column: cells.get(column, "") for column in ("track_id", "title", "artist", "album")}
    if not any(named.values()):
        return
    if wrong:
        problems.append(f"line {line}: {wrong}, expected track left out")
        return
    if rating == 0:
        problems.append(f"line {line}: an expected track rated 0 is ignored")
        return
    if not named["track_id"] and not named["title"]:
        problems.append(f"line {line}: an expected track needs a title or a track_id")
        return
    query.expected.append(SheetExpected(
        row=line, track_id=entity_track_id(named["track_id"], query.source),
        title=named["title"], artist=named["artist"], album=named["album"],
        rating=TOP_RATING if rating is None else rating, comment=cells.get("comment", ""),
    ))


def match_expected(query: SheetQuery, expected: SheetExpected) -> Tuple[Optional[SheetResult], str]:
    """The returned result an expected track named only by its metadata
    stands for, if exactly one fits; otherwise None, and why."""
    fits = metadata_fits((r for r in query.results if r.repeat_of is None),
                         expected.title, expected.artist, expected.album)
    if len(fits) == 1:
        return fits[0], ""
    if len(fits) > 1:
        ranks = ", ".join(str(r.rank) for r in fits)
        return None, (f"line {expected.row}: the expected track fits the results at ranks "
                      f"{ranks}; add its track_id to say which")
    return None, ""


@dataclass
class MergeCount:
    added: int = 0
    changed: int = 0


def merge_sheet(queries: Sequence[SheetQuery], judgments: Judgments, run: str,
                problems: List[str], overwrite: bool = True) -> MergeCount:
    """Record a sheet's ratings and expected tracks in ``judgments``."""
    count = MergeCount()

    def keep(judgment: Judgment) -> None:
        what = judgments.record(judgment, overwrite)
        if what == "added":
            count.added += 1
        elif what == "changed":
            count.changed += 1

    for query in queries:
        judgments.settle_expected(query.source, query.query,
                                  [r for r in query.results if r.repeat_of is None])
        rated_here = {r.track_id for r in query.results if r.rating is not None}
        for expected in query.expected:
            track_id = expected.track_id
            if not track_id:
                fit, ambiguity = match_expected(query, expected)
                if ambiguity:
                    problems.append(ambiguity)
                if fit:
                    problems.append(f"line {expected.row}: the expected track was returned "
                                    f"at rank {fit.rank}; counted there")
                    track_id = fit.track_id
            if track_id and track_id in rated_here:
                continue
            keep(Judgment(query.source, query.query, track_id, expected.rating,
                          expected.title, expected.artist, expected.album,
                          expected.comment, EXPECTED, run))
        for result in query.results:
            if result.rating is not None:
                keep(Judgment(query.source, query.query, result.track_id, result.rating,
                              result.title, result.artist, result.album,
                              result.comment, RESULT, run))
    return count


@dataclass
class QueryScore:
    """A query's scores against the judgments, with unrated results counted
    once as irrelevant (``low``) and once as clearly relevant (``high``).

    The two agree when every result is rated, which is what ``complete``
    says. A failed query has neither.
    """

    query: SheetQuery
    rated: int
    unrated: int
    low: Optional[Scores]
    high: Optional[Scores]

    @property
    def complete(self) -> bool:
        return self.low is not None and self.unrated == 0


def score_query(query: SheetQuery, judgments: Judgments, k: int) -> QueryScore:
    if query.kind == FAILED:
        return QueryScore(query, 0, 0, None, None)
    ratings: List[Optional[int]] = []
    for result in query.results[:k]:
        if result.repeat_of is not None:
            ratings.append(0)
            continue
        judgment = judgments.get(query.source, query.query, result.track_id)
        ratings.append(judgment.rating if judgment else None)
    unrated = sum(1 for rating in ratings if rating is None)
    known = [j.rating for j in judgments.for_query(query.source, query.query)]
    low = score_ranking([r if r is not None else 0 for r in ratings], known, k)
    high = score_ranking([r if r is not None else TOP_RATING for r in ratings],
                         known + [TOP_RATING] * unrated, k)
    rated = sum(1 for r, result in zip(ratings, query.results) if r is not None
                and result.repeat_of is None)
    return QueryScore(query, rated, unrated, low, high)


METRICS = (
    ("precision", "P@{k}"),
    ("hit", "Hit rate @{k}"),
    ("reciprocal_rank", "MRR"),
    ("ndcg", "nDCG@{k}"),
)


def _mean_of(scores: Iterable[Scores], metric: str) -> Optional[float]:
    return mean(getattr(score, metric) for score in scores)


def _number(value: Optional[float]) -> str:
    return "–" if value is None else f"{value:.2f}"


def _range(one: Optional[float], other: Optional[float]) -> str:
    """Both values of a twice-scored metric, smaller first: nDCG can fall as
    unrated results turn relevant, because its ideal ranking improves too."""
    if one is None or other is None:
        return "–"
    low, high = sorted((one, other))
    if high - low < 0.005:
        return f"{low:.2f}"
    return f"{low:.2f} – {high:.2f}"


def _ms(value: Optional[float]) -> str:
    return "–" if value is None else f"{value:.0f} ms"


def _md(text: object) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


@dataclass
class Review:
    """A review sheet, its run record (when there is one) and what reading
    the sheet found wrong."""

    name: str
    queries: List[SheetQuery]
    run: Dict[str, object]
    problems: List[str]

    @property
    def k(self) -> int:
        return int(self.run.get("k") or DEFAULT_K)

    def latencies(self) -> Dict[str, float]:
        return {query_key(q["query"]): q["latency_ms"] for q in self.run.get("queries", [])
                if q.get("outcome") in ANSWERED}


def load_review(path: Path) -> Review:
    run_path = path.with_suffix(".json")
    run: Dict[str, object] = {}
    unreadable = []
    if run_path.exists():
        try:
            run = json.loads(run_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            unreadable.append(f"{run_path.name} could not be read: no server version or latency")
    queries, problems = read_sheet(path, str(run.get("source") or DEFAULT_SOURCE))
    return Review(path.stem, queries, run, unreadable + problems)


def _summary_lines(review: Review, scores: Sequence[QueryScore]) -> List[str]:
    k = review.k
    asked = len(review.queries)
    failed = sum(1 for s in scores if s.low is None)
    empty = sum(1 for s in scores if s.query.kind == NO_RESULTS)
    answered = [s for s in scores if s.low is not None]
    complete = [s for s in answered if s.complete]
    rated = sum(s.rated for s in answered)
    total = rated + sum(s.unrated for s in answered)
    expected = sum(len(s.query.expected) for s in answered)
    server = review.run.get("server") or {}
    lines = [f"# Smart Search review: {review.name}", ""]
    if review.run:
        lines.append(
            f"Server {server.get('server_version') or 'version unknown'} "
            f"(API {server.get('api_version') or '?'}) · source "
            f"`{review.run.get('source')}` · first {k} results · asked "
            f"{str(review.run.get('started', '?'))[:16].replace('T', ' ')} UTC"
        )
        settings = server.get("settings") or {}
        if settings:
            lines += ["", "Search settings: " + ", ".join(f"`{name}={json.dumps(value)}`"
                                                        for name, value in settings.items())]
        for note in server.get("notes") or []:
            lines += ["", f"Note: {note}"]
    else:
        lines.append(f"No run record beside the sheet, so no server version or latency; "
                     f"scored at K = {k}.")
    share = f" ({rated / total:.0%})" if total else ""
    lines += [
        "",
        "## Coverage",
        "",
        f"- Queries: {asked} asked · {len(answered) - empty} with results · "
        f"{empty} with no results · {failed} failed",
        f"- Results rated: {rated} of {total}{share} · queries with every result rated: "
        f"{len(complete)} of {len(answered)}",
        f"- Expected tracks the tester added: {expected}",
        "",
        "## Scores",
        "",
        f"A result rated 1 or 2 counts as relevant for P@{k}, hit rate and MRR; nDCG "
        "uses the grades. A failed query is left out. Every query with an unrated "
        "result is scored twice, once with its unrated results as irrelevant and "
        "once as clearly relevant, and the right column shows both values.",
        "",
        f"| | complete queries (n={len(complete)}) | all answered queries (n={len(answered)}) |",
        "|---|---|---|",
    ]
    for metric, label in METRICS:
        lines.append(
            f"| {label.format(k=k)} | {_number(_mean_of((s.low for s in complete), metric))} | "
            f"{_range(_mean_of((s.low for s in answered), metric), _mean_of((s.high for s in answered), metric))} |"
        )
    latencies = list(review.latencies().values())
    if latencies:
        lines.append(f"| Latency, median / 90th percentile | {_ms(statistics.median(latencies))} / "
                     f"{_ms(percentile(latencies, 0.9))} | |")
    return lines


def _per_query_lines(review: Review, scores: Sequence[QueryScore]) -> List[str]:
    k = review.k
    latency = review.latencies()
    lines = ["", "## Per query", "",
             f"| query | results | rated | P@{k} | MRR | nDCG@{k} | latency |",
             "|---|---|---|---|---|---|---|"]
    for s in scores:
        q = s.query
        if s.low is None:
            lines.append(f"| {_md(q.query)} | failed: {_md(q.error)} | | | | | |")
            continue
        results = len(q.results) if q.kind == RESULT else "none"
        lines.append(
            f"| {_md(q.query)} | {results} | {s.rated}/{s.rated + s.unrated} | "
            f"{_range(s.low.precision, s.high.precision)} | "
            f"{_range(s.low.reciprocal_rank, s.high.reciprocal_rank)} | "
            f"{_range(s.low.ndcg, s.high.ndcg)} | {_ms(latency.get(query_key(q.query)))} |"
        )
    return lines


def _comparison_lines(before: Review, after: Review, judgments: Judgments) -> List[str]:
    k = after.k
    earlier = {query_key(q.query): q for q in before.queries}
    pairs = [(earlier[query_key(q.query)], q) for q in after.queries
             if query_key(q.query) in earlier]
    scored = [(score_query(b, judgments, k), score_query(a, judgments, k)) for b, a in pairs]
    comparable = [(b, a) for b, a in scored if b.complete and a.complete]
    server_before = (before.run.get("server") or {}).get("server_version") or "?"
    server_after = (after.run.get("server") or {}).get("server_version") or "?"
    lines = [
        "", f"## Compared with {before.name}", "",
        f"Server {server_before} → {server_after}. Queries in both runs: {len(pairs)}; "
        f"comparable, with every one of the first {k} results rated in both: "
        f"{len(comparable)}. Only comparable queries enter the scores below, so a "
        "change in what was rated cannot pass for a change in the search.",
        "",
        "| | before | after | change |",
        "|---|---|---|---|",
    ]
    for metric, label in METRICS:
        old = _mean_of((b.low for b, _ in comparable), metric)
        new = _mean_of((a.low for _, a in comparable), metric)
        change = "–" if old is None or new is None else f"{new - old:+.2f}"
        lines.append(f"| {label.format(k=k)} | {_number(old)} | {_number(new)} | {change} |")
    old_latency, new_latency = before.latencies(), after.latencies()
    both = [key for key in new_latency if key in old_latency]
    if both:
        old_median = statistics.median(old_latency[key] for key in both)
        new_median = statistics.median(new_latency[key] for key in both)
        lines.append(f"| Latency, median | {_ms(old_median)} | {_ms(new_median)} | "
                     f"{new_median - old_median:+.0f} ms |")
    lines += ["", "| query | P@{k} before → after | nDCG@{k} before → after | moved up | "
              "moved down | new (unrated) | dropped |".format(k=k),
              "|---|---|---|---|---|---|---|"]
    for (b, a), (old_query, new_query) in zip(scored, pairs):
        old_ranks = {r.track_id: r.rank for r in old_query.results[:k] if r.repeat_of is None}
        new_ranks = {r.track_id: r.rank for r in new_query.results[:k] if r.repeat_of is None}
        up = sum(1 for t, rank in new_ranks.items() if t in old_ranks and rank < old_ranks[t])
        down = sum(1 for t, rank in new_ranks.items() if t in old_ranks and rank > old_ranks[t])
        fresh = [t for t in new_ranks if t not in old_ranks]
        unrated = sum(1 for t in fresh if judgments.get(new_query.source, new_query.query, t) is None)
        dropped = sum(1 for t in old_ranks if t not in new_ranks)

        def change(metric: str) -> str:
            if b.low is None or a.low is None:
                return "failed"
            return (f"{_range(getattr(b.low, metric), getattr(b.high, metric))} → "
                    f"{_range(getattr(a.low, metric), getattr(a.high, metric))}")

        lines.append(f"| {_md(new_query.query)} | {change('precision')} | {change('ndcg')} | "
                     f"{up} | {down} | {len(fresh)} ({unrated}) | {dropped} |")
    return lines


def report_text(review: Review, judgments: Judgments, before: Optional[Review] = None) -> str:
    scores = [score_query(q, judgments, review.k) for q in review.queries]
    lines = _summary_lines(review, scores) + _per_query_lines(review, scores)
    if before is not None:
        lines += _comparison_lines(before, review, judgments)
    problems = review.problems + [f"{before.name}: {p}" for p in (before.problems if before else [])]
    if problems:
        lines += ["", "## Problems in the sheet", ""] + [f"- {_md(p)}" for p in problems]
    return "\n".join(lines) + "\n"


def _unique_stem(folder: Path, stem: str) -> str:
    candidate, number = stem, 2
    while (folder / f"{candidate}.csv").exists() or (folder / f"{candidate}.json").exists():
        candidate, number = f"{stem}-{number}", number + 1
    return candidate


def run_review(client: SearchClient, queries: Sequence[str], source: str, k: int,
               judgments: Judgments, folder: Path,
               log: Callable[[str], None] = print) -> Path:
    """Ask every query once, in order, and write the review sheet and its
    run record. Returns the sheet's path."""
    started = utc_now()
    warm_up = client.search("music", source)
    if warm_up.outcome == UNREACHABLE:
        raise ReviewError(f"Could not reach Kalinka at {client.base}: {warm_up.error}")
    if warm_up.outcome not in ANSWERED:
        log(f"The first search failed ({warm_up.error}); carrying on.")
    info = client.server_info(source)
    if (info["settings"] or {}).get("ai_search.enabled") is False:
        log(f"Smart Search is switched off for {source} on this server: expect no results.")
    answers: List[SearchAnswer] = []
    for number, query in enumerate(queries, start=1):
        answer = client.search(query, source)
        answers.append(answer)
        what = (f"{len(answer.tracks)} tracks" if answer.outcome in ANSWERED
                else f"failed: {answer.error}")
        log(f"[{number}/{len(queries)}] {query}: {what} in {answer.latency_ms / 1000:.1f} s")
    stem = _unique_stem(folder, started.strftime("review-%Y%m%d-%H%M%S"))
    sheet = folder / f"{stem}.csv"
    write_sheet(sheet, sheet_rows(answers, source, k, judgments))
    record = {
        "format": "kalinka-search-review-run",
        "version": TOOL_VERSION,
        "run": stem,
        "started": started.isoformat(),
        "finished": utc_now().isoformat(),
        "source": source,
        "k": k,
        "warm_up": warm_up.outcome,
        "server": info,
        "queries": [
            {"query": a.query, "outcome": a.outcome, "error": a.error,
             "returned": len(a.tracks), "latency_ms": round(a.latency_ms, 1),
             "track_ids": [t.track_id for t in a.tracks[:k]]}
            for a in answers
        ],
    }
    _write_atomically(folder / f"{stem}.json",
                      json.dumps(record, indent=2, ensure_ascii=False) + "\n")
    return sheet


def _run(args: argparse.Namespace) -> int:
    queries = read_queries(Path(args.queries)) if args.queries else list(EXAMPLE_QUERIES)
    folder = Path(args.out)
    folder.mkdir(parents=True, exist_ok=True)
    judgments_path = Path(args.judgments) if args.judgments else folder / JUDGMENTS_FILE
    judgments = Judgments.load(judgments_path)
    client = SearchClient(args.server, args.timeout)
    sheet = run_review(client, queries, args.source, args.k, judgments, folder,
                       log=lambda line: print(line, file=sys.stderr))
    print(f"\nWrote {sheet}. Rate the tracks in it, save it as CSV, then run:\n"
          f"  {'py' if os.name == 'nt' else 'python3'} {Path(sys.argv[0]).name} report \"{sheet}\"")
    return 0


def _report(args: argparse.Namespace) -> int:
    sheet = Path(args.sheet)
    review = load_review(sheet)
    if args.k:
        review.run["k"] = args.k
    judgments_path = Path(args.judgments) if args.judgments else sheet.parent / JUDGMENTS_FILE
    judgments = Judgments.load(judgments_path)
    before = None
    if args.compare:
        before = load_review(Path(args.compare))
        before.run["k"] = review.k
        merge_sheet(before.queries, judgments, before.name, before.problems, overwrite=False)
    count = merge_sheet(review.queries, judgments, review.name, review.problems)
    judgments.save(judgments_path)
    report = sheet.with_name(f"{sheet.stem}-report.md")
    _write_atomically(report, report_text(review, judgments, before))
    print(f"Ratings: {count.added} new, {count.changed} changed; {len(judgments)} kept in "
          f"{judgments_path.name}.")
    if review.problems:
        print(f"{len(review.problems)} problem(s) in the sheet; they are listed in the report.")
    print(f"Wrote {report}")
    return 0


def _example_queries(args: argparse.Namespace) -> int:
    print("# One query per line. Lines starting with # are skipped.")
    print("\n".join(EXAMPLE_QUERIES))
    return 0


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return value


def _one_source(text: str) -> str:
    if not text.strip() or "," in text:
        raise argparse.ArgumentTypeError("name one source, such as localfiles")
    return text.strip()


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(
        prog="smart_search_review.py",
        description="Rate Kalinka's Smart Search results in a spreadsheet and report on them.",
    )
    commands = top.add_subparsers(dest="command", required=True)

    run = commands.add_parser("run", help="ask the queries and write a sheet to rate")
    run.add_argument("--server", required=True,
                     help="Kalinka's address, such as http://kalinka.local:8000")
    run.add_argument("--queries", help="text file, one query per line (default: built-in examples)")
    run.add_argument("--source", type=_one_source, default=DEFAULT_SOURCE,
                     help=f"the source to search (default: {DEFAULT_SOURCE})")
    run.add_argument("--k", type=_positive, default=DEFAULT_K,
                     help=f"how many results per query to rate (default: {DEFAULT_K})")
    run.add_argument("--out", default=".", help="folder for the sheet (default: here)")
    run.add_argument("--judgments", help=f"ratings kept so far (default: {JUDGMENTS_FILE} in --out)")
    run.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S,
                     help=f"seconds to wait for each answer (default: {DEFAULT_TIMEOUT_S:g})")
    run.set_defaults(handler=_run)

    report = commands.add_parser("report", help="read a rated sheet and write its report")
    report.add_argument("sheet", help="the rated review-….csv")
    report.add_argument("--compare", help="an earlier review-….csv to compare with")
    report.add_argument("--judgments",
                        help=f"ratings kept so far (default: {JUDGMENTS_FILE} beside the sheet)")
    report.add_argument("--k", type=_positive, help="results per query to score (default: the run's)")
    report.set_defaults(handler=_report)

    examples = commands.add_parser("example-queries",
                                   help="print the built-in queries, to start a file of your own")
    examples.set_defaults(handler=_example_queries)
    return top


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parser().parse_args(argv)
    try:
        return args.handler(args)
    except ReviewError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
