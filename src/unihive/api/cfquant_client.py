"""CFQuant 本地 REST 上游客户端。

CFQuant (http://127.0.0.1:8765) 没有 MCP 端点, 只有 HTTP JSON API:
成功响应 ``{"ok": true, "data": ...}``, 失败 ``{"ok": false, "error": ...}``。
本客户端把目录条目 (``core.cfquant_catalog``) 翻译成 HTTP 请求, 对外保持
网关统一的 ``ToolResult`` / ``UpstreamStatus`` 契约。

安全约定:

- 账号选择器只从上游配置读取, 不接受工具参数传入, 防止调用方切换账号;
- POST 一律不自动重试 (下单/撤单超时可能已提交, 盲目重试会重复委托)。
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

import httpx

from ..core.cfquant_catalog import CATALOG_BY_ID, CatalogEntry
from .upstream_client import ToolResult, UpstreamStatus

logger = logging.getLogger(__name__)

#: ``GET /api/config`` 的权限探测缓存时长 (秒)。发布与目录接口共用。
CAPABILITIES_TTL = 30.0


@dataclass
class CfquantConfig:
    """CFQuant 上游配置。"""

    name: str = "cfquant"
    base_url: str = "http://127.0.0.1:8765"
    api_key: str = ""
    account_id: str = ""
    account_type: str = ""
    bridge_id: str = ""
    timeout_seconds: float = 15.0
    connect_timeout_seconds: float = 3.0
    max_connections: int = 20
    max_keepalive_connections: int = 10


def _error(
    message: str,
    *,
    error_type: str,
    recoverable: bool,
    source: str,
    duration_ms: int,
) -> ToolResult:
    return ToolResult(
        success=False,
        error=message,
        error_detail={
            "error_type": error_type,
            "message": message,
            "recoverable": recoverable,
        },
        source=source,
        duration_ms=duration_ms,
    )


class CfquantClient:
    """CFQuant HTTP 客户端 (非 MCP)。"""

    def __init__(
        self,
        config: CfquantConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.config = config
        self.name = config.name
        self._status = UpstreamStatus.UNKNOWN
        self._client: httpx.AsyncClient | None = None
        self._transport = transport
        self._caps: dict[str, Any] | None = None
        self._caps_at = 0.0

    # ------------------------------------------------------------------
    # 状态 / 生命周期
    # ------------------------------------------------------------------

    @property
    def status(self) -> UpstreamStatus:
        return self._status

    @property
    def is_available(self) -> bool:
        # DEGRADED 仍可响应 (与 FuyaoClient / OmniClient 对齐)。
        return self._status in (UpstreamStatus.HEALTHY, UpstreamStatus.DEGRADED)

    async def start(self) -> bool:
        """建连并做一次 /api/health 可达性探测。"""
        try:
            timeout = httpx.Timeout(
                self.config.timeout_seconds,
                connect=self.config.connect_timeout_seconds,
            )
            limits = httpx.Limits(
                max_connections=self.config.max_connections,
                max_keepalive_connections=self.config.max_keepalive_connections,
                keepalive_expiry=30.0,
            )
            headers = (
                {"X-API-Key": self.config.api_key}
                if self.config.api_key
                else None
            )
            self._client = httpx.AsyncClient(
                timeout=timeout,
                limits=limits,
                headers=headers,
                transport=self._transport,
            )
            probe_timeout = max(self.config.connect_timeout_seconds, 1.0)
            url = self.config.base_url.rstrip("/") + "/api/health"
            try:
                resp = await self._client.get(url, timeout=probe_timeout)
            except (httpx.HTTPError, TimeoutError):
                logger.warning(
                    "[%s] startup probe failed for %s; status=UNAVAILABLE",
                    self.name,
                    url,
                )
                self._status = UpstreamStatus.UNAVAILABLE
                await self._client.aclose()
                self._client = None
                return False
            # 4xx 说明服务在线但可能鉴权/路由异常, 降级而不是判死。
            self._status = (
                UpstreamStatus.HEALTHY
                if resp.status_code < 400
                else UpstreamStatus.DEGRADED
            )
            logger.info(
                "[%s] Configured for %s (probe HTTP %s)",
                self.name,
                self.config.base_url,
                resp.status_code,
            )
            return True
        except Exception as e:  # noqa: BLE001 - 启动失败只标记不可用
            logger.error("[%s] Failed to start: %s", self.name, e)
            self._status = UpstreamStatus.UNAVAILABLE
            if self._client is not None:
                await self._client.aclose()
                self._client = None
            return False

    async def stop(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
        self._status = UpstreamStatus.UNAVAILABLE

    async def health_check(self) -> bool:
        """本地健康判定, 不额外发请求 (与 FuyaoClient 同策略)。"""
        return self._client is not None and self.is_available

    async def capabilities(self, *, force: bool = False) -> dict[str, Any] | None:
        """读取当前 API Key 的授权域 (``GET /api/config``), 结果缓存 30 秒。

        Returns:
            ``{"scoped_access": bool | None, "permissions": list[str] | None}``;
            探测失败返回 None —— 调用方按「未知」处理, 不据此阻断发布。

        CFQuant 的受限 Key 按精确白名单授权, ``permissions`` 是唯一可靠的
        能力来源 (无 Key 时 401、受限 Key 越界时 403, 都不能反推范围)。
        管理员 Key 的响应没有 ``scoped_access`` 字段, 因此为 None。
        """
        now = time.monotonic()
        if (
            not force
            and self._caps is not None
            and now - self._caps_at < CAPABILITIES_TTL
        ):
            return self._caps
        if self._client is None:
            return None
        url = self.config.base_url.rstrip("/") + "/api/config"
        timeout = max(self.config.connect_timeout_seconds, 1.0) * 2
        try:
            resp = await self._client.get(url, timeout=timeout)
            if resp.status_code >= 400:
                return None
            payload = resp.json()
        except (httpx.HTTPError, TimeoutError, ValueError):
            return None
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            return None
        raw = data.get("permissions")
        scoped = data.get("scoped_access")
        caps: dict[str, Any] = {
            "scoped_access": scoped if isinstance(scoped, bool) else None,
            "permissions": (
                [p for p in raw if isinstance(p, str)]
                if isinstance(raw, list)
                else None
            ),
        }
        self._caps = caps
        self._caps_at = now
        return caps

    # ------------------------------------------------------------------
    # 请求构造
    # ------------------------------------------------------------------

    def _selectors(self) -> dict[str, str]:
        return {
            key: value
            for key, value in (
                ("account_id", self.config.account_id),
                ("account_type", self.config.account_type),
                ("bridge_id", self.config.bridge_id),
            )
            if value
        }

    def _missing_selectors(self) -> list[str]:
        required = ("account_id", "account_type", "bridge_id")
        return [
            key for key in required if not getattr(self.config, key)
        ]

    def _build_request(
        self, entry: CatalogEntry, arguments: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """返回 (query, body)。placement 决定参数去向。"""
        query: dict[str, Any] = {}
        body: dict[str, Any] = {}
        for p in entry.params:
            value = arguments.get(p.name)
            if value is None or value == "":
                continue
            target = query if p.placement == "query" else body
            target[p.name] = value

        if entry.payload_passthrough:
            payload = arguments.get("payload")
            if payload is not None:
                if not isinstance(payload, dict):
                    raise ValueError("payload must be a JSON object")
                # 显式参数优先于 payload, 但账号选择器始终最后覆盖。
                body = {**payload, **body}

        if entry.account_scoped:
            selectors = self._selectors()
            if entry.method == "GET":
                query.update(selectors)
            else:
                body = {**body, **selectors}
        return query, body

    # ------------------------------------------------------------------
    # 调用
    # ------------------------------------------------------------------

    async def call_tool(
        self, tool_name: str, arguments: dict[str, Any]
    ) -> ToolResult:
        """按目录 id 调用 CFQuant HTTP API。

        ``tool_name`` 是 ``upstream_tool_mapping`` 里的目录 id (如 ``account``),
        不是对外 MCP 工具名。
        """
        start_time = time.time()
        entry = CATALOG_BY_ID.get(tool_name)
        if entry is None:
            return _error(
                f"unknown cfquant catalog id: {tool_name!r}",
                error_type="invalid_request",
                recoverable=False,
                source=self.name,
                duration_ms=0,
            )
        if self._client is None:
            return _error(
                "Client not initialized",
                error_type="connection_error",
                recoverable=True,
                source=self.name,
                duration_ms=0,
            )
        if entry.account_scoped:
            missing = self._missing_selectors()
            if missing:
                return _error(
                    "CFQuant 账号绑定未配置, 缺少上游配置字段: "
                    + ", ".join(missing),
                    error_type="invalid_request",
                    recoverable=False,
                    source=self.name,
                    duration_ms=int((time.time() - start_time) * 1000),
                )

        try:
            query, body = self._build_request(entry, arguments)
        except ValueError as e:
            return _error(
                str(e),
                error_type="invalid_request",
                recoverable=False,
                source=self.name,
                duration_ms=int((time.time() - start_time) * 1000),
            )

        url = self.config.base_url.rstrip("/") + entry.path
        kwargs: dict[str, Any] = {}
        if query:
            kwargs["params"] = query
        if entry.method == "POST":
            # 即使是空请求体也显式发 {}: CFQuant 的 POST 端点按 JSON body 解析。
            kwargs["json"] = body

        try:
            resp = await self._client.request(entry.method, url, **kwargs)
        except httpx.TimeoutException as e:
            return _error(
                f"CFQuant 请求超时: {type(e).__name__}: {e}",
                error_type="timeout",
                recoverable=True,
                source=self.name,
                duration_ms=int((time.time() - start_time) * 1000),
            )
        except httpx.HTTPError as e:
            return _error(
                f"CFQuant 连接失败: {type(e).__name__}: {e}",
                error_type="connection_error",
                recoverable=True,
                source=self.name,
                duration_ms=int((time.time() - start_time) * 1000),
            )

        duration_ms = int((time.time() - start_time) * 1000)
        status = resp.status_code
        if status in (401, 403):
            return _error(
                f"CFQuant 鉴权/授权失败 (HTTP {status}): {resp.text[:200]}",
                error_type="invalid_request",
                recoverable=False,
                source=self.name,
                duration_ms=duration_ms,
            )
        if status == 429:
            return _error(
                f"CFQuant 触发限流 (HTTP 429): {resp.text[:200]}",
                error_type="rate_limited",
                recoverable=True,
                source=self.name,
                duration_ms=duration_ms,
            )
        if status >= 500:
            return _error(
                f"CFQuant 服务错误 (HTTP {status}): {resp.text[:200]}",
                error_type="api_error",
                recoverable=True,
                source=self.name,
                duration_ms=duration_ms,
            )
        if status >= 400:
            return _error(
                f"CFQuant 请求被拒 (HTTP {status}): {resp.text[:200]}",
                error_type="invalid_request",
                recoverable=False,
                source=self.name,
                duration_ms=duration_ms,
            )

        try:
            payload = resp.json()
        except ValueError:
            return _error(
                f"CFQuant 返回非 JSON 响应: {resp.text[:200]}",
                error_type="api_error",
                recoverable=False,
                source=self.name,
                duration_ms=duration_ms,
            )

        if isinstance(payload, dict) and payload.get("ok") is False:
            message = str(payload.get("error") or "CFQuant rejected the request")
            code = payload.get("code")
            if code == 429:
                error_type, recoverable = "rate_limited", True
            elif code in (401, 403):
                error_type, recoverable = "invalid_request", False
            else:
                error_type, recoverable = "invalid_request", False
            return _error(
                message[:300],
                error_type=error_type,
                recoverable=recoverable,
                source=self.name,
                duration_ms=duration_ms,
            )

        data = payload.get("data") if isinstance(payload, dict) else payload
        return ToolResult(
            success=True,
            data=data,
            source=self.name,
            duration_ms=duration_ms,
        )
