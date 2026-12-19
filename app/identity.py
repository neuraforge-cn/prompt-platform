"""核对发布环境里已登录的访问者。本地开发不要求登录头。"""

from __future__ import annotations

import os
import threading
import time

import httpx
import jwt
from jwt import PyJWKClient

_lock = threading.Lock()
_jwk_client: PyJWKClient | None = None
_jwk_issuer = ""


def published() -> bool:
    return (os.environ.get("CURSOR_APP_ID") or "").strip() != ""


def _issuer() -> str:
    return (os.environ.get("CURSOR_APP_IDENTITY_ISSUER") or "").strip().rstrip("/")


def _token_from_headers(headers) -> str:
    token = (headers.get("x-cursor-identity-v2") or headers.get("x-cursor-identity") or "").strip()
    return token


def _client(issuer: str) -> PyJWKClient:
    global _jwk_client, _jwk_issuer
    with _lock:
        if _jwk_client is None or _jwk_issuer != issuer:
            _jwk_client = PyJWKClient(issuer + "/keys", cache_keys=True, lifespan=300)
            _jwk_issuer = issuer
        return _jwk_client


def verify_viewer(headers) -> dict | None:
    """返回已验证的访问者；未发布时返回本地访问标记；发布后校验失败返回 None。"""
    if not published():
        return {"verified": True, "local": True}
    app_id = (os.environ.get("CURSOR_APP_ID") or "").strip()
    issuer = _issuer()
    token = _token_from_headers(headers)
    if not app_id or not issuer or not token:
        return None
    try:
        signing_key = _client(issuer).get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            audience=app_id,
            issuer=issuer,
            leeway=60,
            options={"require": ["exp", "sub", "aud", "iss"]},
        )
    except (jwt.PyJWTError, httpx.HTTPError, OSError, ValueError):
        return None
    subject = str(claims.get("sub") or "").strip()
    if not subject:
        return None
    if int(claims.get("exp") or 0) + 60 < int(time.time()):
        return None
    return {"verified": True, "sub": subject}
