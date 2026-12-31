# Paragony — sesje Lidl Plus i Moja Biedronka

Lekki, prywatny serwis do **logowania i utrzymywania sesji** aplikacji Lidl Plus oraz Moja Biedronka. Nie jest to klon aplikacji ani sklep z paragonami — zbiera wyłącznie tokeny OAuth i odświeża je w tle. Pobieranie paragonów (JSON/PDF) można podpiąć pod zapisane sesje w kolejnym kroku.

- logowanie przez formularz w panelu WWW (e-mail/telefon, hasło, kod SMS) — backend wypełnia prawdziwą stronę w Chromium,
- awaryjny podgląd przeglądarki przez noVNC, gdy sklep pokaże captchę lub dodatkowy krok,
- tokeny w SQLite (`/data`), automatyczne odświeżanie i weryfikacja sesji,
- paragony pobierane automatycznie kilka razy dziennie i na żądanie, z lokalnym SQLite (status wysyłki do n8n),
- webhook do n8n dla nowych paragonów (`N8N_WEBHOOK_URL`),
- panel WWW chroniony przez Authentik (tryb produkcyjny),
- bot Telegram: `/status`, `/login lidl|biedronka`, `/sprawdz`, `/wyloguj`, `/anuluj` oraz powiadomienia o wygaśnięciu sesji,
- brak zapisywania haseł i kodów SMS; zdalna przeglądarka żyje tylko podczas logowania.

## Uruchomienie lokalne

```bash
cp .env.example .env   # ustaw APP_PASSWORD
docker compose up -d --build
```

Panel: `http://localhost:8000` (hasło z `APP_PASSWORD`).

## Zmienne środowiskowe

| Zmienna | Domyślnie | Opis |
| --- | --- | --- |
| `APP_PASSWORD` | — | tylko tryb lokalny; produkcyjnie panel korzysta z Authentik |
| `AUTHENTIK_ONLY` | `0` | gdy `1`, dostęp wymaga nagłówka `X-Authentik-Username` z forward_auth |
| `APP_SECRET` | losowany w `/data/secret.key` | klucz do podpisywania ciasteczek i magic-linków |
| `PUBLIC_URL` | `https://paragony.home.sabat.biz` | adres panelu (do linków z Telegrama) |
| `COOKIE_SECURE` | `auto` | `auto` wykrywa HTTPS po `X-Forwarded-Proto`; wymuś `1`/`0` jeśli trzeba |
| `DATA_DIR` | `/data` | katalog na SQLite, klucz i profile tymczasowe |
| `TELEGRAM_BOT_TOKEN` | — | token bota z @BotFather (opcjonalny) |
| `TELEGRAM_ALLOWED_CHAT_IDS` | — | dozwolone chat ID, oddzielone przecinkami |
| `RECEIPT_SYNC_ENABLED` | `1` | automatyczne pobieranie paragonów |
| `RECEIPT_SYNC_INTERVAL_HOURS` | `4` | co ile godzin synchronizować paragony |
| `RECEIPT_BACKFILL_LIMIT` | `24` | ile najnowszych paragonów pobrać przy pierwszej synchronizacji |
| `RECEIPT_MAX_PER_SYNC` | `50` | maksymalnie nowych paragonów na jedną synchronizację |
| `N8N_WEBHOOK_URL` | — | webhook n8n, na który wysyłane są nowe paragony (JSON) |
| `N8N_WEBHOOK_SECRET` | — | opcjonalny nagłówek `X-Paragony-Secret` |
| `LOGIN_TIMEOUT` | `300` | limit czasu logowania w przeglądarce (sekundy) |
| `REFRESH_MARGIN_SECONDS` | `300` | próg odświeżania tokenu przed wygaśnięciem |
| `REFRESH_INTERVAL_SECONDS` | `20` | częstotliwość sprawdzania tokenów |
| `SESSION_TTL_DAYS` | `30` | ważność ciasteczka panelu / magic-linku |
| `CHROME_BINARY` | `/usr/bin/chromium` | ścieżka do Chromium |
| `NOVNC_DIR` | `/usr/share/novnc` | katalog plików noVNC |
| `VNC_HOST` / `VNC_PORT` | `127.0.0.1` / `5900` | lokalny x11vnc (tylko localhost) |

## Telegram

1. Utwórz bota przez @BotFather i ustaw `TELEGRAM_BOT_TOKEN`.
2. Napisz do bota `/id` — odpowie Twoim chat ID. Wpisz je do `TELEGRAM_ALLOWED_CHAT_IDS` (może być kilka po przecinku).
3. Po restarcie komendy:

```
/status
/login lidl
/login biedronka
/paragony
/paragony lidl
/sprawdz lidl
/wyloguj biedronka
/anuluj
```

`/login` uruchamia zdalną przeglądarkę i wysyła prywatny link do panelu (ważny 15 minut). Bot powiadamia też, gdy sesja wygaśnie i wymaga ponownego logowania.

## API (wymaga ciasteczka panelu)

- `GET /api/status`
- `POST /api/{lidl|biedronka}/login`
- `POST /api/{lidl|biedronka}/login/input`
- `POST /api/{lidl|biedronka}/check`
- `POST /api/{lidl|biedronka}/receipts/sync`
- `POST /api/receipts/sync`
- `GET /api/receipts?provider=&limit=&offset=`
- `GET /api/receipts/{provider}/{id}`
- `POST /api/{lidl|biedronka}/logout`
- `POST /api/login/cancel`
- `GET /health`

Tokeny nigdy nie są zwracane przez API. WebSocket `ws://.../ws/vnc` (proxy do x11vnc) wymaga zalogowania.

## Bezpieczeństwo

- Trzymaj `APP_PASSWORD`, `APP_SECRET` i token bota poza repozytorium.
- Sekret panelu jest generowany raz i zapisywany w `/data/secret.key` (chmod 600); zmiana pliku unieważnia ciasteczka i magic-linki.
- Kontener działa jako użytkownik `app` (uid 1000), x11vnc słucha tylko na `127.0.0.1`, a noVNC jest dostępne wyłącznie przez uwierzytelniony WebSocket.
- Tokeny OAuth są równoważne z zalogowaniem do konta sklepu — chroń wolumen `/data`.
- To niezoficjalne API. Zmiana aplikacji Lidl/Biedronka może wymagać aktualizacji endpointów lub wersji klienta.

## Inspiracja / podziękowania

Protokoły OAuth i endpointy opracowane m.in. na podstawie projektów open source: [lidl-plus](https://github.com/Andre0512/lidl-plus) (MIT), [home-assistant-mojabiedronka](https://github.com/Przemko92/home-assistant-mojabiedronka) (MIT) oraz [biedronka-client](https://github.com/Rei-x/biedronka-client) (MIT). Kod w tym repozytorium został napisany od nowa.
