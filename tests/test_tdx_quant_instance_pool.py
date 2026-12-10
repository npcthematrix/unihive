"""策略进程池: 独立 .py 路径、超时杀进程、sticky instance 0。"""
from __future__ import annotations

import logging
import time
from types import SimpleNamespace

import pytest

from src.unihive.api.tdx_quant_instance_pool import (
    TdxQuantInstancePool,
    TdxQuantPoolBusy,
    TdxQuantPoolTimeout,
    write_strategy_files,
)


def test_write_strategy_files_are_unique(tmp_path):
    paths = write_strategy_files(tmp_path, "unihive_gateway", 3)
    assert len(paths) == 3
    assert len(set(paths)) == 3
    from pathlib import Path

    names = {Path(p).name for p in paths}
    assert names == {"unihive_gateway_0.py", "unihive_gateway_1.py", "unihive_gateway_2.py"}
    for p in paths:
        assert Path(p).exists()


def test_write_strategy_files_sanitizes_id(tmp_path):
    paths = write_strategy_files(tmp_path, "a/b c", 1)
    assert "a_b_c_0.py" in paths[0]


def test_pool_rejects_over_cap():
    with pytest.raises(ValueError, match="cap"):
        TdxQuantInstancePool(
            n=9,
            tqcenter_dir="x",
            strategy_paths=[f"{i}.py" for i in range(9)],
        )


class _HangConn:
    def send(self, _msg):
        return None

    def poll(self, timeout):
        time.sleep(min(timeout, 0.02))
        return False

    def recv(self):
        raise RuntimeError("hang conn should not recv")

    def close(self):
        return None


class _OkConn:
    def __init__(self):
        self.last = None

    def send(self, msg):
        self.last = msg

    def poll(self, _timeout):
        return True

    def recv(self):
        return {"ok": True, "data": {"ErrorId": "0", "sticky_probe": self.last}}

    def close(self):
        return None


def _alive_proc():
    return SimpleNamespace(is_alive=lambda: True, pid=4242)


def test_call_timeout_respawns_instance():
    pool = TdxQuantInstancePool(
        n=1, tqcenter_dir="x", strategy_paths=["a.py"], ready_timeout_sec=1
    )
    spawned: list[int] = []

    def fake_spawn(w):
        spawned.append(w.index)
        w.conn = _HangConn()
        w.proc = _alive_proc()

    pool._spawn = fake_spawn  # type: ignore[method-assign]
    pool._workers[0].conn = _HangConn()
    pool._workers[0].proc = _alive_proc()

    with pytest.raises(TdxQuantPoolTimeout):
        pool.call("get_user_sector", {}, timeout=0.05)
    assert spawned == [0]


def test_sticky_goes_to_instance_zero():
    pool = TdxQuantInstancePool(
        n=2, tqcenter_dir="x", strategy_paths=["a.py", "b.py"]
    )
    zero = _OkConn()
    one = _OkConn()
    pool._workers[0].conn = zero
    pool._workers[0].proc = _alive_proc()
    pool._workers[1].conn = one
    pool._workers[1].proc = _alive_proc()
    pool._spawn = lambda w: None  # type: ignore[method-assign]

    data = pool.call("formula_zb", {"code": "1"}, timeout=1, sticky=True)
    assert data["ErrorId"] == "0"
    assert zero.last["method"] == "formula_zb"
    assert one.last is None


def test_non_sticky_uses_free_instance():
    pool = TdxQuantInstancePool(
        n=2, tqcenter_dir="x", strategy_paths=["a.py", "b.py"]
    )
    zero = _OkConn()
    one = _OkConn()
    pool._workers[0].conn = zero
    pool._workers[0].proc = _alive_proc()
    pool._workers[1].conn = one
    pool._workers[1].proc = _alive_proc()
    pool._spawn = lambda w: None  # type: ignore[method-assign]
    assert pool._workers[0].lock.acquire(blocking=False)
    try:
        pool.call("get_market_snapshot", {"stock_code": "600519.SH"}, timeout=1)
        assert one.last["method"] == "get_market_snapshot"
        assert zero.last is None
    finally:
        pool._workers[0].lock.release()


def test_all_busy_raises():
    pool = TdxQuantInstancePool(
        n=1, tqcenter_dir="x", strategy_paths=["a.py"]
    )
    assert pool._workers[0].lock.acquire(blocking=False)
    try:
        with pytest.raises(TdxQuantPoolBusy):
            pool.call("get_user_sector", {}, timeout=1, acquire_timeout=0.02)
    finally:
        pool._workers[0].lock.release()


# --- 关停协议: 等 worker 回 "closed" 再决定杀不杀 -------------------------


class _AckConn:
    """只回一条回执的管道替身。"""

    def __init__(self, replies):
        self._replies = list(replies)
        self.sent: list[dict] = []
        self.closed = False

    def send(self, msg):
        self.sent.append(msg)

    def poll(self, timeout):
        if self._replies:
            return True
        time.sleep(min(timeout, 0.01))
        return False

    def recv(self):
        return self._replies.pop(0)

    def close(self):
        self.closed = True


class _FakeProc:
    def __init__(self, *, dies_on_join: bool):
        self.alive = True
        self.dies_on_join = dies_on_join
        self.killed = False
        self.joins: list[float | None] = []

    def is_alive(self):
        return self.alive

    def join(self, timeout=None):
        self.joins.append(timeout)
        if self.dies_on_join:
            self.alive = False

    def kill(self):
        self.killed = True
        self.alive = False


def _pool(n: int = 1) -> TdxQuantInstancePool:
    return TdxQuantInstancePool(
        n=n, tqcenter_dir="x", strategy_paths=[f"{i}.py" for i in range(n)]
    )


def test_teardown_waits_for_ack_and_does_not_kill():
    pool = _pool()
    worker = pool._workers[0]
    conn = _AckConn([{"ok": True, "event": "closed"}])
    proc = _FakeProc(dies_on_join=True)
    worker.conn, worker.proc = conn, proc

    pool._teardown(worker)

    assert conn.sent == [{"op": "stop"}]
    assert conn.closed is True
    assert proc.killed is False
    # 收到回执 = CloseConnect 已完成, 这里应该用长等待而不是 2s 短等待
    assert proc.joins[0] == 5.0


def test_teardown_kills_when_ack_never_arrives():
    """worker 卡在 DLL 里不会读 stop: 短等之后必须 kill, 否则关停挂死。"""
    pool = _pool()
    worker = pool._workers[0]
    conn = _AckConn([])
    proc = _FakeProc(dies_on_join=False)
    worker.conn, worker.proc = conn, proc

    pool._teardown(worker, ack_timeout=0.05)

    assert conn.sent == [{"op": "stop"}]
    assert conn.closed is True
    assert proc.killed is True


def test_stop_sends_stop_to_every_worker():
    pool = _pool(2)
    conns = []
    for worker in pool._workers:
        conn = _AckConn([{"ok": True, "event": "closed"}])
        worker.conn = conn
        worker.proc = _FakeProc(dies_on_join=True)
        conns.append(conn)

    pool.stop()

    assert all(c.sent == [{"op": "stop"}] for c in conns)
    assert all(c.closed for c in conns)


# ========== 2026-11-25: sticky 实例不能被行情调用挤掉 ==========


def _idle_pool(n: int = 2) -> TdxQuantInstancePool:
    return TdxQuantInstancePool(
        n=n, tqcenter_dir="x", strategy_paths=[f"{i}.py" for i in range(n)]
    )


def test_non_sticky_prefers_non_zero_instance():
    """非 sticky 从 1 号开始扫, 0 号留给公式/交易。"""
    pool = _idle_pool()
    assert pool._acquire(sticky=False, wait=0.0) == 1
    assert pool._acquire(sticky=False, wait=0.0) == 0


def test_sticky_waits_instead_of_failing_when_worker_0_busy():
    """0 号被行情临时占住时, sticky 应等它释放, 而不是 50ms 就报 busy。"""
    import threading

    pool = _idle_pool()
    assert pool._acquire(sticky=False, wait=0.0) == 1
    pool._workers[0].lock.acquire()  # 模拟一个行情调用占住 0 号
    timer = threading.Timer(0.15, pool._workers[0].lock.release)
    timer.start()
    try:
        assert pool._acquire(sticky=True, wait=1.0) == 0
    finally:
        timer.join()
        pool._workers[0].lock.release()


def test_sticky_still_fails_when_worker_0_stuck():
    """0 号超过等待上限仍未释放 → 仍然报 busy, 不无限阻塞。"""
    pool = _idle_pool()
    pool._workers[0].lock.acquire()
    try:
        with pytest.raises(TdxQuantPoolBusy):
            pool._acquire(sticky=True, wait=0.05)
    finally:
        pool._workers[0].lock.release()


# ===== 2026-11-25: worker 背着父进程重连 (run_id 变化) 必须留痕 =====
# tqcenter 的 get_user_sector 等会在内部失败时 _reInitialize() 并吞异常,
# 下一次调用自己 InitConnect —— 旧 run_id 的 CloseConnect 永不发出, 终端
# 「TQ 策略管理」多一条常驻记录。父进程唯一能看到的信号就是回包里的 run_id。


class _RunIdConn(_OkConn):
    """回包里带 run_id, 模拟 worker 每次调用回报当前连接号。"""

    def __init__(self, run_id):
        super().__init__()
        self._run_id = run_id

    def recv(self):
        reply = super().recv()
        reply["run_id"] = self._run_id
        return reply


def test_call_warns_when_worker_re_registers(caplog):
    pool = _idle_pool(1)
    worker = pool._workers[0]
    worker.conn = _RunIdConn(44)
    worker.proc = _alive_proc()
    worker.run_id = 2
    pool._spawn = lambda w: None  # type: ignore[method-assign]

    with caplog.at_level(logging.WARNING):
        pool.call("get_sector_list", {}, timeout=1)

    assert "re-registered behind our back" in caplog.text
    assert "run_id 2 -> 44" in caplog.text
    assert worker.run_id == 44


def test_call_silent_when_run_id_unchanged(caplog):
    pool = _idle_pool(1)
    worker = pool._workers[0]
    worker.conn = _RunIdConn(44)
    worker.proc = _alive_proc()
    worker.run_id = 44
    pool._spawn = lambda w: None  # type: ignore[method-assign]

    with caplog.at_level(logging.WARNING):
        pool.call("get_sector_list", {}, timeout=1)

    assert "re-registered" not in caplog.text
    assert worker.run_id == 44


def test_call_ignores_missing_or_invalid_run_id(caplog):
    """旧 worker / 异常回包没有 run_id: 不误报, 也不把 -1 写进状态。"""
    pool = _idle_pool(1)
    worker = pool._workers[0]
    worker.conn = _OkConn()
    worker.proc = _alive_proc()
    worker.run_id = 7
    pool._spawn = lambda w: None  # type: ignore[method-assign]

    with caplog.at_level(logging.WARNING):
        pool.call("get_sector_list", {}, timeout=1)

    assert "re-registered" not in caplog.text
    assert worker.run_id == 7
