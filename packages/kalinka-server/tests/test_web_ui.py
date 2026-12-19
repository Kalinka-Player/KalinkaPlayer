"""WebUiStaticFiles: install-page fallback vs. serving an installed bundle."""

from __future__ import annotations

import httpx
import pytest
from starlette.exceptions import HTTPException
from starlette.responses import FileResponse, HTMLResponse

from kalinka_server.web_ui import WebUiStaticFiles


def _scope(method: str, path: str) -> dict:
    return {"type": "http", "method": method, "headers": [], "path": path}


async def _get(
    directory, *, sub_path: str = "", url_path: str = "/", method: str = "GET"
):
    sf = WebUiStaticFiles(directory=str(directory), html=True, check_dir=False)
    return await sf.get_response(sub_path, _scope(method, url_path))


async def test_absent_bundle_serves_install_page(tmp_path):
    resp = await _get(tmp_path / "missing")
    assert isinstance(resp, HTMLResponse)
    assert resp.status_code == 200
    assert b"Web player not installed" in resp.body
    assert resp.headers["cache-control"] == "no-cache"


async def test_absent_bundle_head_has_empty_body(tmp_path):
    resp = await _get(tmp_path / "missing", method="HEAD")
    assert not isinstance(resp, HTMLResponse)
    assert resp.status_code == 200
    assert resp.body == b""
    assert resp.headers["cache-control"] == "no-cache"


async def test_installed_bundle_serves_index(tmp_path):
    (tmp_path / "index.html").write_text("<h1>real bundle</h1>")
    resp = await _get(tmp_path)
    # A real file response — the install page must not shadow the bundle.
    assert isinstance(resp, FileResponse)
    assert resp.status_code == 200


async def test_installed_bundle_missing_asset_is_404(tmp_path):
    (tmp_path / "index.html").write_text("<h1>real bundle</h1>")
    with pytest.raises(HTTPException) as exc_info:
        await _get(tmp_path, sub_path="missing.js", url_path="/missing.js")
    assert exc_info.value.status_code == 404


@pytest.mark.parametrize(
    "path", ["", "flutter_bootstrap.js", "main.dart.js", "canvaskit/canvaskit.wasm"]
)
async def test_bundle_revalidates_across_upgrade(tmp_path, path):
    asset = tmp_path / (path or "index.html")
    asset.parent.mkdir(exist_ok=True)
    asset.write_bytes(b"old")
    files = WebUiStaticFiles(directory=str(tmp_path), html=True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=files), base_url="http://testserver"
    ) as client:
        first = await client.get("/" + path)
        assert first.content == b"old"
        assert first.headers["cache-control"] == "no-cache"
        validators = {"If-None-Match": first.headers["etag"]}
        unchanged = await client.get("/" + path, headers=validators)
        assert unchanged.status_code == 304
        assert unchanged.headers["cache-control"] == "no-cache"

        asset.write_bytes(b"upgraded")
        updated = await client.get("/" + path, headers=validators)
        assert updated.status_code == 200
        assert updated.content == b"upgraded"
        assert updated.headers["etag"] != first.headers["etag"]
        assert updated.headers["cache-control"] == "no-cache"
