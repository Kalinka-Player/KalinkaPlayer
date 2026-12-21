"""How a source that cannot serve a request right now is answered.

Registered for the whole app, so that a route has to say nothing for a busy
library to come back as a 503 worth retrying rather than as a server error.
"""

from __future__ import annotations

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.exception_handlers import http_exception_handler

from kalinka_plugin_sdk.inputmodule import SourceUnavailableError

from .module_timeout import CallBudgetExceeded

#: What a route with a catch-all of its own has to let through first.
SOURCE_UNAVAILABLE = (SourceUnavailableError, CallBudgetExceeded)


def source_unavailable(error: Exception) -> HTTPException:
    """The answer for one of :data:`SOURCE_UNAVAILABLE`."""
    detail = (
        "This is taking too long. Try again in a moment."
        if isinstance(error, CallBudgetExceeded)
        else str(error)
    )
    return HTTPException(status_code=503, detail=detail, headers={"Retry-After": "2"})


def register_source_errors(app: FastAPI) -> None:
    async def answer(request: Request, error: Exception) -> Response:
        return await http_exception_handler(request, source_unavailable(error))

    for kind in SOURCE_UNAVAILABLE:
        app.add_exception_handler(kind, answer)
