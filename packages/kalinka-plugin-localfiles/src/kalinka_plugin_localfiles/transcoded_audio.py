"""Fragments of a track, decoded by the server's transcoder for the embedder.

Only the server process holds the connection to the transcoder, and the
embedder runs in one of its own, so it asks for each fragment over a pair of
queues: :class:`FragmentServer` answers in the server process what
:class:`FragmentClient` asks in the worker. One fragment at a time, which takes
one of the transcoder's places and leaves the rest to playback.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import multiprocessing
import struct
import threading
from typing import TYPE_CHECKING, Callable, Optional

import requests
from kalinka_plugin_sdk.transcoder import (
    FLAC,
    WAV,
    TranscodedAudio,
    TranscodeOutput,
    Transcoder,
    TranscodeRefused,
    TranscoderUnavailable,
    TranscodeSource,
)

from .cue_audio import CueSegment
from .ipc import RequestChannel, reply
from .storage import StorageResolver, media_type_of

if TYPE_CHECKING:
    import numpy as np

logger = logging.getLogger(__name__.split(".")[-1])

# A share may have to wake up first. The worker waits longer, so that a slow
# answer is an answer and not a silence.
_ANSWER_TIMEOUT_S = 40.0
_ASK_TIMEOUT_S = 45.0
_READ_TIMEOUT_S = 30.0
_STOP_TIMEOUT_S = 5.0


class FragmentsUnavailable(Exception):
    """No transcoder can take the request now; another time it may."""


class FragmentsUnsupported(Exception):
    """The transcoder can never decode this track."""


def takes_disc_image(path: str) -> bool:
    """Whether the transcoder can take one track out of this disc image. A raw
    one has no header to tell it what the bytes are."""
    return media_type_of(path) in (FLAC, WAV)


def _source(resolver: StorageResolver, request: dict) -> TranscodeSource:
    path = request["path"]
    storage = resolver.for_path(path)
    local = storage.local_path(path)
    shared = None if local is not None else storage.smb_url(path)
    if local is None and shared is None:
        raise TranscodeRefused(
            "unsupported", "the transcoder cannot reach this storage"
        )
    return TranscodeSource(
        shared.url if shared else f"file://{local}",
        media_type_of(path) or "application/octet-stream",
        request["start_ms"],
        request["length_ms"],
        frame_range=request["frame_range"],
        account=shared.account if shared else None,
        approximate_start=True,
    )


def _download(url: str) -> bytes:
    with requests.Session() as session:
        # A proxy cannot reach an address of this machine.
        session.trust_env = False
        response = session.get(url, timeout=_READ_TIMEOUT_S)
        response.raise_for_status()
        return response.content


class FragmentServer:
    """@brief The answering side, in the process that has the transcoder.

    @param resolver Called for every request, so that a changed share login
        holds from the next fragment.
    """

    def __init__(
        self,
        transcoder: Transcoder,
        resolver: Callable[[], StorageResolver],
        request_queue: multiprocessing.Queue,
        reply_queue: multiprocessing.Queue,
    ):
        self._transcoder = transcoder
        self._resolver = resolver
        self._requests = request_queue
        self._replies = reply_queue
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        """Answer from now on, on the running loop."""
        self._loop = asyncio.get_running_loop()
        self._thread = threading.Thread(
            target=self._serve, name="embedder-fragments", daemon=True
        )
        self._thread.start()

    async def stop(self) -> None:
        """@note Only once the asking process is gone: nobody answers after."""
        if self._thread is not None:
            self._requests.put(None)
            # Bounded: a worker killed as it wrote can leave the queue stuck.
            await asyncio.to_thread(self._thread.join, _STOP_TIMEOUT_S)
            self._thread = None
        # Joining would wait forever: for a fragment nobody took, or for a lock
        # the killed worker held.
        for q in (self._requests, self._replies):
            q.cancel_join_thread()

    def _serve(self) -> None:
        while (request := self._requests.get()) is not None:
            answer = asyncio.run_coroutine_threadsafe(self._answer(request), self._loop)
            reply(self._replies, request, answer.result())

    async def _answer(self, request: dict) -> dict:
        path = request.get("path")
        if path is None or not self._transcoder.available:
            return {"available": self._transcoder.available}
        try:
            async with asyncio.timeout(_ANSWER_TIMEOUT_S):
                return {"wav": await self._fragment(request)}
        except TranscodeRefused as e:
            return {"refused": e.reason, "detail": str(e)}
        except (TranscoderUnavailable, TimeoutError) as e:
            logger.debug("No fragment of %s: %s", path, e)
            if self._transcoder.available:
                # There, but not done with this track in time: put off instead,
                # a few such tracks would hold up all the others for good.
                return {"refused": "unreadable", "detail": "It took too long to open"}
            return {"available": False}
        except (OSError, requests.RequestException) as e:
            return {"refused": "unreadable", "detail": type(e).__name__}
        except Exception as e:  # noqa: BLE001 - the worker has to hear something
            logger.warning("No fragment of %s: %s", path, type(e).__name__)
            return {"available": False}

    async def _fragment(self, request: dict) -> bytes:
        source = _source(self._resolver(), request)
        output = TranscodeOutput(
            WAV,
            sample_rate_hz=request["sample_rate"],
            channels=1,
            # The most it offers, for the embedder to quantise its own way.
            bits_per_sample=32,
        )
        audio: TranscodedAudio = await self._transcoder.open(source, output)
        async with contextlib.aclosing(audio):
            return await asyncio.to_thread(_download, audio.url)


class FragmentClient:
    """@brief The asking side, in the embedder.

    @note Blocks for as long as the transcoder takes, so not for an event loop.
    """

    def __init__(
        self,
        request_queue: multiprocessing.Queue,
        reply_queue: multiprocessing.Queue,
        timeout: float = _ASK_TIMEOUT_S,
    ):
        self._channel = RequestChannel(request_queue, reply_queue, timeout)

    @property
    def available(self) -> bool:
        return bool((self._channel.ask({}) or {}).get("available"))

    def read(
        self,
        path: str,
        segment: Optional[CueSegment],
        start_s: float,
        length_s: float,
        sample_rate: int,
    ) -> "np.ndarray":
        """One mono stretch of a track as float32 samples, fewer than asked for
        when the track ends first.

        @param segment The track's part of the file, when that is a disc image;
            ``start_s`` counts from its first frame.
        @raise FragmentsUnavailable when there is no transcoder to ask, or it
            is busy.
        @raise FragmentsUnsupported when it can never decode the track.
        @raise OSError when the track could not be read.
        """
        answer = self._channel.ask(
            {
                "path": path,
                "start_ms": round(start_s * 1000),
                "length_ms": round(length_s * 1000),
                "sample_rate": sample_rate,
                "frame_range": segment
                and (segment.start, segment.end, segment.rate),
            }
        )
        wav = (answer or {}).get("wav")
        if wav is not None:
            return wav_samples(wav)
        reason = (answer or {}).get("refused")
        detail = (answer or {}).get("detail", "")
        if reason == "unsupported":
            raise FragmentsUnsupported(detail)
        if reason == "unreadable":
            raise OSError(detail)
        raise FragmentsUnavailable(detail or "the transcoder is not there")


def wav_samples(wav: bytes) -> "np.ndarray":
    """The samples of a 32-bit integer WAV, whose stated length may be missing
    when it was written as a stream."""
    import numpy as np

    at = 12
    while wav[at : at + 4] != b"data":
        if at + 8 > len(wav):
            raise OSError("The transcoder's WAV has no samples in it")
        at += 8 + struct.unpack_from("<I", wav, at + 4)[0]
    stated = struct.unpack_from("<I", wav, at + 4)[0]
    body = wav[at + 8 : at + 8 + stated]
    samples = np.frombuffer(body, dtype="<i4", count=len(body) // 4)
    return samples.astype(np.float32) / np.float32(2**31)
