"""Small Telegram bot for status, login links, logout and notifications."""

from __future__ import annotations

import asyncio
import logging

import httpx

from .auth import magic_url
from .config import Settings
from .manager import LoginBusy, SessionManager

logger = logging.getLogger(__name__)

HELP_TEXT = (
    "Dostępne komendy:\n"
    "/status — stan sesji i paragonów\n"
    "/login lidl — zaloguj Lidl Plus (link do panelu)\n"
    "/login biedronka — zaloguj Moją Biedronkę\n"
    "/sprawdz lidl|biedronka — zweryfikuj sesję\n"
    "/paragony [lidl|biedronka] — pobierz nowe paragony teraz\n"
    "/wyloguj lidl|biedronka — usuń lokalną sesję\n"
    "/anuluj — przerwij trwające logowanie"
)


def _provider_arg(value: str) -> str | None:
    text = value.strip().lower()
    if text in {"lidl", "lidlplus", "lidl-plus", "lidl plus"}:
        return "lidl"
    if text in {"biedronka", "moja biedronka", "mojabiedronka", "moja-biedronka"}:
        return "biedronka"
    return None


class TelegramBot:
    def __init__(self, settings: Settings, manager: SessionManager, receipts=None) -> None:
        self.settings = settings
        self.manager = manager
        self.receipts = receipts
        self.allowed = set(settings.telegram_allowed_chat_ids)
        self._client: httpx.AsyncClient | None = None
        self._task: asyncio.Task | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.settings.telegram_bot_token)

    @property
    def _base(self) -> str:
        return f"https://api.telegram.org/bot{self.settings.telegram_bot_token}"

    async def start(self) -> None:
        if not self.enabled:
            return
        self.manager.set_notifier(self.notify)
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(40.0, connect=10.0))
        self._task = asyncio.create_task(self._poll_loop(), name="telegram-poll")
        if not self.allowed:
            logger.warning(
                "Telegram bot has no TELEGRAM_ALLOWED_CHAT_IDS; send /id to the bot and configure it"
            )

    async def stop(self) -> None:
        self.manager.set_notifier(None)
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        if self._client:
            await self._client.aclose()

    async def _api(self, method: str, payload: dict | None = None, *, params: dict | None = None):
        assert self._client is not None
        if params is not None:
            response = await self._client.get(f"{self._base}/{method}", params=params)
        else:
            response = await self._client.post(f"{self._base}/{method}", json=payload or {})
        response.raise_for_status()
        data = response.json()
        if not data.get("ok"):
            raise RuntimeError(f"Telegram {method} failed: {data}")
        return data.get("result")

    async def _send(self, chat_id: str, text: str) -> bool:
        if not self.enabled or self._client is None:
            return False
        try:
            await self._api(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": text,
                    "disable_web_page_preview": True,
                },
            )
            return True
        except Exception as exc:
            logger.warning("Telegram sendMessage failed for %s: %s", chat_id, exc)
            return False

    async def notify(self, text: str) -> None:
        if self.settings.gateway_url and self.settings.gateway_api_key:
            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0)) as client:
                    response = await client.post(
                        f"{self.settings.gateway_url}/api/send",
                        headers={"Authorization": f"Bearer {self.settings.gateway_api_key}"},
                        json={
                            "bot": self.settings.gateway_bot,
                            "title": "Paragony",
                            "message": text,
                        },
                    )
                    response.raise_for_status()
                    data = response.json()
                    if data.get("ok"):
                        return
                    raise RuntimeError(f"gateway error: {data}")
            except Exception as exc:
                logger.warning("Gateway notify failed, falling back to direct Telegram: %s", exc)
        if not self.enabled or not self.allowed:
            return
        for chat_id in sorted(self.allowed):
            await self._send(chat_id, text)

    async def _poll_loop(self) -> None:
        offset: int | None = None
        while True:
            try:
                params: dict[str, str | int] = {"timeout": 25, "allowed_updates": '["message"]'}
                if offset is not None:
                    params["offset"] = offset
                data = await self._api("getUpdates", params=params)
                for update in data or []:
                    update_id = update.get("update_id")
                    if isinstance(update_id, int):
                        offset = update_id + 1
                    try:
                        await self._handle_update(update)
                    except Exception:
                        logger.exception("Telegram update handling failed")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Telegram polling error: %s", exc)
                await asyncio.sleep(5)

    async def _handle_update(self, update: dict) -> None:
        message = update.get("message")
        if not isinstance(message, dict):
            return
        chat = message.get("chat") or {}
        chat_id = str(chat.get("id", ""))
        text = str(message.get("text") or "").strip()
        if not chat_id or not text.startswith("/"):
            return
        parts = text.split()
        command = parts[0].split("@", 1)[0].lower()
        args = parts[1:]

        if chat_id not in self.allowed:
            if not self.allowed or command in {"/start", "/id", "/help", "/pomoc"}:
                await self._send(
                    chat_id,
                    "Ten bot jest prywatny. Twój chat ID: "
                    f"{chat_id}\nDodaj go do TELEGRAM_ALLOWED_CHAT_IDS, aby korzystać z komend.",
                )
            return

        if command in {"/start", "/help", "/pomoc"}:
            await self._send(chat_id, HELP_TEXT)
            return
        if command == "/id":
            await self._send(chat_id, f"Twój chat ID: {chat_id}")
            return
        if command == "/status":
            text_out = self.manager.status_text()
            if self.receipts is not None:
                text_out += "\n\n" + self.receipts.status_text()
            await self._send(chat_id, text_out)
            return
        if command in {"/paragony", "/pobierz", "/receipts"}:
            if self.receipts is None:
                await self._send(chat_id, "Moduł paragonów nie jest dostępny.")
                return
            if args:
                provider_key = _provider_arg(args[0])
                if not provider_key:
                    await self._send(chat_id, "Nieznany sklep. Użyj: /paragony lidl albo /paragony biedronka.")
                    return
                result = await self.receipts.sync_provider(provider_key, trigger="telegram")
                results = {provider_key: result}
            else:
                sync = await self.receipts.sync_all(trigger="telegram")
                results = sync.get("results") or {}
            lines = ["🔄 Synchronizacja paragonów:"]
            for key, item in results.items():
                title = item.get("title") or key
                if item.get("ok"):
                    line = f"• {title}: +{item.get('new', 0)} nowych"
                    delivery = item.get("delivery") or {}
                    if delivery.get("enabled"):
                        line += f", do n8n: {delivery.get('delivered', 0)}"
                        if delivery.get("failed"):
                            line += f", błędy: {delivery.get('failed')}"
                        if delivery.get("pending"):
                            line += f", oczekuje: {delivery.get('pending')}"
                    lines.append(line)
                    if item.get("warning"):
                        lines.append(f"  uwaga: {item['warning']}")
                else:
                    lines.append(f"• {title}: błąd — {item.get('error', 'nieznany')}")
            await self._send(chat_id, "\n".join(lines))
            return
        if command == "/login":
            if not args:
                await self._send(chat_id, "Użycie: /login lidl  albo  /login biedronka")
                return
            provider_key = _provider_arg(args[0])
            if not provider_key:
                await self._send(chat_id, "Nieznany sklep. Użyj: lidl albo biedronka.")
                return
            try:
                state = await self.manager.start_login(provider_key)
            except LoginBusy as exc:
                await self._send(chat_id, f"⏳ {exc}")
                return
            link = magic_url(self.settings.public_url, self.settings.secret_key, chat_id)
            await self._send(
                chat_id,
                f"▶️ Logowanie do {state['title']} uruchomione.\n"
                f"Otwórz panel (link ważny 15 minut):\n{link}\n\n"
                "Wpisz numer/e-mail, hasło i kod SMS w formularzu. "
                "Jeśli sklep poprosi o weryfikację, panel pokaże okno przeglądarki.",
            )
            return
        if command in {"/wyloguj", "/logout"}:
            if not args:
                await self._send(chat_id, "Użycie: /wyloguj lidl  albo  /wyloguj biedronka")
                return
            provider_key = _provider_arg(args[0])
            if not provider_key:
                await self._send(chat_id, "Nieznany sklep. Użyj: lidl albo biedronka.")
                return
            deleted = await self.manager.logout(provider_key)
            if deleted:
                await self._send(chat_id, "🚪 Sesja usunięta.")
            else:
                await self._send(chat_id, "Nie było zapisanej sesji dla tego sklepu.")
            return
        if command in {"/sprawdz", "/check"}:
            if not args:
                await self._send(chat_id, "Użycie: /sprawdz lidl  albo  /sprawdz biedronka")
                return
            provider_key = _provider_arg(args[0])
            if not provider_key:
                await self._send(chat_id, "Nieznany sklep. Użyj: lidl albo biedronka.")
                return
            result = await self.manager.check_session(provider_key)
            if result.get("ok"):
                await self._send(chat_id, "✅ " + str(result.get("message") or "Sesja aktywna."))
            else:
                detail = result.get("detail")
                text_out = "❌ " + str(result.get("error") or "Sesja nieaktywna.")
                if detail and detail != result.get("error"):
                    text_out += f"\n{detail}"
                await self._send(chat_id, text_out)
            return
        if command == "/anuluj":
            if self.manager.cancel_login():
                await self._send(chat_id, "⏹️ Anulowanie logowania…")
            else:
                await self._send(chat_id, "Nie trwa żadne logowanie.")
            return
        await self._send(chat_id, "Nieznana komenda.\n\n" + HELP_TEXT)
