"""Log any request the server took over a second to answer.

The access log records that a request finished, not how long it took, so a
slow page could only be guessed at from the outside. Query strings are never
logged.
"""
import logging
import time

log = logging.getLogger(__name__)
THRESHOLD = 1.0


class SlowRequests:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        started = time.monotonic()
        try:
            await self.app(scope, receive, send)
        finally:
            took = time.monotonic() - started
            if took >= THRESHOLD:
                log.warning("slow request %s %s took %.1fs", scope.get("method"), scope.get("path"), took)
