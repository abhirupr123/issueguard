"""API-key authentication with a role on the user.

Keys are high-entropy bearer tokens, not passwords, so they are stored as
HMAC-SHA256(pepper, key). The pepper is an env var. The raw key is never
stored and never logged. Human login (JWT or SSO) belongs with the review
UI; this stub is what the API and the worker trust today.
"""

import hashlib
import hmac
from collections.abc import Callable

from fastapi import Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from ipolens.config import Settings
from ipolens.domain import ROLES
from ipolens.errors import Forbidden, Unauthorized
from ipolens.models import User


def hash_api_key(key: str, pepper: str) -> str:
    return hmac.new(pepper.encode(), key.encode(), hashlib.sha256).hexdigest()


def parse_dev_keys(raw: str) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for part in raw.split(","):
        item = part.strip()
        if not item:
            continue
        role, separator, key = item.partition(":")
        role = role.strip()
        key = key.strip()
        if separator != ":" or role not in ROLES or not key:
            raise RuntimeError("DEV_API_KEYS entries must look like role:key")
        pairs.append((role, key))
    if not pairs:
        raise RuntimeError("DEV_API_KEYS is empty")
    return pairs


def seed_dev_users(settings: Settings, session: Session) -> None:
    if not settings.seed_dev_keys:
        return
    for role, key in parse_dev_keys(settings.dev_api_keys):
        digest = hash_api_key(key, settings.api_key_pepper)
        prefix = key[:8]
        email = f"{role}@ipolens.local"
        user = session.scalar(select(User).where(User.email == email))
        if user is None:
            session.add(
                User(
                    email=email,
                    display_name=f"Dev {role.title()}",
                    role=role,
                    api_key_hash=digest,
                    api_key_prefix=prefix,
                    is_active=True,
                )
            )
        else:
            user.api_key_hash = digest
            user.api_key_prefix = prefix
            user.role = role
            user.is_active = True
    session.commit()


def extract_api_key(request: Request) -> str:
    header = request.headers.get("authorization")
    x_key = request.headers.get("x-api-key")
    bearer: str | None = None
    if header:
        scheme, _, value = header.partition(" ")
        if scheme.lower() != "bearer" or not value.strip():
            raise Unauthorized("invalid authorization scheme")
        bearer = value.strip()
    if x_key is not None:
        supplied = x_key.strip()
        if bearer is not None and not hmac.compare_digest(bearer, supplied):
            raise Unauthorized("conflicting credentials")
        bearer = bearer or supplied
    if not bearer:
        raise Unauthorized("missing api key")
    if len(bearer) > 512:
        raise Unauthorized("invalid api key")
    return bearer


def authenticate(session: Session, request: Request, settings: Settings) -> User:
    key = extract_api_key(request)
    digest = hash_api_key(key, settings.api_key_pepper)
    user = session.scalar(select(User).where(User.api_key_hash == digest))
    if user is None or not user.is_active:
        raise Unauthorized("invalid api key")
    return user


def require_roles(*roles: str) -> Callable[..., User]:
    allowed = set(roles) | {"admin"}

    def _dependency(user: User) -> User:
        if user.role not in allowed:
            raise Forbidden("role is not allowed to do this")
        return user

    return _dependency
