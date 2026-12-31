"""Moja Biedronka (CMA20) OAuth flow, refresh and API session checks."""

from __future__ import annotations

import re
import time
from typing import Any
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
    jwt_exp,
)

AUTH_BASE = "https://konto.biedronka.pl"
REALM = "loyalty"
CLIENT_ID = "cma20"
REDIRECT_URI = "app://cma20.biedronka.pl"
TOKEN_URL = f"{AUTH_BASE}/realms/{REALM}/protocol/openid-connect/token"
AUTH_URL = f"{AUTH_BASE}/realms/{REALM}/protocol/openid-connect/auth"
API_BASE = "https://api.prod.biedronka.cloud/api/v8"

DEFAULT_APP_VERSION = "2.27.0"
KEYCLOAK_USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36"
)

_VERSION_RE = re.compile(r"(\d+(?:\.\d+)+)")


def _version_tuple(version: str | None) -> tuple[int, ...]:
    if not version:
        return ()
    try:
        return tuple(int(part) for part in version.strip().split("."))
    except ValueError:
        return ()


def _newer_version(current: str | None, candidate: str | None) -> str | None:
    if not candidate or not re.fullmatch(r"\d+(?:\.\d+)+", candidate.strip()):
        return None
    if _version_tuple(candidate) > _version_tuple(current):
        return candidate.strip()
    return None


def _required_version(headers: httpx.Headers, body: str) -> str | None:
    header = headers.get("min-supported-version-android")
    if header and _version_tuple(header):
        return header.strip()
    match = _VERSION_RE.search(body or "")
    return match.group(1) if match else None


def _masked(value: Any, visible: int = 4) -> str:
    text = str(value).strip()
    if not text:
        return ""
    if len(text) <= visible:
        return text
    return "•" * max(0, len(text) - visible) + text[-visible:]


class BiedronkaProvider(Provider):
    key = "biedronka"
    title = "Moja Biedronka"
    redirect_prefix = REDIRECT_URI

    def login_request(self) -> LoginRequest:
        verifier, challenge = generate_pkce()
        params = {
            "response_type": "code",
            "client_id": CLIENT_ID,
            "redirect_uri": REDIRECT_URI,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        return LoginRequest(url=f"{AUTH_URL}?{urlencode(params)}", verifier=verifier)

    def extract_code(self, url: str) -> str | None:
        if not url or not url.startswith(self.redirect_prefix):
            return None
        return extract_redirect_code(url, self.redirect_prefix)

    async def _token_request(self, data: dict[str, str], http: httpx.AsyncClient) -> dict:
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": KEYCLOAK_USER_AGENT,
            "Accept": "application/json",
        }
        try:
            response = await http.post(TOKEN_URL, data=data, headers=headers)
        except httpx.HTTPError as exc:
            raise ProviderError("Brak połączenia z serwerem logowania Biedronki.") from exc
        if response.status_code in (400, 401, 403):
            detail = None
            try:
                payload = response.json()
                detail = payload.get("error_description") or payload.get("error")
            except ValueError:
                pass
            raise AuthError(str(detail or "Biedronka odrzuciła token."))
        if response.status_code >= 400:
            raise ProviderError(f"Serwer logowania Biedronki zwrócił HTTP {response.status_code}.")
        try:
            payload = response.json()
        except ValueError as exc:
            raise ProviderError("Nieprawidłowa odpowiedź serwera logowania Biedronki.") from exc
        if not payload.get("access_token") or not payload.get("refresh_token"):
            raise ProviderError("Biedronka nie zwróciła kompletu tokenów.")
        return payload

    async def exchange_code(self, code: str, request: LoginRequest, http: httpx.AsyncClient) -> dict:
        payload = await self._token_request(
            {
                "grant_type": "authorization_code",
                "client_id": CLIENT_ID,
                "redirect_uri": REDIRECT_URI,
                "code": code,
                "code_verifier": request.verifier,
            },
            http,
        )
        expires_at = expires_at_from_response(payload, payload.get("access_token"))
        if expires_at is None:
            expires_at = time.time() + 300
        return {
            "access_token": payload["access_token"],
            "refresh_token": payload["refresh_token"],
            "id_token": payload.get("id_token"),
            "expires_at": expires_at,
            "app_version": DEFAULT_APP_VERSION,
        }

    async def refresh(self, tokens: dict, http: httpx.AsyncClient) -> dict:
        refresh_token = tokens.get("refresh_token")
        if not refresh_token:
            raise AuthError("Brak refresh tokenu Biedronki.")
        payload = await self._token_request(
            {
                "grant_type": "refresh_token",
                "client_id": CLIENT_ID,
                "redirect_uri": REDIRECT_URI,
                "refresh_token": refresh_token,
            },
            http,
        )
        expires_at = expires_at_from_response(payload, payload.get("access_token"))
        if expires_at is None:
            expires_at = jwt_exp(payload.get("access_token")) or (time.time() + 300)
        updated = dict(tokens)
        updated.update(
            {
                "access_token": payload["access_token"],
                "refresh_token": payload.get("refresh_token") or refresh_token,
                "id_token": payload.get("id_token") or tokens.get("id_token"),
                "expires_at": expires_at,
            }
        )
        return updated

    async def _api_get(
        self,
        path: str,
        tokens: dict,
        http: httpx.AsyncClient,
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[Any, dict]:
        updated = dict(tokens)
        app_version = str(updated.get("app_version") or DEFAULT_APP_VERSION)
        url = f"{API_BASE}/{path.lstrip('/')}"
        for attempt in range(2):
            headers = {
                "Authorization": f"Bearer {updated.get('access_token', '')}",
                "User-Agent": f"Android/{app_version}",
                "Accept-Language": "pl-PL",
                "Accept": "application/json",
            }
            if extra_headers:
                headers.update(extra_headers)
            try:
                response = await http.get(url, headers=headers)
            except httpx.HTTPError as exc:
                raise ProviderError("Brak połączenia z API Biedronki.") from exc
            if response.status_code == 401:
                raise AuthError("API Biedronki odrzuciło token.")
            if response.status_code == 426 and attempt == 0:
                required = _required_version(response.headers, response.text)
                newer = _newer_version(app_version, required)
                if newer:
                    app_version = newer
                    updated["app_version"] = newer
                    continue
                raise ProviderError("Aplikacja Biedronka wymaga nowszej wersji klienta.")
            if response.status_code >= 400:
                raise ProviderError(f"API Biedronki zwróciło HTTP {response.status_code}.")
            try:
                return response.json(), updated
            except ValueError as exc:
                raise ProviderError("Nieprawidłowa odpowiedź API Biedronki.") from exc
        raise ProviderError("Nie udało się pobrać danych z API Biedronki.")

    def _profile(self, payload: Any, tokens: dict) -> dict:
        profile: dict[str, Any] = {"label": "", "checked_at": time.time()}
        if isinstance(payload, dict):
            name = " ".join(
                str(payload.get(key)).strip()
                for key in ("first_name", "last_name")
                if payload.get(key)
            ).strip()
            email = payload.get("email")
            card = payload.get("card_number") or payload.get("cardNumber")
            phone = payload.get("phone") or payload.get("phone_number")
            if name:
                profile["label"] = name
            elif isinstance(email, str) and email:
                profile["label"] = email
            elif card:
                profile["label"] = f"Karta {_masked(card, 4)}"
            elif phone:
                profile["label"] = f"Tel. {_masked(phone, 3)}"
        if not profile["label"]:
            profile["label"] = "Konto Biedronka"
        return profile

    async def validate(self, tokens: dict, http: httpx.AsyncClient) -> tuple[dict, dict]:
        payload, updated = await self._api_get("users/me/?refresh=false", tokens, http)
        return self._profile(payload, updated), updated

    async def list_transactions(self, tokens: dict, http: httpx.AsyncClient, page: int = 1) -> tuple[dict, dict]:
        payload, updated = await self._api_get(f"transactions/?page={int(page)}", tokens, http)
        if not isinstance(payload, dict):
            raise ProviderError("Nieprawidłowa lista transakcji Biedronki.")
        return payload, updated

    async def transaction_details(
        self, tokens: dict, http: httpx.AsyncClient, transaction_id: str
    ) -> tuple[Any, dict]:
        return await self._api_get(
            f"transactions/{quote(str(transaction_id), safe='')}/", tokens, http
        )

    async def e_receipt(
        self,
        tokens: dict,
        http: httpx.AsyncClient,
        transaction_id: str,
        output_format: str = "json",
    ) -> tuple[Any, dict]:
        return await self._api_get(
            f"transactions/{quote(str(transaction_id), safe='')}/e-receipt/",
            tokens,
            http,
            extra_headers={"output-format": output_format},
        )
