"""Password hashing (scrypt) and opaque bearer tokens (stored hashed)."""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from datetime import timedelta

from sqlalchemy import select

from .config import settings
from .db import ApiToken, User, as_aware, session_scope, utcnow

_N, _R, _P = 2**14, 8, 1


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(dk).decode()


def verify_password(password: str, stored: str | None) -> bool:
    if not stored or not stored.startswith("scrypt$"):
        return False
    _, salt_b64, dk_b64 = stored.split("$")
    dk = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt_b64), n=_N, r=_R, p=_P, dklen=32)
    return hmac.compare_digest(dk, base64.b64decode(dk_b64))


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def issue_token(session, user_id: int, label: str = "session") -> str:
    token = "twg_" + secrets.token_urlsafe(32)
    session.add(ApiToken(
        user_id=user_id, token_hash=_hash_token(token), label=label,
        expires_at=utcnow() + timedelta(days=settings.token_ttl_days),
    ))
    return token


def user_id_for_token(token: str | None) -> int | None:
    if not token or not token.startswith("twg_"):
        return None
    with session_scope() as s:
        row = s.scalar(select(ApiToken).where(ApiToken.token_hash == _hash_token(token)))
        if not row or row.revoked or as_aware(row.expires_at) < utcnow():
            return None
        if not s.get(User, row.user_id):
            return None
        return row.user_id


def revoke_token(token: str) -> None:
    with session_scope() as s:
        row = s.scalar(select(ApiToken).where(ApiToken.token_hash == _hash_token(token)))
        if row:
            row.revoked = True


def bearer_from_header(value: str | None) -> str | None:
    if not value:
        return None
    parts = value.split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return None
