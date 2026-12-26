"""A server's HTTP API, as a client on the network calls it."""

from __future__ import annotations

from typing import Any

import httpx

_HTTP_TIMEOUT_S = 60.0


class ServerApi:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url
        self._http = httpx.Client(base_url=base_url, timeout=_HTTP_TIMEOUT_S)

    def alive(self) -> bool:
        try:
            return self._http.get("/server/version").status_code == 200
        except httpx.HTTPError:
            return False

    def get(self, path: str, **params: Any) -> Any:
        response = self._http.get(path, params=params)
        response.raise_for_status()
        return response.json()

    def put(self, path: str, **kwargs: Any) -> Any:
        response = self._http.put(path, **kwargs)
        response.raise_for_status()
        return response.json()

    def post(self, path: str, **kwargs: Any) -> Any:
        response = self._http.post(path, **kwargs)
        response.raise_for_status()
        return response.json()

    def raw(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        return self._http.request(method, url, **kwargs)

    def indexer_status(self) -> dict[str, Any]:
        return self.get("/indexer/status").get("localfiles", {})
