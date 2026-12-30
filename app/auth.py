"""Signed cookies and short-lived magic links for the web panel."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from urllib.parse import urlencode

COOKIE_NAME = "paragony_auth"
MAGIC_TTL_SECONDS = 15 * 60


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode((value + padding).encode("ascii"))


def _sign(secret: str, payload: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), payload.encode("ascii"), hashlib.sha256).digest()
    return _b64encode(digest)


def _token(secret: str, claims: dict) -> str:
    payload = _b64encode(json.dumps(claims, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    return f"{payload}.{_sign(secret, payload)}"


def _verify(secret: str, token: str) -> dict | None:
    if not token or "." not in token:
        return None
    payload, signature = token.rsplit(".", 1)
    expected = _sign(secret, payload)
    if not hmac.compare_digest(signature, expected):
        return None
    try:
        claims = json.loads(_b64decode(payload))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(claims, dict):
        return None
    exp = claims.get("exp")
    if not isinstance(exp, (int, float)) or exp < time.time():
        return None
    return claims


def make_session_cookie(secret: str, ttl_seconds: int) -> str:
    now = int(time.time())
    return _token(secret, {"kind": "session", "iat": now, "exp": now + ttl_seconds, "n": secrets.token_hex(4)})


def verify_session_cookie(secret: str, token: str | None) -> bool:
    if not token:
        return False
    claims = _verify(secret, token)
    return bool(claims and claims.get("kind") == "session")


def make_magic_token(secret: str, chat_id: str, ttl_seconds: int = MAGIC_TTL_SECONDS) -> str:
    now = int(time.time())
    return _token(
        secret,
        {"kind": "magic", "chat": str(chat_id), "iat": now, "exp": now + ttl_seconds},
    )


def verify_magic_token(secret: str, token: str) -> str | None:
    claims = _verify(secret, token)
    if not claims or claims.get("kind") != "magic":
        return None
    chat = claims.get("chat")
    return str(chat) if chat is not None else None


def magic_url(public_url: str, secret: str, chat_id: str) -> str:
    token = make_magic_token(secret, chat_id)
    return f"{public_url.rstrip('/')}/auth/telegram?{urlencode({'token': token})}"


def password_matches(expected: str, supplied: str) -> bool:
    if not expected:
        return False
    return hmac.compare_digest(expected.encode("utf-8"), supplied.encode("utf-8"))
