import asyncio
import logging

from app import slow_requests
from app.slow_requests import SlowRequests


def run(path, monkeypatch, caplog, threshold):
    monkeypatch.setattr(slow_requests, "THRESHOLD", threshold)

    async def app(scope, receive, send):
        await asyncio.sleep(0.01)

    with caplog.at_level(logging.WARNING, logger=slow_requests.log.name):
        asyncio.run(SlowRequests(app)({"type": "http", "method": "GET", "path": path,
                                       "query_string": b"secret=1"}, None, None))
    return [r.getMessage() for r in caplog.records]


def test_a_slow_request_is_logged_with_its_path_and_no_query(monkeypatch, caplog):
    lines = run("/api/admin/leagues", monkeypatch, caplog, 0.0)
    assert len(lines) == 1 and "GET /api/admin/leagues took" in lines[0] and "secret" not in lines[0]


def test_a_fast_request_is_not_logged(monkeypatch, caplog):
    assert run("/api/health", monkeypatch, caplog, 5.0) == []
