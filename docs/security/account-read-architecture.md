# Avanza Authenticated Read-Only — Security Architecture

## Scope

The MCP surface is read-only, but the underlying Avanza web session is **not assumed to be read-only**. A stolen cookie/security-token set may have broader authority outside this MCP. Treat Avanza session material as a high-value banking credential.

The single runtime remains read-only and keeps credential handling isolated. For authenticated operations,
all existing public market-data tools may reuse the logged-in Avanza session through an
explicit read-only endpoint allowlist, alongside the reviewed account/session tools.

## Process boundary

The long-lived FastMCP/control-plane process must not hold reusable Avanza cookies or the security token.

```text
ChatGPT / local MCP client
        |
        v
long-lived FastMCP control plane
(no Avanza session material)
        |
        +--> public anonymous Avanza requests
        |
        +--> isolated auth worker
               |
               +--> OS credential store (persistent mode only)
               +--> Avanza authenticated HTTPS
```

Authenticated account results return through the worker IPC channel. Session cookies, security tokens, BankID QR material and raw authenticated headers never do.

Worker commands are operation names plus bounded tool arguments. No generic arbitrary authenticated URL/method tool is exposed.

## Authenticated health-check semantics

`get_auth_status` performs an explicit deep probe through the isolated auth
worker. It validates session availability **and** performs one approved read-only
account read using the same `/_api/position-data/positions` path as `get_accounts`.
It reports `connected` only if that account read succeeds. An unreadable
account returns `error` and a bounded, credential-free diagnostic even when the
session cookie itself still appears valid. Expired or absent access is reported
as `disconnected`.

Only an `AuthStatus` object crosses the worker boundary: account numbers,
positions, balances, cookies and tokens are never returned by the health
probe. Internal broker `status` calls remain lightweight to avoid doubling
account reads for every ordinary market request. Health probes do not consume
a `one_shot` account workflow or extend the memory-only idle timer.

## Session modes

### persistent

The verified session is stored in the native OS credential store. On Windows this is Windows Credential Manager. Each authenticated operation still starts a fresh worker process. The worker loads the stored session once, then runs remote session validation and the requested approved read concurrently. The operation result is released only if validation also succeeds; invalid or inconclusive validation fails closed. Refreshed session material is written back only when it actually changed. The authenticated HTTP clients are then closed and the worker exits.

The long-lived MCP process never receives the session. Approved public market-data
requests use the same short-lived worker pattern, including certificate/warrant filters
and details, leveraged screening dependencies, options/futures, ETFs, funds and stock
market data.

### memory_only (default)

No reusable Avanza session is written to the OS credential store. BankID is performed
inside a dedicated isolated worker. Successful authenticated account and ordinary market-data
operations reset the 2-hour idle timer. Order-depth SSE snapshots deliberately do not reset
it, matching Avanza's `aza-do-not-touch-session: true` semantics.

Market-data, batch and order-depth commands share one paced keep-alive HTTP client inside
the worker (16 in flight, 50 ms between request starts), so they reuse TLS connections and
one 429 cooldown. During that cooldown the worker answers `read_rate_limited` with
`retry_after` at once instead of sleeping. The client is closed as soon as the session ends,
so no pooled client keeps session cookies past logout, invalidation or expiry.

After 2 hours without qualifying authenticated activity the worker sends Avanza remote logout, clears local HTTP/session state, and exits. The memory-only session also has a 16-hour absolute lifetime that activity cannot extend. A process/server/computer restart therefore requires BankID again.

### one_shot

No reusable session is persisted. After BankID, the isolated worker permits one explicit authenticated account workflow. When that workflow completes, the worker performs remote logout and exits. If unused, it logs out after five minutes.

Approved public market-data calls may reuse the one-shot worker's session during its
bounded five-minute window; they do not expand the endpoint allowlist or permit writes.

## Account request allowlist

The model-facing MCP surface exposes session tools, portfolio/account reads, saved-data/research reads, and read-only trading-state reads. Internal client implementations for `get_credit_info` and `get_current_offers` remain unexposed. Placera Forum reads and posts were removed entirely (December 2026); the forum endpoint is not in the account allowlist.

No order placement, modification, cancellation, transfer, withdrawal or settings mutation is implemented.

## Authenticated market reuse

Authenticated market reuse is limited to the exact read-only endpoint families already
used by the 37 public MCP tools. This includes the read-only POST search/filter endpoints
and the bounded GET market-data paths for stocks, funds, certificates, warrants, ETFs,
options/futures and related instrument data. No arbitrary authenticated URL/method is
accepted. The stock quote/order-depth/trades shapes retain their stricter field
projection; all worker responses are additionally rejected if credential-shaped keys
appear in the IPC payload.

Authenticated reuse is opportunistic for these public tools: if a specific approved
market endpoint cannot be served through the isolated auth worker for a non-auth reason,
the client retries that same read-only request anonymously so the existing public tool
still works. Authentication expiry/401 never falls back silently; that remains a hard
auth failure so delayed public data cannot mask an expired login session.

To avoid repeating an expensive failed auth attempt on every page of a batch, the
credential-free broker keeps a 60-second negative capability cache by endpoint family.
The cache stores only a family name and monotonic expiry time: no credentials, request
payloads, responses, instrument IDs, or account data. Successful auth clears the family
backoff, and auth-expiry/401 is never added to this cache.

## Disconnect semantics

Explicit disconnect uses the local confirmation page. Persistent mode loads and validates the saved session inside an isolated worker, removes the OS credential, and sends Avanza remote logout. A 401 from the logout endpoint is treated as an already-invalid remote session; network/other failures can still be reported as `revocation_unconfirmed` after local credential removal.

Memory-only and one-shot modes contain no persistent credential. Explicit disconnect or automatic expiry sends remote logout from the credential-holding worker before it exits.

## Hard security properties

- Reusable session material is absent from the long-lived MCP/control-plane process.
- Worker subprocess arguments and environment do not contain the Avanza session.
- Worker stdout uses a restricted JSON protocol and credential-shaped result keys are rejected.
- Authenticated account operations are explicit operation names, not arbitrary requests.
- Account outputs use strict Pydantic projections with `extra="forbid"`.
- Authenticated upstream error bodies are not surfaced through MCP.
- Persistent-session validation occurs inside the same isolated worker and must succeed before any concurrent operation result is released.
- Auth expiry fails closed for authenticated requests.
- The OS credential store is used only in `persistent` mode.
- Memory-only/one-shot session material disappears when the isolated worker exits.
- The Cloudflare/Docker gateway never receives Avanza cookies or security tokens.
- BankID approval remains a temporary loopback-only browser flow.

## Threat-model limitation

The read-only MCP allowlist protects against model/tool misuse. It does **not** reduce the authority of a stolen Avanza web session outside the MCP. If an attacker compromises the Windows user/process deeply enough to read the active worker's memory or the persistent credential store, the session must be treated as potentially reusable with Avanza directly.

The isolation modes reduce exposure time and persistence; they do not turn an Avanza web session into a server-side read-only token.
