"""CFQuant 本地 REST 服务的 API 目录 (静态, 代码即事实源)。

CFQuant 没有 MCP 端点, 也没有 OpenAPI 文档, 因此可发布为 MCP 工具的
端点清单必须在这里静态维护。控制台「CFQuant 工具」标签页读取本目录,
勾选后由 ``GatewayServer.publish_cfquant_tools`` 落库并热注册。

来源: ``/docs/API_REFERENCE.md`` 与 ``/docs/AI_MCP_TRADING.md`` (8765 本地文档)。
CFQuant 的受限 API Key 按 **精确白名单** 授权, 不是前缀放行:

- ``query``: /api/health、/api/config、/api/account、/api/order/actions、
  /api/credit/actions 以及 /api/data/{full-tick,market,market-ex,instrument,
  sector,trading-dates,financial} 与 /api/credit/query;
- ``trade``: 普通/信用/期货/期货期权/股票期权的下单、批量下单、异步下单与 /api/cancel;
- 受限 Key 明确不开放: 算法单、条件单、订单计划、订阅、WebSocket、数据下载
  以及配置与生命周期管理 (文档原文)。

因此每个条目带 ``scope`` 与 ``account_type`` 两个属性, 由
:func:`blocked_reason` 结合「当前 Key 的权限」和「上游绑定的账户类型」算出
是否可发布 —— 目录负责"有哪些接口", 可用性负责"这台机器上哪些能用"。

设计约束:

- ``mapping`` / ``spec.upstream_tool_mapping`` 都写 ``{"cfquant": entry.id}``,
  路由器据此把网关工具名映射到目录条目; 客户端再用 ``id`` 查回方法/路径。
- 账号选择器 (account_id / account_type / bridge_id) 不进工具参数, 由
  ``CfquantClient`` 从上游配置注入, 避免调用方伪造其他账号。
- 请求体结构未知的端点只暴露一个 ``payload`` 对象做透传, 不臆造字段名;
  已知结构的端点 (full-tick / account / order) 给显式参数。
- 目录工具一律不缓存 (``cache_ttl_key=None``)。
"""
from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field
from typing import Any, Iterable

#: 目录工具来源标记。控制台与发布逻辑用它区分「CFQuant 目录创建的行」
#: 与用户/出厂工具, 避免同名覆盖别人的工具。
CATALOG_SOURCE_FILE = "cfquant_catalog"

#: 上游名固定为 cfquant; 上游实体名不同则目录不可发布。
UPSTREAM_NAME = "cfquant"

#: 权限域。``query`` / ``trade`` 是受限 Key 可授权的两档; ``admin`` 只能由
#: 管理员 Key 调用, 文档明确禁止把它交给 AI 客户端。
SCOPE_QUERY = "query"
SCOPE_TRADE = "trade"
SCOPE_ADMIN = "admin"
SCOPES = (SCOPE_QUERY, SCOPE_TRADE, SCOPE_ADMIN)

#: 接口要求的账户类型; None 表示与绑定类型无关。
ACCOUNT_TYPES = ("STOCK", "CREDIT", "FUTURES", "FUTURE_OPTION", "STOCK_OPTION")

#: 不可发布原因 (前端据此给出行内文案)。
BLOCKED_ADMIN_SCOPE = "admin_scope"
BLOCKED_QUERY_SCOPE = "query_scope"
BLOCKED_TRADE_SCOPE = "trade_scope"
BLOCKED_ACCOUNT_TYPE = "account_type_mismatch"

_TOOL_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")


@dataclass(frozen=True)
class CatalogParam:
    """一个 MCP 工具参数 (同时描述 REST 侧放置位置)。"""

    name: str
    type: str = "str"
    required: bool = False
    description: str = ""
    #: "query" → URL 查询参数; "body" → JSON 请求体字段。
    placement: str = "body"
    enum: tuple[str, ...] = ()


@dataclass(frozen=True)
class CatalogEntry:
    """一个 CFQuant 端点 (是否可发布由 :func:`blocked_reason` 决定)。"""

    id: str
    tool_name: str
    method: str
    path: str
    description: str
    group: str
    #: query / trade / admin, 对应 CFQuant 受限 Key 的授权域。
    scope: str = SCOPE_QUERY
    account_scoped: bool = False
    #: 接口要求的账户类型 (None = 任意类型)。
    account_type: str | None = None
    dangerous: bool = False
    #: True 时接受一个 ``payload`` 对象原样合并进请求体。
    payload_passthrough: bool = False
    params: tuple[CatalogParam, ...] = field(default_factory=tuple)


_PAYLOAD_PARAM = CatalogParam(
    name="payload",
    type="object",
    required=False,
    description=(
        "请求体 JSON 对象, 字段与 CFQuant API 参考一致。"
        "本网关不校验其内部结构, 由 CFQuant 服务端校验。"
    ),
    placement="body",
)


def _e(*args: Any, **kwargs: Any) -> CatalogEntry:
    return CatalogEntry(*args, **kwargs)


def _p(
    entry_id: str,
    tool_name: str,
    method: str,
    path: str,
    description: str,
    group: str,
    *,
    scope: str = SCOPE_QUERY,
    account_scoped: bool = False,
    account_type: str | None = None,
    dangerous: bool = False,
    payload: bool = True,
    params: tuple[CatalogParam, ...] = (),
) -> CatalogEntry:
    """透传型条目的简写 (绝大多数端点都是 payload 透传)。"""
    if payload and not params:
        params = (_PAYLOAD_PARAM,)
    return CatalogEntry(
        id=entry_id,
        tool_name=tool_name,
        method=method,
        path=path,
        description=description,
        group=group,
        scope=scope,
        account_scoped=account_scoped,
        account_type=account_type,
        dangerous=dangerous,
        payload_passthrough=payload,
        params=params,
    )


CATALOG: tuple[CatalogEntry, ...] = (
    # ---------------- 系统 ----------------
    _e(
        "health", "cfquant_health", "GET", "/api/health",
        "读取 CFQuant 服务健康状态。注意: 仅代表 Web 服务在线, 不代表 QMT "
        "或券商桥接就绪; 需要结合 cfquant_account / 行情查询判断链路可用。",
        "系统",
    ),
    _e(
        "config", "cfquant_config", "GET", "/api/config",
        "读取 CFQuant 当前运行配置、绑定账号、当前 Key 的权限与限流。受限 "
        "Key 只返回已授权绑定的基本字段。",
        "系统",
    ),
    _e(
        "version", "cfquant_version", "GET", "/api/version",
        "读取 CFQuant 版本信息 (核心版本、Web 版本、构建号、可选远程版本检查)。"
        "需要管理员 Key, 受限 Key 调用会 403。",
        "系统", scope=SCOPE_ADMIN,
    ),
    _e(
        "server_access", "cfquant_server_access", "GET", "/api/server-access",
        "读取 CFQuant 监听地址、远程访问开关与认证状态。需要管理员 Key。",
        "系统", scope=SCOPE_ADMIN,
    ),
    _e(
        "transport", "cfquant_transport", "GET", "/api/transport",
        "读取 CFQuant 传输层状态 (ctypes / socket 模式与通道概要)。"
        "需要管理员 Key。",
        "系统", scope=SCOPE_ADMIN,
    ),
    _e(
        "pipe_hub", "cfquant_pipe_hub", "GET", "/api/pipe-hub",
        "读取 CFQuant PipeHub 运行状态: 进程、队列、QMT 通道与连接健康度。"
        "需要管理员 Key。",
        "系统", scope=SCOPE_ADMIN,
    ),
    # ---------------- 账户 ----------------
    _e(
        "account", "cfquant_account", "GET", "/api/account",
        "读取已绑定账户的资金、持仓、委托与成交。账号/桥接由网关上游配置"
        "注入, 调用方无需也不能指定其他账号。",
        "账户",
        account_scoped=True,
        params=(
            CatalogParam(
                "sections", "str", False,
                "要读取的段落, 逗号分隔; 默认 asset,positions,orders,trades。",
                "query",
            ),
            CatalogParam(
                "force", "str", False,
                "传 \"1\" 强制刷新 (跳过服务端缓存)。",
                "query",
            ),
        ),
    ),
    # ---------------- 行情数据 ----------------
    _p(
        "market", "cfquant_market", "POST", "/api/data/market",
        "查询行情数据 (K 线/分笔等)。请求体结构以 CFQuant API 参考为准, "
        "通过 payload 传入。",
        "行情数据",
    ),
    _p(
        "market_ex", "cfquant_market_ex", "POST", "/api/data/market-ex",
        "查询扩展行情数据。请求体结构以 CFQuant API 参考为准, 通过 payload 传入。",
        "行情数据",
    ),
    _e(
        "full_tick", "cfquant_full_tick", "POST", "/api/data/full-tick",
        "查询指定标的的全量 Tick 快照。返回数据带时间戳, 调用方应说明行情"
        "时间与是否陈旧。账号/桥接由网关上游配置注入。",
        "行情数据",
        account_scoped=True,
        params=(
            CatalogParam(
                "code_list", "array", True,
                "标的代码数组, 例如 [\"000001.SZ\"]。",
                "body",
            ),
        ),
    ),
    _p(
        "instrument", "cfquant_instrument", "POST", "/api/data/instrument",
        "查询合约详情 (每手股数、涨跌停价、最小变动价位等)。请求体结构以 "
        "CFQuant API 参考为准, 通过 payload 传入。",
        "行情数据",
    ),
    _p(
        "sector", "cfquant_sector", "POST", "/api/data/sector",
        "查询板块成分股。请求体结构以 CFQuant API 参考为准, 通过 payload 传入。",
        "行情数据",
    ),
    _p(
        "trading_dates", "cfquant_trading_dates", "POST", "/api/data/trading-dates",
        "查询交易日历 (必须指定 market)。请求体结构以 CFQuant API 参考为准, "
        "通过 payload 传入。",
        "行情数据",
    ),
    _p(
        "quotes_subscribe", "cfquant_quotes_subscribe", "POST",
        "/api/quotes/subscribe",
        "订阅实时行情。受限 Key 不开放; 订阅会长期占用服务端连接, "
        "且没有对应的 MCP 会话生命周期管理。",
        "行情数据", scope=SCOPE_ADMIN,
    ),
    _p(
        "quotes_whole_subscribe", "cfquant_quotes_whole_subscribe", "POST",
        "/api/quotes/whole/subscribe",
        "订阅全市场行情。受限 Key 不开放; 全市场订阅的资源开销很大。",
        "行情数据", scope=SCOPE_ADMIN,
    ),
    _p(
        "quotes_unsubscribe", "cfquant_quotes_unsubscribe", "POST",
        "/api/quotes/unsubscribe",
        "取消行情订阅。受限 Key 不开放。",
        "行情数据", scope=SCOPE_ADMIN,
    ),
    _p(
        "history_download", "cfquant_history_download", "POST",
        "/api/data/history/download",
        "下载历史行情到本地。受限 Key 不开放; 下载是长耗时任务, "
        "不适合同步工具调用。",
        "行情数据", scope=SCOPE_ADMIN,
    ),
    # ---------------- 财务数据 ----------------
    _p(
        "financial", "cfquant_financial", "POST", "/api/data/financial",
        "查询财务数据。请求体结构以 CFQuant API 参考为准, 通过 payload 传入。",
        "财务数据",
    ),
    _p(
        "financial_download", "cfquant_financial_download", "POST",
        "/api/data/financial/download",
        "下载财务数据到本地。受限 Key 不开放。",
        "财务数据", scope=SCOPE_ADMIN,
    ),
    # ---------------- 信用 ----------------
    _e(
        "credit_actions", "cfquant_credit_actions", "GET", "/api/credit/actions",
        "列出信用账户可用的查询与交易动作 (担保品、融资买入、融券卖出等)。"
        "下单前用它确认 action 与 order_type 取值。",
        "信用", account_scoped=True,
    ),
    _p(
        "credit_query", "cfquant_credit_query", "POST", "/api/credit/query",
        "查询信用账户的额度、负债、担保品与合约。需要 CREDIT 类型的绑定。",
        "信用", account_scoped=True, account_type="CREDIT",
    ),
    _p(
        "credit_order", "cfquant_credit_order", "POST", "/api/credit/order",
        "提交一笔信用账户委托 (担保品买卖、融资买入、融券卖出等)。危险工具: "
        "需要 CREDIT 类型的绑定; 超时不得自动重试, 应先查询委托与成交核对。",
        "信用",
        scope=SCOPE_TRADE,
        account_scoped=True,
        account_type="CREDIT",
        dangerous=True,
    ),
    _p(
        "credit_orders_batch", "cfquant_credit_orders_batch", "POST",
        "/api/credit/orders/batch",
        "批量提交信用账户委托 (最多 100 笔, 按实际笔数消耗交易额度)。危险工具。",
        "信用",
        scope=SCOPE_TRADE,
        account_scoped=True,
        account_type="CREDIT",
        dangerous=True,
    ),
    # ---------------- 交易 ----------------
    _e(
        "order_actions", "cfquant_order_actions", "GET", "/api/order/actions",
        "列出普通/信用/期货/期权账户可用的委托动作与 opType 对照。下单前用"
        "它确认 side、order_type 等取值, 避免凭记忆猜字段。",
        "交易",
    ),
    _p(
        "order", "cfquant_order", "POST", "/api/order",
        "提交一笔普通股票限价委托。危险工具: 发布需 confirm_dangerous, "
        "调用前必须由用户明确确认账户、标的、方向、数量、价格与备注; "
        "超时不得自动重试, 应先查询委托与成交核对。",
        "交易",
        scope=SCOPE_TRADE,
        account_scoped=True,
        account_type="STOCK",
        dangerous=True,
        payload=False,
        params=(
            CatalogParam("stock_code", "str", True, "标的代码, 如 000001.SZ。"),
            CatalogParam(
                "side", "str", True,
                "买卖方向。取值以 cfquant_order_actions 为准 (常见为 buy/sell)。",
            ),
            CatalogParam("volume", "int", True, "委托数量 (股)。"),
            CatalogParam("price", "float", True, "限价。"),
            CatalogParam(
                "confirm_text", "str", True,
                "确认串, 由调用方与用户核对后生成; 服务端仅做参数校验, "
                "不能替代用户批准。",
            ),
            CatalogParam("order_remark", "str", False, "委托备注, 用于事后核对。"),
        ),
    ),
    _p(
        "order_async", "cfquant_order_async", "POST", "/api/order_async",
        "异步提交普通股票委托, 立即返回任务或委托标识。危险工具: 返回的只是"
        "「已受理」, 必须继续查询委托状态; 超时不得自动重试。",
        "交易",
        scope=SCOPE_TRADE,
        account_scoped=True,
        account_type="STOCK",
        dangerous=True,
    ),
    _p(
        "orders_batch", "cfquant_orders_batch", "POST", "/api/orders/batch",
        "批量提交普通股票委托 (最多 100 笔, 按实际笔数消耗交易额度)。"
        "危险工具: 额度不足会整批拒绝, 不是部分成功。",
        "交易",
        scope=SCOPE_TRADE,
        account_scoped=True,
        account_type="STOCK",
        dangerous=True,
    ),
    _p(
        "cancel", "cfquant_cancel", "POST", "/api/cancel",
        "撤销一笔委托。危险工具: 请求体必须包含委托标识; 超时不得自动重试, "
        "应先查询委托状态 (可能已撤或已成交)。",
        "交易",
        scope=SCOPE_TRADE,
        account_scoped=True,
        dangerous=True,
        params=(
            CatalogParam(
                "payload", "object", True,
                "撤单请求体 JSON 对象, 必须包含待撤委托的标识字段。",
                "body",
            ),
        ),
    ),
    # ---------------- 期货 / 期权 ----------------
    _p(
        "future_order", "cfquant_future_order", "POST", "/api/future/order",
        "提交一笔期货委托。危险工具: 需要 FUTURES 类型的绑定; 超时不得自动"
        "重试, 应先查询委托与成交核对。",
        "期货期权",
        scope=SCOPE_TRADE,
        account_scoped=True,
        account_type="FUTURES",
        dangerous=True,
    ),
    _p(
        "future_option_order", "cfquant_future_option_order", "POST",
        "/api/future-option/order",
        "提交一笔期货期权委托。危险工具: 需要 FUTURE_OPTION 类型的绑定。",
        "期货期权",
        scope=SCOPE_TRADE,
        account_scoped=True,
        account_type="FUTURE_OPTION",
        dangerous=True,
    ),
    _p(
        "stock_option_order", "cfquant_stock_option_order", "POST",
        "/api/stock-option/order",
        "提交一笔股票期权委托。危险工具: 需要 STOCK_OPTION 类型的绑定。",
        "期货期权",
        scope=SCOPE_TRADE,
        account_scoped=True,
        account_type="STOCK_OPTION",
        dangerous=True,
    ),
    # ---------------- 算法单 (受限 Key 不开放) ----------------
    _p(
        "algo_submit", "cfquant_algo_submit", "POST", "/api/trade/algo/submit",
        "提交算法单。受限 Key 不开放 (文档: 算法单不在受限 Key 范围内)。",
        "算法单", scope=SCOPE_ADMIN, dangerous=True,
    ),
    _p(
        "algo_query", "cfquant_algo_query", "POST", "/api/trade/algo/query",
        "查询算法单状态。受限 Key 不开放。",
        "算法单", scope=SCOPE_ADMIN,
    ),
    _p(
        "algo_list", "cfquant_algo_list", "POST", "/api/trade/algo/list",
        "列出算法单。受限 Key 不开放。",
        "算法单", scope=SCOPE_ADMIN,
    ),
    _p(
        "algo_pause", "cfquant_algo_pause", "POST", "/api/trade/algo/pause",
        "暂停算法单。受限 Key 不开放。",
        "算法单", scope=SCOPE_ADMIN, dangerous=True,
    ),
    _p(
        "algo_resume", "cfquant_algo_resume", "POST", "/api/trade/algo/resume",
        "恢复算法单。受限 Key 不开放。",
        "算法单", scope=SCOPE_ADMIN, dangerous=True,
    ),
    _p(
        "algo_cancel", "cfquant_algo_cancel", "POST", "/api/trade/algo/cancel",
        "撤销算法单。受限 Key 不开放。",
        "算法单", scope=SCOPE_ADMIN, dangerous=True,
    ),
    # ---------------- 订单计划 (受限 Key 不开放) ----------------
    _p(
        "plan_preview", "cfquant_plan_preview", "POST", "/api/trade/plan/preview",
        "预览订单计划 (不提交)。受限 Key 不开放。",
        "订单计划", scope=SCOPE_ADMIN,
    ),
    _p(
        "plan_submit", "cfquant_plan_submit", "POST", "/api/trade/plan/submit",
        "提交订单计划。受限 Key 不开放。",
        "订单计划", scope=SCOPE_ADMIN, dangerous=True,
    ),
    _p(
        "plan_query", "cfquant_plan_query", "POST", "/api/trade/plan/query",
        "查询订单计划。受限 Key 不开放。",
        "订单计划", scope=SCOPE_ADMIN,
    ),
    _p(
        "plan_list", "cfquant_plan_list", "POST", "/api/trade/plan/list",
        "列出订单计划。受限 Key 不开放。",
        "订单计划", scope=SCOPE_ADMIN,
    ),
    _p(
        "plan_cancel", "cfquant_plan_cancel", "POST", "/api/trade/plan/cancel",
        "撤销订单计划。受限 Key 不开放。",
        "订单计划", scope=SCOPE_ADMIN, dangerous=True,
    ),
    # ---------------- 条件单 (受限 Key 不开放) ----------------
    _p(
        "condition_submit", "cfquant_condition_submit", "POST",
        "/api/trade/condition/submit",
        "提交条件单。受限 Key 不开放。",
        "条件单", scope=SCOPE_ADMIN, dangerous=True,
    ),
    # ---------------- 服务管理 (受限 Key 不开放) ----------------
    _p(
        "account_config", "cfquant_account_config", "POST", "/api/account-config",
        "新增或修改账户绑定。受限 Key 不开放; 会改变网关注入的账号路由。",
        "服务管理", scope=SCOPE_ADMIN, dangerous=True,
    ),
    _p(
        "account_config_delete", "cfquant_account_config_delete", "POST",
        "/api/account-config/delete",
        "删除账户绑定。受限 Key 不开放; 删除当前绑定会让所有账号类工具失效。",
        "服务管理", scope=SCOPE_ADMIN, dangerous=True,
    ),
    _p(
        "setup_initialize", "cfquant_setup_initialize", "POST",
        "/api/setup/initialize",
        "初始化 CFQuant 运行环境。受限 Key 不开放。",
        "服务管理", scope=SCOPE_ADMIN, dangerous=True,
    ),
    _p(
        "setup_reset", "cfquant_setup_reset", "POST", "/api/setup/reset",
        "重置 CFQuant 配置。受限 Key 不开放; 会清空现有绑定。",
        "服务管理", scope=SCOPE_ADMIN, dangerous=True,
    ),
    _p(
        "python_environment", "cfquant_python_environment", "POST",
        "/api/python-environment",
        "设置 Python 环境。受限 Key 不开放。",
        "服务管理", scope=SCOPE_ADMIN, dangerous=True,
    ),
    _p(
        "transport_set", "cfquant_transport_set", "POST", "/api/transport",
        "修改传输层模式 (ctypes / socket)。受限 Key 不开放; 修改后需要重启。",
        "服务管理", scope=SCOPE_ADMIN, dangerous=True,
    ),
    _p(
        "server_access_set", "cfquant_server_access_set", "POST",
        "/api/server-access",
        "修改监听地址与远程访问开关。受限 Key 不开放; 会影响本网关能否连上。",
        "服务管理", scope=SCOPE_ADMIN, dangerous=True,
    ),
    _p(
        "pipe_hub_start", "cfquant_pipe_hub_start", "POST", "/api/pipe-hub/start",
        "启动 PipeHub。受限 Key 不开放。",
        "服务管理", scope=SCOPE_ADMIN, dangerous=True,
    ),
    _p(
        "pipe_hub_stop", "cfquant_pipe_hub_stop", "POST", "/api/pipe-hub/stop",
        "停止 PipeHub。受限 Key 不开放; 会中断所有行情与交易通道。",
        "服务管理", scope=SCOPE_ADMIN, dangerous=True,
    ),
    _p(
        "qmt_start", "cfquant_qmt_start", "POST", "/api/qmt/processes/start",
        "启动 QMT 进程。受限 Key 不开放。",
        "服务管理", scope=SCOPE_ADMIN, dangerous=True,
    ),
    _p(
        "qmt_stop", "cfquant_qmt_stop", "POST", "/api/qmt/processes/stop",
        "停止 QMT 进程。受限 Key 不开放; 会中断交易链路。",
        "服务管理", scope=SCOPE_ADMIN, dangerous=True,
    ),
    _p(
        "management_restart", "cfquant_management_restart", "POST",
        "/api/management/restart",
        "重启 CFQuant 服务。受限 Key 不开放; 重启期间所有工具不可用。",
        "服务管理", scope=SCOPE_ADMIN, dangerous=True,
    ),
    _p(
        "management_stop", "cfquant_management_stop", "POST",
        "/api/management/stop",
        "停止 CFQuant 服务。受限 Key 不开放; 停掉后网关所有 CFQuant 工具失效。",
        "服务管理", scope=SCOPE_ADMIN, dangerous=True,
    ),
)

CATALOG_BY_ID: dict[str, CatalogEntry] = {e.id: e for e in CATALOG}
CATALOG_BY_TOOL: dict[str, CatalogEntry] = {e.tool_name: e for e in CATALOG}


def blocked_reason(
    entry: CatalogEntry,
    *,
    scoped_access: bool | None,
    permissions: Iterable[str] | None,
    account_type: str | None,
) -> str | None:
    """算出该条目在「当前 Key + 当前绑定」下能否发布; None 表示可发布。

    Args:
        scoped_access: ``GET /api/config`` 的 ``scoped_access``。True = 受限
            Key (按 permissions 白名单), False/None = 管理员 Key 或未知。
        permissions: 受限 Key 的权限列表 (``["query"]`` / ``["query","trade"]``)。
            未知时传 None —— 探测失败按放行处理, 发布是可逆操作。
        account_type: 上游绑定的账户类型 (STOCK/CREDIT/...), 未绑定传 None。
    """
    # 只有确知是受限 Key 时才按 scope 拦; 管理员 Key 或探测失败一律放行。
    if scoped_access is True:
        if entry.scope == SCOPE_ADMIN:
            return BLOCKED_ADMIN_SCOPE
        if permissions is not None:
            granted = set(permissions)
            if entry.scope == SCOPE_TRADE and SCOPE_TRADE not in granted:
                return BLOCKED_TRADE_SCOPE
            if entry.scope == SCOPE_QUERY and SCOPE_QUERY not in granted:
                return BLOCKED_QUERY_SCOPE
    if (
        entry.account_type
        and account_type
        and entry.account_type != account_type
    ):
        return BLOCKED_ACCOUNT_TYPE
    return None


def param_spec(p: CatalogParam) -> dict[str, Any]:
    """目录参数 → MCP spec 的 params 条目 (placement 不进对外 schema)。"""
    spec: dict[str, Any] = {
        "name": p.name,
        "type": p.type,
        "required": p.required,
        "description": p.description,
    }
    if p.enum:
        spec["enum"] = list(p.enum)
    return spec


def tool_spec(entry: CatalogEntry) -> dict[str, Any]:
    """目录条目 → 对外 MCP 工具 spec。"""
    return {
        "name": entry.tool_name,
        "routing": entry.tool_name,
        "description": entry.description,
        "params": [param_spec(p) for p in entry.params],
        "dangerous": entry.dangerous,
        "data_source_type": "online",
        "upstream_tool_mapping": {UPSTREAM_NAME: entry.id},
    }


def tool_entity(entry: CatalogEntry) -> dict[str, Any]:
    """目录条目 → config.db ``tool`` 表实体行 (store.upsert_tools 入参形态)。"""
    return {
        "name": entry.tool_name,
        "routing": entry.tool_name,
        "description": entry.description,
        "cache_ttl_key": None,
        "requires_env": None,
        "publish_mode": "default",
        "mapping": {UPSTREAM_NAME: entry.id},
        "spec": tool_spec(entry),
        "source_file": CATALOG_SOURCE_FILE,
        "origin": "user",
    }


def with_tool_entities(
    bundle: dict[str, Any], entries: Iterable[CatalogEntry]
) -> dict[str, Any]:
    """把目录实体并入 bundle (深拷贝), 同名行按目录定义整体替换。"""
    cand = copy.deepcopy(bundle)
    rows = cand.setdefault("tools", [])
    index = {row["name"]: i for i, row in enumerate(rows)}
    for entry in entries:
        entity = tool_entity(entry)
        if entry.tool_name in index:
            rows[index[entry.tool_name]] = entity
        else:
            rows.append(entity)
            index[entry.tool_name] = len(rows) - 1
    return cand


def validate_catalog() -> list[str]:
    """目录自身的一致性校验 (启动测试用; 返回错误列表)。"""
    errors: list[str] = []
    ids: set[str] = set()
    names: set[str] = set()
    for entry in CATALOG:
        if not entry.id or not entry.id.isidentifier():
            errors.append(f"catalog id is not an identifier: {entry.id!r}")
        if entry.id in ids:
            errors.append(f"duplicate catalog id: {entry.id!r}")
        ids.add(entry.id)

        if not _TOOL_NAME_RE.match(entry.tool_name):
            errors.append(f"invalid tool name: {entry.tool_name!r}")
        if not entry.tool_name.startswith(f"{UPSTREAM_NAME}_"):
            errors.append(
                f"tool name {entry.tool_name!r} must start with "
                f"{UPSTREAM_NAME}_"
            )
        if entry.tool_name in names:
            errors.append(f"duplicate tool name: {entry.tool_name!r}")
        names.add(entry.tool_name)

        if entry.method not in ("GET", "POST"):
            errors.append(f"{entry.id}: unsupported method {entry.method!r}")
        if not entry.path.startswith("/api/"):
            errors.append(f"{entry.id}: path must start with /api/: {entry.path!r}")
        if not entry.description.strip():
            errors.append(f"{entry.id}: description must not be empty")
        if entry.scope not in SCOPES:
            errors.append(f"{entry.id}: bad scope {entry.scope!r}")
        if entry.account_type is not None:
            if entry.account_type not in ACCOUNT_TYPES:
                errors.append(
                    f"{entry.id}: bad account_type {entry.account_type!r}"
                )
            if not entry.account_scoped:
                errors.append(
                    f"{entry.id}: account_type requires account_scoped"
                )
        # 交易域一律是危险工具: 漏标会让发布绕过 confirm_dangerous。
        if entry.scope == SCOPE_TRADE and not entry.dangerous:
            errors.append(f"{entry.id}: trade-scope entry must be dangerous")
        if entry.payload_passthrough and not any(
            p.name == "payload" for p in entry.params
        ):
            errors.append(f"{entry.id}: payload_passthrough without payload param")
        if entry.method == "GET" and entry.payload_passthrough:
            errors.append(f"{entry.id}: GET endpoint cannot pass a body payload")
        for p in entry.params:
            if p.placement not in ("query", "body"):
                errors.append(f"{entry.id}.{p.name}: bad placement {p.placement!r}")
            if p.placement == "query" and entry.method != "GET":
                errors.append(
                    f"{entry.id}.{p.name}: query params only supported on GET"
                )
    return errors
