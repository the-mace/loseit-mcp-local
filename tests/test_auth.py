"""App-API login and token refresh (no network)."""
import json
import stat
from urllib.parse import parse_qs

import httpx
import pytest

import auth


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def _ok(access: str, refresh: str = "rt-1"):
    def handler(request: httpx.Request) -> httpx.Response:
        handler.forms.append(parse_qs(request.content.decode()))
        handler.headers.append(request.headers)
        return httpx.Response(
            200,
            json={"access_token": access, "refresh_token": refresh, "token_type": "bearer", "expires_in": 1209600},
        )

    handler.forms, handler.headers = [], []
    return handler


def test_password_login_saves_tokens_private(tmp_path):
    handler = _ok("at-1")
    tokens_path = tmp_path / "tokens.json"

    auth.password_login("me@example.com", "pw", tokens_path, client=_client(handler))

    assert handler.forms[0] == {"grant_type": ["password"], "username": ["me@example.com"], "password": ["pw"]}
    assert handler.headers[0]["x-loseit-device"]
    tokens = json.loads(tokens_path.read_text())
    assert tokens["access_token"] == "at-1" and tokens["refresh_token"] == "rt-1"
    assert "pw" not in tokens_path.read_text()
    assert stat.S_IMODE(tokens_path.stat().st_mode) == 0o600


def test_relogin_keeps_device_id(tmp_path):
    tokens_path = tmp_path / "tokens.json"
    auth.save_tokens({"device_id": "DEV-1", "username": "me@example.com", "access_token": "a", "refresh_token": "r"}, tokens_path)
    handler = _ok("at-2")

    auth.password_login("me@example.com", "pw", tokens_path, client=_client(handler))

    assert handler.headers[0]["x-loseit-device"] == "DEV-1"
    assert json.loads(tokens_path.read_text())["device_id"] == "DEV-1"


def test_refresh_sends_both_tokens_and_saves_new_access_token(tmp_path):
    tokens_path = tmp_path / "tokens.json"
    auth.save_tokens({"device_id": "DEV-1", "username": "u", "access_token": "at-old", "refresh_token": "rt-1"}, tokens_path)
    handler = _ok("at-new")

    assert auth.refresh_session(tokens_path, client=_client(handler)) is True

    assert handler.forms[0] == {"grant_type": ["refresh_token"], "refresh_token": ["rt-1"], "access_token": ["at-old"]}
    assert json.loads(tokens_path.read_text())["access_token"] == "at-new"


def test_refresh_stores_rotated_refresh_token(tmp_path):
    tokens_path = tmp_path / "tokens.json"
    auth.save_tokens({"device_id": "D", "username": "u", "access_token": "a", "refresh_token": "rt-1"}, tokens_path)

    auth.refresh_session(tokens_path, client=_client(_ok("a2", refresh="rt-2")))

    assert json.loads(tokens_path.read_text())["refresh_token"] == "rt-2"


def test_refresh_without_tokens_is_a_noop(tmp_path):
    def handler(request):
        raise AssertionError("no request expected")

    assert auth.refresh_session(tmp_path / "tokens.json", client=_client(handler)) is False


def test_rejected_refresh_raises_and_keeps_saved_tokens(tmp_path):
    tokens_path = tmp_path / "tokens.json"
    saved = {"device_id": "D", "username": "u", "access_token": "a", "refresh_token": "r"}
    auth.save_tokens(saved, tokens_path)

    def handler(request):
        return httpx.Response(400, json={"error": "invalid_grant", "error_description": "expired"})

    with pytest.raises(auth.AuthError, match="HTTP 400: expired"):
        auth.refresh_session(tokens_path, client=_client(handler))
    assert json.loads(tokens_path.read_text()) == saved

