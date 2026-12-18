import httpx
import pytest
from fastapi.testclient import TestClient

from app import supabase_client
from app.supabase_client import RetryingTransport


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(supabase_client.time, "sleep", lambda _: None)


def transport_with(monkeypatch, failures: int):
    """A RetryingTransport whose underlying connection drops `failures` times, then answers 200."""
    calls = {"n": 0}

    def fake(self, request):
        calls["n"] += 1
        if calls["n"] <= failures:
            raise httpx.RemoteProtocolError("Server disconnected")
        return httpx.Response(200, request=request, json={"ok": True})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", fake)
    return httpx.Client(transport=RetryingTransport()), calls


def test_a_dropped_get_is_retried(monkeypatch):
    client, calls = transport_with(monkeypatch, failures=1)
    assert client.get("https://x.test/auth/v1/admin/users/1").status_code == 200
    assert calls["n"] == 2


def test_a_persistently_failing_get_gives_up_after_three_attempts(monkeypatch):
    client, calls = transport_with(monkeypatch, failures=99)
    with pytest.raises(httpx.RemoteProtocolError):
        client.get("https://x.test/rest/v1/invoices")
    assert calls["n"] == 3


def test_a_post_is_never_replayed(monkeypatch):
    client, calls = transport_with(monkeypatch, failures=1)
    with pytest.raises(httpx.RemoteProtocolError):
        client.post("https://x.test/rest/v1/rpc/create_invoice", json={})
    assert calls["n"] == 1


def test_a_dropped_upstream_connection_is_a_503_not_a_500():
    from app.main import app

    @app.get("/_boom", include_in_schema=False)
    def boom():
        raise httpx.RemoteProtocolError("Server disconnected")

    r = TestClient(app, raise_server_exceptions=False).get("/_boom")
    assert r.status_code == 503 and r.json() == {"detail": "Upstream service unavailable, retry"}


def test_every_response_reports_server_timing():
    from app.main import app

    r = TestClient(app).get("/healthz")
    assert r.status_code == 200 and r.headers["Server-Timing"].startswith("total;dur=")


def test_big_responses_are_gzipped():
    from app.main import app

    @app.get("/_big", include_in_schema=False)
    def big():
        return ["x" * 50] * 200

    r = TestClient(app).get("/_big", headers={"Accept-Encoding": "gzip"})
    assert r.headers["content-encoding"] == "gzip" and len(r.json()) == 200


def test_outbound_calls_are_tallied_per_request(monkeypatch):
    client, _ = transport_with(monkeypatch, failures=0)
    stats = {"calls": 0, "seconds": 0.0}
    token = supabase_client.CALL_STATS.set(stats)
    try:
        client.get("https://x.test/a")
        client.get("https://x.test/b")
    finally:
        supabase_client.CALL_STATS.reset(token)
    assert stats["calls"] == 2 and stats["seconds"] >= 0
