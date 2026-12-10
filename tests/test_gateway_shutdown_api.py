"""优雅关停入口 /api/gateway/shutdown: 只许本机, 不阻塞响应。

这个接口存在的唯一目的, 是让 stop_gateway.ps1 不必用 taskkill /T /F:
强杀跳过 atexit, tqcenter 的 CloseConnect 发不出去, TQ 量化终端里就会
积累僵尸 run。
"""
from __future__ import annotations

import asyncio

import pytest

from unihive.utils import console_api as ca


class _Client:
    def __init__(self, host: str) -> None:
        self.host = host


class _Req:
    """最小 Request 替身: 只需要 client.host。"""

    def __init__(self, host: str | None = "127.0.0.1") -> None:
        self.client = None if host is None else _Client(host)


class _Uvicorn:
    def __init__(self) -> None:
        self.should_exit = False


class _Srv:
    def __init__(self, *, with_uvicorn: bool = True) -> None:
        self._uvicorn_server = _Uvicorn() if with_uvicorn else None
        self.stopped = False

    async def stop(self) -> None:
        self.stopped = True


@pytest.fixture(autouse=True)
def _reset_task():
    ca._shutdown_task = None
    yield
    task = ca._shutdown_task
    if task is not None and not task.done():
        task.cancel()
    ca._shutdown_task = None


def _run(coro):
    return asyncio.run(coro)


def test_rejects_non_loopback(monkeypatch):
    srv = _Srv()
    monkeypatch.setattr(ca, "_gateway_server", srv)
    resp = _run(ca.gateway_shutdown_api(_Req(host="192.168.1.6")))
    assert resp.status_code == 403
    assert ca._shutdown_task is None
    assert srv.stopped is False


def test_requires_gateway(monkeypatch):
    monkeypatch.setattr(ca, "_gateway_server", None)
    resp = _run(ca.gateway_shutdown_api(_Req()))
    assert resp.status_code == 503


def test_sets_should_exit_without_blocking_the_response(monkeypatch):
    srv = _Srv()
    monkeypatch.setattr(ca, "_gateway_server", srv)

    async def _case():
        resp = await ca.gateway_shutdown_api(_Req())
        assert resp.status_code == 202
        # 响应先返回, 关停动作在后台任务里; 这时还没置位。
        assert srv._uvicorn_server.should_exit is False
        await asyncio.sleep(0.5)
        assert srv._uvicorn_server.should_exit is True

    _run(_case())
    # 走 uvicorn 的 should_exit 就不该自己再调 stop() (serve_http 的
    # finally 会调, 重复调用虽然幂等但会打乱时序)。
    assert srv.stopped is False


def test_falls_back_to_stop_without_uvicorn(monkeypatch):
    """stdio 模式 / 测试实例没有 uvicorn, 直接 stop()。"""
    srv = _Srv(with_uvicorn=False)
    monkeypatch.setattr(ca, "_gateway_server", srv)

    async def _case():
        resp = await ca.gateway_shutdown_api(_Req())
        assert resp.status_code == 202
        await asyncio.sleep(0.5)
        assert srv.stopped is True

    _run(_case())


def test_second_call_reuses_the_same_task(monkeypatch):
    srv = _Srv()
    monkeypatch.setattr(ca, "_gateway_server", srv)

    async def _case():
        first = await ca.gateway_shutdown_api(_Req())
        task = ca._shutdown_task
        second = await ca.gateway_shutdown_api(_Req())
        assert first.status_code == second.status_code == 202
        assert ca._shutdown_task is task
        await asyncio.sleep(0.5)

    _run(_case())
