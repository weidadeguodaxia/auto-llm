"""Administrator sessions and Bearer parsing; business grants are checked separately."""
from __future__ import annotations

import hashlib
import hmac
import math
import os
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import urlsplit

from fastapi import HTTPException, Request

ADMIN_COOKIE = "auto_llm_admin"
_PASSWORD_ROUNDS = 600_000
_MAX_SESSIONS = 64
_MAX_LOGIN_SOURCES = 256


@dataclass(frozen=True)
class SecuritySettings:
    mode: Literal["demo", "managed"] = "demo"
    admin_password_hash: str = field(default="", repr=False)
    cookie_secure: bool = True
    session_ttl_seconds: float = 28_800
    idle_seconds: float = 1_800

    def __post_init__(self) -> None:
        if self.mode not in {"demo", "managed"} or type(self.cookie_secure) is not bool:
            raise ValueError("管理安全模式或 Cookie 配置无效")
        for value in (self.session_ttl_seconds, self.idle_seconds):
            if type(value) not in {int, float} or not 0 < value <= 604_800 or not math.isfinite(value):
                raise ValueError("管理会话有效期必须是 7 天以内的正数")


def load_security_settings() -> SecuritySettings:
    """Read process settings only; never open or rewrite a real .env file."""
    mode = os.environ.get("AUTO_LLM_MODE", "demo").strip().lower()
    secure = os.environ.get("AUTO_LLM_COOKIE_SECURE", "true").strip().lower()
    if secure not in {"true", "false", "1", "0", "yes", "no", "on", "off"}:
        raise ValueError("AUTO_LLM_COOKIE_SECURE 必须是布尔值")
    return SecuritySettings(
        mode=mode,
        admin_password_hash=os.environ.get("AUTO_LLM_ADMIN_PASSWORD_HASH", "").strip(),
        cookie_secure=secure in {"true", "1", "yes", "on"},
    )


def _password_bytes(password: object) -> bytes | None:
    if not isinstance(password, str) or not password.strip() or len(password) > 4096:
        return None
    try:
        return password.encode("utf-8")
    except UnicodeError:
        return None


def make_password_hash(password: str) -> str:
    """Generate a salted PBKDF2 hash for offline provisioning; never persist it here."""
    encoded = _password_bytes(password)
    if encoded is None:
        raise ValueError("密码不能为空，且不能超过 4096 字符")
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", encoded, salt, _PASSWORD_ROUNDS)
    return f"pbkdf2_sha256${_PASSWORD_ROUNDS}${salt.hex()}${digest.hex()}"


def _parse_password_hash(value: object) -> tuple[int, bytes, bytes] | None:
    if not isinstance(value, str):
        return None
    parts = value.split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
        return None
    try:
        rounds = int(parts[1])
        if not 100_000 <= rounds <= 2_000_000 or len(parts[2]) != 32 or len(parts[3]) != 64:
            return None
        if any(character not in "0123456789abcdefABCDEF" for character in parts[2] + parts[3]):
            return None
        return rounds, bytes.fromhex(parts[2]), bytes.fromhex(parts[3])
    except ValueError:
        return None


@dataclass(frozen=True)
class ProxyContext:
    api_key: str = field(repr=False)
    identity: str


@dataclass
class _Session:
    csrf_token: str = field(repr=False)
    created_at: float
    last_seen: float


class Security:
    def __init__(self, settings: SecuritySettings):
        self.settings = settings
        self._password = _parse_password_hash(settings.admin_password_hash)
        self._identity_secret = secrets.token_bytes(32)
        self._sessions: dict[str, _Session] = {}
        self._login_failures: dict[str, list[float]] = {}
        self._lock = threading.RLock()
        self._password_slots = threading.BoundedSemaphore(2)

    @property
    def configured(self) -> bool:
        return self.settings.mode == "demo" or self._password is not None

    def _require_configured(self) -> None:
        if not self.configured:
            raise HTTPException(503, "管理登录尚未配置")

    @staticmethod
    def _check_origin(request: Request) -> None:
        if request.headers.get("sec-fetch-site", "").lower() == "cross-site":
            raise HTTPException(403, "拒绝跨站管理请求")
        origin = request.headers.get("origin")
        if origin is None:
            return
        try:
            parsed = urlsplit(origin)
            if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username
                    or parsed.password or parsed.path not in {"", "/"} or parsed.query or parsed.fragment):
                raise ValueError
            received = (parsed.scheme, parsed.hostname.lower(), parsed.port or (443 if parsed.scheme == "https" else 80))
            expected = (request.url.scheme, request.url.hostname.lower(),
                        request.url.port or (443 if request.url.scheme == "https" else 80))
            if received != expected:
                raise ValueError
        except (ValueError, AttributeError):
            raise HTTPException(403, "拒绝跨站管理请求") from None

    def _prune(self, now: float) -> None:
        expired = [digest for digest, session in self._sessions.items()
                   if now - session.created_at >= self.settings.session_ttl_seconds
                   or now - session.last_seen >= self.settings.idle_seconds]
        for digest in expired:
            del self._sessions[digest]

    @staticmethod
    def _cookie_digest(request: Request) -> str | None:
        token = request.cookies.get(ADMIN_COOKIE, "")
        if not token or len(token) > 256:
            return None
        return hashlib.sha256(token.encode("utf-8", errors="replace")).hexdigest()

    def _session(self, request: Request, *, touch: bool = True) -> _Session | None:
        with self._lock:
            now = time.monotonic()
            self._prune(now)
            session = self._sessions.get(self._cookie_digest(request))
            if session is not None and touch:
                session.last_seen = now
            return session

    def status(self, request: Request) -> dict:
        self._check_origin(request)
        session = self._session(request) if self.settings.mode == "managed" else None
        return {"mode": self.settings.mode, "configured": self.configured,
                "authenticated": self.settings.mode == "demo" or session is not None,
                "csrf_token": session.csrf_token if session else None}

    def _login_source(self, request: Request) -> str:
        source = request.client.host if request.client else "unknown"
        return hmac.new(self._identity_secret, source.encode(), hashlib.sha256).hexdigest()

    def login(self, request: Request, password: str) -> tuple[str, str]:
        self._check_origin(request)
        self._require_configured()
        if self.settings.mode != "managed":
            raise HTTPException(409, "演示模式无需管理登录")
        source = self._login_source(request)
        with self._lock:
            now = time.monotonic()
            self._login_failures = {key: [stamp for stamp in stamps if now - stamp < 60]
                                    for key, stamps in self._login_failures.items()
                                    if any(now - stamp < 60 for stamp in stamps)}
            if len(self._login_failures.get(source, [])) >= 10:
                raise HTTPException(429, "登录尝试过于频繁，请稍后重试", headers={"Retry-After": "60"})
        encoded = _password_bytes(password)
        rounds, salt, expected = self._password
        # Invalid input still performs one bounded password calculation.
        if not self._password_slots.acquire(blocking=False):
            raise HTTPException(429, "登录服务繁忙，请稍后重试", headers={"Retry-After": "1"})
        try:
            actual = hashlib.pbkdf2_hmac("sha256", encoded if encoded is not None else b"", salt, rounds)
        finally:
            self._password_slots.release()
        if encoded is None or not hmac.compare_digest(actual, expected):
            with self._lock:
                if source not in self._login_failures and len(self._login_failures) >= _MAX_LOGIN_SOURCES:
                    del self._login_failures[next(iter(self._login_failures))]
                self._login_failures[source] = (self._login_failures.get(source, []) + [time.monotonic()])[-10:]
            raise HTTPException(401, "管理员凭据无效")
        token, csrf_token = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        with self._lock:
            now = time.monotonic()
            self._prune(now)
            self._login_failures.pop(source, None)
            self._sessions.pop(self._cookie_digest(request), None)
            if len(self._sessions) >= _MAX_SESSIONS:
                oldest = min(self._sessions, key=lambda digest: self._sessions[digest].last_seen)
                del self._sessions[oldest]
            self._sessions[hashlib.sha256(token.encode()).hexdigest()] = _Session(csrf_token, now, now)
        return token, csrf_token

    def require_admin(self, request: Request) -> None:
        self._check_origin(request)
        self._require_configured()
        if self.settings.mode == "demo":
            return
        with self._lock:
            session = self._session(request, touch=False)
            if session is None:
                raise HTTPException(401, "请先登录管理界面")
            if request.method.upper() not in {"GET", "HEAD", "OPTIONS"}:
                supplied = request.headers.get("x-csrf-token", "")
                if len(supplied) > 256 or not hmac.compare_digest(supplied.encode("utf-8"), session.csrf_token.encode()):
                    raise HTTPException(403, "管理请求校验失败")
            session.last_seen = time.monotonic()

    def logout(self, request: Request) -> None:
        self.require_admin(request)
        with self._lock:
            self._sessions.pop(self._cookie_digest(request), None)

    def proxy_context(self, request: Request) -> ProxyContext:
        authorization = request.headers.get("authorization", "")
        parts = authorization.split()
        if not authorization and self.settings.mode == "demo":
            return ProxyContext(api_key="", identity="demo")
        if (len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1]
                or len(parts[1]) > 4096 or any(not 33 <= ord(char) <= 126 for char in parts[1])):
            raise HTTPException(401, "需要有效的虚拟 API Key",
                                headers={"WWW-Authenticate": "Bearer"})
        key = parts[1]
        identity = hmac.new(self._identity_secret, b"proxy:" + key.encode(), hashlib.sha256).hexdigest()
        return ProxyContext(api_key=key, identity=identity)
