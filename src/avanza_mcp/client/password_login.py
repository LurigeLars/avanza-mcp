"""Unattended Avanza login with username, password and a TOTP secret.

Protocol provenance: ``Qluxzz/avanza`` (MIT), the same historical flow that
``avanza-market-scan`` used before it became public-only. Only the login
itself lives here; the result is the same verified ``SessionMaterial`` that a
BankID login produces, so every downstream read keeps its existing allowlist.
"""

import asyncio
import base64
import binascii
import hashlib
import hmac
import struct
import time
from dataclasses import dataclass

from .bankid import (
    BankIDClient,
    BankIDError,
    BankIDErrorCode,
    SessionMaterial,
    _SessionInfo,
)

_CREDENTIALS_PATH = "/_api/authentication/sessions/usercredentials"
_TOTP_PATH = "/_api/authentication/sessions/totp"
# Avanza accepts 30-1440; the longest window keeps re-logins rare.
MAX_INACTIVE_MINUTES = 24 * 60
_TOTP_STEP_SECONDS = 30


class PasswordLoginError(Exception):
    """Safe login failure; never carries credentials or upstream payloads."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(f"Avanza password login failed: {code}")


@dataclass(frozen=True, repr=False)
class LoginCredentials:
    username: str
    password: str
    totp_secret: str

    def __repr__(self) -> str:
        return "LoginCredentials([REDACTED])"

    def __post_init__(self) -> None:
        for value in (self.username, self.password, self.totp_secret):
            if not isinstance(value, str) or not value or len(value) > 1024:
                raise ValueError("credentials must be non-empty strings")
        normalize_totp_secret(self.totp_secret)


def normalize_totp_secret(secret: str) -> bytes:
    """Decode a base32 TOTP secret as shown by Avanza (spaces/case tolerated)."""
    cleaned = "".join(secret.split()).upper().rstrip("=")
    if not cleaned:
        raise ValueError("empty TOTP secret")
    padded = cleaned + "=" * (-len(cleaned) % 8)
    try:
        key = base64.b32decode(padded, casefold=False)
    except (ValueError, binascii.Error):
        raise ValueError("TOTP secret is not valid base32") from None
    if len(key) < 10:
        raise ValueError("TOTP secret is too short")
    return key


def totp_code(secret: str, at: float | None = None, *, digits: int = 6) -> str:
    """RFC 6238 TOTP (SHA-1, 30 s, 6 digits), as Avanza's authenticator setup uses."""
    key = normalize_totp_secret(secret)
    counter = int((time.time() if at is None else at) // _TOTP_STEP_SECONDS)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(value % (10**digits)).zfill(digits)


def seconds_to_next_totp_window(now: float | None = None) -> float:
    now = time.time() if now is None else now
    return _TOTP_STEP_SECONDS - (now % _TOTP_STEP_SECONDS)


class PasswordLoginClient(BankIDClient):
    """One isolated username/password/TOTP login attempt."""

    def __init__(self, *, attempt_timeout: float = 90.0, **kwargs) -> None:
        super().__init__(attempt_timeout=attempt_timeout, **kwargs)

    async def login(
        self,
        credentials: LoginCredentials,
        *,
        _sleep=asyncio.sleep,
        _clock=time.time,
    ) -> SessionMaterial:
        if self._deadline is not None:
            raise PasswordLoginError("protocol")
        self._ensure_active()
        self._deadline = time.monotonic() + self._attempt_timeout
        try:
            return await self._login(credentials, _sleep=_sleep, _clock=_clock)
        except BankIDError as error:
            if error.upstream_status == 401:
                raise PasswordLoginError("invalid_credentials") from None
            if error.upstream_status == 403:
                # Avanza answers a wrong password with 401. A 403 is a block in
                # front of the login (bot or rate protection), so it gets the
                # short retry backoff, not the 6 h wrong-password lock.
                raise PasswordLoginError("forbidden") from None
            if error.code in {BankIDErrorCode.NETWORK, BankIDErrorCode.TIMEOUT}:
                raise PasswordLoginError("network") from None
            raise PasswordLoginError(error.code.value) from None

    async def _login(self, credentials, *, _sleep, _clock) -> SessionMaterial:
        response = await self._request(
            "POST",
            _CREDENTIALS_PATH,
            json={
                "maxInactiveMinutes": MAX_INACTIVE_MINUTES,
                "username": credentials.username,
                "password": credentials.password,
            },
        )
        body = self._json_object(response)
        header_token = response.headers.get("X-SecurityToken")
        two_factor = body.get("twoFactorLogin")
        if two_factor is not None:
            if not isinstance(two_factor, dict) or two_factor.get("method") != "TOTP":
                raise PasswordLoginError("unsupported_second_factor")
            header_token = await self._submit_totp(
                credentials, _sleep=_sleep, _clock=_clock
            )

        info = await self._get_session_info()
        if not info.verified:
            raise PasswordLoginError("session_unverified")
        if info.security_token is None and header_token and len(header_token) <= 4096:
            info = _SessionInfo(
                verified=True, user_id=info.user_id, security_token=header_token
            )
        return self._session_material(info)

    async def _submit_totp(self, credentials, *, _sleep, _clock) -> str | None:
        for attempt in range(2):
            code = totp_code(credentials.totp_secret, _clock())
            response = await self._request(
                "POST",
                _TOTP_PATH,
                json={"method": "TOTP", "totpCode": code},
                allowed_statuses={401} if attempt == 0 else None,
            )
            if response.status_code != 401:
                return response.headers.get("X-SecurityToken")
            # A code at the edge of its window can be rejected: wait for the
            # next window once, exactly as the reference client does.
            wait = seconds_to_next_totp_window(_clock()) + 1
            if time.monotonic() + wait >= (self._deadline or 0):
                raise PasswordLoginError("invalid_credentials")
            await _sleep(wait)
        raise PasswordLoginError("invalid_credentials")
