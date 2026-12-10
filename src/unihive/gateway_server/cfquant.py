"""CfquantMixin — 把 CFQuant API 目录条目发布为对外 MCP 工具。

与 ``ConfigEditsMixin.apply_tool_edit`` 同构: 先构造候选运行态并过 lint,
再在 toggle 锁内切运行态、热注册 provider, 最后写 config.db; 任一步失败
回滚运行态与 provider, 库保持原样。

发布语义:

- 新建行 / 覆盖同来源 (``source_file=cfquant_catalog``) 的旧行;
- 同名但非本目录来源 → :class:`ToolNameConflict` (409), 不覆盖别人的工具;
- 上游未启用 / dangerous 被全局封禁时行照常落库, 但 ``published`` 为空,
  由调用方展示「已配置未发布」。
"""
from __future__ import annotations

import logging
from typing import Any

from ..core import registry
from ..core.cfquant_catalog import (
    CATALOG_BY_ID,
    CATALOG_SOURCE_FILE,
    UPSTREAM_NAME,
    CatalogEntry,
    with_tool_entities,
)
from ..core.entity_edit import DangerousConfirmationRequired, ToolNameConflict

from ._helpers import switch_runtime_locked

logger = logging.getLogger(__name__)


class CfquantMixin:
    """CFQuant 目录发布方法簇 (GatewayServer 组装时混入)。"""

    async def publish_cfquant_tools(
        self,
        ids: list[str],
        *,
        confirm_dangerous: bool = False,
        expected_revision: int | None = None,
    ) -> dict:
        """把选中的目录条目创建/覆盖为工具实体并热发布。

        Returns:
            ``{changed, revision, published, configured, skipped,
            upstream_enabled, dangerous_blocked}``
        """
        from ..core.config_db import assemble_runtime_candidate
        from ..core.config_lint import ERROR as LINT_ERROR
        from ..core.config_lint import LintRejected, lint_config
        from ..utils import console_api as _ca

        store = self.config_store
        if store is None:
            raise RuntimeError(
                "cfquant publishing requires the config.db entity source "
                "(UNIHIVE_CONFIG_SOURCE=db); current source has no store"
            )
        if self.mcp is None or not getattr(self, "tool_specs", None):
            raise RuntimeError("Gateway not initialized")

        entries = self._resolve_catalog_entries(ids)
        blocked = await self._cfquant_blocked(entries)
        if blocked:
            detail = ", ".join(f"{name}({reason})" for name, reason in blocked[:5])
            more = f" 等 {len(blocked)} 项" if len(blocked) > 5 else ""
            raise ValueError(
                "cfquant entries are not publishable with the current API key "
                f"or account binding: {detail}{more}"
            )
        dangerous = [e for e in entries if e.dangerous]
        if dangerous and not confirm_dangerous:
            raise DangerousConfirmationRequired(
                [e.tool_name for e in dangerous]
            )

        bundle, plan_revision = await store.read_bundle()
        upstreams = {
            row["name"]: row for row in bundle.get("upstreams") or []
        }
        if UPSTREAM_NAME not in upstreams:
            raise ValueError(
                "cfquant upstream is not configured; run "
                "`unihive config upgrade-db --apply` and restart the gateway "
                "before publishing cfquant tools"
            )

        target_names = {e.tool_name for e in entries}
        conflicts = [
            row["name"]
            for row in bundle.get("tools") or []
            if row["name"] in target_names
            and row.get("source_file") != CATALOG_SOURCE_FILE
        ]
        if conflicts:
            raise ToolNameConflict(conflicts)

        entities = [self._catalog_entity(e) for e in entries]
        cand_bundle = with_tool_entities(bundle, entries)
        candidate, candidate_specs, candidate_hidden = (
            assemble_runtime_candidate(
                cand_bundle,
                config_path=getattr(self, "config_path", None),
                strict_env=bool(getattr(self, "_strict_env", False)),
            )
        )
        lint_errors = [
            issue
            for issue in lint_config(candidate, candidate_specs)
            if issue.severity == LINT_ERROR
        ]
        if lint_errors:
            raise LintRejected(lint_errors)

        upstream_enabled = bool(
            (candidate.get("upstreams") or {})
            .get(UPSTREAM_NAME, {})
            .get("enabled", False)
        )
        dangerous_blocked = bool(candidate.get("disable_dangerous", False))

        async with self._upstream_toggle_lock:
            old_config = self.config
            old_specs = list(self.tool_specs)
            old_hidden = set(self._db_hidden_tools)
            previously_published = {
                name for name in target_names if name in self._published_tools
            }

            published: list[str] = []
            try:
                switch_runtime_locked(
                    self, candidate, candidate_specs, candidate_hidden
                )
                # 先摘除目标工具, 保证重复发布/重新发布不会撞 FastMCP 重名。
                for name in target_names:
                    try:
                        self.mcp.local_provider.remove_tool(name)
                    except KeyError:
                        pass
                    self._published_tools.discard(name)

                wanted = {
                    spec["name"]
                    for spec in self._publishable_specs(candidate_specs)
                } & target_names
                for spec in candidate_specs:
                    if spec["name"] not in wanted:
                        continue
                    registry.register_tool(self, spec)
                    self._published_tools.add(spec["name"])
                    published.append(spec["name"])

                expected = (
                    expected_revision
                    if expected_revision is not None
                    else plan_revision
                )
                revision = await store.upsert_tools(
                    entities,
                    expected_revision=expected,
                    publish_mode="default",
                )
            except BaseException:
                self._rollback_cfquant_publish_locked(
                    old_config=old_config,
                    old_specs=old_specs,
                    old_hidden=old_hidden,
                    target_names=target_names,
                    previously_published=previously_published,
                )
                raise

        _ca.set_config_db(store, revision)
        _ca.invalidate_config_caches()

        skipped = self._cfquant_skipped(
            entries,
            published=set(published),
            upstream_enabled=upstream_enabled,
            dangerous_blocked=dangerous_blocked,
        )
        return {
            "changed": revision != plan_revision,
            "revision": revision,
            "published": sorted(published),
            "configured": sorted(target_names),
            "skipped": skipped,
            "upstream_enabled": upstream_enabled,
            "dangerous_blocked": dangerous_blocked,
        }

    # ------------------------------------------------------------------
    # 内部辅助
    # ------------------------------------------------------------------

    async def _cfquant_blocked(
        self, entries: list[CatalogEntry]
    ) -> list[tuple[str, str]]:
        """按当前 Key 权限与绑定账户类型找出不可发布的条目。

        探测失败 (无客户端 / 请求失败) 时按「未知」处理 —— 发布是可逆操作,
        宁可放行让调用方拿到 CFQuant 的真实 403, 也不因为一次网络抖动拒绝。
        """
        from ..core.cfquant_catalog import blocked_reason
        from ..utils import console_api as _ca

        client = _ca._get_upstream_client(UPSTREAM_NAME)
        caps: dict | None = None
        if client is not None and hasattr(client, "capabilities"):
            try:
                caps = await client.capabilities()
            except Exception:  # noqa: BLE001 - 探测失败不阻断发布
                logger.warning("cfquant capabilities probe failed", exc_info=True)
        live = (
            ((getattr(self, "config", {}) or {}).get("upstreams") or {}).get(
                UPSTREAM_NAME
            )
            or {}
        )
        account_type = str(live.get("account_type") or "").strip().upper() or None
        blocked: list[tuple[str, str]] = []
        for entry in entries:
            reason = blocked_reason(
                entry,
                scoped_access=(caps or {}).get("scoped_access"),
                permissions=(caps or {}).get("permissions"),
                account_type=account_type,
            )
            if reason:
                blocked.append((entry.tool_name, reason))
        return blocked

    @staticmethod
    def _resolve_catalog_entries(ids: list[str]) -> list[CatalogEntry]:
        if not isinstance(ids, list) or not ids:
            raise ValueError("ids must be a non-empty array of catalog ids")
        seen: set[str] = set()
        entries: list[CatalogEntry] = []
        for raw in ids:
            if not isinstance(raw, str) or not raw.strip():
                raise ValueError("catalog id must be a non-empty string")
            entry_id = raw.strip()
            if entry_id in seen:
                continue
            seen.add(entry_id)
            entry = CATALOG_BY_ID.get(entry_id)
            if entry is None:
                raise ValueError(f"unknown cfquant catalog id: {entry_id!r}")
            entries.append(entry)
        return entries

    @staticmethod
    def _catalog_entity(entry: CatalogEntry) -> dict[str, Any]:
        from ..core.cfquant_catalog import tool_entity

        return tool_entity(entry)

    @staticmethod
    def _cfquant_skipped(
        entries: list[CatalogEntry],
        *,
        published: set[str],
        upstream_enabled: bool,
        dangerous_blocked: bool,
    ) -> list[dict[str, str]]:
        skipped: list[dict[str, str]] = []
        for entry in entries:
            if entry.tool_name in published:
                continue
            if not upstream_enabled:
                reason = "upstream_disabled"
            elif dangerous_blocked and entry.dangerous:
                reason = "dangerous_blocked"
            else:
                reason = "not_publishable"
            skipped.append({"name": entry.tool_name, "reason": reason})
        return skipped

    def _rollback_cfquant_publish_locked(
        self,
        *,
        old_config: dict,
        old_specs: list[dict],
        old_hidden: set[str],
        target_names: set[str],
        previously_published: set[str],
    ) -> None:
        """发布失败回滚: 摘除候选工具 → 运行态复位 → 补发旧工具。"""
        for name in target_names:
            try:
                self.mcp.local_provider.remove_tool(name)
            except KeyError:
                pass
            self._published_tools.discard(name)

        switch_runtime_locked(self, old_config, old_specs, old_hidden)

        for name in previously_published:
            old_spec = next(
                (s for s in old_specs if s["name"] == name), None
            )
            if old_spec is None:
                continue
            try:
                registry.register_tool(self, old_spec)
                self._published_tools.add(name)
            except Exception:
                logger.exception(
                    "cfquant publish rollback: failed to re-register %r", name
                )
                self._published_tools.discard(name)
