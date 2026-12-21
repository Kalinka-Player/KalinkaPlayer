"""A source that cannot answer right now is a 503 from any route."""

import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from kalinka_plugin_sdk.datamodel import EntityId
from kalinka_plugin_sdk.inputmodule import InputModule, SourceUnavailableError

from kalinka_server.browse_route import register_browse_routes
from kalinka_server.module_timeout import TimeLimitedInputModule
from kalinka_server.source_errors import register_source_errors


class _Busy(InputModule):
    async def browse(self, *args, **kwargs):
        raise SourceUnavailableError("The library is busy")


class _Slow(InputModule):
    async def browse(self, *args, **kwargs):
        await asyncio.sleep(30)


@pytest.mark.parametrize("path", ["/any", "/browse/kalinka:testsource:catalog:albums"])
@pytest.mark.parametrize(
    "module, reason",
    [
        (_Busy(), "The library is busy"),
        (_Slow(), "This is taking too long. Try again in a moment."),
    ],
)
def test_a_busy_or_slow_source_is_worth_retrying(path, module, reason):
    source = TimeLimitedInputModule(module, "testsource", timeout_s=0.05)
    app = FastAPI()
    register_source_errors(app)
    register_browse_routes(app, lambda _: source, EntityId.from_string, lambda o, l: None)

    @app.get("/any")
    async def any_route():
        return await source.browse(None)

    r = TestClient(app, raise_server_exceptions=False).get(path)

    assert r.status_code == 503
    assert r.json() == {"detail": reason}
    assert r.headers["Retry-After"] == "2"


def test_a_modules_own_failure_is_still_a_server_error():
    app = FastAPI()
    register_source_errors(app)

    @app.get("/any")
    async def any_route():
        raise TimeoutError("some other timeout")

    r = TestClient(app, raise_server_exceptions=False).get("/any")
    assert r.status_code == 500
