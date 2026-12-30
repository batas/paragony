"""Common types and helpers for receipt-provider clients."""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlsplit

import httpx


class AuthError(Exception):
    """The provider rejected the credentials or tokens; a new login is needed."""


class ProviderError(Exception):
    """A transient or unexpected provider/API error."""


@dataclass
class LoginRequest:
    url: str
    verifier: str
    state: str | None = None
    data: dict[str, str] = field(default_factory=dict)


def generate_pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    return verifier, challenge


def jwt_claims(token: str | None) -> dict:
    if not token or token.count(".") < 2:
        return {}
    try:
        payload = token.split(".")[1]
        padded = payload + "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
    except (ValueError, json.JSONDecodeError):
        return {}
    return claims if isinstance(claims, dict) else {}


def jwt_exp(token: str | None) -> float | None:
    exp = jwt_claims(token).get("exp")
    return float(exp) if isinstance(exp, (int, float)) else None


def expires_at_from_response(payload: dict, access_token: str | None) -> float | None:
    expires_in = payload.get("expires_in")
    if isinstance(expires_in, (int, float)) and expires_in > 0:
        return time.time() + float(expires_in)
    return jwt_exp(access_token)


def extract_redirect_code(url: str, redirect_prefix: str) -> str | None:
    if not url or not url.startswith(redirect_prefix):
        return None
    parsed = urlsplit(url)
    query = parse_qs(parsed.query)
    code = (query.get("code") or [None])[0]
    if code:
        return code
    if parsed.fragment:
        fragment = parse_qs(parsed.fragment)
        return (fragment.get("code") or [None])[0]
    return None


def redirect_state(url: str) -> str | None:
    parsed = urlsplit(url)
    query = parse_qs(parsed.query)
    return (query.get("state") or [None])[0]


class Provider(ABC):
    key: str
    title: str
    redirect_prefix: str

    @abstractmethod
    def login_request(self) -> LoginRequest: ...

    @abstractmethod
    def extract_code(self, url: str) -> str | None: ...

    @abstractmethod
    async def exchange_code(self, code: str, request: LoginRequest, http: httpx.AsyncClient) -> dict: ...

    @abstractmethod
    async def refresh(self, tokens: dict, http: httpx.AsyncClient) -> dict: ...

    @abstractmethod
    async def validate(self, tokens: dict, http: httpx.AsyncClient) -> tuple[dict, dict]:
        """Call a lightweight authenticated endpoint.

        Returns (profile_summary, possibly_updated_tokens).
        Raises AuthError when the session is no longer valid.
        """

    def expires_at(self, tokens: dict) -> float:
        exp = tokens.get("expires_at")
        if isinstance(exp, (int, float)):
            return float(exp)
        derived = jwt_exp(tokens.get("access_token"))
        return derived if derived is not None else 0.0

    def is_expiring(self, tokens: dict, margin_seconds: int) -> bool:
        expires_at = self.expires_at(tokens)
        return expires_at <= time.time() + margin_seconds
