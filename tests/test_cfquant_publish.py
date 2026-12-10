"""CfquantMixin.publish_cfquant_tools: 创建/发布、冲突、危险门与回滚。"""
from __future__ import annotations

import asyncio
import copy

import pytest

from unihive.core.entity_edit import (
    DangerousConfirmationRequired,
    ToolNameConflict,
)
from unihive.gateway_server import GatewayServer
from unihive.storage.config_store import ConfigStore, RevisionConflict
from unihive.utils import console_api as ca

VERSION = "c" * 64


class FakeCfquantClient:
    """只实现能力探测; is_available 让目录接口也能用同一份替身。"""

    def __init__(self, caps: dict | None):
        self._caps = caps
        self.is_available = True

    async def capabilities(self):
        return self._caps


@pytest.fixture(autouse=True)
def _isolate_upstream_registry(monkeypatch):
    """上游注册表是模块级全局, 用例之间必须隔离。"""
    monkeypatch.setattr(ca, "_upstream_registry", {})


def _bundle(*, upstream_enabled: bool = True, extra_tools=None) -> dict:
    return {
        "sections": {},
        "upstreams": [
            {
                "name": "cfquant",
                "type": "cfquant",
                "enabled": upstream_enabled,
                "config": {"base_url": "http://127.0.0.1:8765"},
            }
        ],
        "tools": list(extra_tools or []),
    }


class FakeProvider:
    """最小 FastMCP 替身: tool() 装饰器登记, remove_tool 幂等。"""

    def __init__(self) -> None:
        self.tools: dict[str, object] = {}

    def tool(self, **kwargs):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator

    def remove_tool(self, name: str) -> None:
        self.tools.pop(name)  # 缺失时 KeyError, 与真实 provider 一致


class FakeMCP:
    def __init__(self) -> None:
        self.local_provider = FakeProvider()

    def tool(self, **kwargs):
        return self.local_provider.tool(**kwargs)


def _server(store: ConfigStore) -> GatewayServer:
    server = GatewayServer.__new__(GatewayServer)
    server.config_store = store
    server.mcp = FakeMCP()
    server.tool_specs = [
        {"name": "seed_tool", "routing": "seed_tool", "params": []}
    ]
    server.config = {
        "upstreams": {"cfquant": {"enabled": True, "type": "cfquant"}},
        "upstream_tool_mapping": {},
        "disable_dangerous": False,
    }
    server._published_tools = set()
    server._db_hidden_tools = set()
    server._upstream_toggle_lock = asyncio.Lock()
    server.router = None
    server.config_path = None
    server._strict_env = False
    return server


@pytest.fixture
async def store(tmp_path):
    s = ConfigStore(tmp_path / "config.db")
    await s.initialize()
    yield s
    await s.close()


async def _seeded(tmp_path, **kwargs) -> tuple[GatewayServer, ConfigStore]:
    store = ConfigStore(tmp_path / "config.db")
    await store.initialize()
    await store.seed_from_bundle(VERSION, _bundle(**kwargs))
    return _server(store), store


async def test_publish_creates_rows_and_registers_tools(tmp_path):
    server, store = await _seeded(tmp_path)
    result = await server.publish_cfquant_tools(["health", "account"])

    assert result["published"] == ["cfquant_account", "cfquant_health"]
    assert result["configured"] == ["cfquant_account", "cfquant_health"]
    assert result["skipped"] == []
    assert result["revision"] == 1
    assert set(server.mcp.local_provider.tools) == {
        "cfquant_account",
        "cfquant_health",
    }
    assert server._published_tools == {"cfquant_account", "cfquant_health"}

    rows = {row["name"]: row for row in (await store.load_bundle())["tools"]}
    assert rows["cfquant_health"]["mapping"] == {"cfquant": "health"}
    assert rows["cfquant_health"]["source_file"] == "cfquant_catalog"
    assert rows["cfquant_health"]["origin"] == "user"
    assert rows["cfquant_health"]["spec"]["dangerous"] is False
    await store.close()


async def test_republish_is_idempotent_and_restores_hidden(tmp_path):
    server, store = await _seeded(tmp_path)
    await server.publish_cfquant_tools(["health"])

    # 模拟用户手动下架
    await store.update_tool("cfquant_health", {"publish_mode": "hidden"})
    hidden = await store.get_tool("cfquant_health")
    assert hidden["publish_mode"] == "hidden"

    before = await store.revision()
    result = await server.publish_cfquant_tools(["health"])
    assert result["published"] == ["cfquant_health"]
    assert result["changed"] is True
    assert await store.revision() == before + 1
    restored = await store.get_tool("cfquant_health")
    assert restored["publish_mode"] == "default"

    # 再次原样发布: 无净变化
    again = await server.publish_cfquant_tools(["health"])
    assert again["changed"] is False
    await store.close()


async def test_dangerous_requires_confirmation(tmp_path):
    server, store = await _seeded(tmp_path)
    with pytest.raises(DangerousConfirmationRequired):
        await server.publish_cfquant_tools(["order"])
    assert server.mcp.local_provider.tools == {}

    result = await server.publish_cfquant_tools(
        ["order"], confirm_dangerous=True
    )
    assert result["published"] == ["cfquant_order"]
    await store.close()


async def test_name_conflict_with_other_source(tmp_path):
    conflict_row = {
        "name": "cfquant_health",
        "routing": "cfquant_health",
        "description": "someone else",
        "cache_ttl_key": None,
        "requires_env": None,
        "publish_mode": "default",
        "mapping": {"cfquant": "health"},
        "spec": {"name": "cfquant_health", "routing": "cfquant_health", "params": []},
        "source_file": "tools_other.yaml",
        "origin": "builtin",
    }
    server, store = await _seeded(tmp_path, extra_tools=[conflict_row])
    with pytest.raises(ToolNameConflict) as exc:
        await server.publish_cfquant_tools(["health"])
    assert exc.value.conflicts == ["cfquant_health"]
    await store.close()


async def test_disabled_upstream_persists_but_does_not_publish(tmp_path):
    server, store = await _seeded(tmp_path, upstream_enabled=False)
    result = await server.publish_cfquant_tools(["health"])

    assert result["published"] == []
    assert result["configured"] == ["cfquant_health"]
    assert result["upstream_enabled"] is False
    assert result["skipped"] == [
        {"name": "cfquant_health", "reason": "upstream_disabled"}
    ]
    assert server.mcp.local_provider.tools == {}
    rows = {row["name"]: row for row in (await store.load_bundle())["tools"]}
    assert "cfquant_health" in rows
    await store.close()


async def test_blocked_entries_are_rejected_for_query_only_key(tmp_path):
    """受限 Key 只有 query: 交易类条目在落库前就被拒绝。"""
    server, store = await _seeded(tmp_path)
    ca.set_upstream_registry(
        {
            "cfquant": FakeCfquantClient(
                {"scoped_access": True, "permissions": ["query"]}
            )
        }
    )
    with pytest.raises(ValueError, match="trade_scope"):
        await server.publish_cfquant_tools(["order"], confirm_dangerous=True)
    # 管理接口同 Key 也不可发布
    with pytest.raises(ValueError, match="admin_scope"):
        await server.publish_cfquant_tools(["version"])
    # 什么都没写进库
    assert (await store.load_bundle())["tools"] == []
    assert server.mcp.local_provider.tools == {}
    await store.close()


async def test_account_type_mismatch_is_rejected(tmp_path):
    server, store = await _seeded(tmp_path)
    server.config["upstreams"]["cfquant"]["account_type"] = "STOCK"
    ca.set_upstream_registry(
        {
            "cfquant": FakeCfquantClient(
                {"scoped_access": True, "permissions": ["query"]}
            )
        }
    )
    with pytest.raises(ValueError, match="account_type_mismatch"):
        await server.publish_cfquant_tools(["credit_query"])
    assert (await store.load_bundle())["tools"] == []
    await store.close()


async def test_trade_scope_allows_order_when_key_has_permission(tmp_path):
    server, store = await _seeded(tmp_path)
    server.config["upstreams"]["cfquant"]["account_type"] = "STOCK"
    ca.set_upstream_registry(
        {
            "cfquant": FakeCfquantClient(
                {"scoped_access": True, "permissions": ["query", "trade"]}
            )
        }
    )
    result = await server.publish_cfquant_tools(
        ["order"], confirm_dangerous=True
    )
    assert result["published"] == ["cfquant_order"]
    await store.close()


async def test_missing_upstream_is_rejected(tmp_path):
    store = ConfigStore(tmp_path / "config.db")
    await store.initialize()
    await store.seed_from_bundle(
        VERSION,
        {
            "sections": {},
            "upstreams": [],
            "tools": [],
        },
    )
    server = _server(store)
    with pytest.raises(ValueError, match="cfquant upstream is not configured"):
        await server.publish_cfquant_tools(["health"])
    await store.close()


async def test_store_failure_rolls_back_runtime_and_provider(
    tmp_path, monkeypatch
):
    server, store = await _seeded(tmp_path)
    old_config = copy.deepcopy(server.config)
    old_specs = list(server.tool_specs)

    async def fail(*args, **kwargs):
        raise RevisionConflict(0, 1)

    monkeypatch.setattr(store, "upsert_tools", fail)
    with pytest.raises(RevisionConflict):
        await server.publish_cfquant_tools(["health", "account"])

    assert server.mcp.local_provider.tools == {}
    assert server._published_tools == set()
    assert server.config == old_config
    assert server.tool_specs == old_specs
    assert await store.get_tool("cfquant_health") is None
    await store.close()
