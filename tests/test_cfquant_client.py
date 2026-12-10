"""CfquantClient: 请求构造、账号选择器注入与错误映射 (httpx.MockTransport)。"""
from __future__ import annotations

import json

import httpx
import pytest

from unihive.api.cfquant_client import CfquantClient, CfquantConfig
from unihive.api.upstream_client import UpstreamStatus


def _health(request: httpx.Request) -> httpx.Response | None:
    if request.url.path == "/api/health":
        return httpx.Response(200, json={"ok": True, "data": {"status": "ok"}})
    return None


def _client(handler, **cfg) -> CfquantClient:
    return CfquantClient(
        CfquantConfig(**cfg), transport=httpx.MockTransport(handler)
    )


@pytest.mark.asyncio
async def test_start_probe_sets_healthy_and_sends_api_key():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["key"] = request.headers.get("x-api-key")
        return httpx.Response(200, json={"ok": True, "data": {"status": "ok"}})

    client = _client(handler, api_key="k")
    assert await client.start() is True
    assert client.status is UpstreamStatus.HEALTHY
    assert seen == {"path": "/api/health", "key": "k"}
    await client.stop()
    assert client.status is UpstreamStatus.UNAVAILABLE


@pytest.mark.asyncio
async def test_start_probe_failure_marks_unavailable():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    client = _client(handler)
    assert await client.start() is False
    assert client.status is UpstreamStatus.UNAVAILABLE


@pytest.mark.asyncio
async def test_account_get_injects_selectors_into_query():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        resp = _health(request)
        if resp is not None:
            return resp
        seen["params"] = dict(request.url.params)
        return httpx.Response(200, json={"ok": True, "data": {"asset": 1}})

    client = _client(
        handler,
        account_id="ACC",
        account_type="STOCK",
        bridge_id="BR",
    )
    await client.start()
    result = await client.call_tool("account", {"sections": "asset"})
    assert result.success is True
    assert result.data == {"asset": 1}
    assert seen["params"] == {
        "sections": "asset",
        "account_id": "ACC",
        "account_type": "STOCK",
        "bridge_id": "BR",
    }


@pytest.mark.asyncio
async def test_full_tick_post_merges_selectors_and_code_list():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        resp = _health(request)
        if resp is not None:
            return resp
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"ok": True, "data": []})

    client = _client(
        handler,
        account_id="ACC",
        account_type="STOCK",
        bridge_id="BR",
    )
    await client.start()
    result = await client.call_tool(
        "full_tick", {"code_list": ["000001.SZ"]}
    )
    assert result.success is True
    assert seen["body"] == {
        "code_list": ["000001.SZ"],
        "account_id": "ACC",
        "account_type": "STOCK",
        "bridge_id": "BR",
    }


@pytest.mark.asyncio
async def test_payload_cannot_spoof_account_selectors():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        resp = _health(request)
        if resp is not None:
            return resp
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"ok": True, "data": {}})

    client = _client(
        handler,
        account_id="ACC",
        account_type="STOCK",
        bridge_id="BR",
    )
    await client.start()
    await client.call_tool(
        "cancel", {"payload": {"account_id": "EVIL", "order_id": "1"}}
    )
    assert seen["body"]["account_id"] == "ACC"
    assert seen["body"]["order_id"] == "1"


@pytest.mark.asyncio
async def test_missing_account_binding_fails_fast():
    def handler(request: httpx.Request) -> httpx.Response:
        return _health(request) or httpx.Response(200, json={"ok": True})

    client = _client(handler)
    await client.start()
    result = await client.call_tool("account", {})
    assert result.success is False
    assert result.error_detail["error_type"] == "invalid_request"
    assert "account_id" in (result.error or "")


@pytest.mark.asyncio
async def test_unknown_catalog_id_is_invalid_request():
    def handler(request: httpx.Request) -> httpx.Response:
        return _health(request) or httpx.Response(200, json={"ok": True})

    client = _client(handler)
    await client.start()
    result = await client.call_tool("nope", {})
    assert result.success is False
    assert result.error_kind == "invalid_request"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (401, "invalid_request"),
        (403, "invalid_request"),
        (429, "rate_limited"),
        (500, "upstream_unavailable"),
        (503, "upstream_unavailable"),
        (400, "invalid_request"),
    ],
)
async def test_http_status_error_mapping(status, expected):
    def handler(request: httpx.Request) -> httpx.Response:
        resp = _health(request)
        if resp is not None:
            return resp
        return httpx.Response(status, json={"ok": False, "error": "x"})

    client = _client(
        handler, account_id="A", account_type="STOCK", bridge_id="B"
    )
    await client.start()
    result = await client.call_tool("account", {})
    assert result.success is False
    assert result.error_kind == expected


@pytest.mark.asyncio
async def test_ok_false_envelope_is_failure():
    def handler(request: httpx.Request) -> httpx.Response:
        resp = _health(request)
        if resp is not None:
            return resp
        return httpx.Response(
            200, json={"ok": False, "error": "bad params", "code": 400}
        )

    client = _client(
        handler, account_id="A", account_type="STOCK", bridge_id="B"
    )
    await client.start()
    result = await client.call_tool("account", {})
    assert result.success is False
    assert "bad params" in (result.error or "")
    assert result.error_kind == "invalid_request"


@pytest.mark.asyncio
async def test_timeout_maps_to_retryable_timeout():
    def handler(request: httpx.Request) -> httpx.Response:
        resp = _health(request)
        if resp is not None:
            return resp
        raise httpx.ReadTimeout("slow", request=request)

    client = _client(
        handler, account_id="A", account_type="STOCK", bridge_id="B"
    )
    await client.start()
    result = await client.call_tool("account", {})
    assert result.success is False
    assert result.error_kind == "timeout"
    assert result.error_detail["recoverable"] is True


@pytest.mark.asyncio
async def test_payload_must_be_object():
    def handler(request: httpx.Request) -> httpx.Response:
        return _health(request) or httpx.Response(200, json={"ok": True})

    client = _client(handler)
    await client.start()
    result = await client.call_tool("market", {"payload": "not-an-object"})
    assert result.success is False
    assert result.error_kind == "invalid_request"
