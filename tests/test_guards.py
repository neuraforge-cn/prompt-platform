import httpx
import pytest

from app.collection import _read_limited, resolve_public_ip, validate_source_url
from app.identity import verify_viewer


def test_private_and_local_source_hosts_are_rejected():
    with pytest.raises(ValueError):
        resolve_public_ip("127.0.0.1")
    with pytest.raises(ValueError):
        resolve_public_ip("10.0.0.8")
    with pytest.raises(ValueError):
        validate_source_url("https://localhost/prompts.csv")
    with pytest.raises(ValueError):
        validate_source_url("https://example.com:8443/prompts.csv")


def test_download_stops_when_body_exceeds_limit():
    response = httpx.Response(200, content=b"abcdef")
    with pytest.raises(RuntimeError):
        _read_limited(response, 3)
    assert _read_limited(httpx.Response(200, content=b"abc"), 3) == b"abc"


def test_published_requests_need_a_verified_viewer(monkeypatch):
    monkeypatch.setenv("CURSOR_APP_ID", "app_test")
    monkeypatch.setenv("CURSOR_APP_IDENTITY_ISSUER", "https://issuer.example/identity")
    assert verify_viewer({}) is None
    assert verify_viewer({"x-cursor-identity": "not-a-token"}) is None
    monkeypatch.delenv("CURSOR_APP_ID")
    assert verify_viewer({})["local"] is True
