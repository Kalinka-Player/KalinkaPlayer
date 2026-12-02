"""SDK 3.26: fetching a file a plugin needs, such as a model or an index."""

from __future__ import annotations

import contextlib
import logging
import os
import urllib.request
from typing import Optional

logger = logging.getLogger(__name__)

_CHUNK = 1 << 20


def download_file(
    url: str,
    dest: str,
    *,
    timeout_s: float = 30.0,
    max_bytes: Optional[int] = None,
) -> bool:
    """Fetches ``url`` to ``dest``; True once it is there whole.

    Blocking, so call it from an executor. Only a complete body replaces
    ``dest``, through ``dest + ".part"``. Returns False, with the reason
    logged, when the address fails or answers with an error, when the
    connection sends nothing for ``timeout_s``, when the body ends short of
    its Content-Length, or when it runs over ``max_bytes``.
    """
    tmp = dest + ".part"
    limit = float("inf") if max_bytes is None else max_bytes
    try:
        os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
        logger.info("downloading %s", url)
        with (
            urllib.request.urlopen(url, timeout=timeout_s) as response,
            open(tmp, "wb") as out,
        ):
            announced = response.headers.get("Content-Length")
            expected = None if announced is None else int(announced)
            if expected is not None and expected > limit:
                raise ValueError(f"{expected} bytes announced, over {max_bytes}")
            received = 0
            while chunk := response.read(_CHUNK):
                received += len(chunk)
                if received > limit:
                    raise ValueError(f"the body runs over {max_bytes} bytes")
                out.write(chunk)
            if expected is not None and received < expected:
                raise ValueError(f"the body ended at {received} of {expected} bytes")
            # A power cut after the rename must not leave a short dest.
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, dest)
        return True
    except Exception as e:
        logger.warning("download failed (%s): %s", url, e)
        with contextlib.suppress(OSError):
            os.remove(tmp)
        return False
