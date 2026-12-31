"""Lidl Plus native-client OAuth flow and token refresh."""

from __future__ import annotations

import base64
import secrets
import time
import uuid
from urllib.parse import quote, urlencode

import httpx

from .base import (
    AuthError,
    LoginRequest,
    Provider,
    ProviderError,
    expires_at_from_response,
    extract_redirect_code,
    generate_pkce,
    jwt_claims,
)

AUTH_BASE = "https://accounts.lidl.com"
TICKETS_BASE = "https://tickets.lidlplus.com"
CLIENT_ID = "LidlPlusNativeClient"
CLIENT_SECRET = "secret"
REDIRECT_URI = "com.lidlplus.app://callback"
SCOPES = "openid profile offline_access lpprofile lpapis"

APP_VERSION = "16.40.20"
USER_AGENT = (
    "LidlSocialInternacional/16.40.20 (com.lidl.eci.lidl.plus; build:1378; "
    "iOS 17.3.1) Alamofire/5.10.2"
)


def _basic_auth() -> str:
    return base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode("ascii")).decode("ascii")


class LidlProvider(Provider):
    key = "lidl"
    title = "Lidl Plus"
    redirect_prefix = "com.lidlplus.app://"

    def __init__(self, country: str = "PL") -> None:
        self.country = country.upper()

    def login_request(self) -> LoginRequest:
        verifier, challenge = generate_pkce()
        state = secrets.token_urlsafe(24)
        nonce = secrets.token_urlsafe(24)
        params = {
            "client_id": CLIENT_ID,
            "redirect_uri": REDIRECT_URI,
            "response_type": "code",
            "scope": SCOPES,
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "language": f"{self.country.lower()}-{self.country}",
            "Country": self.country,
            "track": "true",
        }
        return LoginRequest(
            url=f"{AUTH_BASE}/connect/authorize?{urlencode(params)}",
            verifier=verifier,
            state=state,
            data={"device_id": str(uuid.uuid4()).upper(), "nonce": nonce},
        )

    def extract_code(self, url: str) -> str | None:
        return extract_redirect_code(url, self.redirect_prefix)

    async def _token_request(self, data: dict[str, str], http: httpx.AsyncClient) -> dict:
        headers = {
            "Authorization": f"Basic {_basic_auth()}",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "Accept": "application/json",
        }
        try:
            response = await http.post(f"{AUTH_BASE}/connect/token", headers=headers, data=data)
        except httpx.HTTPError as exc:
            raise ProviderError("Brak połączenia z serwerem logowania Lidl.") from exc
        if response.status_code in (400, 401, 403):
            try:
                detail = response.json().get("error_description") or response.json().get("error")
            except ValueError:
                detail = None
            raise AuthError(str(detail or "Lidl odrzucił token."))
        if response.status_code >= 400:
            raise ProviderError(f"Serwer logowania Lidl zwrócił HTTP {response.status_code}.")
        try:
            return response.json()
        except ValueError as exc:
            raise ProviderError("Nieprawidłowa odpowiedź serwera logowania Lidl.") from exc

    async def exchange_code(self, code: str, request: LoginRequest, http: httpx.AsyncClient) -> dict:
        payload = await self._token_request(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT_URI,
                "code_verifier": request.verifier,
            },
            http,
        )
        if not payload.get("access_token"):
            raise ProviderError("Lidl nie zwrócił tokenu dostępu.")
        expires_at = expires_at_from_response(payload, payload.get("access_token"))
        if expires_at is None:
            expires_at = time.time() + 3600
        tokens = {
            "access_token": payload["access_token"],
            "refresh_token": payload.get("refresh_token"),
            "id_token": payload.get("id_token"),
            "expires_at": expires_at,
            "device_id": request.data.get("device_id") or str(uuid.uuid4()).upper(),
            "country": self.country,
        }
        if payload.get("refresh_token"):
            tokens["refresh_token_expires_at"] = time.time() + 30 * 24 * 3600
        return tokens

    async def refresh(self, tokens: dict, http: httpx.AsyncClient) -> dict:
        refresh_token = tokens.get("refresh_token")
        if not refresh_token:
            raise AuthError("Brak refresh tokenu Lidl.")
        payload = await self._token_request(
            {"grant_type": "refresh_token", "refresh_token": refresh_token},
            http,
        )
        if not payload.get("access_token"):
            raise ProviderError("Lidl nie zwrócił nowego tokenu dostępu.")
        expires_at = expires_at_from_response(payload, payload.get("access_token"))
        if expires_at is None:
            expires_at = time.time() + 3600
        updated = dict(tokens)
        updated.update(
            {
                "access_token": payload["access_token"],
                "refresh_token": payload.get("refresh_token") or refresh_token,
                "id_token": payload.get("id_token") or tokens.get("id_token"),
                "expires_at": expires_at,
            }
        )
        if payload.get("refresh_token"):
            updated["refresh_token_expires_at"] = time.time() + 30 * 24 * 3600
        return updated

    def _api_headers(self, tokens: dict) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {tokens.get('access_token', '')}",
            "User-Agent": USER_AGENT,
            "Accept": "*/*",
            "Accept-Language": "pl-pl",
            "App-Version": APP_VERSION,
            "Operating-System": "iOS",
            "App": "com.lidl.eci.lidl.plus",
            "Deviceid": str(tokens.get("device_id") or uuid.uuid4()).upper(),
            "Brand": "Apple",
        }

    def _profile_label(self, tokens: dict) -> str:
        for token_name in ("id_token", "access_token"):
            claims = jwt_claims(tokens.get(token_name))
            if not claims:
                continue
            email = claims.get("email")
            if isinstance(email, str) and email:
                return email
            name = " ".join(
                str(part)
                for part in (claims.get("given_name"), claims.get("family_name"))
                if isinstance(part, str) and part
            ).strip()
            if name:
                return name
            for key in ("name", "preferred_username"):
                value = claims.get(key)
                if isinstance(value, str) and value:
                    return value
        return ""

    async def validate(self, tokens: dict, http: httpx.AsyncClient) -> tuple[dict, dict]:
        url = f"{TICKETS_BASE}/api/v2/{self.country}/tickets"
        try:
            response = await http.get(
                url,
                params={"onlyFavorite": "false", "pageNumber": "1"},
                headers=self._api_headers(tokens),
            )
        except httpx.HTTPError as exc:
            raise ProviderError("Brak połączenia z API Lidl.") from exc
        if response.status_code in (401, 403):
            raise AuthError("API Lidl odrzuciło token.")
        if response.status_code >= 400:
            raise ProviderError(f"API Lidl zwróciło HTTP {response.status_code}.")
        try:
            body = response.json()
        except ValueError as exc:
            raise ProviderError("Nieprawidłowa odpowiedź API Lidl.") from exc
        profile = {
            "label": self._profile_label(tokens),
            "tickets_total": body.get("totalCount") if isinstance(body, dict) else None,
            "checked_at": time.time(),
        }
        return profile, tokens

    async def list_receipts(
        self, tokens: dict, http: httpx.AsyncClient, page: int = 1
    ) -> dict:
        url = f"{TICKETS_BASE}/api/v2/{self.country}/tickets"
        headers = self._api_headers(tokens)
        try:
            response = await http.get(
                url,
                params={"onlyFavorite": "false", "pageNumber": str(page)},
                headers=headers,
            )
        except httpx.HTTPError as exc:
            raise ProviderError("Brak połączenia z API Lidl.") from exc
        if response.status_code in (401, 403):
            raise AuthError("API Lidl odrzuciło token.")
        if response.status_code >= 400:
            raise ProviderError(f"API Lidl zwróciło HTTP {response.status_code}.")
        try:
            payload = response.json()
        except ValueError as exc:
            raise ProviderError("Nieprawidłowa odpowiedź API Lidl.") from exc
        if not isinstance(payload, dict):
            raise ProviderError("Nieprawidłowa lista paragonów Lidl.")
        return payload

    async def receipt_details(
        self, tokens: dict, http: httpx.AsyncClient, ticket_id: str
    ) -> dict:
        url = f"{TICKETS_BASE}/api/v3/{self.country}/tickets/{quote(str(ticket_id), safe='')}"
        headers = self._api_headers(tokens)
        headers["Accept-Language"] = self.country.lower()
        try:
            response = await http.get(url, headers=headers)
        except httpx.HTTPError as exc:
            raise ProviderError("Brak połączenia z API Lidl.") from exc
        if response.status_code in (401, 403):
            raise AuthError("API Lidl odrzuciło token.")
        if response.status_code >= 400:
            raise ProviderError(f"API Lidl zwróciło HTTP {response.status_code} dla paragonu {ticket_id}.")
        try:
            payload = response.json()
        except ValueError as exc:
            raise ProviderError("Nieprawidłowa odpowiedź szczegółów paragonu Lidl.") from exc
        if not isinstance(payload, dict):
            raise ProviderError("Nieprawidłowe szczegóły paragonu Lidl.")
        return payload
