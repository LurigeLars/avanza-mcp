import pytest


@pytest.fixture(autouse=True)
def _isolated_instrument_catalog(tmp_path, monkeypatch):
    # Without this, tests on a Windows host with a live install read the real catalog in
    # %LOCALAPPDATA%\avanza-mcp and see real Avanza instruments. Tests that need a catalog
    # set their own path, which overrides this one.
    monkeypatch.setenv("AVANZA_MCP_INSTRUMENT_CATALOG", str(tmp_path / "instrument-catalog.sqlite3"))


@pytest.fixture(autouse=True)
def _no_stored_password_login(monkeypatch, tmp_path):
    # Never read real Avanza login credentials or the shared backoff file from a
    # developer machine. Tests that exercise unattended login install their own.
    from avanza_mcp.auth import password_login

    class _Empty:
        async def load(self):
            return None

    monkeypatch.setattr(password_login, "create_login_credential_store", lambda: _Empty())
    monkeypatch.setattr(
        password_login, "_backoff_path", lambda: tmp_path / "password-login-backoff.json"
    )
    monkeypatch.setattr(
        password_login, "_login_lock_path", lambda: tmp_path / "password-login.lock"
    )
