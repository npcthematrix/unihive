"""StrategyMixin —— 本地 TDX 交易策略的启停与日志 (控制台「TQ量化策略管理」)。

进程本身由 :class:`core.strategy_supervisor.StrategySupervisor` 管; 这里只做
两件事:

1. 把同步的进程操作包成 ``asyncio.to_thread``, 不阻塞事件循环 (停止最多
   等 ``stop_timeout_sec`` 秒);
2. 网关关停时按需停止策略进程; 策略不会随网关启动自动拉起, 只能由页面手动
   启动。
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from ..core.strategy_supervisor import StrategyNotFound, StrategySupervisor
from ..core.strategy_registry import register_strategy

logger = logging.getLogger(__name__)


class StrategyMixin:
    """策略进程管理方法簇 (GatewayServer 组装时混入)。"""

    def strategy_supervisor(self) -> StrategySupervisor:
        sup = getattr(self, "_strategy_supervisor", None)
        if sup is None:
            sup = StrategySupervisor()
            self._strategy_supervisor = sup
        return sup

    async def list_strategies(self) -> dict[str, Any]:
        sup = self.strategy_supervisor()
        return await asyncio.to_thread(sup.snapshot)

    async def start_strategy(
        self, strategy_id: str, *, confirm_dangerous: bool = False
    ) -> dict[str, Any]:
        sup = self.strategy_supervisor()
        return await asyncio.to_thread(
            sup.start, strategy_id, confirm_dangerous=confirm_dangerous
        )

    async def stop_strategy(self, strategy_id: str) -> dict[str, Any]:
        sup = self.strategy_supervisor()
        return await asyncio.to_thread(sup.stop, strategy_id)

    async def register_strategy(
        self, strategy_id: str, *, name: str | None = None,
    ) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(
                register_strategy, strategy_id, name=name,
            )
        except KeyError:
            raise StrategyNotFound(strategy_id) from None

    def _strategy_terminal_port(self) -> int:
        client = (getattr(self, "upstreams", None) or {}).get("tdx_quant")
        settings = getattr(getattr(client, "config", None), "settings", None)
        return int(getattr(settings, "tdx_remote_port", 17709))

    async def diagnose_strategy(self, strategy_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(
            self.strategy_supervisor().diagnose, strategy_id,
            port=self._strategy_terminal_port(),
        )

    async def restart_strategy(
        self, strategy_id: str, *, confirm_dangerous: bool = False,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self.strategy_supervisor().restart, strategy_id,
            confirm_dangerous=confirm_dangerous, port=self._strategy_terminal_port(),
        )

    async def strategy_logs(
        self,
        strategy_id: str,
        *,
        source: str = "auto",
        lines: int = 300,
        level: str | None = None,
        offset: int | None = None,
        sig: str | None = None,
    ) -> dict[str, Any]:
        sup = self.strategy_supervisor()
        return await asyncio.to_thread(
            sup.tail,
            strategy_id,
            source=source,
            lines=lines,
            level=level,
            offset=offset,
            sig=sig,
        )

    # -- 生命周期钩子 -----------------------------------------------------

    async def stop_all_strategies(self, *, preserve_running: bool = False) -> None:
        sup = getattr(self, "_strategy_supervisor", None)
        if sup is None or preserve_running:
            return
        try:
            stopped = await asyncio.to_thread(sup.stop_all)
        except Exception as exc:  # noqa: BLE001 - 关停路径不能再抛
            logger.warning("strategy stop_all failed: %s", exc)
            return
        if stopped:
            logger.info("stopped strategies: %s", ", ".join(stopped))
