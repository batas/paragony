from __future__ import annotations

import time
from pathlib import Path

from fastapi.testclient import TestClient

from app.auth import (
    make_magic_token,
    make_session_cookie,
    verify_magic_token,
    verify_session_cookie,
)
from app.config import Settings
from app.main import create_app
from app.providers.base import (
    expires_at_from_response,
    extract_redirect_code,
    generate_pkce,
)
from app.providers.biedronka import BiedronkaProvider
from app.providers.lidl import LidlProvider
from app.store import Session, Store


def make_settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path,
        app_password="tajne-haslo",
        authentik_only=False,
        public_url="http://testserver",
        cookie_secure="0",
        telegram_bot_token="",
        telegram_allowed_chat_ids=(),
        novnc_dir=str(tmp_path / "missing-novnc"),
    )


def test_auth_tokens_roundtrip():
    secret = "sekret"
    cookie = make_session_cookie(secret, 60)
    assert verify_session_cookie(secret, cookie)
    assert not verify_session_cookie("inny", cookie)
    magic = make_magic_token(secret, "12345")
    assert verify_magic_token(secret, magic) == "12345"
    assert verify_magic_token(secret, magic + "x") is None
    assert not verify_session_cookie(secret, magic)


def test_provider_redirect_extraction():
    lidl = LidlProvider()
    assert lidl.extract_code("com.lidlplus.app://callback?code=abc&state=xyz") == "abc"
    assert lidl.extract_code("https://example.com/?code=abc") is None
    biedronka = BiedronkaProvider()
    assert biedronka.extract_code("app://cma20.biedronka.pl?code=qwe") == "qwe"
    assert biedronka.extract_code("app://cma20.biedronka.pl/?code=zxc") == "zxc"
    assert biedronka.extract_code("app://other?code=no") is None


def test_pkce_and_expiry():
    verifier, challenge = generate_pkce()
    assert len(verifier) >= 43
    assert "=" not in challenge
    now = time.time()
    assert abs(expires_at_from_response({"expires_in": 100}, None) - (now + 100)) < 2
    from app.providers.base import jwt_claims

    exp = int(now) + 500
    assert jwt_claims("a.eyJleHAiOjUwMH0.c") == {"exp": 500}
    assert expires_at_from_response({"expires_in": 200}, None) < now + 205


def test_store_roundtrip(tmp_path: Path):
    store = Store(tmp_path / "db.sqlite3")
    store.upsert(Session(provider="lidl", tokens={"access_token": "x"}, profile={"label": "a"}))
    got = store.get("lidl")
    assert got is not None and got.tokens["access_token"] == "x"
    assert store.delete("lidl")
    assert store.get("lidl") is None


def test_web_auth_and_status(tmp_path: Path):
    settings = make_settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        response = client.get("/", follow_redirects=False)
        assert response.status_code == 303 and response.headers["location"] == "/login"
        assert client.get("/api/status").status_code == 401

        bad = client.post("/login", data={"password": "zle"}, follow_redirects=False)
        assert bad.status_code == 303 and bad.headers["location"] == "/login?error=1"

        good = client.post("/login", data={"password": "tajne-haslo"}, follow_redirects=False)
        assert good.status_code == 303 and good.headers["location"] == "/"
        assert "paragony_auth" in client.cookies

        status = client.get("/api/status").json()
        assert [item["key"] for item in status["providers"]] == ["lidl", "biedronka"]
        assert all(item["status"] == "none" for item in status["providers"])
        assert client.get("/").status_code == 200
        assert client.post("/api/unknown/login").status_code == 404

        assert client.post("/api/lidl/check").json()["ok"] is False
        assert client.post("/api/lidl/logout").json()["deleted"] is False

    app2 = create_app(make_settings(tmp_path))
    with TestClient(app2) as client:
        token = make_magic_token(settings.secret_key, "999")
        response = client.get(f"/auth/telegram?token={token}", follow_redirects=False)
        assert response.status_code == 303 and response.headers["location"] == "/"
        assert client.get("/api/status").status_code == 200
        bad = client.get("/auth/telegram?token=zly", follow_redirects=False)
        assert bad.status_code == 401


def test_websocket_requires_cookie(tmp_path: Path):
    settings = make_settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        from starlette.websockets import WebSocketDisconnect

        with client.websocket_connect("/ws/vnc") as ws:
            try:
                ws.receive_bytes()
                raise AssertionError("should have been closed")
            except WebSocketDisconnect as exc:
                assert exc.code == 4401


def test_authentik_only_requires_forward_auth_header(tmp_path: Path):
    settings = make_settings(tmp_path)
    settings.authentik_only = True
    app = create_app(settings)
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/", follow_redirects=False).status_code == 303
        assert client.get("/api/status").status_code == 401
        assert client.get("/", headers={"X-Authentik-Username": "mateusz"}).status_code == 200
        assert client.get("/api/status", headers={"X-Authentik-Username": "mateusz"}).status_code == 200


def test_telegram_commands(tmp_path: Path):
    import asyncio

    from app.telegram import TelegramBot

    class FakeManager:
        providers = {"lidl": object(), "biedronka": object()}

        def __init__(self) -> None:
            self.calls = []

        def status_text(self) -> str:
            return "Status sesji:\n• Lidl Plus: połączono"

        async def start_login(self, key: str) -> dict:
            self.calls.append(("login", key))
            return {"title": key}

        async def logout(self, key: str) -> bool:
            self.calls.append(("logout", key))
            return True

        async def check_session(self, key: str) -> dict:
            self.calls.append(("check", key))
            return {"ok": True, "message": "Sesja aktywna."}

        def cancel_login(self) -> bool:
            return True

    settings = make_settings(tmp_path)
    settings.telegram_bot_token = "token"
    settings.telegram_allowed_chat_ids = ("42",)
    manager = FakeManager()
    bot = TelegramBot(settings, manager)
    sent = []

    async def fake_send(chat_id: str, text: str) -> bool:
        sent.append((chat_id, text))
        return True

    bot._send = fake_send  # type: ignore[method-assign]

    def update(chat_id: int, text: str) -> dict:
        return {"message": {"chat": {"id": chat_id}, "text": text}}

    async def run():
        await bot._handle_update(update(7, "/status"))
        assert sent == []
        await bot._handle_update(update(42, "/status"))
        assert "Lidl Plus" in sent[-1][1]
        await bot._handle_update(update(42, "/login lidl"))
        assert manager.calls[-1] == ("login", "lidl")
        assert "/auth/telegram?token=" in sent[-1][1]
        await bot._handle_update(update(42, "/sprawdz biedronka"))
        assert manager.calls[-1] == ("check", "biedronka")
        await bot._handle_update(update(42, "/wyloguj lidl"))
        assert manager.calls[-1] == ("logout", "lidl")
        total = len(sent)
        await bot._handle_update(update(42, "/login kaufland"))
        assert "Nieznany sklep" in sent[-1][1]
        assert len(sent) == total + 1

    asyncio.run(run())


def test_login_input_validation_and_queue(tmp_path: Path):
    import asyncio

    import pytest

    from app.manager import LoginInputError, SessionManager

    settings = make_settings(tmp_path)
    store = Store(tmp_path / "db.sqlite3")
    manager = SessionManager(settings, store, [LidlProvider(settings.country), BiedronkaProvider()])
    manager.login = {
        "provider": "lidl",
        "status": "running",
        "step": "identifier",
        "fields": ["identifier"],
    }
    manager._login_queue = asyncio.Queue()

    async def run():
        state = await manager.submit_login_input("lidl", {"identifier": "  jan@example.com  "})
        assert state["step"] == "working"
        assert state["fields"] == []
        assert await manager._login_queue.get() == {"identifier": "jan@example.com"}
        with pytest.raises(LoginInputError):
            await manager.submit_login_input("lidl", {"identifier": "again@example.com"})
        with pytest.raises(LoginInputError):
            await manager.submit_login_input("biedronka", {"phone": "600700800"})

    asyncio.run(run())
