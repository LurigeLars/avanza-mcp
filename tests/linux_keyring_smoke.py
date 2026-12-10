"""Verify the native credential store against a disposable Linux session bus."""

import asyncio
import os
from base64 import b32encode

import keyring
from keyring.backends.SecretService import Keyring

from avanza_mcp.auth.password_login import LoginCredentials, create_login_credential_store
from avanza_mcp.auth.store import AuthStoreError, create_credential_backend
from avanza_mcp.capacity_bridge import Pairing


async def check():
    if "DBUS_SESSION_BUS_ADDRESS" not in os.environ:
        try:
            create_credential_backend()
        except AuthStoreError:
            return
        raise AssertionError("Credential access succeeded without the private session bus")

    assert isinstance(create_credential_backend(), Keyring)
    assert isinstance(keyring.get_keyring(), Keyring)

    store = create_login_credential_store()
    fixture = LoginCredentials(
        "synthetic-login", "synthetic-password", b32encode(b"offline-test-keyring").decode()
    )
    assert await store.load() is None
    await store.save(fixture)
    assert await create_login_credential_store().load() == fixture
    await store.delete()
    assert await store.load() is None

    origin = "chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    code = Pairing().issue()
    token = Pairing().pair(origin, code)
    assert token and Pairing().authorized(origin, token)
    assert Pairing().pair(origin, code) is None
    assert not Pairing().authorized("chrome-extension://bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", token)


if __name__ == "__main__":
    if os.environ.get("AVANZA_NATIVE_STORE_FIXTURE") != "1":
        raise SystemExit("Run only with the disposable test keyring")
    asyncio.run(check())
