"""Unit tests for the Avanza client."""

import json
import logging
import re
import asyncio
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from functools import partial

import pytest
import httpx
import respx
from tenacity import retry
from unittest.mock import AsyncMock
from avanza_mcp.client.endpoints import (
    AuthenticatedMarketEndpoint,
    PublicEndpoint,
    authenticated_public_request_allowed,
    authenticated_public_request_family,
)
from avanza_mcp.client.bankid import SessionMaterial
from avanza_mcp.client.exceptions import (
    AvanzaAuthError,
    AvanzaNetworkError,
    AvanzaTimeoutError,
)

from avanza_mcp.client import (
    AvanzaClient,
    AvanzaAPIError,
    AvanzaNotFoundError,
    AvanzaRateLimitError,
)


@pytest.fixture(autouse=True)
def no_retry_sleep(monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr("avanza_mcp.client.base.retry", partial(retry, sleep=sleep))
    return sleep


@pytest.fixture
def mock_client():
    """Create a mock Avanza client."""
    return AvanzaClient(base_url="https://test.avanza.se", max_retries=1)


class TestAvanzaClientInit:
    """Tests for client initialization."""

    def test_default_values(self):
        """Test default configuration values."""
        client = AvanzaClient()
        assert client._base_url == "https://www.avanza.se"
        assert client._timeout == 30.0
        assert client._connect_timeout == 5.0
        assert client._max_connections == 10
        assert client._max_keepalive_connections == 5
        assert client._max_retries == 3
        assert client._request_timeout == 30.0
        assert client._max_in_flight_requests == 4
        assert client._min_request_interval == 0.125
        assert client._request_jitter == 0.025
        assert client._rate_limit_cooldown == 5.0

    def test_custom_values(self):
        """Test custom configuration values."""
        client = AvanzaClient(
            base_url="https://custom.url",
            timeout=60.0,
            connect_timeout=10.0,
            max_connections=20,
            max_keepalive_connections=10,
            max_retries=5,
            request_timeout=90.0,
        )
        assert client._base_url == "https://custom.url"
        assert client._timeout == 60.0
        assert client._connect_timeout == 10.0
        assert client._max_connections == 20
        assert client._max_keepalive_connections == 10
        assert client._max_retries == 5
        assert client._request_timeout == 90.0


class TestAvanzaClientContextManager:
    """Tests for context manager functionality."""

    async def test_enter_creates_client(self, mock_client):
        """Test that __aenter__ creates httpx client."""
        async with mock_client as client:
            assert client._client is not None
            assert isinstance(client._client, httpx.AsyncClient)

    async def test_exit_closes_client(self, mock_client):
        """Test that __aexit__ closes httpx client."""
        async with mock_client as client:
            internal_client = client._client
        # After context exit, the client should be closed
        assert internal_client.is_closed


@pytest.mark.parametrize("method", ["get", "post"])
class TestAvanzaClientRequests:
    """Test both public methods through the shared request pipeline."""

    @respx.mock
    async def test_successful_request(self, mock_client, method, caplog):
        """Test response parsing, outgoing headers, and logged request IDs."""
        caplog.set_level(logging.DEBUG, logger="avanza_mcp.client.base")
        route = respx.route(
            method=method.upper(), url="https://test.avanza.se/test/endpoint"
        ).mock(return_value=httpx.Response(200, json={"key": "value"}))

        async with mock_client as client:
            result = await getattr(client, method)("/test/endpoint")
            assert result == {"key": "value"}

        assert route.call_count == 1
        headers = route.calls.last.request.headers
        assert "User-Agent" in headers
        assert "avanza-mcp" in headers["User-Agent"]
        assert headers["Accept"] == "application/json"
        assert any(
            re.match(
                rf"{method.upper()} \[[0-9a-f]{{8}}\] /test/endpoint(?: |$)",
                record.message,
            )
            for record in caplog.records
            if record.name == "avanza_mcp.client.base"
        )

    @respx.mock
    async def test_request_with_payload(self, mock_client, method):
        """Test query parameters for GET and a JSON body for POST."""
        route = respx.route(
            method=method.upper(), url="https://test.avanza.se/test/endpoint"
        ).mock(return_value=httpx.Response(200, json={"data": "test"}))

        async with mock_client as client:
            arguments = {"params" if method == "get" else "json": {"foo": "bar"}}
            result = await getattr(client, method)("/test/endpoint", **arguments)
            assert result == {"data": "test"}

        assert route.call_count == 1
        request = route.calls.last.request
        if method == "get":
            assert dict(request.url.params) == {"foo": "bar"}
            assert request.content == b""
        else:
            assert json.loads(request.content) == {"foo": "bar"}
            assert not request.url.params

    @respx.mock
    async def test_authentication_is_reused_across_approved_public_market_paths(self, method):
        active = SessionMaterial((), "sentinel-token")
        if method == "get":
            path = "/_api/market-guide/stock/123/quote"
            payload = {"last": 10, "isRealTime": True, "sessionId": "must-not-leak"}
        else:
            path = "/_api/search/filtered-search"
            payload = {"ok": True}

        route = respx.route(
            method=method.upper(), url=f"https://www.avanza.se{path}"
        ).mock(return_value=httpx.Response(200, json=payload))
        client = AvanzaClient(session_provider=lambda: active, max_retries=1)

        async with client:
            result = await getattr(client, method)(path)

        headers = route.calls.last.request.headers
        assert headers["x-securitytoken"] == "sentinel-token"
        if method == "get":
            assert result == {"last": 10, "isRealTime": True}
        else:
            assert result == {"ok": True}

    @respx.mock
    async def test_expired_authenticated_session_fails_closed(self, method):
        active = SessionMaterial((), "sentinel-token")
        invalidated = 0

        async def invalidate():
            nonlocal active, invalidated
            active = None
            invalidated += 1

        path = (
            "/_api/market-guide/stock/123/quote"
            if method == "get"
            else "/_api/search/filtered-search"
        )
        route = respx.route(
            method=method.upper(), url=f"https://www.avanza.se{path}"
        ).mock(return_value=httpx.Response(401, json={"error": "expired"}))
        client = AvanzaClient(
            session_provider=lambda: active,
            session_invalidated=invalidate,
            max_retries=1,
        )

        async with client:
            with pytest.raises(AvanzaAuthError):
                await getattr(client, method)(path)

        assert route.call_count == 1
        assert invalidated == 1
        assert route.calls.last.request.headers["x-securitytoken"] == "sentinel-token"

    @respx.mock
    async def test_authenticated_market_payload_is_strictly_projected(self, method):
        _ = method
        active = SessionMaterial((), "sentinel-token")
        path = "/_api/market-guide/stock/123/quote"
        route = respx.get(f"https://www.avanza.se{path}").mock(
            return_value=httpx.Response(
                200,
                json={
                    "last": 10,
                    "isRealTime": True,
                    "securityToken": "secret",
                    "sessionId": "secret",
                    "personalIdentityNumber": "secret",
                    "futureUnknownField": {"secret": True},
                },
            )
        )
        client = AvanzaClient(session_provider=lambda: active, max_retries=1)
        async with client:
            result = await client.get(path)
        assert result == {"last": 10, "isRealTime": True}
        assert route.call_count == 1

    @respx.mock
    async def test_trading_critical_market_data_requires_auth_and_projects_quote(self, method):
        if method != "get":
            return
        active = SessionMaterial((), "sentinel-token")
        path = "/_api/trading-critical/rest/marketdata/1528333"
        route = respx.get(f"https://www.avanza.se{path}").mock(
            return_value=httpx.Response(
                200,
                json={
                    "quote": {
                        "buy": 202.5,
                        "sell": 202.55,
                        "last": 203.0,
                        "updated": "2026-09-28T07:30:01.000+00:00",
                        "timeOfLast": "2026-09-28T07:29:59.000+00:00",
                        "futureUnknownQuoteField": "discard",
                    },
                    "orderDepth": {"levels": [{"accountId": "discard"}]},
                    "trades": [{"price": 203.0, "accountId": "discard"}],
                    "securityToken": "discard",
                },
            )
        )
        client = AvanzaClient(session_provider=lambda: active, max_retries=1)
        async with client:
            result = await client.get_authenticated(path)

        assert result == {
            "quote": {
                "buy": 202.5,
                "sell": 202.55,
                "last": 203.0,
                "updated": "2026-09-28T07:30:01.000+00:00",
                "timeOfLast": "2026-09-28T07:29:59.000+00:00",
            }
        }
        assert route.call_count == 1
        assert route.calls.last.request.headers["x-securitytoken"] == "sentinel-token"

    async def test_trading_critical_market_data_never_falls_back_public(self, method):
        if method != "get":
            return
        client = AvanzaClient(session_provider=lambda: None, max_retries=1)
        async with client:
            client._client.request = AsyncMock()
            with pytest.raises(AvanzaAuthError):
                await client.get_authenticated(
                    "/_api/trading-critical/rest/marketdata/1528333"
                )
            client._client.request.assert_not_awaited()

    async def test_get_authenticated_rejects_unreviewed_same_origin_path(self, method):
        if method != "get":
            return
        active = SessionMaterial((), "sentinel-token")
        client = AvanzaClient(session_provider=lambda: active, max_retries=1)
        async with client:
            with pytest.raises(AvanzaAuthError, match="not approved"):
                await client.get_authenticated("/_api/trading/rest/orders")

    @respx.mock
    async def test_authenticated_order_depth_projection_strips_nested_unknowns(self, method):
        _ = method
        active = SessionMaterial((), "sentinel-token")
        path = "/_api/market-guide/stock/123/orderdepth"
        route = respx.get(f"https://www.avanza.se{path}").mock(
            return_value=httpx.Response(
                200,
                json={
                    "receivedTime": 1,
                    "accountId": "secret",
                    "levels": [
                        {
                            "buySide": {
                                "price": 10,
                                "volume": 2,
                                "priceString": "10",
                                "authorization": "secret",
                            },
                            "sellSide": None,
                            "sessionId": "secret",
                        }
                    ],
                },
            )
        )
        client = AvanzaClient(session_provider=lambda: active, max_retries=1)
        async with client:
            result = await client.get(path)
        assert result == {
            "receivedTime": 1,
            "levels": [
                {
                    "buySide": {"price": 10, "volume": 2, "priceString": "10"},
                    "sellSide": None,
                }
            ],
        }
        assert route.call_count == 1

    @respx.mock
    async def test_authenticated_error_body_is_never_logged_or_exposed(self, method, caplog):
        if method != "get":
            return
        caplog.set_level(logging.WARNING, logger="avanza_mcp.client.base")
        active = SessionMaterial((), "sentinel-token")
        path = "/_api/market-guide/stock/123/quote"
        secret = "sentinel-private-upstream-body"
        respx.get(f"https://www.avanza.se{path}").mock(
            return_value=httpx.Response(403, json={"message": secret})
        )
        client = AvanzaClient(session_provider=lambda: active, max_retries=1)

        async with client:
            with pytest.raises(AvanzaAuthError) as exc:
                await client.get(path)

        assert secret not in str(exc.value)
        assert secret not in caplog.text

    @respx.mock
    async def test_clear_authenticated_session_closes_and_dereferences_cached_client(self, method):
        if method != "get":
            return
        active = SessionMaterial((), "sentinel-token")
        path = "/_api/market-guide/stock/123/quote"
        respx.get(f"https://www.avanza.se{path}").mock(
            return_value=httpx.Response(200, json={"last": 10, "isRealTime": True})
        )
        client = AvanzaClient(session_provider=lambda: active, max_retries=1)

        async with client:
            await client.get(path)
            cached = client._authenticated_client
            assert cached is not None and not cached.is_closed

            await client.clear_authenticated_session()

            assert cached.is_closed
            assert client._authenticated_client is None
            assert client._authenticated_session is None

    @respx.mock
    async def test_concurrent_disconnect_cannot_resurrect_stale_authenticated_client(self, method):
        if method != "get":
            return
        active = SessionMaterial((), "sentinel-token")
        path = "/_api/market-guide/stock/123/quote"
        first_entered = asyncio.Event()
        release_first = asyncio.Event()
        seen_tokens: list[str | None] = []
        calls = 0

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            seen_tokens.append(request.headers.get("x-securitytoken"))
            if calls == 1:
                first_entered.set()
                await release_first.wait()
            return httpx.Response(200, json={"last": calls, "isRealTime": calls == 1})

        respx.get(f"https://www.avanza.se{path}").mock(side_effect=handler)
        client = AvanzaClient(session_provider=lambda: active, max_retries=1)

        async with client:
            first = asyncio.create_task(client.get(path))
            await first_entered.wait()

            active = None
            queued = asyncio.create_task(client.get(path))
            clearing = asyncio.create_task(client.clear_authenticated_session())
            await asyncio.sleep(0)
            assert not clearing.done()

            release_first.set()
            _ = await first
            _ = await queued
            _ = await clearing

            assert seen_tokens == ["sentinel-token", None]
            assert client._authenticated_client is None
            assert client._authenticated_session is None

    @respx.mock
    async def test_authenticated_batch_really_overlaps_and_preserves_order(
        self, method, monkeypatch
    ):
        if method != "get":
            return

        active = SessionMaterial((), "sentinel-token")
        in_flight = 0
        max_in_flight = 0

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal in_flight, max_in_flight
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            try:
                await asyncio.sleep(0.02)
                value = int(request.url.path.rsplit("/", 1)[-1])
                return httpx.Response(200, json={"quote": {"buy": value}})
            finally:
                in_flight -= 1

        route = respx.route(
            method="GET",
            url__regex=re.compile(
                r"https://www\.avanza\.se/_api/trading-critical/rest/marketdata/\d+"
            ),
        ).mock(side_effect=handler)
        client = AvanzaClient(
            session_provider=lambda: active,
            max_retries=1,
            max_connections=8,
            max_keepalive_connections=8,
            max_in_flight_requests=8,
            min_request_interval=0,
            request_jitter=0,
        )
        paths = [
            f"/_api/trading-critical/rest/marketdata/{index}"
            for index in range(1, 9)
        ]

        async with client:
            responses = await client.request_authenticated_batch(
                paths, max_concurrency=8
            )

        assert route.call_count == 8
        assert max_in_flight > 1
        assert [
            response.json()["quote"]["buy"] if response is not None else None
            for response in responses
        ] == list(range(1, 9))

    async def test_request_authenticated_rejects_non_relative_same_origin_paths(self, method):
        if method != "get":
            return
        active = SessionMaterial((), "sentinel-token")
        client = AvanzaClient(session_provider=lambda: active, max_retries=1)
        invalid = (
            "https://evil.example/_api/account",
            "//evil.example/_api/account",
            "/_api/account?next=https://evil.example",
            "/_api/account#fragment",
        )

        async with client:
            for path in invalid:
                with pytest.raises(AvanzaAuthError, match="relative same-origin"):
                    await client.request_authenticated("GET", path)

    @respx.mock
    async def test_429_raises_rate_limit(self, mock_client, method):
        """Test that 429 raises AvanzaRateLimitError."""
        respx.route(
            method=method.upper(), url="https://test.avanza.se/test/endpoint"
        ).mock(
            return_value=httpx.Response(
                429, json={"message": "Rate limited"}, headers={"Retry-After": "60"}
            )
        )

        async with mock_client as client:
            with pytest.raises(AvanzaRateLimitError) as exc_info:
                await getattr(client, method)("/test/endpoint")
            assert exc_info.value.retry_after == 60

    @respx.mock
    async def test_empty_response(self, mock_client, method):
        """Test handling of empty response body."""
        respx.route(
            method=method.upper(), url="https://test.avanza.se/test/endpoint"
        ).mock(return_value=httpx.Response(200, content=b""))

        async with mock_client as client:
            with pytest.raises(AvanzaAPIError, match="Empty JSON response"):
                await getattr(client, method)("/test/endpoint")

    async def test_without_context_manager_raises(self, mock_client, method):
        """Test that requests without context manager raise RuntimeError."""
        with pytest.raises(RuntimeError, match="Client not initialized"):
            await getattr(mock_client, method)("/test/endpoint")


@pytest.mark.parametrize("method", ["get", "post"])
class TestAvanzaClientRetry:
    """Tests for retry functionality."""

    @respx.mock
    async def test_retry_on_500(self, method):
        """Test that 500 errors trigger retry."""
        client = AvanzaClient(base_url="https://test.avanza.se", max_retries=3)

        # First two calls fail with 500, third succeeds
        route = respx.route(
            method=method.upper(), url="https://test.avanza.se/test/endpoint"
        )
        route.side_effect = [
            httpx.Response(500, json={"error": "Server error"}),
            httpx.Response(500, json={"error": "Server error"}),
            httpx.Response(200, json={"success": True}),
        ]

        async with client:
            result = await getattr(client, method)("/test/endpoint")
            assert result == {"success": True}
            assert route.call_count == 3

    @respx.mock
    async def test_no_retry_on_400(self, method):
        """Test that 400 errors don't trigger retry (client errors are not retried)."""
        client = AvanzaClient(base_url="https://test.avanza.se", max_retries=3)

        route = respx.route(
            method=method.upper(), url="https://test.avanza.se/test/endpoint"
        ).mock(return_value=httpx.Response(400, json={"error": "Bad request"}))

        async with client:
            with pytest.raises(AvanzaAPIError) as exc_info:
                await getattr(client, method)("/test/endpoint")
            # Should only be called once, no retry for client errors
            assert route.call_count == 1
            assert exc_info.value.status_code == 400

    @respx.mock
    async def test_no_retry_on_404(self, method):
        """Test that 404 errors don't trigger retry."""
        client = AvanzaClient(base_url="https://test.avanza.se", max_retries=3)
        route = respx.route(
            method=method.upper(), url="https://test.avanza.se/test/endpoint"
        ).mock(return_value=httpx.Response(404, json={"message": "Not found"}))
        async with client:
            with pytest.raises(AvanzaNotFoundError):
                await getattr(client, method)("/test/endpoint")
            assert route.call_count == 1


@pytest.mark.parametrize("method", ["get", "post"])
class TestClientFailureBoundaries:
    @pytest.mark.parametrize(
        "failure,public_error",
        [
            (httpx.ConnectTimeout, AvanzaTimeoutError),
            (httpx.ReadTimeout, AvanzaTimeoutError),
            (httpx.WriteTimeout, AvanzaTimeoutError),
            (httpx.ConnectError, AvanzaNetworkError),
            (httpx.ReadError, AvanzaNetworkError),
            (httpx.WriteError, AvanzaNetworkError),
            (httpx.RemoteProtocolError, AvanzaNetworkError),
        ],
    )
    @pytest.mark.parametrize("recover", [True, False])
    async def test_transient_failures(
        self, method, failure, public_error, recover, no_retry_sleep
    ):
        async with AvanzaClient() as client:
            request = AsyncMock(
                side_effect=[
                    failure("transient"),
                    failure("transient"),
                    httpx.Response(200, json=[]) if recover else failure("exhausted"),
                ]
            )
            client._client.request = request
            if recover:
                assert await getattr(client, method)("/test") == []
            else:
                with pytest.raises(public_error) as exc:
                    await getattr(client, method)("/test")
                assert isinstance(exc.value.__cause__, failure)
            assert request.await_count == 3
            assert no_retry_sleep.await_count == 2
            assert 2 <= no_retry_sleep.call_args_list[0].args[0] <= 3
            assert 4 <= no_retry_sleep.call_args_list[1].args[0] <= 5

    @pytest.mark.parametrize(
        "failure,public_error",
        [
            (httpx.PoolTimeout, AvanzaTimeoutError),
            (httpx.LocalProtocolError, httpx.LocalProtocolError),
            (httpx.UnsupportedProtocol, httpx.UnsupportedProtocol),
        ],
    )
    async def test_nontransient_transport(
        self, method, failure, public_error, no_retry_sleep
    ):
        async with AvanzaClient() as client:
            client._client.request = AsyncMock(side_effect=failure("failure"))
            with pytest.raises(public_error):
                await getattr(client, method)("/test")
            assert client._client.request.await_count == 1
            no_retry_sleep.assert_not_awaited()

    async def test_server_exhaustion(self, method):
        async with AvanzaClient() as client:
            client._client.request = AsyncMock(
                return_value=httpx.Response(503, json={"message": "Unavailable"})
            )
            with pytest.raises(AvanzaAPIError) as exc:
                await getattr(client, method)("/test")
            assert type(exc.value) is AvanzaAPIError
            assert exc.value.status_code == 503
            assert exc.value.response == {"message": "Unavailable"}
            assert "will retry" not in str(exc.value)
            assert client._client.request.await_count == 3

    @pytest.mark.parametrize(
        "status,error",
        [
            (400, AvanzaAPIError),
            (401, AvanzaAuthError),
            (403, AvanzaAuthError),
            (404, AvanzaNotFoundError),
            (408, AvanzaAPIError),
            (429, AvanzaRateLimitError),
            (499, AvanzaAPIError),
        ],
    )
    @pytest.mark.parametrize(
        "body",
        [
            b'{"message":null}',
            b'{"message":123}',
            b'{"message":["bad"]}',
            b'{"message":{"bad":true}}',
            b"[]",
            b"null",
            b"not json",
            b"x" * 2000,
        ],
    )
    async def test_malformed_errors(self, method, status, error, body):
        async with AvanzaClient() as client:
            client._client.request = AsyncMock(
                return_value=httpx.Response(status, content=body)
            )
            with pytest.raises(error) as exc:
                await getattr(client, method)("/test")
            assert len(str(exc.value)) < 600
            assert client._client.request.await_count == 1

    @pytest.mark.parametrize(
        "header,expected",
        [
            ("60", 60),
            (" 0 ", 0),
            ("invalid", None),
            ("-1", None),
            ("1.5", None),
            ("", None),
            ("Wed, 99 Jan 2020 00:00:00 GMT", None),
            ("Wed, 01 Jan 2020 00:00:00 GMT", 0),
        ],
    )
    async def test_retry_after(self, method, header, expected):
        async with AvanzaClient() as client:
            client._client.request = AsyncMock(
                return_value=httpx.Response(
                    429, json={}, headers={"Retry-After": header}
                )
            )
            with pytest.raises(AvanzaRateLimitError) as exc:
                await getattr(client, method)("/test")
            assert exc.value.retry_after == expected
            assert "retry" in str(exc.value)
            assert client._client.request.await_count == 1

    async def test_retry_after_future_date(self, method):
        date = format_datetime(
            datetime.now(timezone.utc) + timedelta(seconds=60), usegmt=True
        )
        async with AvanzaClient() as client:
            client._client.request = AsyncMock(
                return_value=httpx.Response(429, headers={"Retry-After": date})
            )
            with pytest.raises(AvanzaRateLimitError) as exc:
                await getattr(client, method)("/test")
            assert 59 <= exc.value.retry_after <= 60

    @pytest.mark.parametrize(
        "body", [b"", b" ", b"null", b"123", b'"text"', b"false", b"invalid"]
    )
    async def test_invalid_json(self, method, body):
        async with AvanzaClient() as client:
            client._client.request = AsyncMock(
                return_value=httpx.Response(200, content=body)
            )
            with pytest.raises(AvanzaAPIError, match="JSON response"):
                await getattr(client, method)("/test")
            assert client._client.request.await_count == 1

    @pytest.mark.parametrize("during_backoff", [False, True])
    @pytest.mark.parametrize("cancel", [False, True])
    async def test_deadline_and_cancellation(
        self, method, during_backoff, cancel, no_retry_sleep
    ):
        entered = asyncio.Event()

        async def block(*args, **kwargs):
            entered.set()
            await asyncio.Future()

        async with AvanzaClient(request_timeout=30 if cancel else 0.01) as client:
            client._client.request = AsyncMock(
                side_effect=httpx.ReadTimeout("retry") if during_backoff else block
            )
            if during_backoff:
                no_retry_sleep.side_effect = block
            task = asyncio.create_task(getattr(client, method)("/test"))
            await entered.wait()
            if cancel:
                task.cancel()
            with pytest.raises(
                asyncio.CancelledError if cancel else AvanzaTimeoutError
            ):
                await task
            assert client._client.request.await_count == 1


@pytest.mark.parametrize(
    "value",
    [
        "",
        "../123",
        "1/2",
        "1?x=2",
        "-1",
        "1.0",
        " 123",
        "123 ",
        "\u0661",
        "\u00b2",
        True,
        None,
    ],
)
def test_invalid_order_book_id(value):
    with pytest.raises(ValueError, match="Order-book id"):
        PublicEndpoint.STOCK_INFO.format(id=value)
    with pytest.raises(ValueError, match="Order-book id"):
        AuthenticatedMarketEndpoint.TRADING_CRITICAL_MARKET_DATA.format(id=value)


@pytest.mark.parametrize("value", [123, "123", "00123", "0"])
def test_order_book_id_and_period(value):
    assert (
        PublicEndpoint.FUND_CHART.format(id=value, time_period="three_years")
        == f"/_api/fund-guide/chart/{value}/three_years"
    )
    assert PublicEndpoint.SEARCH.format() == PublicEndpoint.SEARCH.value


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan")])
def test_invalid_request_deadline(timeout):
    with pytest.raises(ValueError, match="request_timeout"):
        AvanzaClient(request_timeout=timeout)



@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/_api/search/filtered-search"),
        ("POST", "/_api/market-certificate-filter/"),
        ("POST", "/_api/market-warrant-filter/"),
        ("POST", "/_api/market-etf-filter/"),
        ("POST", "/_api/market-option-future-forward-list/matrix"),
        ("GET", "/_api/market-option-future-forward-list/filter-options"),
        ("GET", "/_api/market-guide/stock/4478"),
        ("GET", "/_api/market-guide/stock/4478/analysis"),
        ("GET", "/_api/market-guide/stock/4478/quote"),
        ("GET", "/_api/market-guide/stock/4478/orderdepth"),
        ("GET", "/_api/trading-critical/rest/marketdata/1528333"),
        ("GET", "/_api/price-chart/stock/4478"),
        ("GET", "/_api/price-chart/marketmaker/123"),
        ("GET", "/_api/fund-guide/guide/123"),
        ("GET", "/_api/fund-guide/chart/123/three_years"),
        ("GET", "/_api/market-guide/certificate/123"),
        ("GET", "/_api/market-guide/certificate/123/details"),
        ("GET", "/_api/market-guide/warrant/123"),
        ("GET", "/_api/market-guide/warrant/123/details"),
        ("GET", "/_api/market-etf/123"),
        ("GET", "/_api/market-guide/futureforward/123"),
        ("GET", "/_api/market-guide/option/123"),
        ("GET", "/_api/market-guide/number-of-owners/123"),
        ("GET", "/_api/market-guide/short-selling/123"),
    ],
)
def test_authenticated_public_market_allowlist(method, path):
    assert authenticated_public_request_allowed(method, path)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/_api/trading/rest/orders"),
        ("DELETE", "/_api/trading/rest/orders/123"),
        ("POST", "/_api/account-overview/overview/categorizedAccounts"),
        ("GET", "/_api/customer-offer/currentoffers/"),
        ("GET", "/_api/market-guide/forum/123"),
        ("GET", "/_api/superloan/creditinfo/credited"),
        ("GET", "/_api/market-guide/stock/123/unknown"),
        ("GET", "/_api/market-guide/certificate/123/../../account"),
    ],
)
def test_authenticated_public_market_allowlist_rejects_non_public_or_removed_paths(method, path):
    assert not authenticated_public_request_allowed(method, path)



def test_authenticated_public_market_family_normalizes_dynamic_ids():
    assert (
        authenticated_public_request_family(
            "GET", "/_api/trading-critical/rest/marketdata/1704709"
        )
        == "trading_critical_market_data"
    )
    assert (
        authenticated_public_request_family(
            "GET", "/_api/market-guide/warrant/1704709"
        )
        == "warrant_info"
    )
    assert (
        authenticated_public_request_family(
            "GET", "/_api/market-guide/warrant/1709700"
        )
        == "warrant_info"
    )
    assert (
        authenticated_public_request_family(
            "GET", "/_api/market-guide/warrant/1704709/details"
        )
        == "warrant_details"
    )
    assert (
        authenticated_public_request_family(
            "POST", "/_api/market-warrant-filter/"
        )
        == "warrant_filter"
    )
    assert authenticated_public_request_family(
        "POST", "/_api/trading/rest/orders"
    ) is None


@pytest.mark.parametrize(
    "path",
    [
        "/_api/market-stock-analysis/estimate/recommendation/5269",
        "/_api/market-stock-analysis/estimate/pricetarget/5269",
        "/_api/market-stock-analysis/estimate/history/5269",
        "/_api/market-stock-analysis/analysis/5269",
    ],
)
def test_analyst_estimate_paths_are_one_reviewed_get_family(path):
    assert authenticated_public_request_family("GET", path) == "analyst_estimates"
    assert authenticated_public_request_family("POST", path) is None


@pytest.mark.parametrize(
    "path",
    [
        "/_api/market-stock-analysis/estimate/other/5269",
        "/_api/market-stock-analysis/analysis/5269/sector",
        "/_api/market-stock-analysis/estimate/history/x",
    ],
)
def test_analyst_estimate_family_rejects_lookalike_paths(path):
    assert authenticated_public_request_family("GET", path) is None


@respx.mock
async def test_get_public_bypasses_authenticated_session_reuse():
    active = SessionMaterial((), "sentinel-token")
    provider_calls = 0

    def provider():
        nonlocal provider_calls
        provider_calls += 1
        return active

    path = PublicEndpoint.OPTION_INFO.format(id="123")
    route = respx.get(f"https://www.avanza.se{path}").mock(
        return_value=httpx.Response(200, json={"orderbookId": "123"})
    )
    client = AvanzaClient(session_provider=provider, max_retries=1)

    async with client:
        result = await client.get_public(path)

    assert result == {"orderbookId": "123"}
    assert route.call_count == 1
    assert provider_calls == 0
    assert "x-securitytoken" not in route.calls.last.request.headers


@respx.mock
async def test_post_public_bypasses_authenticated_session_reuse():
    active = SessionMaterial((), "sentinel-token")
    provider_calls = 0

    def provider():
        nonlocal provider_calls
        provider_calls += 1
        return active

    path = PublicEndpoint.FUTURE_FORWARD_MATRIX.value
    route = respx.post(f"https://www.avanza.se{path}").mock(
        return_value=httpx.Response(200, json={"matchedOptions": []})
    )
    client = AvanzaClient(session_provider=provider, max_retries=1)

    async with client:
        result = await client.post_public(path, json={"filter": {}})

    assert result == {"matchedOptions": []}
    assert route.call_count == 1
    assert provider_calls == 0
    assert "x-securitytoken" not in route.calls.last.request.headers


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"max_in_flight_requests": 0}, "max_in_flight_requests"),
        ({"max_in_flight_requests": True}, "max_in_flight_requests"),
        ({"min_request_interval": -0.1}, "min_request_interval"),
        ({"request_jitter": float("inf")}, "request_jitter"),
        ({"rate_limit_cooldown": -1.0}, "rate_limit_cooldown"),
    ],
)
def test_invalid_request_governor_configuration(kwargs, message):
    with pytest.raises(ValueError, match=message):
        AvanzaClient(**kwargs)


@pytest.mark.asyncio
async def test_request_governor_bounds_total_upstream_concurrency():
    active = 0
    peak = 0
    active_lock = asyncio.Lock()

    async def fake_send(*_args, **_kwargs):
        nonlocal active, peak
        async with active_lock:
            active += 1
            peak = max(peak, active)
        await asyncio.sleep(0.02)
        async with active_lock:
            active -= 1
        return httpx.Response(200, json={"ok": True}), False

    client = AvanzaClient(
        base_url="https://test.avanza.se",
        max_retries=1,
        max_in_flight_requests=2,
        min_request_interval=0,
        request_jitter=0,
    )

    async with client:
        client._send_request_unpaced = AsyncMock(side_effect=fake_send)
        results = await asyncio.gather(*(client.get("/test") for _ in range(6)))

    assert all(result == {"ok": True} for result in results)
    assert peak == 2


@pytest.mark.asyncio
async def test_request_governor_spaces_request_starts():
    starts = []

    async def fake_send(*_args, **_kwargs):
        starts.append(asyncio.get_running_loop().time())
        return httpx.Response(200, json={"ok": True}), False

    client = AvanzaClient(
        base_url="https://test.avanza.se",
        max_retries=1,
        max_in_flight_requests=4,
        min_request_interval=0.02,
        request_jitter=0,
    )

    async with client:
        client._send_request_unpaced = AsyncMock(side_effect=fake_send)
        await asyncio.gather(*(client.get("/test") for _ in range(3)))

    assert len(starts) == 3
    assert starts[1] - starts[0] >= 0.015
    assert starts[2] - starts[1] >= 0.015


@pytest.mark.asyncio
async def test_request_governor_honors_rate_limit_cooldown():
    starts = []

    async def fake_send(*_args, **_kwargs):
        starts.append(asyncio.get_running_loop().time())
        return httpx.Response(200, json={"ok": True}), False

    client = AvanzaClient(
        base_url="https://test.avanza.se",
        max_retries=1,
        min_request_interval=0,
        request_jitter=0,
    )

    async with client:
        client._send_request_unpaced = AsyncMock(side_effect=fake_send)
        loop = asyncio.get_running_loop()
        before = loop.time()
        client._note_rate_limit(0.03)
        await client.get("/test")

    assert starts[0] - before >= 0.025


@pytest.mark.asyncio
async def test_429_retry_after_extends_shared_cooldown():
    client = AvanzaClient(
        base_url="https://test.avanza.se",
        max_retries=1,
        min_request_interval=0,
        request_jitter=0,
    )

    async with client:
        client._client.request = AsyncMock(
            return_value=httpx.Response(
                429,
                json={"message": "Rate limited"},
                headers={"Retry-After": "2"},
            )
        )
        loop = asyncio.get_running_loop()
        with pytest.raises(AvanzaRateLimitError) as exc:
            await client.get("/test")
        remaining = client._rate_limit_until - loop.time()

    assert exc.value.retry_after == 2
    assert 1.8 <= remaining <= 2.0


@pytest.mark.asyncio
async def test_authenticated_market_data_batch_uses_one_delegate_call():
    paths = [
        "/_api/trading-critical/rest/marketdata/101",
        "/_api/trading-critical/rest/marketdata/102",
        "/_api/trading-critical/rest/marketdata/103",
    ]
    delegate = AsyncMock(
        return_value=[
            {"quote": {"buy": 10.0}},
            None,
            {"quote": {"buy": 30.0}},
        ]
    )
    client = AvanzaClient(
        authenticated_market_data_batch_delegate=delegate,
        max_retries=1,
    )

    async with client:
        result = await client.get_authenticated_market_data_batch(paths)

    assert result == [
        {"quote": {"buy": 10.0}},
        None,
        {"quote": {"buy": 30.0}},
    ]
    delegate.assert_awaited_once_with(paths)


@pytest.mark.asyncio
async def test_authenticated_market_data_batch_rejects_other_auth_paths():
    delegate = AsyncMock()
    client = AvanzaClient(
        authenticated_market_data_batch_delegate=delegate,
        max_retries=1,
    )

    async with client:
        with pytest.raises(AvanzaAuthError, match="trading-critical"):
            await client.get_authenticated_market_data_batch(
                ["/_api/market-guide/stock/4478/quote"]
            )

    delegate.assert_not_awaited()


@pytest.mark.asyncio
async def test_authenticated_market_data_batch_rejects_misaligned_result():
    delegate = AsyncMock(return_value=[{"quote": {"buy": 10.0}}])
    client = AvanzaClient(
        authenticated_market_data_batch_delegate=delegate,
        max_retries=1,
    )
    paths = [
        "/_api/trading-critical/rest/marketdata/101",
        "/_api/trading-critical/rest/marketdata/102",
    ]

    async with client:
        with pytest.raises(AvanzaAPIError, match="result count"):
            await client.get_authenticated_market_data_batch(paths)
