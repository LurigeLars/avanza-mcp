"""Offline tests for unattended username/password/TOTP login."""

import asyncio
import json

import httpx
import pytest

from avanza_mcp.auth import password_login, worker
from avanza_mcp.auth.store import AuthStoreError
from avanza_mcp.client.bankid import SessionMaterial
from avanza_mcp.client.password_login import (
    LoginCredentials,
    PasswordLoginClient,
    PasswordLoginError,
    totp_code,
)

CREDS = "/_api/authentication/sessions/usercredentials"
TOTP = "/_api/authentication/sessions/totp"
INFO = "/_api/authentication/session/info/session"
# RFC 6238 SHA-1 test key "12345678901234567890" in base32.
RFC_SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"


def info(logged_in=True, token="synthetic-token"):
    return {
        "user": {"loggedIn": logged_in, "id": "u1" if logged_in else None,
                 "securityToken": token if logged_in else "-"},
        "isContextVerifiedWithBackend": logged_in,
    }


def creds():
    return LoginCredentials("user", "pw", RFC_SECRET)


@pytest.mark.parametrize(
    "at,expected",
    [(59, "287082"), (1111111109, "081804"), (1234567890, "005924"), (2000000000, "279037")],
)
def test_totp_matches_rfc6238_vectors(at, expected):
    assert totp_code(RFC_SECRET, at) == expected


def test_totp_secret_tolerates_spaces_and_case():
    assert totp_code("gezd gnbv gy3t qojq gezd gnbv gy3t qojq", 59) == "287082"


def test_credentials_repr_is_redacted_and_secret_validated():
    assert "pw" not in repr(creds())
    with pytest.raises(ValueError):
        LoginCredentials("user", "pw", "not base32 !!")


async def test_login_posts_credentials_then_totp_and_verifies():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.url.path == CREDS:
            body = json.loads(request.content)
            assert body == {"maxInactiveMinutes": 1440, "username": "user", "password": "pw"}
            return httpx.Response(200, json={"twoFactorLogin": {"method": "TOTP"}})
        if request.url.path == TOTP:
            body = json.loads(request.content)
            assert body == {"method": "TOTP", "totpCode": "287082"}
            return httpx.Response(200, json={}, headers={"X-SecurityToken": "hdr"})
        return httpx.Response(200, json=info())

    client = PasswordLoginClient(_transport=httpx.MockTransport(handler))
    session = await client.login(creds(), _clock=lambda: 59)
    await client.aclose()
    assert isinstance(session, SessionMaterial)
    assert session._security_token == "synthetic-token"
    assert [path for _, path in seen] == [CREDS, TOTP, INFO]


async def test_login_uses_header_token_when_session_info_has_none():
    def handler(request):
        if request.url.path == CREDS:
            return httpx.Response(200, json={"twoFactorLogin": {"method": "TOTP"}})
        if request.url.path == TOTP:
            return httpx.Response(200, json={}, headers={"X-SecurityToken": "hdr"})
        return httpx.Response(200, json=info(token="-"))

    client = PasswordLoginClient(_transport=httpx.MockTransport(handler))
    session = await client.login(creds(), _clock=lambda: 59)
    await client.aclose()
    assert session._security_token == "hdr"


async def test_rejected_totp_retries_once_in_next_window():
    calls = {"totp": 0}
    slept = []

    def handler(request):
        if request.url.path == CREDS:
            return httpx.Response(200, json={"twoFactorLogin": {"method": "TOTP"}})
        if request.url.path == TOTP:
            calls["totp"] += 1
            return httpx.Response(401 if calls["totp"] == 1 else 200, json={})
        return httpx.Response(200, json=info())

    async def sleep(seconds):
        slept.append(seconds)

    client = PasswordLoginClient(_transport=httpx.MockTransport(handler))
    await client.login(creds(), _sleep=sleep, _clock=lambda: 50)
    await client.aclose()
    assert calls["totp"] == 2 and slept == [11]


async def test_wrong_password_is_invalid_credentials():
    def handler(request):
        return httpx.Response(401, json={})

    client = PasswordLoginClient(_transport=httpx.MockTransport(handler))
    with pytest.raises(PasswordLoginError) as error:
        await client.login(creds())
    await client.aclose()
    assert error.value.code == "invalid_credentials"
    assert "pw" not in str(error.value)


async def test_forbidden_is_not_treated_as_wrong_password():
    def handler(request):
        return httpx.Response(403, json={})

    client = PasswordLoginClient(_transport=httpx.MockTransport(handler))
    with pytest.raises(PasswordLoginError) as error:
        await client.login(creds())
    await client.aclose()
    # 403 is a block in front of the login: short backoff, not the 6 h lock.
    assert error.value.code == "forbidden"


async def test_non_totp_second_factor_is_refused():
    def handler(request):
        return httpx.Response(200, json={"twoFactorLogin": {"method": "SMS"}})

    client = PasswordLoginClient(_transport=httpx.MockTransport(handler))
    with pytest.raises(PasswordLoginError) as error:
        await client.login(creds())
    await client.aclose()
    assert error.value.code == "unsupported_second_factor"


class FakeBackend:
    def __init__(self):
        self.values = {}

    def get_password(self, service, username):
        return self.values.get((service, username))

    def set_password(self, service, username, password):
        self.values[(service, username)] = password

    def delete_password(self, service, username):
        self.values.pop((service, username), None)


async def test_credential_store_round_trip_and_delete():
    store = password_login.LoginCredentialStore(FakeBackend())
    assert await store.load() is None
    await store.save(creds())
    loaded = await store.load()
    assert (loaded.username, loaded.password, loaded.totp_secret) == ("user", "pw", RFC_SECRET)
    await store.delete()
    assert await store.load() is None


class SessionStore:
    def __init__(self, saved=None):
        self.saved = saved
        self.deleted = False

    async def load(self):
        return self.saved

    async def save(self, session):
        self.saved = session

    async def delete(self):
        self.deleted = True
        self.saved = None


class CredStore:
    def __init__(self, value):
        self.value = value

    async def load(self):
        return self.value


async def test_auto_login_without_credentials_keeps_bankid_behaviour():
    assert await password_login.auto_login(SessionStore(), credential_store=CredStore(None)) == (None, None)


async def test_auto_login_saves_session_and_failure_backs_off(monkeypatch):
    fresh = SessionMaterial((), "t")
    outcomes = [PasswordLoginError("invalid_credentials"), fresh]
    calls = []

    async def fake_login(credentials):
        calls.append(credentials)
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(password_login, "login_with_credentials", fake_login)
    store = SessionStore()
    assert await password_login.auto_login(store, credential_store=CredStore(creds())) == (
        None, "password_login_invalid_credentials")
    # A wrong password must not be retried by the next automatic job.
    assert await password_login.auto_login(store, credential_store=CredStore(creds())) == (
        None, "password_login_invalid_credentials")
    assert len(calls) == 1

    password_login.clear_backoff()
    session, code = await password_login.auto_login(store, credential_store=CredStore(creds()))
    assert session is fresh and code is None and store.saved is fresh


async def test_concurrent_auto_logins_make_one_attempt(monkeypatch):
    calls = []

    async def wrong_password(credentials):
        calls.append(credentials)
        await asyncio.sleep(0.05)
        raise PasswordLoginError("invalid_credentials")

    monkeypatch.setattr(password_login, "login_with_credentials", wrong_password)
    results = await asyncio.gather(*(
        password_login.auto_login(SessionStore(), credential_store=CredStore(creds()))
        for _ in range(4)
    ))
    # The others wait for the lock, then see the backoff instead of retrying.
    assert len(calls) == 1
    assert {code for _, code in results} == {"password_login_invalid_credentials"}


async def test_auto_login_reuses_session_another_process_saved(monkeypatch):
    expired = SessionMaterial((), "expired")
    newer = SessionMaterial((), "newer")

    async def must_not_login(credentials):
        raise AssertionError("logged in although a fresh session was stored")

    monkeypatch.setattr(password_login, "login_with_credentials", must_not_login)
    store = SessionStore(newer)
    assert await password_login.auto_login(
        store, expired=expired, credential_store=CredStore(creds())
    ) == (newer, None)
    assert store.saved is newer and not store.deleted


async def test_auto_login_deletes_only_the_expired_session(monkeypatch):
    expired = SessionMaterial((), "expired")
    fresh = SessionMaterial((), "fresh")

    async def login(credentials):
        return fresh

    monkeypatch.setattr(password_login, "login_with_credentials", login)
    store = SessionStore(SessionMaterial((), "expired"))
    assert await password_login.auto_login(
        store, expired=expired, credential_store=CredStore(creds())
    ) == (fresh, None)
    assert store.deleted and store.saved is fresh


async def test_auto_login_treats_unreadable_store_as_unconfigured():
    class Broken:
        async def load(self):
            raise AuthStoreError

    assert await password_login.auto_login(SessionStore(), credential_store=Broken()) == (None, None)


async def test_run_once_replaces_expired_session_with_password_login(monkeypatch, capsys):
    old = SessionMaterial((), "old")
    fresh = SessionMaterial((), "fresh")
    store = SessionStore(old)
    used = []

    async def validate(session):
        return None, None  # Avanza says the saved session is gone.

    async def account(request_auth, operation, arguments):
        used.append(request_auth.session._security_token)
        if request_auth.session is old:
            return {"ok": False, "code": "auth_expired"}
        return {"ok": True, "result": {"accounts": []}}

    async def relogin(session_store, **_):
        await session_store.save(fresh)
        return fresh, None

    monkeypatch.setattr(worker, "create_session_store", lambda: store)
    monkeypatch.setattr(worker, "_validate_saved_session", validate)
    monkeypatch.setattr(worker, "_account_operation", account)
    monkeypatch.setattr(worker, "auto_login", relogin)
    await worker._run_once({"action": "account", "operation": "accounts", "arguments": {}})

    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1]) == {
        "ok": True, "result": {"accounts": []}}
    assert used == ["old", "fresh"] and store.saved is fresh


async def test_run_once_without_session_logs_in_when_configured(monkeypatch, capsys):
    fresh = SessionMaterial((), "fresh")
    store = SessionStore(None)

    async def market(request_auth, command):
        assert request_auth.session is fresh
        return {"ok": True, "result": {"x": 1}}

    async def relogin(session_store, **_):
        await session_store.save(fresh)
        return fresh, None

    monkeypatch.setattr(worker, "create_session_store", lambda: store)
    monkeypatch.setattr(worker, "_market_operation", market)
    monkeypatch.setattr(worker, "auto_login", relogin)
    await worker._run_once({"action": "market", "path": "/x"})
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["ok"] is True


async def test_run_once_reports_login_failure_code(monkeypatch, capsys):
    store = SessionStore(None)

    async def relogin(session_store, **_):
        return None, "password_login_network"

    monkeypatch.setattr(worker, "create_session_store", lambda: store)
    monkeypatch.setattr(worker, "auto_login", relogin)
    await worker._run_once({"action": "market", "path": "/x"})
    assert json.loads(capsys.readouterr().out.strip()) == {
        "ok": False, "code": "password_login_network"}


async def test_market_daemon_loader_relogs_after_expiry(monkeypatch):
    fresh = SessionMaterial((), "fresh")
    store = SessionStore(SessionMaterial((), "old"))

    async def validate(session):
        return None, None

    async def relogin(session_store, **_):
        await session_store.save(fresh)
        return fresh, None

    monkeypatch.setattr(worker, "_validate_saved_session", validate)
    monkeypatch.setattr(worker, "auto_login", relogin)
    assert await worker._load_validated_market_session(store) == (fresh, None)
