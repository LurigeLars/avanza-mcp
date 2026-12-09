# Avanza authentication protocol provenance

Status: current provenance record for the authenticated read-only implementation.

## Current implementation source

The BankID implementation is selectively ported from `AnteWall/avanza-mcp`:
- feature commit: `e03009672e9c18e8575497768c2755c2fd20a279`
- CI/keyring fix: `4a26a8d4ff7b20f5878865780ac7221b5beb765b`
- upstream license: MIT

Relevant protocol endpoints:
- `POST /_api/authentication/v2/sessions/bankid`
- `POST /_api/authentication/v2/sessions/bankid/restart`
- `POST /_api/authentication/v2/sessions/bankid/collect`
- `POST /_api/authentication/v2/sessions/bankid/cancel`
- `GET /_api/authentication/session/info/session`
- `DELETE /_api/authentication/sessions/webtoken`

The implementation keeps an isolated cookie jar, verifies the resulting Avanza session, captures `X-SecurityToken`, and stores only the verified session material in the native OS credential store.

## Historical reference

The older `LurigeLars/avanza-market-scan` authentication path used Avanza username/password plus optional TOTP and was derived from `Qluxzz/avanza`. That flow is now ported, opt-in, as unattended re-login for `persistent` mode (see below). BankID remains the default and the only interactive login.

## Opt-in unattended password + TOTP re-login

- Endpoints: `POST /_api/authentication/sessions/usercredentials` (with `maxInactiveMinutes: 1440`) and `POST /_api/authentication/sessions/totp`, then the same session-info verification as BankID.
- Credentials are written only by the local `avanza-mcp-login-setup` program, after a successful test login, to the native OS credential store (`avanza-mcp` / `avanza-password-login-v1`). No MCP tool, gateway or environment variable reads or accepts them.
- Only the isolated auth worker reads them, and only when a `persistent` session is missing or expired. The resulting session goes through the unchanged read-only allowlist.
- A failed login writes a non-secret backoff file (`%LOCALAPPDATA%\avanza-mcp\password-login-backoff.json`): 6 hours after rejected credentials (HTTP 401, or a TOTP code rejected twice) so automatic jobs cannot lock the account, 2 minutes after other failures (including HTTP 403, a block in front of the login). Re-running the setup clears it. A lock file next to it (`password-login.lock`) lets only one process at a time check the stored session and log in, so parallel jobs never send parallel login attempts, and a session that another process just stored is reused instead of deleted.
- Risk accepted by the owner: password and TOTP secret together are both factors. Protection rests on the Windows account (BitLocker, sign-in) of the host that stores them.

Independent historical corroboration also existed in `AnteWall/avanza-rs` and `Eitraz/avanza-api`. Those repositories are references only and are not runtime dependencies.

## Local modifications to upstream auth

This fork deliberately differs from upstream by:
- preserving the fork's FastMCP 4/public market contracts;
- disabling automatic BankID browser launch;
- failing closed instead of silently falling back to anonymous market data after auth expiry;
- adding authenticated-payload redaction;
- enforcing a fixed account HTTP method/path allowlist;
- hiding `get_credit_info` and `get_current_offers` from the MCP catalog (Placera Forum support was later removed entirely);
- retaining the existing public gateway as credential-free.

No real account credential or session material is committed to the repository or used in offline tests.
