import logging

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from backend_common import request_timing
from backend_common.request_timing import RequestTimingMiddleware


def _app(monkeypatch, slow_ms: str, header: str) -> TestClient:
    monkeypatch.setenv("SLOW_REQUEST_MS", slow_ms)
    monkeypatch.setenv("REQUEST_TIMING_HEADER", header)
    engine = create_engine("sqlite://")
    app = FastAPI()

    @app.get("/items/{item_id}")
    def item(item_id: int):
        with engine.connect() as conn:
            conn.execute(text("select 1"))
            conn.execute(text("select 2"))
        return {"id": item_id}

    app.add_middleware(RequestTimingMiddleware, service_name="demo")
    return TestClient(app)


def test_header_counts_sql(monkeypatch):
    response = _app(monkeypatch, "0", "1").get("/items/5")
    assert response.status_code == 200
    assert 'desc="2 sql"' in response.headers["server-timing"]


def test_header_off_by_default(monkeypatch):
    assert "server-timing" not in _app(monkeypatch, "0", "").get("/items/5").headers


def test_slow_request_logged_with_route_template(monkeypatch, caplog):
    client = _app(monkeypatch, "1", "")
    monkeypatch.setattr(request_timing.time, "perf_counter", iter(range(0, 10_000, 5)).__next__)
    with caplog.at_level(logging.WARNING, logger="request_timing"):
        client.get("/items/5")
    line = next(r.getMessage() for r in caplog.records if r.name == "request_timing")
    assert "path=/items/{item_id}" in line and "service=demo" in line and "sql_count=2" in line
