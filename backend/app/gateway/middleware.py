"""Request-id correlation wrapping the whole ASGI stack.

The wrapper sits outside Starlette's ServerErrorMiddleware so that even
unhandled-exception (500) responses carry X-Request-ID and their log records
keep the correlation id.
"""

from __future__ import annotations

from fastapi import FastAPI
from starlette.types import Message, Receive, Scope, Send

from app.core.request_context import (
    REQUEST_ID_HEADER,
    clear_request_id,
    new_request_id,
    set_request_id,
)


class CorrelatedFastAPI(FastAPI):
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await super().__call__(scope, receive, send)
            return
        request_id = new_request_id()
        set_request_id(request_id)

        async def send_with_request_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers.append((REQUEST_ID_HEADER.lower().encode(), request_id.encode()))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await super().__call__(scope, receive, send_with_request_id)
        finally:
            clear_request_id()
