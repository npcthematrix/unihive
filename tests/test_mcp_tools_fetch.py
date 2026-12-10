"""原始 tools/list 拉取 (src/unihive/api/mcp_tools_fetch.py) 与客户端适配器。

全部走真实 httpx 路径 (MockTransport), 这样状态码 / 超时 / 每页 header 都是
真的经过 httpx 的, 而不是我们自己 stub 出来的。

控制台的 /api/mcp-browser/* 端点与页面已于 2026-11-26 下线, 本文件保留的
是仍然在用的通用能力: fuyao 等 "自身即 MCP server" 的上游靠
``list_tools_raw()`` 分页拉全量工具。
"""
import json

import httpx
import pytest

from src.unihive.api.fuyao_client import FuyaoClient, FuyaoConfig
from src.unihive.api.mcp_tools_fetch import (
    ERROR_HTTP,
    ERROR_JSONRPC,
    ERROR_MALFORMED,
    ERROR_NOT_INITIALIZED,
    ERROR_TIMEOUT,
    ERROR_TRANSPORT,
    TRUNCATED_CURSOR_LOOP,
    TRUNCATED_MAX_BYTES,
    TRUNCATED_MAX_TOOLS,
    TRUNCATED_PAGE_CAP,
    fetch_all_raw_tools,
)
from src.unihive.api.upstream_client import UpstreamStatus


# ---------------------------------------------------------------------------
# 脚手架
# ---------------------------------------------------------------------------


class _RaisingTransport(httpx.AsyncBaseTransport):
    """MockTransport 不好模拟超时, 用它把异常直接抛进 httpx 调用栈。"""

    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        raise self._exc


def _client(handler, **kwargs) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)


def _page(tools: list[dict], next_cursor=None) -> dict:
    result: dict = {"tools": tools}
    if next_cursor is not None:
        result["nextCursor"] = next_cursor
    return {"jsonrpc": "2.0", "id": 1, "result": result}


def _paged_handler(pages: list[dict], record: list | None = None):
    """按调用顺序依次返回 pages。

    游标是不透明的 (上游方决定它长什么样), 所以这里不拿它当索引 —— 只按顺序
    发页, 并检查被请求的游标是否真的是上一页给的那个 (见 cursor_mismatch)。
    """
    state: dict = {"n": 0, "cursor_mismatch": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if record is not None:
            record.append(request)
        body = json.loads(request.content.decode("utf-8"))
        cursor = body.get("params", {}).get("cursor")
        if state["n"] > 0:
            expected = pages[state["n"] - 1]["result"].get("nextCursor")
            if str(cursor) != str(expected):
                state["cursor_mismatch"] = True
        page = pages[min(state["n"], len(pages) - 1)]
        state["n"] += 1
        return httpx.Response(200, json=page)

    handler.state = state  # type: ignore[attr-defined]
    return handler


def _tool(name: str) -> dict:
    return {"name": name, "description": f"{name} 描述", "inputSchema": {"type": "object"}}


class _StubMcpConfig:
    """最小 MCP 上游配置 (测试用)。"""

    def __init__(self, name: str, base_url: str):
        self.name = name
        self.base_url = base_url


class _StubMcpClient:
    """最小 MCP 上游客户端, 只实现 fetch_all_raw_tools 依赖的契约。

    真实适配器已随该数据源下线删除, 但 fetch_all_raw_tools 是通用能力
    (fuyao 等上游共用), 这里用最小 stub 保住覆盖:
    ``list_tools_raw()`` 的存在即「这是 MCP server」的判据。
    httpx.AsyncClient 在调用期创建, 让 monkeypatch 注入的 MockTransport 生效。
    """

    def __init__(self, config: _StubMcpConfig):
        self.config = config
        self.name = config.name
        self._status = UpstreamStatus.UNKNOWN
        self._client: httpx.AsyncClient | None = None

    @property
    def status(self) -> UpstreamStatus:
        return self._status

    @property
    def is_available(self) -> bool:
        return self._status in (UpstreamStatus.HEALTHY, UpstreamStatus.DEGRADED)

    async def list_tools_raw(self, **kwargs):
        # 测试可直接注入 MockTransport 客户端; 未注入时现建一个, 让
        # monkeypatch 的 httpx.AsyncClient 生效。
        if self._client is not None:
            return await fetch_all_raw_tools(
                self._client, self.config.base_url, self.name, **kwargs
            )
        async with httpx.AsyncClient() as client:
            return await fetch_all_raw_tools(
                client, self.config.base_url, self.name, **kwargs
            )

    async def list_tools(self) -> list[dict]:
        result = await self.list_tools_raw()
        return result.tools if result.ok else []


def _three_pages() -> list[dict]:
    """上游分页实测形状: 32 / 32 / 23, 游标是 JSON 字符串。"""
    return [
        _page([_tool(f"vendor_t{i:02d}") for i in range(32)], next_cursor="32"),
        _page([_tool(f"vendor_t{i:02d}") for i in range(32, 64)], next_cursor="64"),
        _page([_tool(f"vendor_t{i:02d}") for i in range(64, 87)]),
    ]


async def _fetch(handler, **kwargs):
    async with _client(handler) as client:
        return await fetch_all_raw_tools(client, "http://up.test/mcp", "test-up", **kwargs)


# ---------------------------------------------------------------------------
# 分页
# ---------------------------------------------------------------------------


async def test_paginates_three_pages_to_87_tools():
    """核心回归: 旧 list_tools() 只返回首页 32 个。"""
    result = await _fetch(_paged_handler(_three_pages()))

    assert result.ok is True
    assert result.pages == 3
    assert len(result.tools) == 87
    assert result.truncated is False
    assert result.error is None


async def test_page_order_is_preserved():
    """分页拼接顺序必须是上游给的顺序, 不能倒插或去重。"""
    result = await _fetch(_paged_handler(_three_pages()))

    names = [t["name"] for t in result.tools]
    assert names == sorted(names)
    assert names[0] == "vendor_t00"
    assert names[-1] == "vendor_t86"
    assert len(set(names)) == 87


async def test_tools_are_passed_through_verbatim():
    """反归一化契约: 上游发什么就带回来什么, 一个键都不增删不改写。"""
    original = {
        "name": "vendor_market_login",
        "title": "登录行情",
        "description": "登录",
        "inputSchema": {"type": "object", "properties": {"a": {"type": "string"}}},
        "annotations": {"readOnlyHint": True, "destructiveHint": False},
        "_meta": {"vendor": {"nested": [1, 2, 3]}},
        "totallyUnknownKey": {"deep": True},
    }
    result = await _fetch(_paged_handler([_page([original])]))

    # 逐字段相等, 含嵌套的 _meta 与未知键。数据过了一趟 JSON, 所以这里断言的是
    # "无损往返", 不是对象同一性。
    assert result.tools == [original]
    assert result.tools[0]["_meta"] == {"vendor": {"nested": [1, 2, 3]}}
    assert result.tools[0]["totallyUnknownKey"] == {"deep": True}
    assert set(result.tools[0]) == set(original)


async def test_single_page_without_cursor():
    """fuyao 形状: 无 nextCursor, 一页到底。"""
    result = await _fetch(
        _paged_handler([{"jsonrpc": "2.0", "id": 1, "result": {"tools": [_tool("a"), _tool("b")]}}])
    )

    assert result.ok is True
    assert result.pages == 1
    assert len(result.tools) == 2
    assert result.truncated is False


async def test_int_cursor_is_accepted():
    """规范没规定 nextCursor 类型, int 也得收 (收进来会归一成字符串发回去)。"""
    record: list[httpx.Request] = []
    pages = [_page([_tool("a")], next_cursor=1), _page([_tool("b")])]

    result = await _fetch(_paged_handler(pages, record=record))

    assert result.pages == 2
    assert [t["name"] for t in result.tools] == ["a", "b"]
    second = json.loads(record[1].content.decode("utf-8"))
    assert second["params"] == {"cursor": "1"}


async def test_blank_cursor_ends_pagination():
    """空串/空白串等同于 "没有下一页", 不能当成一个会循环的游标。"""
    result = await _fetch(_paged_handler([_page([_tool("a")], next_cursor="   ")]))

    assert result.pages == 1
    assert result.truncated is False


async def test_empty_tools_is_success_not_failure():
    """最重要的回归项: 上游合法地没工具 = ok=True, 与 "上游炸了" 必须可分。"""
    result = await _fetch(_paged_handler([_page([])]))

    assert result.ok is True
    assert result.tools == []
    assert result.pages == 1
    assert result.error is None
    assert result.error_kind is None


async def test_cursor_loop_stops_and_is_truncated_not_error():
    """游标不动会无限循环; 必须停下来, 且带回已经拿到的数据。"""
    pages: list[dict] = [
        _page([_tool("a")], next_cursor="same"),
        _page([_tool("b")], next_cursor="same"),
    ]
    result = await _fetch(_paged_handler(pages))

    assert result.ok is True
    assert result.truncated is True
    assert result.truncated_reason == TRUNCATED_CURSOR_LOOP
    assert [t["name"] for t in result.tools] == ["a", "b"]


async def test_page_cap_truncates_with_partial_data():
    pages = [_page([_tool(f"t{i}")], next_cursor=str(i + 1)) for i in range(10)]
    result = await _fetch(_paged_handler(pages), page_cap=3)

    assert result.ok is True
    assert result.truncated is True
    assert result.truncated_reason == TRUNCATED_PAGE_CAP
    assert result.pages == 3
    assert len(result.tools) == 3


async def test_max_tools_truncates():
    pages = [_page([_tool(f"t{i}")], next_cursor=str(i + 1)) for i in range(10)]
    result = await _fetch(_paged_handler(pages), max_tools=2)

    assert result.truncated_reason == TRUNCATED_MAX_TOOLS
    assert result.ok is True


async def test_max_bytes_truncates():
    big = {"name": "big", "description": "x" * 4000}
    pages = [_page([big], next_cursor=str(i + 1)) for i in range(10)]
    result = await _fetch(_paged_handler(pages), max_bytes=5000)

    assert result.truncated_reason == TRUNCATED_MAX_BYTES
    assert result.ok is True


async def test_last_page_is_not_reported_as_truncated():
    """页数正好等于上限但上游已经自然结束 —— 不是截断。"""
    pages = [_page([_tool("a")], next_cursor="1"), _page([_tool("b")])]
    result = await _fetch(_paged_handler(pages), page_cap=2)

    assert result.pages == 2
    assert result.truncated is False


# ---------------------------------------------------------------------------
# 错误分类
# ---------------------------------------------------------------------------


async def test_none_client_is_not_initialized():
    result = await fetch_all_raw_tools(None, "http://up.test/mcp", "test-up")

    assert result.ok is False
    assert result.error_kind == ERROR_NOT_INITIALIZED
    assert result.tools == []


async def test_http_error_status():
    handler = lambda request: httpx.Response(500, text="upstream exploded")  # noqa: E731
    result = await _fetch(handler)

    assert result.ok is False
    assert result.error_kind == ERROR_HTTP
    assert "500" in result.error
    assert "upstream exploded" in result.error


async def test_jsonrpc_error():
    handler = lambda request: httpx.Response(  # noqa: E731
        200, json={"jsonrpc": "2.0", "id": 1, "error": {"code": -32601, "message": "no such method"}}
    )
    result = await _fetch(handler)

    assert result.ok is False
    assert result.error_kind == ERROR_JSONRPC
    assert "no such method" in result.error


@pytest.mark.parametrize(
    "payload",
    [
        {"jsonrpc": "2.0", "id": 1},  # 没有 result
        {"jsonrpc": "2.0", "id": 1, "result": "nope"},  # result 不是 dict
        {"jsonrpc": "2.0", "id": 1, "result": {"tools": "nope"}},  # tools 不是 list
        [1, 2, 3],  # 顶层不是 dict
    ],
)
async def test_malformed_result(payload):
    result = await _fetch(lambda request: httpx.Response(200, json=payload))

    assert result.ok is False
    assert result.error_kind == ERROR_MALFORMED


async def test_non_json_body():
    result = await _fetch(lambda request: httpx.Response(200, text="<html>oops</html>"))

    assert result.ok is False
    assert result.error_kind == ERROR_MALFORMED


async def test_timeout_is_classified_separately_from_transport():
    async with httpx.AsyncClient(transport=_RaisingTransport(httpx.ReadTimeout("too slow"))) as c:
        result = await fetch_all_raw_tools(c, "http://up.test/mcp", "test-up")

    assert result.ok is False
    assert result.error_kind == ERROR_TIMEOUT


async def test_connect_error_is_transport():
    async with httpx.AsyncClient(transport=_RaisingTransport(httpx.ConnectError("refused"))) as c:
        result = await fetch_all_raw_tools(c, "http://up.test/mcp", "test-up")

    assert result.ok is False
    assert result.error_kind == ERROR_TRANSPORT


# ---------------------------------------------------------------------------
# headers
# ---------------------------------------------------------------------------


async def test_api_key_header_is_sent_on_every_page():
    """提升到循环外就会让第 2 页起丢掉 X-api-key —— 分页化最容易犯的错。"""
    record: list[httpx.Request] = []
    await _fetch(_paged_handler(_three_pages(), record=record), headers={"X-api-key": "secret"})

    assert len(record) == 3
    assert all(r.headers.get("X-api-key") == "secret" for r in record)


async def test_cursor_is_sent_as_jsonrpc_param():
    record: list[httpx.Request] = []
    await _fetch(_paged_handler(_three_pages(), record=record))

    bodies = [json.loads(r.content.decode("utf-8")) for r in record]
    assert [b["method"] for b in bodies] == ["tools/list"] * 3
    assert bodies[0]["params"] == {}
    assert bodies[1]["params"] == {"cursor": "32"}
    assert bodies[2]["params"] == {"cursor": "64"}


# ---------------------------------------------------------------------------
# 两个客户端的适配器
# ---------------------------------------------------------------------------


async def test_fuyao_adapter_sends_api_key_and_paginates():
    record: list[httpx.Request] = []
    client = FuyaoClient(FuyaoConfig(name="fuyao_meta", base_url="http://fy.test/mcp", api_key="k"))
    client._client = _client(_paged_handler(_three_pages(), record=record))

    result = await client.list_tools_raw()

    assert len(result.tools) == 87
    assert all(r.headers.get("X-api-key") == "k" for r in record)


async def test_mcp_adapter_returns_all_87():
    record: list[httpx.Request] = []
    client = _StubMcpClient(_StubMcpConfig(name="vendor-gateway", base_url="http://ths.test/mcp"))
    client._client = _client(_paged_handler(_three_pages(), record=record))

    result = await client.list_tools_raw()

    assert result.ok is True
    assert result.pages == 3
    assert len(result.tools) == 87
    assert all(r.headers.get("X-api-key") is None for r in record)


# ---------------------------------------------------------------------------
# list_tools() 委托 (cleanup step: 契约保持, 不再丢 nextCursor)
# ---------------------------------------------------------------------------


async def test_stub_list_tools_returns_all_87():
    """旧实现静默返回首页 32 个; 委托后必须返回全量。"""
    client = _StubMcpClient(_StubMcpConfig(name="vendor", base_url="http://ths.test/mcp"))
    client._client = _client(_paged_handler(_three_pages()))

    tools = await client.list_tools()

    assert len(tools) == 87
    assert tools[0]["name"] == "vendor_t00"


async def test_fuyao_list_tools_returns_all():
    client = FuyaoClient(FuyaoConfig(name="fy", base_url="http://fy.test/mcp", api_key="k"))
    client._client = _client(_paged_handler(_three_pages()))

    tools = await client.list_tools()

    assert len(tools) == 87


async def test_list_tools_keeps_error_contract():
    """契约不变: ok=False → 记 error + 返回 [], 不抛异常。"""
    client = _StubMcpClient(_StubMcpConfig(name="vendor", base_url="http://ths.test/mcp"))
    client._client = httpx.AsyncClient(transport=_RaisingTransport(httpx.ConnectError("refused")))

    tools = await client.list_tools()

    assert tools == []
