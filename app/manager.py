"""Session lifecycle: browser logins, token storage, refresh and validation."""

from __future__ import annotations

import asyncio
import logging
import shutil
import socket
import subprocess
import tempfile
import time
from collections.abc import Awaitable, Callable

import httpx

from .config import Settings
from .browser_flow import LoginCancelled, LoginTimeout, NeedManual, biedronka_flow, lidl_flow
from .providers.base import AuthError, LoginRequest, Provider, ProviderError
from .store import Session, Store

logger = logging.getLogger(__name__)

STATE_LABELS = {
    "connected": "połączono",
    "needs_login": "wymagane logowanie",
    "error": "błąd (ponawiam)",
    "none": "brak sesji",
}


class LoginBusy(Exception):
    def __init__(self, provider_title: str) -> None:
        self.provider_title = provider_title
        super().__init__(f"Trwa już logowanie do {provider_title}.")


class LoginInputError(Exception):
    pass


class SessionManager:
    def __init__(self, settings: Settings, store: Store, providers: list[Provider]) -> None:
        self.settings = settings
        self.store = store
        self.providers = {provider.key: provider for provider in providers}
        self.http: httpx.AsyncClient | None = None
        self._locks = {key: asyncio.Lock() for key in self.providers}
        self._login_lock = asyncio.Lock()
        self._login_task: asyncio.Task | None = None
        self._login_cancel = asyncio.Event()
        self._login_queue: asyncio.Queue | None = None
        self.login: dict | None = None
        self._refresh_task: asyncio.Task | None = None
        self._closing = False
        self._notifier: Callable[[str], Awaitable[None]] | None = None

    def set_notifier(self, notifier: Callable[[str], Awaitable[None]] | None) -> None:
        self._notifier = notifier

    async def start(self) -> None:
        self.http = httpx.AsyncClient(
            timeout=httpx.Timeout(25.0, connect=10.0),
            follow_redirects=True,
            headers={"Accept-Language": "pl-PL,pl;q=0.9,en;q=0.5"},
        )
        self._refresh_task = asyncio.create_task(self._refresh_loop(), name="token-refresh")

    async def stop(self) -> None:
        self._closing = True
        if self._login_task and not self._login_task.done():
            self._login_cancel.set()
            self._login_task.cancel()
            try:
                await self._login_task
            except (asyncio.CancelledError, Exception):
                pass
        if self._refresh_task:
            self._refresh_task.cancel()
            try:
                await self._refresh_task
            except (asyncio.CancelledError, Exception):
                pass
        if self.http:
            await self.http.aclose()

    # ------------------------------------------------------------------ status

    def provider_key(self, key: str) -> str:
        if key not in self.providers:
            raise KeyError(key)
        return key

    def _provider_status(self, provider: Provider, session: Session | None) -> dict:
        now = time.time()
        if session is None:
            return {
                "key": provider.key,
                "title": provider.title,
                "connected": False,
                "status": "none",
                "profile": {},
                "expires_at": None,
                "expires_in": None,
                "last_refresh_at": None,
                "updated_at": None,
                "last_error": None,
            }
        expires_at = session.tokens.get("expires_at")
        expires_in = None
        if isinstance(expires_at, (int, float)):
            expires_in = max(0, int(float(expires_at) - now))
        return {
            "key": provider.key,
            "title": provider.title,
            "connected": session.status == "connected",
            "status": session.status,
            "profile": session.profile,
            "expires_at": expires_at,
            "expires_in": expires_in,
            "last_refresh_at": session.last_refresh_at,
            "updated_at": session.updated_at,
            "last_error": session.last_error,
        }

    def status(self) -> dict:
        return {
            "providers": [
                self._provider_status(provider, self.store.get(provider.key))
                for provider in self.providers.values()
            ],
            "login": self.login,
            "telegram": self.settings.telegram_enabled,
            "now": time.time(),
        }

    def status_text(self) -> str:
        data = self.status()
        lines = ["Status sesji:"]
        for item in data["providers"]:
            label = STATE_LABELS.get(item["status"], item["status"])
            line = f"• {item['title']}: {label}"
            profile_label = item["profile"].get("label") if isinstance(item["profile"], dict) else ""
            if item["status"] == "connected" and profile_label:
                line += f" ({profile_label})"
            lines.append(line)
            if item["status"] in {"error", "needs_login"} and item["last_error"]:
                lines.append(f"  {item['last_error']}")
        login = data.get("login")
        if login and login.get("status") == "running":
            lines.append(f"\nTrwa logowanie: {login.get('title')}.")
        return "\n".join(lines)

    # ------------------------------------------------------------------- login

    async def start_login(self, key: str) -> dict:
        provider = self.providers[self.provider_key(key)]
        async with self._login_lock:
            if self.login and self.login.get("status") == "running":
                raise LoginBusy(self.login.get("title") or "usługę")
            if self._login_task and not self._login_task.done():
                raise LoginBusy(provider.title)
            request = provider.login_request()
            cancel_event = asyncio.Event()
            self._login_cancel = cancel_event
            self.login = {
                "provider": provider.key,
                "title": provider.title,
                "status": "running",
                "message": "Przeglądarka otwiera stronę logowania…",
                "step": "starting",
                "fields": [],
                "error": None,
                "manual": False,
                "started_at": time.time(),
                "finished_at": None,
            }
            queue: asyncio.Queue = asyncio.Queue()
            self._login_queue = queue
            self._login_task = asyncio.create_task(
                self._run_login(provider, request, cancel_event, queue),
                name=f"login-{provider.key}",
            )
            return dict(self.login)

    def cancel_login(self) -> bool:
        if self.login and self.login.get("status") == "running":
            self._login_cancel.set()
            return True
        return False

    async def submit_login_input(self, key: str, payload: dict) -> dict:
        if not self.login or self.login.get("status") != "running" or self.login.get("provider") != key:
            raise LoginInputError("Brak aktywnego logowania dla tego sklepu.")
        step = self.login.get("step")
        if step in {"starting", "working", "manual", "finished"} or self._login_queue is None:
            raise LoginInputError("Trwa przetwarzanie — poczekaj chwilę.")
        if not isinstance(payload, dict):
            raise LoginInputError("Nieprawidłowe dane.")
        cleaned: dict[str, str] = {}
        for field in self.login.get("fields") or []:
            value = payload.get(field)
            if value is None:
                continue
            if not isinstance(value, str):
                raise LoginInputError("Nieprawidłowe dane.")
            if field != "password":
                value = value.strip()
            if len(value) > 256:
                raise LoginInputError("Pole jest za długie.")
            cleaned[field] = value
        if not cleaned:
            raise LoginInputError("Wpisz wymagane dane.")
        self._login_queue.put_nowait(cleaned)
        self._set_login(step="working", message="Sprawdzam dane…", fields=[], error=None, manual=False)
        return dict(self.login)

    def _set_login(self, **updates) -> None:
        if self.login is not None:
            self.login.update(updates)

    def _finish_login(self, status: str, message: str) -> None:
        self._set_login(
            status=status,
            message=message,
            finished_at=time.time(),
            step="finished",
            fields=[],
            error=None,
            manual=False,
        )

    async def _wait_manual(self, captured: dict, cancel_event: asyncio.Event, deadline: float, message: str) -> None:
        self._set_login(step="manual", message=message, fields=[], error=None, manual=True)
        loop = asyncio.get_running_loop()
        while loop.time() < deadline:
            if captured.get("code"):
                return
            if cancel_event.is_set():
                raise LoginCancelled()
            await asyncio.sleep(0.25)
        raise LoginTimeout()

    async def _run_login(
        self,
        provider: Provider,
        request: LoginRequest,
        cancel_event: asyncio.Event,
        queue: asyncio.Queue,
    ) -> None:
        settings = self.settings
        loop = asyncio.get_running_loop()
        profile_dir = tempfile.mkdtemp(prefix=f"login-{provider.key}-", dir=str(settings.data_dir))
        callback_file = settings.data_dir / "callback-url"
        try:
            callback_file.unlink()
        except FileNotFoundError:
            pass
        captured: dict[str, str | None] = {"code": None, "url": None}
        login_succeeded = False

        def handle_url(url: str, source: str = "") -> None:
            if not url or captured["code"]:
                return
            code = provider.extract_code(url)
            if not code:
                return
            if request.state:
                from .providers.base import redirect_state

                returned_state = redirect_state(url)
                if returned_state and returned_state != request.state:
                    logger.warning("Login %s: state mismatch, ignoring redirect", provider.key)
                    return
            captured["code"] = code
            captured["url"] = url
            logger.info("Login %s: captured authorization code (%s)", provider.key, source)

        browser_proc: subprocess.Popen | None = None
        browser = None
        try:
            from playwright.async_api import async_playwright

            def free_local_port() -> int:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                    sock.bind(("127.0.0.1", 0))
                    return int(sock.getsockname()[1])

            async with async_playwright() as playwright:
                # Launch Chromium directly instead of through Playwright's
                # launcher: Playwright's launch flags make Cloudflare Turnstile
                # fail on Biedronka with error 600010. A direct headful launch
                # with an explicit debugging port passes Turnstile normally.
                port = free_local_port()
                browser_proc = subprocess.Popen(
                    [
                        settings.chrome_binary,
                        "--no-sandbox",
                        f"--user-data-dir={profile_dir}",
                        "--no-first-run",
                        "--no-default-browser-check",
                        "--disable-features=ExternalProtocolDialog",
                        "--disable-dev-shm-usage",
                        "--window-position=0,0",
                        "--window-size=1280,900",
                        "--start-maximized",
                        f"--remote-debugging-port={port}",
                        "--remote-allow-origins=*",
                        "--lang=pl-PL",
                        "--accept-lang=pl-PL,pl",
                        "about:blank",
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                last_error: Exception | None = None
                for _ in range(80):
                    if browser_proc.poll() is not None:
                        raise RuntimeError(f"Chromium zakończył się z kodem {browser_proc.returncode}.")
                    try:
                        browser = await playwright.chromium.connect_over_cdp(
                            f"http://127.0.0.1:{port}", timeout=5000
                        )
                        break
                    except Exception as exc:
                        last_error = exc
                        await asyncio.sleep(0.25)
                if browser is None:
                    raise RuntimeError(f"Nie udało się połączyć z przeglądarką: {last_error}")
                context = browser.contexts[0] if browser.contexts else await browser.new_context()
                try:
                    page = context.pages[0] if context.pages else await context.new_page()

                    async def dismiss_dialog(dialog) -> None:
                        try:
                            await dialog.dismiss()
                        except Exception:
                            pass

                    page.on("dialog", lambda dialog: asyncio.ensure_future(dismiss_dialog(dialog)))

                    cdp = await context.new_cdp_session(page)
                    await cdp.send("Network.enable")

                    def on_request_will_be_sent(event: dict) -> None:
                        req = event.get("request") or {}
                        handle_url(str(req.get("url") or ""), "cdp-request")
                        redirect = event.get("redirectResponse") or {}
                        headers = redirect.get("headers") or {}
                        location = headers.get("location") or headers.get("Location")
                        if location:
                            handle_url(str(location), "cdp-redirect")

                    cdp.on("Network.requestWillBeSent", on_request_will_be_sent)

                    def attach_page(target) -> None:
                        target.on("request", lambda req: handle_url(req.url, "request"))
                        target.on("framenavigated", lambda frame: handle_url(frame.url, "navigation"))
                        target.on(
                            "dialog",
                            lambda dialog: asyncio.ensure_future(dismiss_dialog(dialog)),
                        )

                    attach_page(page)
                    context.on("page", attach_page)

                    deadline = loop.time() + settings.login_timeout

                    async def ask(step: str, message: str, fields: list[str], error: str | None = None):
                        self._set_login(step=step, message=message, fields=fields, error=error, manual=False)
                        while True:
                            if captured["code"]:
                                return None
                            if cancel_event.is_set():
                                raise LoginCancelled()
                            if loop.time() > deadline:
                                raise LoginTimeout()
                            try:
                                payload = await asyncio.wait_for(queue.get(), timeout=0.25)
                            except asyncio.TimeoutError:
                                continue
                            self._set_login(step="working", message="Sprawdzam dane…", fields=[], error=None, manual=False)
                            return payload

                    async def monitor() -> None:
                        while True:
                            for open_page in context.pages:
                                handle_url(open_page.url, "poll")
                            try:
                                for line in callback_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                                    handle_url(line.strip(), "xdg-open")
                            except FileNotFoundError:
                                pass
                            await asyncio.sleep(0.25)

                    logger.info("Login %s: opening browser", provider.key)
                    try:
                        await page.goto(request.url, wait_until="domcontentloaded", timeout=45000)
                    except Exception as exc:
                        logger.warning("Login %s: initial navigation warning: %s", provider.key, exc)

                    monitor_task = asyncio.create_task(monitor())
                    flow = lidl_flow if provider.key == "lidl" else biedronka_flow
                    manual_message: str | None = None
                    try:
                        try:
                            await flow(
                                page,
                                ask,
                                is_done=lambda: bool(captured["code"]),
                                is_cancelled=cancel_event.is_set,
                                deadline=deadline,
                            )
                        except LoginCancelled:
                            pass
                        except LoginTimeout:
                            pass
                        except NeedManual as exc:
                            manual_message = str(exc)
                        except Exception:
                            logger.exception("Login %s automation failed; falling back to VNC", provider.key)
                            manual_message = (
                                "Automat nie rozpoznał strony logowania — dokończ logowanie "
                                "w oknie przeglądarki (VNC)."
                            )
                        if manual_message and not captured["code"] and not cancel_event.is_set() and loop.time() < deadline:
                            try:
                                await self._wait_manual(captured, cancel_event, deadline, manual_message)
                            except (LoginCancelled, LoginTimeout):
                                pass
                    finally:
                        monitor_task.cancel()
                        await asyncio.gather(monitor_task, return_exceptions=True)
                finally:
                    try:
                        if browser is not None:
                            await browser.close()
                    except Exception as exc:
                        logger.debug("Login %s: browser close warning: %s", provider.key, exc)
                    if browser_proc is not None and browser_proc.poll() is None:
                        try:
                            browser_proc.terminate()
                            browser_proc.wait(timeout=5)
                        except Exception:
                            try:
                                browser_proc.kill()
                            except Exception:
                                pass

            if cancel_event.is_set() and not captured["code"]:
                self._finish_login("cancelled", "Logowanie anulowane.")
                return
            if not captured["code"]:
                self._finish_login(
                    "failed",
                    f"Przekroczono czas logowania ({settings.login_timeout} s). Spróbuj ponownie.",
                )
                await self._notify(f"❌ Logowanie do {provider.title} nie powiodło się: przekroczono czas.")
                return

            logger.info("Login %s: exchanging authorization code", provider.key)
            assert self.http is not None
            try:
                tokens = await provider.exchange_code(str(captured["code"]), request, self.http)
            except AuthError as exc:
                message = f"Serwer odrzucił logowanie: {exc}"
                self._finish_login("failed", message)
                await self._notify(f"❌ Logowanie do {provider.title} nie powiodło się: {exc}")
                return
            except ProviderError as exc:
                message = f"Błąd wymiany tokenu: {exc}"
                self._finish_login("failed", message)
                await self._notify(f"❌ Logowanie do {provider.title} nie powiodło się: {exc}")
                return

            profile: dict = {"label": ""}
            try:
                profile, tokens = await provider.validate(tokens, self.http)
            except AuthError:
                logger.warning("Login %s: fresh token rejected by API during validation", provider.key)
            except ProviderError as exc:
                logger.warning("Login %s: session validation after login failed: %s", provider.key, exc)

            now = time.time()
            self.store.upsert(
                Session(
                    provider=provider.key,
                    tokens=tokens,
                    profile=profile,
                    status="connected",
                    last_error=None,
                    updated_at=now,
                    last_refresh_at=now,
                )
            )
            login_succeeded = True
            self._finish_login("success", f"Zalogowano do {provider.title}.")
            await self._notify(f"✅ Zalogowano do {provider.title}.")
        except asyncio.CancelledError:
            self._finish_login("cancelled", "Logowanie anulowane.")
            raise
        except Exception as exc:
            logger.exception("Login %s failed", provider.key)
            self._finish_login("failed", f"Nie udało się uruchomić lub obsłużyć przeglądarki: {exc}")
            await self._notify(f"❌ Logowanie do {provider.title} nie powiodło się: {exc}")
        finally:
            if browser_proc is not None and browser_proc.poll() is None:
                try:
                    browser_proc.terminate()
                    browser_proc.wait(timeout=5)
                except Exception:
                    try:
                        browser_proc.kill()
                    except Exception:
                        pass
            shutil.rmtree(profile_dir, ignore_errors=True)
            try:
                callback_file.unlink()
            except FileNotFoundError:
                pass
            if not login_succeeded and self.login and self.login.get("status") == "running":
                self._finish_login("failed", "Logowanie zakończone niepowodzeniem.")

    # ------------------------------------------------------- provider API calls

    async def _mark_needs_login(self, provider: Provider, session: Session, message: str) -> None:
        previous = session.status
        session.status = "needs_login"
        session.last_error = message
        session.updated_at = time.time()
        self.store.upsert(session)
        if previous != "needs_login":
            await self._notify(
                f"🔒 Sesja {provider.title} wygasła. Użyj /login {provider.key}, aby zalogować się ponownie."
            )

    async def call_provider_api(self, key: str, operation):
        """Run an authenticated provider request with refresh/retry on 401."""
        provider = self.providers[self.provider_key(key)]
        async with self._locks[key]:
            session = self.store.get(key)
            if session is None or not session.tokens:
                raise AuthError("Brak zapisanej sesji.")
            if session.status == "needs_login":
                raise AuthError("Sesja wymaga ponownego logowania.")
            assert self.http is not None
            tokens = dict(session.tokens)

            async def refresh_and_save() -> None:
                nonlocal tokens
                tokens = await provider.refresh(dict(tokens), self.http)
                now = time.time()
                session.tokens = tokens
                session.status = "connected"
                session.last_error = None
                session.last_refresh_at = now
                session.updated_at = now
                self.store.upsert(session)

            if provider.is_expiring(tokens, 60):
                try:
                    await refresh_and_save()
                except AuthError as exc:
                    await self._mark_needs_login(provider, session, str(exc))
                    raise
                except ProviderError:
                    raise
            try:
                return await operation(provider, tokens, self.http)
            except AuthError:
                try:
                    await refresh_and_save()
                except AuthError as exc:
                    await self._mark_needs_login(provider, session, str(exc))
                    raise
                try:
                    return await operation(provider, tokens, self.http)
                except AuthError as exc:
                    await self._mark_needs_login(provider, session, str(exc))
                    raise

    # ---------------------------------------------------------------- refresh

    async def _notify(self, text: str) -> None:
        if not self._notifier:
            return
        try:
            await self._notifier(text)
        except Exception:
            logger.exception("Notification failed")

    async def _refresh_loop(self) -> None:
        try:
            await asyncio.sleep(3)
            while not self._closing:
                for key in self.providers:
                    try:
                        await self._auto_refresh(key)
                    except Exception:
                        logger.exception("Auto-refresh %s failed", key)
                await asyncio.sleep(self.settings.refresh_interval_seconds)
        except asyncio.CancelledError:
            raise

    async def _auto_refresh(self, key: str) -> None:
        provider = self.providers[key]
        session = self.store.get(key)
        if session is None or session.status == "needs_login" or not session.tokens:
            return
        margin = self.settings.refresh_margin_seconds
        if session.status == "connected" and not provider.is_expiring(session.tokens, margin):
            return
        async with self._locks[key]:
            session = self.store.get(key)
            if session is None or session.status == "needs_login" or not session.tokens:
                return
            if session.status == "connected" and not provider.is_expiring(session.tokens, margin):
                return
            assert self.http is not None
            try:
                tokens = await provider.refresh(dict(session.tokens), self.http)
            except AuthError as exc:
                previous = session.status
                now = time.time()
                session.status = "needs_login"
                session.last_error = str(exc)
                session.updated_at = now
                self.store.upsert(session)
                logger.warning("Session %s needs login: %s", key, exc)
                if previous != "needs_login":
                    await self._notify(
                        f"🔒 Sesja {provider.title} wygasła. Użyj /login {provider.key}, aby zalogować się ponownie."
                    )
            except ProviderError as exc:
                session.status = "error"
                session.last_error = str(exc)
                session.updated_at = time.time()
                self.store.upsert(session)
                logger.warning("Auto-refresh %s transient error: %s", key, exc)
            else:
                now = time.time()
                session.tokens = tokens
                session.status = "connected"
                session.last_error = None
                session.last_refresh_at = now
                session.updated_at = now
                self.store.upsert(session)
                logger.info("Refreshed %s tokens", key)

    # ------------------------------------------------------------------ check

    async def check_session(self, key: str) -> dict:
        provider = self.providers[self.provider_key(key)]
        async with self._locks[key]:
            session = self.store.get(key)
            if session is None or not session.tokens:
                return {
                    "ok": False,
                    "error": "Brak zapisanej sesji — zaloguj się najpierw.",
                    "status": self._provider_status(provider, None),
                }
            previous = session.status
            tokens = dict(session.tokens)
            assert self.http is not None
            refreshed_on_expiry = False
            refreshed_after_auth = False

            async def mark_needs_login(message: str) -> dict:
                session.status = "needs_login"
                session.last_error = message
                session.updated_at = time.time()
                self.store.upsert(session)
                if previous != "needs_login":
                    await self._notify(
                        f"🔒 Sesja {provider.title} wygasła. Użyj /login {provider.key}, aby zalogować się ponownie."
                    )
                return {
                    "ok": False,
                    "error": "Sesja wygasła — zaloguj się ponownie.",
                    "detail": message,
                    "status": self._provider_status(provider, self.store.get(key)),
                }

            async def mark_error(message: str) -> dict:
                if session.status != "needs_login":
                    session.status = "error"
                session.last_error = message
                session.updated_at = time.time()
                self.store.upsert(session)
                return {
                    "ok": False,
                    "error": message,
                    "status": self._provider_status(provider, self.store.get(key)),
                }

            while True:
                try:
                    if provider.is_expiring(tokens, 60) and not refreshed_on_expiry:
                        tokens = await provider.refresh(tokens, self.http)
                        refreshed_on_expiry = True
                        session.last_refresh_at = time.time()
                    profile, tokens = await provider.validate(tokens, self.http)
                except AuthError as exc:
                    if not refreshed_after_auth:
                        refreshed_after_auth = True
                        try:
                            tokens = await provider.refresh(dict(tokens), self.http)
                            session.last_refresh_at = time.time()
                            continue
                        except AuthError as refresh_exc:
                            return await mark_needs_login(str(refresh_exc))
                        except ProviderError as exc2:
                            return await mark_error(str(exc2))
                    return await mark_needs_login(str(exc))
                except ProviderError as exc:
                    return await mark_error(str(exc))
                else:
                    now = time.time()
                    session.tokens = tokens
                    session.profile = profile
                    session.status = "connected"
                    session.last_error = None
                    session.updated_at = now
                    self.store.upsert(session)
                    return {
                        "ok": True,
                        "message": "Sesja aktywna.",
                        "profile": profile,
                        "status": self._provider_status(provider, self.store.get(key)),
                    }

    # ----------------------------------------------------------------- logout

    async def logout(self, key: str) -> bool:
        provider = self.providers[self.provider_key(key)]
        if self.login and self.login.get("status") == "running" and self.login.get("provider") == key:
            self._login_cancel.set()
        async with self._locks[key]:
            deleted = self.store.delete(key)
        if deleted:
            await self._notify(f"🚪 Wylogowano z {provider.title} (sesja usunięta lokalnie).")
        return deleted
