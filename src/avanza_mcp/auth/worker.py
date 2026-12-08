"""Isolated process that is the only runtime allowed to hold Avanza session material."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import logging
import os
import sys
import threading
import time
from datetime import date
from typing import Any, TextIO

from ..client.accounts import AccountAuthExpired, AccountClient, AccountReadError
from ..client.contract_notes import download_contract_notes
from ..client.trade_archive import read_trade_archive, sync_trade_archive
from ..models.account import InstrumentNewsBatch, InstrumentNewsBatchItem
from ..client.bankid import BankIDClient, BankIDError, SessionMaterial
from ..client.base import (
    AvanzaClient,
    _authenticated_market_kind,
    _project_authenticated_market_payload,
)
from ..client.endpoints import authenticated_public_request_allowed
from ..client.exceptions import (
    AvanzaAPIError,
    AvanzaAuthError,
    AvanzaNetworkError,
    AvanzaRateLimitError,
    AvanzaTimeoutError,
)
from .browser import AuthStatus, BrowserAuth
from .forum import ForumBrowserAuth
from ..client.forum import ForumAPIClient, ForumError
from .password_login import auto_login
from .store import AuthStoreError, create_session_store

_INTERNAL_BROWSER_IDLE_SECONDS = 365 * 24 * 60 * 60
_MARKET_BATCH_CONCURRENCY = 16
_MARKET_BATCH_MIN_REQUEST_INTERVAL = 0.05
_MARKET_SESSION_REVALIDATE_SECONDS = 15 * 60
_ORDER_DEPTH_TIMEOUT_SECONDS = 3.0
_MEMORY_ONLY_IDLE_SECONDS = 2 * 60 * 60
_MEMORY_ONLY_ABSOLUTE_SECONDS = 16 * 60 * 60
_ONE_SHOT_IDLE_SECONDS = 5 * 60
_TERMINAL_STATES = frozenset({"connected", "disconnected", "denied", "timed_out", "error"})
# Exit codes tell the broker why a memory-only daemon (and its session) ended.
DAEMON_EXIT_CODES = {
    "shutdown": 0,
    "invalid_mode": 2,
    "idle_timeout": 10,
    "absolute_timeout": 11,
    "parent_gone": 12,
    "stdin_closed": 13,
}
_ALLOWED_ACCOUNT_OPERATIONS = frozenset(
    {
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
)
_FORBIDDEN_MARKET_RESULT_KEYS = frozenset(
    {
        "cookies",
        "securitytoken",
        "security_token",
        "authenticationsession",
        "authentication_session",
        "sessionid",
        "session_id",
        "authorization",
        "x_securitytoken",
        "x_security_token",
        "set_cookie",
    }
)


class _RequestAuth:
    """One operation-local session holder; persistence is owned by the worker."""

    def __init__(self, session: SessionMaterial) -> None:
        self.session: SessionMaterial | None = session

    async def invalidate_session(self) -> None:
        self.session = None


def _cookie_state(cookie: Any) -> tuple[Any, ...]:
    return (
        cookie.version,
        cookie.name,
        cookie.value,
        cookie.port,
        cookie.port_specified,
        cookie.domain,
        cookie.domain_specified,
        cookie.domain_initial_dot,
        cookie.path,
        cookie.path_specified,
        cookie.secure,
        cookie.expires,
        cookie.discard,
        cookie.comment,
        cookie.comment_url,
        tuple(sorted(cookie._rest.items())),
        cookie.rfc2109,
    )


def _same_session_material(left: SessionMaterial, right: SessionMaterial) -> bool:
    return (
        left._security_token == right._security_token
        and tuple(_cookie_state(item) for item in left._cookies)
        == tuple(_cookie_state(item) for item in right._cookies)
    )


async def _validate_saved_session(
    session: SessionMaterial,
) -> tuple[SessionMaterial | None, str | None]:
    attempt = BankIDClient()
    try:
        return await attempt.validate_session(session), None
    except BankIDError as error:
        code = (
            f"{error.code.value}_http_{error.upstream_status}"
            if error.upstream_status is not None
            else error.code.value
        )
        return None, code
    finally:
        await attempt.aclose()


def _contains_forbidden_market_result(value: Any) -> bool:
    if isinstance(value, dict):
        for key, item in value.items():
            normalized = str(key).replace("-", "_").lower()
            if normalized in _FORBIDDEN_MARKET_RESULT_KEYS:
                return True
            if _contains_forbidden_market_result(item):
                return True
    elif isinstance(value, list):
        return any(_contains_forbidden_market_result(item) for item in value)
    return False


_PORTFOLIO_PERIODS = frozenset(
    {"TODAY", "ONE_WEEK", "THIS_YEAR", "THREE_YEARS_ROLLING"}
)
_TRANSACTION_TYPES = frozenset(
    {"DIVIDEND", "BUY", "SELL", "WITHDRAW", "DEPOSIT", "UNKNOWN"}
)


_PROTOCOL_STDOUT: TextIO | None = None


def _isolate_protocol_stdout() -> None:
    """Reserve the original stdout pipe for worker protocol frames only.

    Third-party code may write diagnostics to stdout. Duplicate the broker pipe,
    then redirect ordinary fd 1 to stderr so such output cannot corrupt IPC.
    """
    global _PROTOCOL_STDOUT
    if _PROTOCOL_STDOUT is not None:
        return
    sys.stdout.flush()
    protocol_fd = os.dup(sys.stdout.fileno())
    _PROTOCOL_STDOUT = os.fdopen(
        protocol_fd,
        "w",
        encoding="utf-8",
        buffering=1,
        closefd=True,
    )
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())


def _emit(value: dict[str, Any]) -> None:
    stream = _PROTOCOL_STDOUT or sys.stdout
    stream.write(json.dumps(value, separators=(",", ":"), ensure_ascii=False) + "\n")
    stream.flush()


def _safe_status(status: AuthStatus) -> dict[str, Any]:
    return {"ok": True, "status": status.model_dump(mode="json")}


def _parent_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        process_query_limited_information = 0x1000
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        handle = kernel32.OpenProcess(process_query_limited_information, 0, pid)
        if handle:
            kernel32.CloseHandle(handle)
            return True
        # Access denied still proves that a process with this PID exists.
        return ctypes.get_last_error() == 5

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


async def _restore_persistent(
    auth: BrowserAuth, store: Any
) -> tuple[str, AuthStatus]:
    try:
        saved = await store.load()
    except AuthStoreError:
        return (
            "store_error",
            AuthStatus(
                state="error",
                message="The OS credential store is unavailable.",
                error_code="credential_store",
            ),
        )
    if saved is None:
        session, _ = await auto_login(store)
        if session is None:
            return "none", AuthStatus(
                state="disconnected", message="Avanza is not connected."
            )

    status = await auth.restore()
    if status.state == "disconnected":
        # restore() discards an expired saved session; replace it when
        # unattended password login is configured.
        session, _ = await auto_login(store)
        if session is not None:
            status = await auth.restore()
    if status.state == "connected" and auth.session is not None:
        return "connected", status
    if status.state == "disconnected":
        return "expired", status
    return "error", status


def _bounded_int(value: Any, *, default: int, minimum: int, maximum: int) -> int:
    if value is None:
        value = default
    if isinstance(value, bool):
        raise ValueError
    parsed = int(value)
    if parsed < minimum or parsed > maximum:
        raise ValueError
    return parsed


def _numeric_order_book_id(value: Any) -> str:
    parsed = str(value)
    if not parsed or not parsed.isascii() or not parsed.isdecimal():
        raise ValueError
    return parsed


def _only_arguments(arguments: dict[str, Any], allowed: set[str] | frozenset[str]) -> None:
    if set(arguments) - set(allowed):
        raise ValueError


def _safe_account_read_failure_code(error: AccountReadError) -> str:
    """Reduce account read failures to a small credential-free diagnostic vocabulary."""
    raw = str(error)
    if raw in {"network", "invalid_json", "response_too_large", "request_not_allowed"}:
        return f"read_error_{raw}"
    if raw.startswith("http_") and len(raw) == 8 and raw[5:].isdigit():
        return f"read_error_{raw}"
    return "read_error_response_shape"


def _account_read_health_status(result: dict[str, Any]) -> AuthStatus:
    """Collapse an account read to a safe status, never an account payload."""
    if result.get("ok") is True:
        return AuthStatus(
            state="connected",
            message="Avanza account access verified with a read-only request.",
        )

    code = result.get("code")
    if code in {"auth_required", "auth_expired", "no_session"}:
        return AuthStatus(
            state="disconnected",
            message="Avanza account access requires reconnection.",
            error_code="auth_expired" if code == "auth_expired" else "auth_required",
        )

    diagnostic = "account_read_failed"
    if (
        isinstance(code, str)
        and code.startswith(("read_error_", "worker_error_"))
        and len(code) <= 80
        and code.replace("_", "").isalnum()
    ):
        diagnostic = f"account_{code}"

    return AuthStatus(
        state="error",
        message="Avanza session exists, but authenticated account reads are failing.",
        error_code=diagnostic,
    )


async def _account_operation(
    auth: BrowserAuth | _RequestAuth, operation: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    if operation not in _ALLOWED_ACCOUNT_OPERATIONS:
        return {"ok": False, "code": "operation_not_allowed"}
    if auth.session is None:
        return {"ok": False, "code": "auth_required"}

    try:
        async with AvanzaClient(
            session_provider=lambda: auth.session,
            session_invalidated=auth.invalidate_session,
        ) as client:
            account = AccountClient(client)

            if operation == "accounts":
                _only_arguments(arguments, frozenset())
                result = await account.accounts()
            elif operation == "holdings":
                _only_arguments(arguments, frozenset())
                result = await account.holdings()
            elif operation == "transactions":
                _only_arguments(
                    arguments,
                    {"from_date", "to_date", "limit", "isin", "transaction_types"},
                )
                raw_from = arguments.get("from_date")
                raw_to = arguments.get("to_date")
                from_date = date.fromisoformat(raw_from) if raw_from else None
                to_date = date.fromisoformat(raw_to) if raw_to else None
                if from_date is not None and to_date is not None and from_date > to_date:
                    raise ValueError

                raw_isin = arguments.get("isin")
                isin = None
                if raw_isin is not None:
                    isin = str(raw_isin)
                    if (
                        not 1 <= len(isin) <= 32
                        or not isin.isascii()
                        or not isin.isalnum()
                    ):
                        raise ValueError

                raw_types = arguments.get("transaction_types")
                transaction_types = None
                if raw_types is not None:
                    if (
                        not isinstance(raw_types, list)
                        or not 1 <= len(raw_types) <= len(_TRANSACTION_TYPES)
                    ):
                        raise ValueError
                    transaction_types = [str(value) for value in raw_types]
                    if (
                        len(set(transaction_types)) != len(transaction_types)
                        or any(value not in _TRANSACTION_TYPES for value in transaction_types)
                    ):
                        raise ValueError

                result = await account.transactions(
                    from_date=from_date,
                    to_date=to_date,
                    limit=_bounded_int(
                        arguments.get("limit"), default=100, minimum=1, maximum=1000
                    ),
                    isin=isin,
                    transaction_types=transaction_types,
                )
            elif operation == "contract_notes":
                _only_arguments(arguments, {"from_date", "to_date", "dry_run"})
                raw_from = arguments.get("from_date")
                raw_to = arguments.get("to_date")
                if not isinstance(raw_from, str) or not isinstance(raw_to, str):
                    raise ValueError
                from_date = date.fromisoformat(raw_from)
                to_date = date.fromisoformat(raw_to)
                dry_run = arguments.get("dry_run", False)
                if not isinstance(dry_run, bool):
                    raise ValueError
                if from_date > to_date or (to_date - from_date).days > 366:
                    raise ValueError
                result = await download_contract_notes(
                    account, from_date, to_date, dry_run=dry_run
                )
            elif operation == "sync_trade_archive":
                _only_arguments(
                    arguments,
                    {"from_date", "to_date", "download_notes", "max_notes"},
                )
                raw_from = arguments.get("from_date")
                raw_to = arguments.get("to_date")
                from_date = date.fromisoformat(raw_from) if isinstance(raw_from, str) else None
                to_date = date.fromisoformat(raw_to) if isinstance(raw_to, str) else None
                if raw_from is not None and from_date is None:
                    raise ValueError
                if raw_to is not None and to_date is None:
                    raise ValueError
                should_download = arguments.get("download_notes", True)
                if not isinstance(should_download, bool):
                    raise ValueError
                result = await sync_trade_archive(
                    account, from_date, to_date,
                    download_notes=should_download,
                    max_notes=_bounded_int(
                        arguments.get("max_notes"),
                        default=30, minimum=0, maximum=200,
                    ),
                )
            elif operation == "read_trade_archive":
                _only_arguments(
                    arguments, {"from_date", "to_date", "limit", "offset"}
                )
                raw_from = arguments.get("from_date")
                raw_to = arguments.get("to_date")
                if not isinstance(raw_from, str) or not isinstance(raw_to, str):
                    raise ValueError
                from_date = date.fromisoformat(raw_from)
                to_date = date.fromisoformat(raw_to)
                result = read_trade_archive(
                    from_date, to_date,
                    _bounded_int(
                        arguments.get("limit"), default=100, minimum=1, maximum=500
                    ),
                    offset=_bounded_int(
                        arguments.get("offset"), default=0, minimum=0, maximum=100000
                    ),
                )
            elif operation == "watchlists":
                _only_arguments(arguments, frozenset())
                result = await account.watchlists()
            elif operation == "price_alerts":
                _only_arguments(arguments, {"order_book_id"})
                result = await account.price_alerts(
                    _numeric_order_book_id(arguments["order_book_id"])
                )
            elif operation == "portfolio_insights":
                _only_arguments(arguments, {"time_period"})
                time_period = str(arguments.get("time_period", "THIS_YEAR"))
                if time_period not in _PORTFOLIO_PERIODS:
                    raise ValueError
                accounts = await account.accounts()
                result = await account.insights(
                    [item.account_id for item in accounts.accounts],
                    time_period,
                )
            elif operation == "portfolio_snapshot":
                _only_arguments(arguments, {"limit"})
                result = await account.portfolio_snapshot(
                    _bounded_int(
                        arguments.get("limit"), default=100, minimum=1, maximum=100
                    )
                )
            elif operation == "instrument_news":
                _only_arguments(arguments, {"order_book_id", "limit"})
                result = await account.news(
                    _numeric_order_book_id(arguments["order_book_id"]),
                    _bounded_int(
                        arguments.get("limit"), default=20, minimum=1, maximum=100
                    ),
                )
            elif operation == "instrument_news_batch":
                _only_arguments(arguments, {"order_book_ids", "limit_per_instrument"})
                raw_ids = arguments.get("order_book_ids")
                if (
                    not isinstance(raw_ids, list)
                    or not 1 <= len(raw_ids) <= 100
                ):
                    raise ValueError
                order_book_ids = [_numeric_order_book_id(value) for value in raw_ids]
                if len(set(order_book_ids)) != len(order_book_ids):
                    raise ValueError
                limit = _bounded_int(
                    arguments.get("limit_per_instrument"),
                    default=5,
                    minimum=1,
                    maximum=20,
                )
                semaphore = asyncio.Semaphore(8)

                async def fetch_news(order_book_id: str):
                    async with semaphore:
                        try:
                            return order_book_id, await account.news(order_book_id, limit), None
                        except AccountAuthExpired:
                            raise
                        except AccountReadError:
                            return order_book_id, None, order_book_id

                rows = await asyncio.gather(
                    *(fetch_news(order_book_id) for order_book_id in order_book_ids)
                )
                result = InstrumentNewsBatch(
                    items=[
                        InstrumentNewsBatchItem(
                            order_book_id=order_book_id,
                            articles=news.articles,
                            truncated=news.truncated,
                        )
                        for order_book_id, news, failed in rows
                        if news is not None and failed is None
                    ],
                    failed_order_book_ids=[
                        failed for _, _, failed in rows if failed is not None
                    ],
                )
            elif operation == "forum_posts":
                _only_arguments(arguments, {"order_book_id", "limit"})
                result = await account.forum_posts(
                    _numeric_order_book_id(arguments["order_book_id"]),
                    _bounded_int(
                        arguments.get("limit"), default=20, minimum=1, maximum=100
                    ),
                )
            elif operation == "insider_transactions":
                _only_arguments(arguments, {"order_book_id", "limit"})
                result = await account.insider_transactions(
                    _numeric_order_book_id(arguments["order_book_id"]),
                    _bounded_int(
                        arguments.get("limit"), default=20, minimum=1, maximum=100
                    ),
                )
            elif operation == "active_orders":
                _only_arguments(arguments, {"limit"})
                result = await account.active_orders(
                    _bounded_int(
                        arguments.get("limit"), default=100, minimum=1, maximum=100
                    )
                )
            elif operation == "deals":
                _only_arguments(arguments, {"limit"})
                result = await account.deals(
                    _bounded_int(
                        arguments.get("limit"), default=100, minimum=1, maximum=100
                    )
                )
            else:
                _only_arguments(arguments, {"limit"})
                result = await account.stop_losses(
                    _bounded_int(
                        arguments.get("limit"), default=100, minimum=1, maximum=100
                    )
                )
    except AccountAuthExpired:
        await auth.invalidate_session()
        return {"ok": False, "code": "auth_expired"}
    except AccountReadError as error:
        return {"ok": False, "code": _safe_account_read_failure_code(error)}
    except (ValueError, KeyError, TypeError):
        return {"ok": False, "code": "read_error_response_shape"}
    except Exception as error:
        name = type(error).__name__
        if name.isidentifier() and len(name) <= 64:
            return {"ok": False, "code": f"worker_error_{name}"}
        return {"ok": False, "code": "worker_error"}

    return {"ok": True, "result": result.model_dump(mode="json")}

async def _market_operation(
    auth: BrowserAuth | _RequestAuth,
    command: dict[str, Any],
    client: AvanzaClient | None = None,
) -> dict[str, Any]:
    method = str(command.get("method", ""))
    path = str(command.get("path", ""))
    if not authenticated_public_request_allowed(method, path):
        return {"ok": False, "code": "operation_not_allowed"}
    if auth.session is None:
        return {"ok": False, "code": "no_session"}

    params = command.get("params")
    json_body = command.get("json")
    if params is not None and not isinstance(params, dict):
        return {"ok": False, "code": "protocol_error"}
    if json_body is not None and not isinstance(json_body, dict):
        return {"ok": False, "code": "protocol_error"}

    async def execute(active_client: AvanzaClient) -> dict[str, Any]:
        try:
            response = await active_client.request_authenticated(
                method,
                path,
                params=params,
                json=json_body,
            )
            if response.status_code == 401:
                await auth.invalidate_session()
                return {"ok": False, "code": "auth_expired"}
            if response.status_code != 200:
                return {"ok": False, "code": "read_error"}
            result = response.json()
            if not isinstance(result, (dict, list)):
                return {"ok": False, "code": "read_error"}
            kind = _authenticated_market_kind(method, path)
            if kind is not None:
                result = _project_authenticated_market_payload(kind, result)
            elif _contains_forbidden_market_result(result):
                return {"ok": False, "code": "unsafe_upstream_payload"}
        except AvanzaAuthError:
            await auth.invalidate_session()
            return {"ok": False, "code": "auth_expired"}
        except Exception:
            return {"ok": False, "code": "read_error"}
        return {"ok": True, "result": result}

    if client is not None:
        return await execute(client)

    async with AvanzaClient(
        session_provider=lambda: auth.session,
        session_invalidated=auth.invalidate_session,
    ) as transient_client:
        return await execute(transient_client)


async def _order_depth_operation(
    auth: BrowserAuth | _RequestAuth,
    command: dict[str, Any],
    client: AvanzaClient | None = None,
) -> dict[str, Any]:
    """Read one bounded ORDER_DEPTH event without exposing session material."""
    if auth.session is None:
        return {"ok": False, "code": "no_session"}

    try:
        order_book_id = _numeric_order_book_id(command["order_book_id"])
        max_levels = _bounded_int(
            command.get("max_levels"), default=10, minimum=1, maximum=50
        )
    except (KeyError, TypeError, ValueError):
        return {"ok": False, "code": "protocol_error"}

    async def execute(active_client: AvanzaClient) -> dict[str, Any]:
        try:
            result = await active_client.get_authenticated_order_depth_snapshot(
                order_book_id,
                max_levels=max_levels,
                timeout=_ORDER_DEPTH_TIMEOUT_SECONDS,
            )
        except AvanzaAuthError:
            await auth.invalidate_session()
            return {"ok": False, "code": "auth_expired"}
        except AvanzaTimeoutError:
            return {"ok": False, "code": "read_timeout"}
        except AvanzaNetworkError:
            return {"ok": False, "code": "read_disconnect"}
        except AvanzaRateLimitError:
            return {"ok": False, "code": "read_rate_limited"}
        except (ValueError, TypeError):
            return {"ok": False, "code": "read_error_response_shape"}
        except AvanzaAPIError:
            return {"ok": False, "code": "read_error"}
        except Exception:
            return {"ok": False, "code": "read_error"}

        if _contains_forbidden_market_result(result):
            return {"ok": False, "code": "unsafe_upstream_payload"}
        return {"ok": True, "result": result}

    if client is not None:
        return await execute(client)

    async with AvanzaClient(
        session_provider=lambda: auth.session,
        session_invalidated=auth.invalidate_session,
    ) as transient_client:
        return await execute(transient_client)


async def _market_batch_operation(
    auth: BrowserAuth | _RequestAuth,
    command: dict[str, Any],
    client: AvanzaClient | None = None,
) -> dict[str, Any]:
    """Fetch trading-critical quotes concurrently inside one isolated auth worker."""
    paths = command.get("paths")
    if not isinstance(paths, list) or any(not isinstance(path, str) for path in paths):
        return {"ok": False, "code": "protocol_error"}
    kinds = {_authenticated_market_kind("GET", path) for path in paths}
    if (len(kinds) != 1 or not kinds <= {"marketdata", "orderdepth"}
            or ("orderdepth" in kinds and len(paths) > 5)):
        return {"ok": False, "code": "operation_not_allowed"}
    if any(
        authenticated_public_request_allowed("GET", path) is False
        for path in paths
    ):
        return {"ok": False, "code": "operation_not_allowed"}
    if auth.session is None:
        return {"ok": False, "code": "no_session"}

    async def execute(active_client: AvanzaClient) -> dict[str, Any]:
        try:
            responses = await active_client.request_authenticated_batch(
                paths,
                max_concurrency=_MARKET_BATCH_CONCURRENCY,
                **({"item_timeout": 1.5} if "orderdepth" in kinds else {}),
            )
        except AvanzaRateLimitError as error:
            return {"ok": False, "code": "read_rate_limited", "retry_after": error.retry_after}
        except AvanzaAuthError:
            await auth.invalidate_session()
            return {"ok": False, "code": "auth_expired"}
        except Exception:
            return {"ok": False, "code": "read_error"}

        results: list[dict[str, Any] | None] = []
        for path, response in zip(paths, responses):
            if response is None:
                results.append(None)
                continue
            if response.status_code == 401:
                await auth.invalidate_session()
                return {"ok": False, "code": "auth_expired"}
            if response.status_code == 429:
                try:
                    active_client._handle_error(response, path, "market-batch", authenticated=True)
                except AvanzaRateLimitError as error:
                    return {"ok": False, "code": "read_rate_limited", "retry_after": error.retry_after}
            if response.status_code != 200:
                results.append(None)
                continue
            try:
                payload = response.json()
                projected = _project_authenticated_market_payload(_authenticated_market_kind("GET", path), payload)
            except (ValueError, TypeError):
                results.append(None)
                continue
            if _contains_forbidden_market_result(projected):
                return {"ok": False, "code": "unsafe_upstream_payload"}
            if not isinstance(projected, dict):
                results.append(None)
                continue
            results.append(projected)
        return {"ok": True, "result": results}

    if client is not None:
        return await execute(client)

    async with AvanzaClient(
        session_provider=lambda: auth.session,
        session_invalidated=auth.invalidate_session,
        max_connections=_MARKET_BATCH_CONCURRENCY,
        max_keepalive_connections=_MARKET_BATCH_CONCURRENCY,
        max_in_flight_requests=_MARKET_BATCH_CONCURRENCY,
        min_request_interval=_MARKET_BATCH_MIN_REQUEST_INTERVAL,
    ) as transient_client:
        return await execute(transient_client)


async def _run_once(command: dict[str, Any]) -> None:
    store = create_session_store()
    action = command.get("action")

    if action == "status":
        auth = BrowserAuth(
            store=store,
            session_idle_seconds=_INTERNAL_BROWSER_IDLE_SECONDS,
        )
        try:
            _, status = await _restore_persistent(auth, store)
            _emit(_safe_status(status))
            return
        finally:
            await auth.aclose()

    if action == "account":
        operation = command.get("operation")
        arguments = command.get("arguments", {})
        if not isinstance(operation, str) or not isinstance(arguments, dict):
            _emit({"ok": False, "code": "protocol_error"})
            return
    elif action not in {"health", "market", "market_batch", "order_depth"}:
        _emit({"ok": False, "code": "operation_not_allowed"})
        return

    def run_operation(session: SessionMaterial):
        request_auth = _RequestAuth(session)
        if action == "account":
            return _account_operation(request_auth, operation, arguments)
        if action == "health":
            return _account_operation(request_auth, "accounts", {})
        if action == "market_batch":
            return _market_batch_operation(request_auth, command)
        if action == "order_depth":
            return _order_depth_operation(request_auth, command)
        return _market_operation(request_auth, command)

    async def relogin_and_emit(expired: SessionMaterial | None = None) -> bool:
        """Replace an expired session by password login; emit and return True."""
        session, code = await auto_login(store, expired=expired)
        if session is None:
            if code is None:
                return False
            if action == "health":
                _emit(_safe_status(AuthStatus(
                    state="disconnected",
                    message="Avanza session expired and automatic login failed.",
                    error_code=code,
                )))
            else:
                _emit({"ok": False, "code": code})
            return True
        retried = await run_operation(session)
        if action == "health":
            _emit(_safe_status(_account_read_health_status(retried)))
        else:
            _emit(retried)
        return True

    try:
        saved = await store.load()
    except AuthStoreError:
        _emit({"ok": False, "code": "credential_store"})
        return
    if saved is None:
        if await relogin_and_emit():
            return
        if action == "health":
            _emit(_safe_status(AuthStatus(state="disconnected", message="Avanza is not connected.")))
        else:
            _emit({"ok": False, "code": "no_session"})
        return

    validation_task = asyncio.create_task(_validate_saved_session(saved))
    operation_task = asyncio.create_task(run_operation(saved))

    validated, result = await asyncio.gather(validation_task, operation_task)
    refreshed, validation_error = validated

    if validation_error is not None:
        # Never report connected when independent session validation fails.
        if action == "health":
            _emit(_safe_status(AuthStatus(
                state="error",
                message="Avanza session validation failed; account access is unverified.",
                error_code="session_validation_failed",
            )))
        else:
            _emit({"ok": False, "code": validation_error})
        return

    if refreshed is None:
        if await relogin_and_emit(expired=saved):
            return
        try:
            await store.delete()
        except AuthStoreError:
            _emit({"ok": False, "code": "credential_store"})
            return
        if action == "health":
            _emit(_safe_status(AuthStatus(
                state="disconnected",
                message="Avanza session expired. Reconnect with BankID.",
                error_code="auth_expired",
            )))
        else:
            _emit({"ok": False, "code": "auth_expired"})
        return

    if not _same_session_material(saved, refreshed):
        try:
            await store.save(refreshed)
        except AuthStoreError:
            _emit({"ok": False, "code": "credential_store"})
            return

    if result.get("code") == "auth_expired":
        # The session-info request may have refreshed cookies/token that the
        # concurrently started operation did not yet have. Retry once with the
        # verified material before declaring the saved session expired.
        result = await run_operation(refreshed)

        if result.get("code") == "auth_expired":
            if await relogin_and_emit(expired=refreshed):
                return
            try:
                await store.delete()
            except AuthStoreError:
                _emit({"ok": False, "code": "credential_store"})
                return

    if action == "health":
        _emit(_safe_status(_account_read_health_status(result)))
    else:
        _emit(result)

async def _run_ui(command: dict[str, Any], parent_pid: int) -> None:
    store = create_session_store()
    auth = BrowserAuth(
        store=store,
        session_idle_seconds=_INTERNAL_BROWSER_IDLE_SECONDS,
    )
    try:
        state, restored = await _restore_persistent(auth, store)
        action = command.get("action")

        if action == "connect":
            if state in {"store_error", "error"}:
                _emit(_safe_status(restored))
                return
            status = await auth.open_browser()
        elif action == "disconnect":
            if state in {"store_error", "error"}:
                _emit(_safe_status(restored))
                return
            status = await auth.open_disconnect_browser()
        else:
            _emit({"ok": False, "code": "operation_not_allowed"})
            return

        _emit(_safe_status(status))
        if status.state in _TERMINAL_STATES:
            return

        while _parent_alive(parent_pid):
            current = auth.status()
            if current.state in _TERMINAL_STATES:
                _emit(_safe_status(current))
                # Keep the success/failure page reachable long enough to render.
                await asyncio.sleep(2.2)
                return
            await asyncio.sleep(0.25)
    finally:
        await auth.aclose()


def _start_stdin_reader(
    loop: asyncio.AbstractEventLoop, queue: asyncio.Queue[str | None]
) -> None:
    def reader() -> None:
        try:
            for line in sys.stdin:
                loop.call_soon_threadsafe(queue.put_nowait, line)
        finally:
            loop.call_soon_threadsafe(queue.put_nowait, None)

    threading.Thread(target=reader, name="avanza-auth-stdin", daemon=True).start()


async def _load_validated_market_session(
    store: Any,
) -> tuple[SessionMaterial | None, str | None]:
    try:
        saved = await store.load()
    except AuthStoreError:
        return None, "credential_store"
    if saved is None:
        session, code = await auto_login(store)
        return (session, None) if session is not None else (None, code or "no_session")

    refreshed, validation_error = await _validate_saved_session(saved)
    if validation_error is not None:
        return None, validation_error
    if refreshed is None:
        session, code = await auto_login(store, expired=saved)
        if session is not None:
            return session, None
        if code is not None:
            return None, code
        try:
            await store.delete()
        except AuthStoreError:
            return None, "credential_store"
        return None, "auth_expired"
    if not _same_session_material(saved, refreshed):
        try:
            await store.save(refreshed)
        except AuthStoreError:
            return None, "credential_store"
    return refreshed, None


async def _run_persistent_market_daemon(parent_pid: int) -> None:
    """Keep market-only session material in one isolated reusable child process."""
    store = create_session_store()
    queue: asyncio.Queue[str | None] = asyncio.Queue()
    loop = asyncio.get_running_loop()
    _start_stdin_reader(loop, queue)

    auth: _RequestAuth | None = None
    client: AvanzaClient | None = None
    last_validated = 0.0

    async def ensure_session(*, force: bool = False) -> str | None:
        nonlocal auth, client, last_validated
        now = time.monotonic()
        if (
            not force
            and auth is not None
            and auth.session is not None
            and now - last_validated < _MARKET_SESSION_REVALIDATE_SECONDS
        ):
            return None

        session, error = await _load_validated_market_session(store)
        if error is not None or session is None:
            if client is not None:
                await client.__aexit__(None, None, None)
                client = None
            auth = None
            return error or "auth_expired"

        if auth is None:
            auth = _RequestAuth(session)
        else:
            auth.session = session

        if client is None:
            client = AvanzaClient(
                session_provider=lambda: auth.session if auth is not None else None,
                session_invalidated=auth.invalidate_session,
                max_connections=_MARKET_BATCH_CONCURRENCY,
                max_keepalive_connections=_MARKET_BATCH_CONCURRENCY,
                max_in_flight_requests=_MARKET_BATCH_CONCURRENCY,
                min_request_interval=_MARKET_BATCH_MIN_REQUEST_INTERVAL,
            )
            await client.__aenter__()
        last_validated = now
        return None

    try:
        while True:
            if not _parent_alive(parent_pid):
                return

            try:
                line = await asyncio.wait_for(queue.get(), timeout=0.25)
            except TimeoutError:
                continue
            if line is None:
                return

            try:
                command = json.loads(line)
            except json.JSONDecodeError:
                _emit({"ok": False, "code": "protocol_error"})
                continue
            if not isinstance(command, dict):
                _emit({"ok": False, "code": "protocol_error"})
                continue

            action = command.get("action")
            if action == "shutdown":
                _emit({"ok": True})
                return
            if action not in {"warm", "market", "market_batch", "order_depth"}:
                _emit({"ok": False, "code": "operation_not_allowed"})
                continue

            error = await ensure_session()
            if action == "warm":
                _emit(
                    {"ok": True}
                    if error is None
                    else {"ok": False, "code": error}
                )
                continue
            if error is not None or auth is None or client is None:
                _emit({"ok": False, "code": error or "auth_required"})
                continue

            previous_session = auth.session
            if action == "market_batch":
                result = await _market_batch_operation(auth, command, client)
            elif action == "order_depth":
                result = await _order_depth_operation(auth, command, client)
            else:
                result = await _market_operation(auth, command, client)

            if result.get("code") == "auth_expired" and previous_session is not None:
                auth.session = previous_session
                error = await ensure_session(force=True)
                if error is None and auth is not None and client is not None:
                    if action == "market_batch":
                        result = await _market_batch_operation(auth, command, client)
                    elif action == "order_depth":
                        result = await _order_depth_operation(auth, command, client)
                    else:
                        result = await _market_operation(auth, command, client)
                else:
                    result = {"ok": False, "code": error or "auth_expired"}

            _emit(result)
    finally:
        if client is not None:
            await client.__aexit__(None, None, None)


def _daemon_session_expired(
    *,
    mode: str,
    now: float,
    last_activity: float | None,
    session_started_at: float | None,
) -> str | None:
    """Return the expiry reason, or None while the session may continue."""
    if last_activity is not None:
        idle_seconds = (
            _MEMORY_ONLY_IDLE_SECONDS
            if mode == "memory_only"
            else _ONE_SHOT_IDLE_SECONDS
        )
        if now - last_activity >= idle_seconds:
            return "idle_timeout"

    if (
        mode == "memory_only"
        and session_started_at is not None
        and now - session_started_at >= _MEMORY_ONLY_ABSOLUTE_SECONDS
    ):
        return "absolute_timeout"
    return None


async def _run_daemon(mode: str, parent_pid: int) -> str:
    """Serve one in-memory session; return why it ended (see DAEMON_EXIT_CODES)."""
    if mode not in {"memory_only", "one_shot"}:
        _emit({"ok": False, "code": "invalid_mode"})
        return "invalid_mode"
    auth = BrowserAuth(
        store=None,
        session_idle_seconds=_INTERNAL_BROWSER_IDLE_SECONDS,
    )
    queue: asyncio.Queue[str | None] = asyncio.Queue()
    loop = asyncio.get_running_loop()
    _start_stdin_reader(loop, queue)
    last_activity: float | None = None
    session_started_at: float | None = None
    # One paced keep-alive client per session: a fresh client per market command
    # paid a new TLS handshake (~0.6 s) and reset the shared 429 cooldown.
    market_client: AvanzaClient | None = None

    async def close_market_client() -> None:
        nonlocal market_client
        if market_client is not None:
            client, market_client = market_client, None
            await client.__aexit__(None, None, None)

    async def session_market_client() -> AvanzaClient:
        nonlocal market_client
        if market_client is None:
            market_client = AvanzaClient(
                session_provider=lambda: auth.session,
                session_invalidated=auth.invalidate_session,
                max_connections=_MARKET_BATCH_CONCURRENCY,
                max_keepalive_connections=_MARKET_BATCH_CONCURRENCY,
                max_in_flight_requests=_MARKET_BATCH_CONCURRENCY,
                min_request_interval=_MARKET_BATCH_MIN_REQUEST_INTERVAL,
            )
            await market_client.__aenter__()
        return market_client

    def market_cooldown() -> dict[str, Any] | None:
        # Fail fast instead of sleeping out Retry-After: a wait beyond the broker's
        # command timeout would retire this daemon and its in-memory session.
        if market_client is None:
            return None
        remaining = market_client._rate_limit_until - loop.time()
        if remaining <= 0:
            return None
        return {
            "ok": False,
            "code": "read_rate_limited",
            "retry_after": math.ceil(remaining),
        }

    try:
        while True:
            now = time.monotonic()
            if not _parent_alive(parent_pid):
                if auth.session is not None:
                    await auth.disconnect()
                return "parent_gone"

            if auth.session is not None:
                if last_activity is None:
                    last_activity = now
                if session_started_at is None:
                    session_started_at = now
            else:
                last_activity = None
                session_started_at = None
                # Never keep session cookies in a pooled client after the session ends.
                await close_market_client()

            expired = (
                _daemon_session_expired(
                    mode=mode,
                    now=now,
                    last_activity=last_activity,
                    session_started_at=session_started_at,
                )
                if auth.session is not None
                else None
            )
            if expired is not None:
                await auth.disconnect()
                return expired

            try:
                line = await asyncio.wait_for(queue.get(), timeout=0.25)
            except TimeoutError:
                continue
            if line is None:
                if auth.session is not None:
                    await auth.disconnect()
                return "stdin_closed"

            try:
                command = json.loads(line)
            except json.JSONDecodeError:
                _emit({"ok": False, "code": "protocol_error"})
                continue
            if not isinstance(command, dict):
                _emit({"ok": False, "code": "protocol_error"})
                continue

            action = command.get("action")
            if action == "connect":
                _emit(_safe_status(await auth.open_browser()))
                continue
            if action == "disconnect":
                _emit(_safe_status(await auth.open_disconnect_browser()))
                continue
            if action == "status":
                _emit(_safe_status(auth.status()))
                continue
            if action == "health":
                status = auth.status()
                if status.state == "connected":
                    read_result = await _account_operation(auth, "accounts", {})
                    # A verified account read is an ordinary authenticated request
                    # that also refreshes Avanza's own session, so count it as use.
                    if read_result.get("ok") is True and mode == "memory_only":
                        last_activity = time.monotonic()
                    status = _account_read_health_status(read_result)
                _emit(_safe_status(status))
                continue
            if action == "shutdown":
                if auth.session is not None:
                    status = await auth.disconnect()
                else:
                    status = AuthStatus(
                        state="disconnected", message="Avanza is not connected."
                    )
                _emit(_safe_status(status))
                return "shutdown"
            if action == "account":
                operation = command.get("operation")
                arguments = command.get("arguments", {})
                if not isinstance(operation, str) or not isinstance(arguments, dict):
                    _emit({"ok": False, "code": "protocol_error"})
                    continue
                response = await _account_operation(auth, operation, arguments)
                if response.get("ok") is True:
                    last_activity = time.monotonic()
                    if mode == "one_shot":
                        await auth.disconnect()
                        _emit(response)
                        return "shutdown"
                _emit(response)
                continue
            if action == "market":
                response = market_cooldown() or await _market_operation(
                    auth, command, await session_market_client()
                )
                if response.get("ok") is True and mode == "memory_only":
                    last_activity = time.monotonic()
                _emit(response)
                continue
            if action == "market_batch":
                response = market_cooldown() or await _market_batch_operation(
                    auth, command, await session_market_client()
                )
                if response.get("ok") is True and mode == "memory_only":
                    last_activity = time.monotonic()
                _emit(response)
                continue
            if action == "order_depth":
                response = market_cooldown() or await _order_depth_operation(
                    auth, command, await session_market_client()
                )
                # Avanza's order-depth SSE explicitly asks the server not to touch
                # the session idle timer, so keep our local inactivity semantics aligned.
                _emit(response)
                continue

            _emit({"ok": False, "code": "operation_not_allowed"})
    finally:
        try:
            await close_market_client()
            if auth.session is not None:
                await auth.disconnect()
        finally:
            await auth.aclose()


async def _forum_post_operation(
    auth: ForumBrowserAuth, arguments: dict[str, Any]
) -> dict[str, Any]:
    _only_arguments(arguments, {"isin", "title", "content", "confirm"})
    if arguments.get("confirm") is not True:
        return {"ok": False, "code": "confirmation_required"}
    isin = arguments.get("isin")
    title = arguments.get("title", "")
    content = arguments.get("content")
    if (
        not isinstance(isin, str)
        or not 1 <= len(isin) <= 32
        or not isinstance(title, str)
        or len(title) > 300
        or not isinstance(content, str)
        or not 1 <= len(content) <= 20_000
    ):
        return {"ok": False, "code": "invalid_arguments"}
    session = auth.session
    token = session._security_token if session is not None else None
    if not token:
        return {"ok": False, "code": "auth_required"}

    try:
        async with ForumAPIClient(token) as forum:
            receipt = await forum.create_post(isin=isin, title=title, content=content)
    except ForumError as error:
        if error.code == "auth_expired":
            await auth.disconnect()
            return {"ok": False, "code": "auth_expired"}
        safe = {
            "network",
            "invalid_isin",
            "instrument_not_unique",
            "malformed_response",
            "request_failed",
        }
        return {
            "ok": False,
            "code": error.code if error.code in safe else "forum_error",
        }

    return {
        "ok": True,
        "result": {
            "post_id": receipt.post_id,
            "instrument_name": receipt.instrument_name,
            "instrument_slug": receipt.instrument_slug,
            "company_name": receipt.company_name,
            "company_slug": receipt.company_slug,
        },
    }


async def _forum_reply_operation(
    auth: ForumBrowserAuth, arguments: dict[str, Any]
) -> dict[str, Any]:
    _only_arguments(arguments, {"parent_post_id", "content", "confirm"})
    if arguments.get("confirm") is not True:
        return {"ok": False, "code": "confirmation_required"}
    parent_id = arguments.get("parent_post_id")
    content = arguments.get("content")
    if (
        not isinstance(parent_id, str)
        or len(parent_id) != 36
        or not isinstance(content, str)
        or not 1 <= len(content) <= 20_000
    ):
        return {"ok": False, "code": "invalid_arguments"}
    session = auth.session
    token = session._security_token if session is not None else None
    if not token:
        return {"ok": False, "code": "auth_required"}
    try:
        async with ForumAPIClient(token) as forum:
            reply_id = await forum.reply_to_post(parent_post_id=parent_id, content=content)
    except ForumError as error:
        if error.code == "auth_expired":
            await auth.disconnect()
            return {"ok": False, "code": "auth_expired"}
        safe = {"network", "invalid_parent_id", "invalid_content",
                "parent_unavailable", "malformed_response", "request_failed",
                "reply_not_verified"}
        return {"ok": False, "code": error.code if error.code in safe else "forum_error"}
    return {"ok": True, "result": {"post_id": reply_id, "parent_post_id": parent_id}}


async def _run_forum_daemon(parent_pid: int) -> None:
    auth = ForumBrowserAuth()
    queue: asyncio.Queue[str | None] = asyncio.Queue()
    loop = asyncio.get_running_loop()
    _start_stdin_reader(loop, queue)

    try:
        while True:
            if not _parent_alive(parent_pid):
                if auth.session is not None:
                    await auth.disconnect()
                return

            try:
                line = await asyncio.wait_for(queue.get(), timeout=0.25)
            except TimeoutError:
                continue
            if line is None:
                if auth.session is not None:
                    await auth.disconnect()
                return

            try:
                command = json.loads(line)
            except json.JSONDecodeError:
                _emit({"ok": False, "code": "protocol_error"})
                continue
            if not isinstance(command, dict):
                _emit({"ok": False, "code": "protocol_error"})
                continue

            action = command.get("action")
            if action == "connect":
                _emit(_safe_status(await auth.open_browser()))
                continue
            if action == "disconnect":
                _emit(_safe_status(await auth.disconnect()))
                continue
            if action == "status":
                _emit(_safe_status(auth.status()))
                continue
            if action == "forum_reply":
                arguments = command.get("arguments", {})
                if not isinstance(arguments, dict):
                    _emit({"ok": False, "code": "protocol_error"})
                    continue
                _emit(await _forum_reply_operation(auth, arguments))
                continue
            if action == "forum_post":
                arguments = command.get("arguments", {})
                if not isinstance(arguments, dict):
                    _emit({"ok": False, "code": "protocol_error"})
                    continue
                _emit(await _forum_post_operation(auth, arguments))
                continue
            if action == "shutdown":
                if auth.session is not None:
                    await auth.disconnect()
                _emit({"ok": True})
                return

            _emit({"ok": False, "code": "operation_not_allowed"})
    finally:
        await auth.aclose()


async def _read_first_command() -> dict[str, Any] | None:
    line = await asyncio.to_thread(sys.stdin.readline)
    if not line:
        return None
    try:
        value = json.loads(line)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


async def _async_main(args: argparse.Namespace) -> int:
    if args.kind == "daemon":
        return DAEMON_EXIT_CODES[await _run_daemon(args.mode, args.parent_pid)]

    if args.kind == "market-daemon":
        if args.mode != "persistent":
            _emit({"ok": False, "code": "invalid_mode"})
            return 2
        await _run_persistent_market_daemon(args.parent_pid)
        return 0

    if args.kind == "forum-daemon":
        if args.mode != "memory_only":
            _emit({"ok": False, "code": "invalid_mode"})
            return 2
        await _run_forum_daemon(args.parent_pid)
        return 0

    command = await _read_first_command()
    if command is None:
        _emit({"ok": False, "code": "protocol_error"})
        return 2

    if args.kind == "once":
        if args.mode != "persistent":
            _emit({"ok": False, "code": "invalid_mode"})
            return 2
        await _run_once(command)
        return 0

    if args.kind == "ui":
        if args.mode != "persistent":
            _emit({"ok": False, "code": "invalid_mode"})
            return 2
        await _run_ui(command, args.parent_pid)
        return 0

    _emit({"ok": False, "code": "invalid_kind"})
    return 2


def main() -> int:
    # HTTP diagnostics can include signed document URLs; emit safe protocol frames only.
    logging.disable(logging.CRITICAL)
    _isolate_protocol_stdout()
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument(
        "--kind",
        choices=("once", "ui", "daemon", "market-daemon", "forum-daemon"),
        required=True,
    )
    parser.add_argument(
        "--mode",
        choices=("persistent", "memory_only", "one_shot"),
        required=True,
    )
    parser.add_argument("--parent-pid", type=int, required=True)
    args = parser.parse_args()
    return asyncio.run(_async_main(args))


if __name__ == "__main__":
    raise SystemExit(main())
