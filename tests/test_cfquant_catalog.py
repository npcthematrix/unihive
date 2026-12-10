"""CFQuant 静态目录: 结构自检与实体/spec 转换。"""
from __future__ import annotations

from collections import Counter

from unihive.core.cfquant_catalog import (
    BLOCKED_ACCOUNT_TYPE,
    BLOCKED_ADMIN_SCOPE,
    BLOCKED_TRADE_SCOPE,
    CATALOG,
    CATALOG_BY_ID,
    CATALOG_BY_TOOL,
    CATALOG_SOURCE_FILE,
    SCOPE_ADMIN,
    SCOPE_QUERY,
    SCOPE_TRADE,
    blocked_reason,
    tool_entity,
    tool_spec,
    validate_catalog,
    with_tool_entities,
)


def test_catalog_is_self_consistent():
    assert validate_catalog() == []
    # 56 = 系统 6 + 账户 1 + 行情 10 + 财务 2 + 信用 4 + 交易 5 + 期货期权 3
    #      + 算法单 6 + 订单计划 5 + 条件单 1 + 服务管理 13
    assert len(CATALOG) == 56
    assert len(CATALOG_BY_ID) == len(CATALOG)
    assert len(CATALOG_BY_TOOL) == len(CATALOG)


def test_scope_split_matches_documented_key_allowlist():
    """query 13 / trade 9 必须与 API_REFERENCE 的受限 Key 白名单一致。"""
    counts = Counter(entry.scope for entry in CATALOG)
    assert counts[SCOPE_QUERY] == 13
    assert counts[SCOPE_TRADE] == 9
    assert counts[SCOPE_ADMIN] == 34


def test_tool_names_are_prefixed_and_unique():
    names = [entry.tool_name for entry in CATALOG]
    assert len(set(names)) == len(names)
    assert all(name.startswith("cfquant_") for name in names)


def test_trade_scope_is_always_dangerous():
    for entry in CATALOG:
        if entry.scope == SCOPE_TRADE:
            assert entry.dangerous, entry.id


def test_blocked_reason_for_restricted_query_key():
    caps = dict(scoped_access=True, permissions=["query"], account_type="STOCK")
    allowed = {
        entry.id for entry in CATALOG if blocked_reason(entry, **caps) is None
    }
    # 13 个 query 接口里 credit_query 需要 CREDIT 绑定, 当前是 STOCK。
    assert allowed == {
        "health", "config", "account", "order_actions", "credit_actions",
        "market", "market_ex", "full_tick", "instrument", "sector",
        "trading_dates", "financial",
    }
    assert blocked_reason(CATALOG_BY_ID["order"], **caps) == BLOCKED_TRADE_SCOPE
    assert blocked_reason(CATALOG_BY_ID["version"], **caps) == BLOCKED_ADMIN_SCOPE
    assert (
        blocked_reason(CATALOG_BY_ID["credit_query"], **caps)
        == BLOCKED_ACCOUNT_TYPE
    )


def test_blocked_reason_trusts_admin_key_and_trade_permission():
    admin = dict(scoped_access=False, permissions=None, account_type=None)
    assert blocked_reason(CATALOG_BY_ID["management_stop"], **admin) is None

    trade_key = dict(
        scoped_access=True, permissions=["query", "trade"], account_type="STOCK"
    )
    assert blocked_reason(CATALOG_BY_ID["order"], **trade_key) is None
    # 账户类型仍要匹配
    assert (
        blocked_reason(CATALOG_BY_ID["future_order"], **trade_key)
        == BLOCKED_ACCOUNT_TYPE
    )


def test_blocked_reason_fails_open_when_probe_unknown():
    unknown = dict(scoped_access=None, permissions=None, account_type=None)
    assert blocked_reason(CATALOG_BY_ID["management_stop"], **unknown) is None
    assert blocked_reason(CATALOG_BY_ID["order"], **unknown) is None


def test_known_schemas_are_explicit_and_unknown_use_payload():
    account = CATALOG_BY_ID["account"]
    assert [p.name for p in account.params] == ["sections", "force"]
    assert all(p.placement == "query" for p in account.params)

    full_tick = CATALOG_BY_ID["full_tick"]
    assert [p.name for p in full_tick.params] == ["code_list"]
    assert full_tick.params[0].type == "array"
    assert full_tick.params[0].required is True

    for entry_id in ("market", "instrument", "sector", "financial"):
        entry = CATALOG_BY_ID[entry_id]
        assert entry.payload_passthrough is True
        assert [p.name for p in entry.params] == ["payload"]


def test_tool_spec_maps_to_catalog_id_without_cache():
    entry = CATALOG_BY_ID["full_tick"]
    spec = tool_spec(entry)
    assert spec["name"] == "cfquant_full_tick"
    assert spec["routing"] == "cfquant_full_tick"
    assert spec["upstream_tool_mapping"] == {"cfquant": "full_tick"}
    assert "cache_ttl_key" not in spec
    assert spec["data_source_type"] == "online"
    assert spec["dangerous"] is False


def test_tool_entity_shape_matches_store_input():
    entry = CATALOG_BY_ID["order"]
    entity = tool_entity(entry)
    assert entity["mapping"] == {"cfquant": "order"}
    assert entity["spec"]["upstream_tool_mapping"] == entity["mapping"]
    assert entity["source_file"] == CATALOG_SOURCE_FILE
    assert entity["publish_mode"] == "default"
    assert entity["cache_ttl_key"] is None
    assert entity["requires_env"] is None
    # 账号选择器绝不能进 spec 参数
    names = {p["name"] for p in entity["spec"]["params"]}
    assert "account_id" not in names
    assert "bridge_id" not in names


def test_with_tool_entities_appends_and_replaces():
    bundle = {
        "sections": {},
        "upstreams": [],
        "tools": [
            {
                "name": "cfquant_health",
                "routing": "cfquant_health",
                "description": "stale",
                "cache_ttl_key": None,
                "requires_env": None,
                "publish_mode": "hidden",
                "mapping": {"cfquant": "health"},
                "spec": {"name": "cfquant_health"},
                "source_file": CATALOG_SOURCE_FILE,
                "origin": "user",
            }
        ],
    }
    cand = with_tool_entities(
        bundle, [CATALOG_BY_ID["health"], CATALOG_BY_ID["account"]]
    )
    assert len(cand["tools"]) == 2
    assert bundle["tools"][0]["description"] == "stale"  # 原 bundle 不被改
    by_name = {row["name"]: row for row in cand["tools"]}
    assert by_name["cfquant_health"]["description"] != "stale"
    assert by_name["cfquant_health"]["publish_mode"] == "default"
    assert by_name["cfquant_account"]["mapping"] == {"cfquant": "account"}
