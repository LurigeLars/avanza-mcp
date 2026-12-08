"""Offline round-trip and failure tests for native credential stores."""

from http.cookiejar import Cookie
from types import SimpleNamespace

import pytest

from avanza_mcp.auth.store import (
    AuthStoreError,
    KeyringSessionStore,
    create_session_store,
)
from avanza_mcp.client.bankid import SessionMaterial


class FakeKeyring:
    def __init__(self):
        self.value = None

    def get_password(self, service, username):
        return self.value

    def set_password(self, service, username, password):
        self.value = password

    def delete_password(self, service, username):
        self.value = None


def cookie(name, value, domain, path, *, discard, secure=False):
    return Cookie(
        version=0,
        name=name,
        value=value,
        port=None,
        port_specified=False,
        domain=domain,
        domain_specified=True,
        domain_initial_dot=domain.startswith("."),
        path=path,
        path_specified=True,
        secure=secure,
        expires=None,
        discard=discard,
        comment=None,
        comment_url=None,
        rest={"HttpOnly": None, "SameSite": "Lax"},
        rfc2109=False,
    )


async def test_session_round_trip_preserves_cookie_identity_and_attributes(tmp_path):
    backend = FakeKeyring()
    store = KeyringSessionStore(backend, lock_path=tmp_path / "session.lock")
    session = SessionMaterial(
        (
            cookie("session", "one", ".avanza.se", "/", discard=True),
            cookie(
                "session",
                "two",
                "www.avanza.se",
                "/_api",
                discard=False,
                secure=True,
            ),
        ),
        "synthetic-security-token",
    )

    await store.save(session)
    restored = await store.load()

    assert restored is not None
    assert restored._security_token == "synthetic-security-token"
    assert [
        (
            item.name,
            item.value,
            item.domain,
            item.path,
            item.discard,
            item.secure,
            item._rest,
        )
        for item in restored._cookies
    ] == [
        (
            item.name,
            item.value,
            item.domain,
            item.path,
            item.discard,
            item.secure,
            item._rest,
        )
        for item in session._cookies
    ]

    await store.delete()
    assert await store.load() is None
    await store.delete()


async def test_malformed_or_failed_keyring_is_safe(tmp_path):
    backend = FakeKeyring()
    store = KeyringSessionStore(backend, lock_path=tmp_path / "session.lock")
    # An unreadable record is dropped and reads as "not connected", so a new
    # login can replace it instead of failing on every call.
    backend.value = '{"security_token":"sentinel"}'
    assert await store.load() is None
    assert backend.value is None

    def fail(*args):
        raise RuntimeError("sentinel-backend-secret")

    backend.get_password = fail
    with pytest.raises(AuthStoreError) as caught:
        await store.load()
    assert "sentinel" not in str(caught.value)


@pytest.mark.parametrize(
    ("platform", "module_name", "class_name"),
    [
        ("darwin", "keyring.backends.macOS", "Keyring"),
        ("linux", "keyring.backends.SecretService", "Keyring"),
        ("win32", "keyring.backends.Windows", "WinVaultKeyring"),
    ],
)
def test_platform_selects_only_native_backend(
    monkeypatch, platform, module_name, class_name
):
    class Backend(FakeKeyring):
        priority = 5

    loaded = []

    def load(name):
        loaded.append(name)
        return SimpleNamespace(**{class_name: Backend})

    monkeypatch.setattr("avanza_mcp.auth.store.sys.platform", platform)
    monkeypatch.setattr("avanza_mcp.auth.store.importlib.import_module", load)

    store = create_session_store()

    assert isinstance(store, KeyringSessionStore)
    assert loaded == [module_name]


def test_unsupported_or_unavailable_platform_fails_closed(monkeypatch):
    monkeypatch.setattr("avanza_mcp.auth.store.sys.platform", "freebsd")
    with pytest.raises(AuthStoreError, match="native credential store"):
        create_session_store()

    monkeypatch.setattr("avanza_mcp.auth.store.sys.platform", "linux")
    monkeypatch.setattr(
        "avanza_mcp.auth.store.importlib.import_module",
        lambda name: (_ for _ in ()).throw(RuntimeError("sentinel-backend-secret")),
    )
    with pytest.raises(AuthStoreError) as caught:
        create_session_store()
    assert "sentinel" not in str(caught.value)


class WinVaultLikeKeyring:
    """Per-service entries with Windows Credential Manager's 1280-char cap."""

    def __init__(self):
        self.values = {}

    def get_password(self, service, username):
        return self.values.get((service, username))

    def set_password(self, service, username, password):
        if len(password) > 1280:
            raise OSError(1783, "CredWrite")
        self.values[(service, username)] = password

    def delete_password(self, service, username):
        self.values.pop((service, username), None)


def big_session(count):
    return SessionMaterial(
        tuple(
            cookie(f"c{index}", "v" * 120, ".avanza.se", "/", discard=False)
            for index in range(count)
        ),
        "t" * 200,
    )


async def test_large_session_is_split_under_windows_credential_cap(tmp_path):
    backend = WinVaultLikeKeyring()
    store = KeyringSessionStore(backend, lock_path=tmp_path / "session.lock")
    await store.save(big_session(12))
    assert all(len(value) <= 1280 for value in backend.values.values())
    assert len(backend.values) > 2
    loaded = await store.load()
    assert [c.name for c in loaded._cookies] == [f"c{i}" for i in range(12)]

    # Shrinking removes stale parts; deleting removes everything.
    await store.save(big_session(1))
    assert len(backend.values) == 1
    await store.save(big_session(12))
    await store.delete()
    assert backend.values == {}
    assert await store.load() is None


async def test_missing_session_part_fails_closed(tmp_path):
    backend = WinVaultLikeKeyring()
    store = KeyringSessionStore(backend, lock_path=tmp_path / "session.lock")
    await store.save(big_session(12))
    backend.values.pop(("avanza-mcp/session-part-1", "avanza-session-v1"))
    assert await store.load() is None
    assert backend.values == {}


async def test_session_cut_off_mid_save_is_dropped(tmp_path):
    # Power cut after new parts but before the new header: the old header now
    # points at a mix of new and stale parts.
    backend = WinVaultLikeKeyring()
    store = KeyringSessionStore(backend, lock_path=tmp_path / "session.lock")
    await store.save(big_session(12))
    header = backend.values[("avanza-mcp", "avanza-session-v1")]
    await store.save(big_session(6))
    backend.values[("avanza-mcp", "avanza-session-v1")] = header
    backend.values[("avanza-mcp/session-part-9", "avanza-session-v1")] = "stale"
    assert await store.load() is None
    assert backend.values == {}
    await store.save(big_session(3))
    assert len((await store.load())._cookies) == 3
