"""Opt-in unattended re-login for the persistent session mode.

When the owner has stored username, password and TOTP secret in the native
OS credential store (``avanza-mcp-login-setup``), an expired or missing
persistent session is replaced by a fresh password+TOTP login instead of
failing with ``auth_expired``. Nothing here is reachable from MCP tools: the
credentials are only written by the local setup program and only read by the
isolated auth worker.

Failed logins are throttled through a small non-secret state file shared by
all worker processes, so a wrong password cannot trigger repeated attempts
(and an Avanza account lock) from automatic jobs.
"""

import asyncio
import json
import os
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from pydantic import BaseModel, ConfigDict, ValidationError

from ..client.bankid import SessionMaterial
from ..client.password_login import (
    LoginCredentials,
    PasswordLoginClient,
    PasswordLoginError,
)
from .store import (
    AuthStoreError,
    CredentialBackend,
    cache_directory,
    create_credential_backend,
    same_session,
)

_SERVICE = "avanza-mcp"
_ACCOUNT = "avanza-password-login-v1"
_MAX_RECORD_BYTES = 8 * 1024

# Wrong credentials need the owner; anything else is retried soon.
_INVALID_CREDENTIALS_BACKOFF_SECONDS = 6 * 60 * 60
_OTHER_FAILURE_BACKOFF_SECONDS = 2 * 60
# One login attempt may take up to 90 s; waiters give up a little after that.
_LOGIN_LOCK_WAIT_SECONDS = 150.0


class _CredentialRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str
    password: str
    totp_secret: str


class LoginCredentialStore:
    def __init__(self, backend: CredentialBackend) -> None:
        self._backend = backend

    async def load(self) -> LoginCredentials | None:
        payload = await self._call(self._backend.get_password, _SERVICE, _ACCOUNT)
        if payload is None:
            return None
        if len(payload.encode("utf-8")) > _MAX_RECORD_BYTES:
            raise AuthStoreError
        try:
            record = _CredentialRecord.model_validate_json(payload)
            return LoginCredentials(
                record.username, record.password, record.totp_secret
            )
        except (ValidationError, ValueError, TypeError):
            raise AuthStoreError from None

    async def save(self, credentials: LoginCredentials) -> None:
        payload = _CredentialRecord(
            username=credentials.username,
            password=credentials.password,
            totp_secret=credentials.totp_secret,
        ).model_dump_json()
        await self._call(self._backend.set_password, _SERVICE, _ACCOUNT, payload)
        if await self._call(self._backend.get_password, _SERVICE, _ACCOUNT) != payload:
            raise AuthStoreError

    async def delete(self) -> None:
        if await self._call(self._backend.get_password, _SERVICE, _ACCOUNT) is None:
            return
        await self._call(self._backend.delete_password, _SERVICE, _ACCOUNT)
        if await self._call(self._backend.get_password, _SERVICE, _ACCOUNT) is not None:
            raise AuthStoreError

    @staticmethod
    async def _call(function, *args):
        try:
            return await asyncio.to_thread(function, *args)
        except Exception as error:
            raise AuthStoreError from error


def create_login_credential_store() -> LoginCredentialStore:
    return LoginCredentialStore(create_credential_backend())


def _backoff_path() -> Path:
    return cache_directory() / "password-login-backoff.json"


def _login_lock_path() -> Path:
    return cache_directory() / "password-login.lock"


class _LoginLockUnavailable(Exception):
    pass


def _try_lock(descriptor: int) -> bool:
    try:
        if sys.platform == "win32":
            import msvcrt

            os.lseek(descriptor, 0, os.SEEK_SET)
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _unlock(descriptor: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        os.lseek(descriptor, 0, os.SEEK_SET)
        msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(descriptor, fcntl.LOCK_UN)


@asynccontextmanager
async def _login_lock() -> AsyncIterator[None]:
    """Let only one process at a time (re)check the session and log in.

    Without it, every worker that sees the same expired session logs in on its
    own, and with a wrong password several failed attempts reach Avanza before
    the first one has written the backoff file.
    """
    path = _login_lock_path()
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        raise _LoginLockUnavailable from None
    try:
        deadline = time.monotonic() + _LOGIN_LOCK_WAIT_SECONDS
        while not _try_lock(descriptor):
            if time.monotonic() >= deadline:
                raise _LoginLockUnavailable
            await asyncio.sleep(0.5)
        try:
            yield
        finally:
            try:
                _unlock(descriptor)
            except OSError:
                # Closing the descriptor below releases the lock anyway.
                pass
    finally:
        os.close(descriptor)


def read_backoff(path: Path | None = None, *, now: float | None = None) -> str | None:
    """Return the failure code while a previous failure still blocks retries."""
    path = path or _backoff_path()
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        until = float(state["until"])
        code = str(state["code"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return code if (time.time() if now is None else now) < until else None


def _write_backoff(code: str, path: Path | None = None) -> None:
    path = path or _backoff_path()
    seconds = (
        _INVALID_CREDENTIALS_BACKOFF_SECONDS
        if code == "invalid_credentials"
        else _OTHER_FAILURE_BACKOFF_SECONDS
    )
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps({"code": code, "until": time.time() + seconds}),
            encoding="utf-8",
        )
        os.replace(temporary, path)
    except OSError:
        # Best effort: without the file the next job may retry one login sooner.
        pass


def clear_backoff(path: Path | None = None) -> None:
    try:
        (path or _backoff_path()).unlink()
    except OSError:
        # Already absent (or unremovable): read_backoff ignores stale state anyway.
        pass


async def login_with_credentials(credentials: LoginCredentials) -> SessionMaterial:
    client = PasswordLoginClient()
    try:
        return await client.login(credentials)
    finally:
        await client.aclose()


async def auto_login(
    session_store,
    *,
    expired: SessionMaterial | None = None,
    credential_store: LoginCredentialStore | None = None,
) -> tuple[SessionMaterial | None, str | None]:
    """Log in again when unattended login is configured.

    ``expired`` is the session the caller found expired; it is deleted here,
    under the login lock, only if it is still the stored one. A different
    stored session means another process already logged in, and it is reused.

    Returns ``(session, None)`` on success, ``(None, None)`` when no login
    credentials are stored (callers keep their BankID behaviour), and
    ``(None, code)`` for a safe failure code.
    """
    try:
        store = credential_store or create_login_credential_store()
        credentials = await store.load()
    except AuthStoreError:
        # Unattended login is optional: without a readable credential store
        # callers keep their normal BankID expiry behaviour.
        return None, None
    if credentials is None:
        return None, None

    try:
        async with _login_lock():
            return await _login_locked(session_store, credentials, expired)
    except _LoginLockUnavailable:
        return None, "password_login_busy"


async def _login_locked(session_store, credentials, expired):
    try:
        current = await session_store.load()
        if current is not None:
            if expired is None or not same_session(current, expired):
                return current, None
            await session_store.delete()
    except AuthStoreError:
        return None, "credential_store"

    blocked = read_backoff()
    if blocked is not None:
        return None, f"password_login_{blocked}"

    try:
        session = await login_with_credentials(credentials)
    except PasswordLoginError as error:
        _write_backoff(error.code)
        return None, f"password_login_{error.code}"

    try:
        await session_store.save(session)
    except AuthStoreError:
        return None, "credential_store"
    clear_backoff()
    return session, None
