"""FastAPI application: web panel, auth, JSON API and noVNC websocket proxy."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from .auth import COOKIE_NAME, make_session_cookie, magic_url, password_matches, verify_magic_token, verify_session_cookie
from .config import Settings
from .manager import LoginBusy, LoginInputError, SessionManager
from .providers.biedronka import BiedronkaProvider
from .providers.lidl import LidlProvider
from .receipts import ReceiptService
from .store import Store
from .telegram import TelegramBot

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)


def _error_page(title: str, message: str) -> HTMLResponse:
    return HTMLResponse(
        f"""<!doctype html><html lang="pl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title>
<style>body{{font-family:system-ui,sans-serif;display:grid;place-items:center;min-height:100vh;margin:0;
background:#0f172a;color:#e2e8f0}}main{{max-width:32rem;padding:2rem;text-align:center}}
a{{color:#7dd3fc}}</style></head><body><main><h1>{title}</h1><p>{message}</p>
<p><a href="/login">Przejdź do logowania</a></p></main></body></html>""",
        status_code=401,
    )


def create_app(settings_obj: Settings | None = None) -> FastAPI:
    settings = settings_obj or Settings()
    store = Store(settings.data_dir / "paragony.sqlite3")
    manager = SessionManager(
        settings,
        store,
        [LidlProvider(settings.country), BiedronkaProvider()],
    )
    receipts = ReceiptService(settings, store, manager)
    bot = TelegramBot(settings, manager, receipts)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await manager.start()
        await receipts.start()
        await bot.start()
        logger.info(
            "Paragony started (data_dir=%s, telegram=%s, public_url=%s)",
            settings.data_dir,
            "on" if bot.enabled else "off",
            settings.public_url,
        )
        try:
            yield
        finally:
            await bot.stop()
            await receipts.stop()
            await manager.stop()

    app = FastAPI(title="Paragony — sesje", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.settings = settings
    app.state.store = store
    app.state.manager = manager
    app.state.receipts = receipts
    app.state.bot = bot

    def is_authed(request: Request) -> bool:
        if settings.authentik_only:
            return bool(request.headers.get("x-authentik-username"))
        return verify_session_cookie(settings.secret_key, request.cookies.get(COOKIE_NAME))

    def set_auth_cookie(response: Response, request: Request) -> None:
        ttl = settings.session_ttl_days * 24 * 3600
        response.set_cookie(
            key=COOKIE_NAME,
            value=make_session_cookie(settings.secret_key, ttl),
            max_age=ttl,
            httponly=True,
            samesite="lax",
            secure=settings.cookie_secure_for(request.headers.get("x-forwarded-proto")),
            path="/",
        )

    @app.middleware("http")
    async def auth_gate(request: Request, call_next):
        path = request.url.path
        if path in {"/health", "/login", "/auth/telegram"} or path.startswith("/static/"):
            return await call_next(request)
        if path == "/favicon.ico":
            return Response(status_code=204)
        if not is_authed(request):
            if path.startswith("/api/"):
                return JSONResponse(
                    {"ok": False, "error": "Wymagane zalogowanie do panelu."}, status_code=401
                )
            return RedirectResponse("/login", status_code=303)
        return await call_next(request)

    @app.get("/health")
    async def health() -> dict:
        return {"ok": True}

    @app.get("/login")
    async def login_page() -> FileResponse:
        if settings.authentik_only:
            return RedirectResponse("/", status_code=303)
        return FileResponse(
            settings.static_dir / "login.html",
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/login")
    async def login_submit(request: Request):
        if settings.authentik_only:
            return RedirectResponse("/", status_code=303)
        if not settings.app_password:
            return RedirectResponse("/login?error=2", status_code=303)
        body = (await request.body()).decode("utf-8", errors="replace")
        supplied = (parse_qs(body).get("password") or [""])[0]
        if not password_matches(settings.app_password, supplied):
            await asyncio.sleep(0.4)
            return RedirectResponse("/login?error=1", status_code=303)
        response = RedirectResponse("/", status_code=303)
        set_auth_cookie(response, request)
        return response

    @app.post("/logout")
    async def logout_panel(request: Request):
        if settings.authentik_only:
            return RedirectResponse("/", status_code=303)
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie(COOKIE_NAME, path="/")
        return response

    @app.get("/auth/telegram")
    async def telegram_magic_login(request: Request, token: str = ""):
        if settings.authentik_only:
            return RedirectResponse("/", status_code=303)
        chat_id = verify_magic_token(settings.secret_key, token)
        if chat_id is None:
            return _error_page("Link nieprawidłowy", "Link logowania wygasł lub jest nieprawidłowy.")
        response = RedirectResponse("/", status_code=303)
        set_auth_cookie(response, request)
        return response

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(
            settings.static_dir / "index.html",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/status")
    async def api_status() -> dict:
        data = manager.status()
        data["receipts"] = receipts.status()
        return data

    @app.get("/api/magic-link")
    async def api_magic_link() -> dict:
        # Convenience for development/scripts: creates a panel login link for chat "web".
        return {"url": magic_url(settings.public_url, settings.secret_key, "web")}

    def provider_or_404(key: str) -> str:
        if key not in manager.providers:
            raise HTTPException(status_code=404, detail="Nieznany sklep.")
        return key

    @app.post("/api/{provider}/login")
    async def api_login(provider: str):
        key = provider_or_404(provider)
        try:
            state = await manager.start_login(key)
        except LoginBusy as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
        return {"ok": True, "login": state}

    @app.post("/api/{provider}/login/input")
    async def api_login_input(provider: str, request: Request):
        key = provider_or_404(provider)
        try:
            payload = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "Nieprawidłowe dane."}, status_code=400)
        try:
            state = await manager.submit_login_input(key, payload)
        except LoginInputError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
        return {"ok": True, "login": state}

    @app.post("/api/login/cancel")
    async def api_login_cancel() -> dict:
        cancelled = manager.cancel_login()
        return {"ok": True, "cancelled": cancelled, "status": manager.status()}

    @app.post("/api/{provider}/receipts/sync")
    async def api_receipts_sync(provider: str) -> dict:
        key = provider_or_404(provider)
        result = await receipts.sync_provider(key, trigger="manual")
        return {**result, "status": receipts.status()}

    @app.post("/api/receipts/sync")
    async def api_receipts_sync_all() -> dict:
        result = await receipts.sync_all(trigger="manual")
        return {**result, "status": receipts.status()}

    @app.get("/api/receipts")
    async def api_receipts(provider: str | None = None, limit: int = 100, offset: int = 0) -> dict:
        if provider is not None:
            provider_or_404(provider)
        limit = max(1, min(int(limit), 500))
        offset = max(0, int(offset))
        rows = store.list_receipts(provider=provider, limit=limit, offset=offset)
        return {
            "ok": True,
            "total": store.count_receipts(provider),
            "receipts": [
                {
                    **row.payload,
                    "delivery": {
                        "delivered_at": row.delivered_at,
                        "attempts": row.delivery_attempts,
                        "error": row.delivery_error,
                    },
                }
                for row in rows
            ],
        }

    @app.get("/api/receipts/{provider}/{receipt_id}")
    async def api_receipt_detail(provider: str, receipt_id: str) -> dict:
        key = provider_or_404(provider)
        row = store.get_receipt(key, receipt_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Nie znaleziono paragonu.")
        return {"ok": True, "receipt": row.payload, "raw": row.raw, "delivery": {
            "delivered_at": row.delivered_at,
            "attempts": row.delivery_attempts,
            "error": row.delivery_error,
        }}

    @app.post("/api/{provider}/check")
    async def api_check(provider: str) -> dict:
        key = provider_or_404(provider)
        result = await manager.check_session(key)
        return result

    @app.post("/api/{provider}/logout")
    async def api_logout(provider: str) -> dict:
        key = provider_or_404(provider)
        deleted = await manager.logout(key)
        return {"ok": True, "deleted": deleted, "status": manager.status()}

    @app.websocket("/ws/vnc")
    async def ws_vnc(websocket: WebSocket) -> None:
        token = websocket.cookies.get(COOKIE_NAME)
        authenticated = (
            bool(websocket.headers.get("x-authentik-username"))
            if settings.authentik_only
            else verify_session_cookie(settings.secret_key, token)
        )
        if not authenticated:
            await websocket.accept()
            await websocket.close(code=4401)
            return
        await websocket.accept()
        try:
            reader, writer = await asyncio.open_connection(settings.vnc_host, settings.vnc_port)
        except OSError as exc:
            logger.warning("VNC backend unavailable: %s", exc)
            await websocket.close(code=1011)
            return

        async def ws_to_tcp() -> None:
            while True:
                message = await websocket.receive()
                if message.get("type") == "websocket.disconnect":
                    return
                data = message.get("bytes")
                if data is None:
                    text = message.get("text")
                    if text is None:
                        continue
                    data = text.encode("utf-8")
                writer.write(data)
                await writer.drain()

        async def tcp_to_ws() -> None:
            while True:
                data = await reader.read(65536)
                if not data:
                    return
                await websocket.send_bytes(data)

        tasks = [asyncio.create_task(ws_to_tcp()), asyncio.create_task(tcp_to_ws())]
        try:
            _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            for task in tasks:
                task.cancel()
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            try:
                await websocket.close()
            except Exception:
                pass

    app.mount("/static", StaticFiles(directory=str(settings.static_dir)), name="static")
    novnc_path = Path(settings.novnc_dir)
    if novnc_path.is_dir():
        app.mount("/novnc", StaticFiles(directory=str(novnc_path)), name="novnc")
    else:
        logger.warning("noVNC assets not found at %s; login browser preview will be unavailable", novnc_path)

    return app


app = create_app()
