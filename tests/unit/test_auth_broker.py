"""Policy tests for the credential-isolating auth broker."""

import asyncio
import json

import pytest
from unittest.mock import AsyncMock
from types import SimpleNamespace

from avanza_mcp.auth.broker import (
    AuthProcessBroker,
    AuthWorkerOperationError,
    AuthWorkerRequired,
    _contains_forbidden_key,
    session_mode_from_environment,
)


def test_session_mode_defaults_to_memory_only(monkeypatch):
    monkeypatch.delenv("AVANZA_SESSION_MODE", raising=False)
    assert session_mode_from_environment() == "memory_only"


@pytest.mark.parametrize("mode", ["persistent", "memory_only", "one_shot"])
def test_session_modes_are_explicit(monkeypatch, mode):
    monkeypatch.setenv("AVANZA_SESSION_MODE", mode)
    assert session_mode_from_environment() == mode


def test_invalid_session_mode_is_rejected(monkeypatch):
    monkeypatch.setenv("AVANZA_SESSION_MODE", "forever")
    with pytest.raises(RuntimeError, match="AVANZA_SESSION_MODE"):
        session_mode_from_environment()


def test_worker_result_secret_keys_are_rejected():
    assert _contains_forbidden_key({"result": {"securityToken": "sentinel"}})
    assert _contains_forbidden_key({"result": [{"cookies": []}]})
    assert _contains_forbidden_key({"result": {"sessionId": "sentinel"}})
    assert not _contains_forbidden_key({"result": {"account_id": "123"}})

    with pytest.raises(AuthWorkerOperationError, match="unsafe"):
        AuthProcessBroker._decode_response(
            json.dumps({"ok": True, "result": {"security_token": "sentinel"}}).encode()
        )



@pytest.mark.asyncio
async def test_cancelled_ipc_read_retires_memory_only_daemon(monkeypatch):
    broker = AuthProcessBroker(mode="memory_only")
    pending = asyncio.Event()
    started = asyncio.Event()
    async def stuck_read():
        started.set()
        await pending.wait()
    process = SimpleNamespace(
        returncode=None,
        stdin=SimpleNamespace(write=lambda _: None, drain=AsyncMock()),
        stdout=SimpleNamespace(readline=stuck_read),
    )
    broker._daemon = process
    stop = AsyncMock()
    monkeypatch.setattr(broker, "_stop_process", stop)
    task = asyncio.create_task(broker._command(process, {"action": "status"}))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.gather(task)
    assert broker._daemon is None
    stop.assert_awaited_once_with(process)
    disconnected = await broker.status()
    assert disconnected.state == "disconnected"


@pytest.mark.asyncio
async def test_mismatched_ipc_frame_is_never_reused(monkeypatch):
    broker = AuthProcessBroker(mode="memory_only")
    process = SimpleNamespace(
        returncode=None,
        stdin=SimpleNamespace(write=lambda _: None, drain=AsyncMock()),
        stdout=SimpleNamespace(readline=AsyncMock(
            return_value=b'{"ok":true,"result":{}}\n')),
    )
    broker._daemon = process
    stop = AsyncMock()
    monkeypatch.setattr(broker, "_stop_process", stop)
    with pytest.raises(AuthWorkerOperationError, match="Invalid auth status"):
        await broker._command(process, {"action": "status"})
    assert broker._daemon is None
    stop.assert_awaited_once_with(process)


@pytest.mark.asyncio
async def test_valid_ipc_status_does_not_retire_session(monkeypatch):
    broker = AuthProcessBroker(mode="memory_only")
    process = SimpleNamespace(
        returncode=None,
        stdin=SimpleNamespace(write=lambda _: None, drain=AsyncMock()),
        stdout=SimpleNamespace(readline=AsyncMock(
            return_value=b'{"ok":true,"status":{"state":"connected","message":"connected"}}\n')),
    )
    broker._daemon = process
    stop = AsyncMock()
    monkeypatch.setattr(broker, "_stop_process", stop)
    response = await broker._command(process, {"action": "status"})
    assert response["status"]["state"] == "connected"
    assert broker._daemon is process
    stop.assert_not_awaited()


async def test_one_shot_mode_reuses_live_session_for_approved_market_calls(monkeypatch):
    broker = AuthProcessBroker(mode="one_shot")
    process = _LiveProcess()
    broker._daemon = process  # type: ignore[assignment]
    command = AsyncMock(
        side_effect=[
            {
                "ok": True,
                "status": {
                    "state": "connected",
                    "message": "Avanza is connected for this MCP process.",
                    "error_code": None,
                },
            },
            {"ok": True, "result": {"last": 10}},
        ]
    )
    monkeypatch.setattr(broker, "_command", command)
    try:
        response = await broker.market_request(
            "GET",
            "/_api/market-guide/stock/123/quote",
            {"params": None},
        )
        assert response is not None
        assert response.status_code == 200
        assert response.json() == {"last": 10}
        assert command.await_count == 2
        sent = command.await_args_list[1].args[1]
        assert sent["action"] == "market"
        assert sent["path"] == "/_api/market-guide/stock/123/quote"
    finally:
        broker._daemon = None
        await broker.aclose()


async def test_persistent_market_batch_uses_one_worker_and_preserves_alignment(monkeypatch):
    broker = AuthProcessBroker(mode="persistent")
    worker = AsyncMock(
        return_value={
            "ok": True,
            "result": [
                {"quote": {"buy": 10.0, "sell": 10.1}},
                None,
                {"quote": {"buy": 20.0, "sell": 20.1}},
            ],
        }
    )
    monkeypatch.setattr(broker, "_persistent_market_command", worker)
    paths = [
        "/_api/trading-critical/rest/marketdata/101",
        "/_api/trading-critical/rest/marketdata/102",
        "/_api/trading-critical/rest/marketdata/103",
    ]
    try:
        result = await broker.market_data_batch(paths)
        assert result == [
            {"quote": {"buy": 10.0, "sell": 10.1}},
            None,
            {"quote": {"buy": 20.0, "sell": 20.1}},
        ]
        worker.assert_awaited_once()
        command = worker.await_args.args[0]
        assert command == {"action": "market_batch", "paths": paths}
    finally:
        await broker.aclose()


async def test_market_batch_rejects_non_trading_critical_path(monkeypatch):
    broker = AuthProcessBroker(mode="persistent")
    worker = AsyncMock()
    monkeypatch.setattr(broker, "_persistent_market_command", worker)
    try:
        result = await broker.market_data_batch(
            [
                "/_api/trading-critical/rest/marketdata/101",
                "/_api/market-guide/stock/4478/quote",
            ]
        )
        assert result is None
        worker.assert_not_awaited()
    finally:
        await broker.aclose()


async def test_market_broker_rejects_non_allowlisted_authenticated_path(monkeypatch):
    broker = AuthProcessBroker(mode="persistent")
    command = AsyncMock()
    monkeypatch.setattr(broker, "_persistent_market_command", command)
    try:
        response = await broker.market_request(
            "POST",
            "/_api/trading/rest/orders",
            {"json": {"side": "BUY"}},
        )
        assert response is None
        command.assert_not_awaited()
    finally:
        await broker.aclose()


class _ReusableMarketProcess:
    returncode = None


async def test_persistent_market_worker_prewarm_uses_market_daemon(monkeypatch):
    broker = AuthProcessBroker(mode="persistent")
    command = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(broker, "_persistent_market_command", command)

    try:
        await broker.warm_market_worker()
        command.assert_awaited_once_with({"action": "warm"})
    finally:
        await broker.aclose()


async def test_persistent_market_requests_reuse_one_market_daemon(monkeypatch):
    broker = AuthProcessBroker(mode="persistent")
    process = _ReusableMarketProcess()
    spawn = AsyncMock(return_value=process)
    command = AsyncMock(
        side_effect=[
            {"ok": True, "result": {"last": 10}},
            {"ok": True, "result": {"last": 11}},
        ]
    )
    stop = AsyncMock()
    monkeypatch.setattr(broker, "_spawn", spawn)
    monkeypatch.setattr(broker, "_command", command)
    monkeypatch.setattr(broker, "_stop_process", stop)

    try:
        first = await broker.market_request(
            "GET",
            "/_api/market-guide/stock/123/quote",
            {"params": None},
        )
        second = await broker.market_request(
            "GET",
            "/_api/market-guide/stock/123/quote",
            {"params": None},
        )

        assert first is not None and first.json()["last"] == 10
        assert second is not None and second.json()["last"] == 11
        spawn.assert_awaited_once_with("market-daemon", "persistent")
        assert command.await_count == 2
        assert broker._market_daemon is process
    finally:
        broker._market_daemon = None
        await broker.aclose()


async def test_persistent_order_depth_cancellation_stops_market_worker(monkeypatch):
    broker = AuthProcessBroker(mode="persistent")
    process = _ReusableMarketProcess()
    started = asyncio.Event()
    blocker = asyncio.Event()

    async def blocked_command(active_process, command, timeout=90.0):
        assert active_process is process
        assert command == {
            "action": "order_depth",
            "order_book_id": "741117",
            "max_levels": 10,
        }
        started.set()
        await blocker.wait()

    spawn = AsyncMock(return_value=process)
    stop = AsyncMock()
    monkeypatch.setattr(broker, "_spawn", spawn)
    monkeypatch.setattr(broker, "_command", blocked_command)
    monkeypatch.setattr(broker, "_stop_process", stop)

    task = asyncio.create_task(broker.order_depth_snapshot("741117"))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        _ = await task

    assert broker._market_daemon is None
    stop.assert_awaited_once_with(process)
    await broker.aclose()


async def test_persistent_account_stops_reusable_market_daemon(monkeypatch):
    broker = AuthProcessBroker(mode="persistent")
    stop_market = AsyncMock()
    worker = AsyncMock(return_value={"ok": True, "result": {"accounts": []}})
    monkeypatch.setattr(broker, "_stop_market_daemon", stop_market)
    monkeypatch.setattr(broker, "_run_once", worker)

    try:
        result = await broker.account("accounts", {})
        assert result == {"accounts": []}
        stop_market.assert_awaited_once()
        worker.assert_awaited_once()
    finally:
        await broker.aclose()


class _LiveProcess:
    returncode = None


async def test_persistent_disconnect_blocks_new_authenticated_operations():
    broker = AuthProcessBroker(mode="persistent")
    broker._ui_action = "disconnect"
    broker._ui_process = _LiveProcess()  # type: ignore[assignment]
    try:
        with pytest.raises(AuthWorkerOperationError, match="Disconnect"):
            await broker.account("accounts", {})

        response = await broker.market_request(
            "GET",
            "/_api/market-guide/stock/123/quote",
            {"params": None},
        )
        assert response is None
    finally:
        broker._ui_process = None
        broker._ui_action = None
        await broker.aclose()


def test_worker_account_allowlist_excludes_hidden_internal_operations():
    from avanza_mcp.auth.worker import _ALLOWED_ACCOUNT_OPERATIONS

    assert {
        "credit_info",
        "current_offers",
    }.isdisjoint(_ALLOWED_ACCOUNT_OPERATIONS)
    assert _ALLOWED_ACCOUNT_OPERATIONS == {
        "accounts",
        "holdings",
        "transactions",
        "contract_notes",
        "sync_trade_archive",
        "read_trade_archive",
        "watchlists",
        "price_alerts",
        "portfolio_insights",
        "portfolio_snapshot",
        "instrument_news",
        "instrument_news_batch",
        "forum_posts",
        "insider_transactions",
        "active_orders",
        "deals",
        "stop_loss_orders",
    }


def test_worker_argument_validators_fail_closed():
    from avanza_mcp.auth.worker import _bounded_int, _numeric_order_book_id, _only_arguments

    assert _bounded_int(None, default=20, minimum=1, maximum=100) == 20
    assert _numeric_order_book_id("4478") == "4478"
    _only_arguments({"limit": 20}, {"limit"})

    for value in (0, 101, True):
        with pytest.raises((TypeError, ValueError)):
            _bounded_int(value, default=20, minimum=1, maximum=100)

    for value in ("", "12x", "１２３"):
        with pytest.raises(ValueError):
            _numeric_order_book_id(value)

    with pytest.raises(ValueError):
        _only_arguments({"limit": 20, "extra": "blocked"}, {"limit"})



def test_worker_blocks_credential_shaped_market_payload_before_ipc():
    from avanza_mcp.auth.worker import _contains_forbidden_market_result

    assert _contains_forbidden_market_result({"securityToken": "secret"})
    assert _contains_forbidden_market_result({"nested": {"sessionId": "secret"}})
    assert _contains_forbidden_market_result({"authorization": "Bearer secret"})
    assert not _contains_forbidden_market_result(
        {"last": 10, "isRealTime": True, "bid": 9.9, "ask": 10.1}
    )



async def test_market_worker_non_auth_failure_falls_back_to_public(monkeypatch):
    broker = AuthProcessBroker(mode="persistent")
    monkeypatch.setattr(
        broker,
        "_persistent_market_command",
        AsyncMock(return_value={"ok": False, "code": "read_error"}),
    )
    try:
        response = await broker.market_request(
            "GET",
            "/_api/market-guide/warrant/1704709",
            {"params": None},
        )
        assert response is None
    finally:
        await broker.aclose()


async def test_market_worker_auth_expiry_never_falls_back(monkeypatch):
    broker = AuthProcessBroker(mode="persistent")
    monkeypatch.setattr(
        broker,
        "_persistent_market_command",
        AsyncMock(return_value={"ok": False, "code": "auth_expired"}),
    )
    try:
        response = await broker.market_request(
            "GET",
            "/_api/market-guide/stock/4478/quote",
            {"params": None},
        )
        assert response is not None
        assert response.status_code == 401
    finally:
        await broker.aclose()


async def test_market_worker_protocol_failure_degrades_to_public(monkeypatch):
    broker = AuthProcessBroker(mode="persistent")
    monkeypatch.setattr(
        broker,
        "_persistent_market_command",
        AsyncMock(side_effect=AuthWorkerOperationError("worker failed")),
    )
    try:
        response = await broker.market_request(
            "GET",
            "/_api/market-guide/warrant/1704709",
            {"params": None},
        )
        assert response is None
    finally:
        await broker.aclose()



async def test_market_family_backoff_skips_repeated_failed_auth_attempts(monkeypatch):
    broker = AuthProcessBroker(mode="persistent")
    worker = AsyncMock(
        side_effect=[
            {"ok": False, "code": "read_error"},
            {"ok": True, "result": {"last": 10}},
        ]
    )
    monkeypatch.setattr(broker, "_persistent_market_command", worker)
    monkeypatch.setattr("avanza_mcp.auth.broker.monotonic", lambda: 100.0)
    try:
        first = await broker.market_request(
            "GET",
            "/_api/market-guide/warrant/1704709",
            {"params": None},
        )
        repeated_family = await broker.market_request(
            "GET",
            "/_api/market-guide/warrant/1709700",
            {"params": None},
        )
        different_family = await broker.market_request(
            "GET",
            "/_api/market-guide/stock/4478/quote",
            {"params": None},
        )

        assert first is None
        assert repeated_family is None
        assert different_family is not None
        assert different_family.status_code == 200
        assert worker.await_count == 2
    finally:
        await broker.aclose()


async def test_market_family_backoff_expires(monkeypatch):
    broker = AuthProcessBroker(mode="persistent")
    worker = AsyncMock(return_value={"ok": True, "result": {"ok": True}})
    monkeypatch.setattr(broker, "_persistent_market_command", worker)
    now = [120.0]
    monkeypatch.setattr("avanza_mcp.auth.broker.monotonic", lambda: now[0])
    broker._market_auth_backoff_until["warrant_filter"] = 160.0
    try:
        blocked = await broker.market_request(
            "POST",
            "/_api/market-warrant-filter/",
            {"json": {}},
        )
        assert blocked is None
        worker.assert_not_awaited()

        now[0] = 161.0
        retried = await broker.market_request(
            "POST",
            "/_api/market-warrant-filter/",
            {"json": {}},
        )
        assert retried is not None
        assert retried.status_code == 200
        assert worker.await_count == 1
        assert "warrant_filter" not in broker._market_auth_backoff_until
    finally:
        await broker.aclose()


async def test_auth_expiry_is_never_added_to_market_family_backoff(monkeypatch):
    broker = AuthProcessBroker(mode="persistent")
    worker = AsyncMock(return_value={"ok": False, "code": "auth_expired"})
    monkeypatch.setattr(broker, "_persistent_market_command", worker)
    monkeypatch.setattr("avanza_mcp.auth.broker.monotonic", lambda: 100.0)
    try:
        first = await broker.market_request(
            "GET",
            "/_api/market-guide/stock/4478/quote",
            {"params": None},
        )
        second = await broker.market_request(
            "GET",
            "/_api/market-guide/stock/4478/quote",
            {"params": None},
        )
        assert first is not None and first.status_code == 401
        assert second is not None and second.status_code == 401
        assert worker.await_count == 2
        assert broker._market_auth_backoff_until == {}
    finally:
        await broker.aclose()


async def test_forum_broker_uses_dedicated_memory_only_worker(monkeypatch):
    broker = AuthProcessBroker(mode="persistent")
    process = _LiveProcess()
    spawn = AsyncMock(return_value=process)
    command = AsyncMock(
        side_effect=[
            {
                "ok": True,
                "status": {
                    "state": "awaiting_approval",
                    "message": "Approve Placera Forum sign-in in the local browser window.",
                    "error_code": None,
                },
            },
            {
                "ok": True,
                "status": {
                    "state": "connected",
                    "message": "Placera Forum is connected for this MCP process.",
                    "error_code": None,
                },
            },
        ]
    )
    monkeypatch.setattr(broker, "_spawn", spawn)
    monkeypatch.setattr(broker, "_command", command)

    try:
        connected = await broker.connect_forum()
        status = await broker.forum_status()
        assert connected.state == "awaiting_approval"
        assert status.state == "connected"
        spawn.assert_awaited_once_with("forum-daemon", "memory_only")
        assert broker._forum_daemon is process
    finally:
        broker._forum_daemon = None
        await broker.aclose()


async def test_forum_post_requires_connected_forum_worker(monkeypatch):
    broker = AuthProcessBroker(mode="memory_only")
    process = _LiveProcess()
    broker._forum_daemon = process  # type: ignore[assignment]
    command = AsyncMock(
        return_value={
            "ok": True,
            "status": {
                "state": "disconnected",
                "message": "Placera Forum is not connected.",
                "error_code": None,
            },
        }
    )
    monkeypatch.setattr(broker, "_command", command)

    try:
        with pytest.raises(AuthWorkerRequired):
            await broker.forum_post(
                {
                    "isin": "SE0000115446",
                    "title": "",
                    "content": "test",
                    "confirm": True,
                }
            )
    finally:
        broker._forum_daemon = None
        await broker.aclose()


async def test_forum_post_delegates_exact_confirmed_payload(monkeypatch):
    broker = AuthProcessBroker(mode="memory_only")
    process = _LiveProcess()
    broker._forum_daemon = process  # type: ignore[assignment]
    payload = {
        "isin": "SE0000115446",
        "title": "Title",
        "content": "Exact body",
        "confirm": True,
    }
    command = AsyncMock(
        side_effect=[
            {
                "ok": True,
                "status": {
                    "state": "connected",
                    "message": "Placera Forum is connected for this MCP process.",
                    "error_code": None,
                },
            },
            {
                "ok": True,
                "result": {
                    "post_id": "post-1",
                    "instrument_name": "Volvo B",
                    "instrument_slug": "volvo-b",
                    "company_name": "Volvo",
                    "company_slug": "volvo",
                },
            },
        ]
    )
    monkeypatch.setattr(broker, "_command", command)

    try:
        result = await broker.forum_post(payload)
        assert result["post_id"] == "post-1"
        assert command.await_args_list[1].args[1] == {
            "action": "forum_post",
            "arguments": payload,
        }
    finally:
        broker._forum_daemon = None
        await broker.aclose()


@pytest.mark.asyncio
async def test_stop_after_shutdown_lets_worker_exit_cleanly():
    # Terminating right after "shutdown" made Windows log exit code 1 (a fake crash).
    closed = []

    async def wait():
        return 0

    process = SimpleNamespace(
        returncode=None,
        stdin=SimpleNamespace(is_closing=lambda: False, close=lambda: closed.append(True)),
        wait=wait,
        terminate=lambda: pytest.fail("terminated a worker that exits by itself"),
    )
    await AuthProcessBroker._stop_process(process, grace=1.0)
    assert closed == [True]


@pytest.mark.asyncio
async def test_market_daemon_bare_shutdown_ack_exits_without_terminate():
    # The market daemon answers shutdown with {"ok": true}. Treating that as a
    # bad frame killed it at once, and Windows logged exit code 1 (a fake crash).
    broker = AuthProcessBroker(mode="persistent")
    exited = asyncio.Event()

    async def wait():
        await exited.wait()
        return 0

    def close():
        exited.set()

    process = SimpleNamespace(
        returncode=None,
        stdin=SimpleNamespace(
            write=lambda _: None, drain=AsyncMock(), is_closing=lambda: False, close=close
        ),
        stdout=SimpleNamespace(readline=AsyncMock(return_value=b'{"ok":true}\n')),
        wait=wait,
        terminate=lambda: pytest.fail("terminated a worker that acknowledged shutdown"),
    )
    broker._market_daemon = process
    await broker._stop_market_daemon()
    assert broker._market_daemon is None
