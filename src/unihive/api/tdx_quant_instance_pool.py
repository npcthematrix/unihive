"""多个 TQ 策略实例 (各一进程, 各一个 run_id)。

父进程不加载 TPythClient.dll。超时可以杀掉卡住的子进程再拉起来,
这是线程池做不到的 (asyncio.wait_for 杀不掉已进 DLL 的线程)。
"""
from __future__ import annotations

import logging
import multiprocessing as mp
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from ..models.tdx_quant_config import MAX_STRATEGY_INSTANCES
from .tdx_quant_worker import worker_main

logger = logging.getLogger(__name__)

_MAX_INSTANCES = MAX_STRATEGY_INSTANCES
_READY_TIMEOUT_SEC = 60.0
# 正常 stop() 时等 worker 回 "closed" 的上限。CloseConnect 是同步 DLL 调用,
# TQ 降级时会卡几秒; 等不到就 kill 会把 run 留在 TQ 里 (僵尸记录)。
_CLOSE_ACK_TIMEOUT_SEC = 10.0
# 超时重生时的等待上限。实测 CloseConnect 稳定要 ~1.6s (2026-11-25 直连
# TQ 探针 3 轮: 1.63/1.61/1.62s), 2s 只剩 0.4s 余量 —— 健康循环每次重连
# 都走这条路, 余量不够时 kill 会白白留下一条 run 记录。给到 6s: 重生延迟
# 最多多 4s, 换 run 记录不漏。
_RESPAWN_ACK_TIMEOUT_SEC = 6.0
# sticky (公式/交易) 等 0 号实例的上限。上层已用 _formula_lock/_trade_lock
# 串行化, 这里只需等占用者跑完; 超过这个时间仍未释放才认为真的卡死。
_STICKY_ACQUIRE_TIMEOUT_SEC = 3.0


class TdxQuantPoolBusy(Exception):
    """所有策略实例都在忙, 新请求应快速失败。"""


class TdxQuantPoolTimeout(TimeoutError):
    """某个策略实例在 timeout 内没有返回; 该实例已被杀掉并重建。"""


@dataclass
class _Worker:
    index: int
    strategy_path: str
    proc: Any = None
    conn: Any = None
    #: TQ 侧连接标识 (InitConnect 返回)。终端「TQ 策略管理」里每一行就是一个
    #: run_id; 只有 CloseConnect 能把它删掉, 所以 run_id 是排查残留的唯一线索。
    run_id: int = -1
    lock: threading.Lock = field(default_factory=threading.Lock)


class TdxQuantInstancePool:
    """N 个 spawn 子进程, 每个 initialize 一个独立 .py 策略路径。"""

    def __init__(
        self,
        *,
        n: int,
        tqcenter_dir: str,
        strategy_paths: list[str],
        ready_timeout_sec: float = _READY_TIMEOUT_SEC,
    ) -> None:
        if n < 1:
            raise ValueError("strategy_instances must be >= 1")
        if n > _MAX_INSTANCES:
            raise ValueError(f"strategy_instances cap is {_MAX_INSTANCES}")
        if len(strategy_paths) != n:
            raise ValueError("strategy_paths length must equal n")
        self._n = n
        self._tqcenter_dir = tqcenter_dir
        self._strategy_paths = list(strategy_paths)
        self._ready_timeout_sec = ready_timeout_sec
        self._ctx = mp.get_context("spawn")
        self._workers: list[_Worker] = [
            _Worker(index=i, strategy_path=strategy_paths[i]) for i in range(n)
        ]

    @property
    def size(self) -> int:
        return self._n

    def snapshot(self) -> dict[str, Any]:
        rows = []
        for w in self._workers:
            alive = bool(w.proc is not None and w.proc.is_alive())
            rows.append({
                "index": w.index,
                "pid": int(w.proc.pid) if alive and w.proc is not None else None,
                "alive": alive,
                "busy": w.lock.locked(),
                "strategy_path": w.strategy_path,
                "run_id": w.run_id,
            })
        return {"instances": rows, "size": self._n}

    def start(self) -> None:
        errors: list[str] = []
        for w in self._workers:
            try:
                self._spawn(w)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"instance {w.index}: {exc}")
        if errors:
            self.stop()
            raise RuntimeError("; ".join(errors))

    def stop(self) -> None:
        # 各 worker 的关闭互不依赖, 并行等 ack: 串行的话最坏情况是 N×10s。
        threads = [
            threading.Thread(target=self._teardown, args=(w,), daemon=True)
            for w in self._workers
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    def restart(self) -> None:
        self.stop()
        self.start()

    def call(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout: float,
        sticky: bool = False,
        acquire_timeout: float = 0.05,
    ) -> Any:
        """同步调用。sticky=True 固定打到 instance 0 (公式会话 / 交易)。"""
        # sticky 等 0 号实例可以久一点: 公式/交易已被上层 _formula_lock /
        # _trade_lock 串行化, 不存在排队风暴; 0 号被行情调用临时占住时应该
        # 等它跑完, 而不是 50ms 就报 busy 让公式调用失败。
        wait = acquire_timeout
        if sticky:
            wait = max(acquire_timeout, min(timeout, _STICKY_ACQUIRE_TIMEOUT_SEC))
        idx = self._acquire(sticky=sticky, wait=wait)
        w = self._workers[idx]
        try:
            if w.conn is None or w.proc is None or not w.proc.is_alive():
                self._spawn(w)
            w.conn.send({"op": "call", "method": method, "params": params or {}})
            if not w.conn.poll(timeout):
                logger.warning(
                    "tdx_quant instance %s (%s) timed out on %s after %.1fs; respawning",
                    w.index, w.strategy_path, method, timeout,
                )
                self._spawn(w)
                raise TdxQuantPoolTimeout(
                    f"strategy instance {w.index} timed out on {method}"
                )
            reply = w.conn.recv()
            if not reply or not reply.get("ok"):
                raise RuntimeError(reply.get("error") if reply else "empty reply")
            self._note_run_id(w, reply.get("run_id"))
            return reply.get("data")
        finally:
            w.lock.release()

    def _note_run_id(self, w: _Worker, raw: Any) -> None:
        """发现 worker 背着父进程重新 InitConnect 时报警。

        tqcenter 的若干方法在内部失败时会 ``_reInitialize()`` 并吞掉异常,
        下一次调用就自己重连 —— 旧 run_id 的 CloseConnect 永远不会发出,
        终端「TQ 策略管理」里于是多一条常驻记录。父进程只能在回包里看到
        run_id 变了, 及时记一条 WARNING 供排查 (2026-11-25 实测)。
        """
        try:
            run_id = int(raw)
        except (TypeError, ValueError):
            return
        if run_id <= 0 or run_id == w.run_id:
            return
        logger.warning(
            "tdx_quant instance %s re-registered behind our back "
            "(run_id %s -> %s): the previous TQ strategy record stays in "
            "the terminal",
            w.index, w.run_id, run_id,
        )
        w.run_id = run_id

    def _acquire(self, *, sticky: bool, wait: float) -> int:
        if sticky:
            if not self._workers[0].lock.acquire(timeout=wait):
                raise TdxQuantPoolBusy("sticky instance 0 is busy")
            return 0
        # 非 sticky 从 1 号开始扫, 0 号留给 sticky: 顺序遍历会让每一路行情
        # 都先占 0 号, 公式/交易随后只能报 busy (2026-11-25 实测)。
        order = self._workers[1:] + self._workers[:1]
        deadline = time.monotonic() + max(0.0, wait)
        while True:
            for w in order:
                if w.lock.acquire(blocking=False):
                    return w.index
            if time.monotonic() >= deadline:
                raise TdxQuantPoolBusy("all strategy instances busy")
            time.sleep(0.005)

    def _spawn(self, w: _Worker) -> None:
        self._teardown(w, ack_timeout=_RESPAWN_ACK_TIMEOUT_SEC)
        parent_conn, child_conn = self._ctx.Pipe()
        spec = {
            "tqcenter_dir": self._tqcenter_dir,
            "strategy_path": w.strategy_path,
        }
        proc = self._ctx.Process(
            target=worker_main,
            args=(child_conn, spec),
            name=f"unihive-tdx-quant-{w.index}",
            daemon=True,
        )
        proc.start()
        child_conn.close()
        w.proc = proc
        w.conn = parent_conn
        if not parent_conn.poll(self._ready_timeout_sec):
            self._teardown(w)
            raise TimeoutError(
                f"strategy instance {w.index} did not become ready in "
                f"{self._ready_timeout_sec:.0f}s"
            )
        reply = parent_conn.recv()
        if not reply or not reply.get("ok"):
            err = (reply or {}).get("error") or "initialize failed"
            self._teardown(w)
            raise RuntimeError(f"instance {w.index} initialize: {err}")
        w.run_id = int(reply.get("run_id", -1) or -1)
        # WARNING 而非 INFO: 默认日志级别是 WARNING, 而这条是排查「终端里
        # 为什么有几十条 TQ 连接」的唯一审计线索 —— 每次 InitConnect 都在
        # 终端策略管理器里新增一行, 只有对应 run_id 的 CloseConnect 能删掉。
        logger.warning(
            "tdx_quant instance %s connected (run_id=%s, pid=%s)",
            w.index, w.run_id, getattr(proc, "pid", "?"),
        )

    def _teardown(self, w: _Worker, *, ack_timeout: float = _CLOSE_ACK_TIMEOUT_SEC) -> None:
        """让 worker 自己 tq.close() 并等它回执, 等不到才 kill。

        旧实现固定 ``join(2.0)`` 后 kill: CloseConnect 慢一点就被砍断,
        TQ 侧的 run 记录关不掉, 量化终端里越积越多。现在 worker 在
        ``tq.close()`` 之后回 ``{"event": "closed"}``, 收到就证明 DLL 侧
        已经注销, 剩下的只是解释器退出, 可以安心多等一会儿。
        """
        conn, proc = w.conn, w.proc
        w.conn = None
        w.proc = None
        closed = False
        if conn is not None and proc is not None and proc.is_alive():
            try:
                conn.send({"op": "stop"})
            except Exception:
                pass
            deadline = time.monotonic() + max(0.0, ack_timeout)
            while time.monotonic() < deadline:
                try:
                    if not conn.poll(0.1):
                        continue
                    reply = conn.recv()
                except Exception:
                    break
                if isinstance(reply, dict) and reply.get("event") == "closed":
                    closed = True
                    break
        if closed:
            # 与 connected 同为 WARNING: grep "tdx_quant instance" 即可核对
            # 每次 InitConnect 都有配对的 CloseConnect。
            logger.warning(
                "tdx_quant instance %s disconnected (run_id=%s, CloseConnect acked)",
                w.index, w.run_id,
            )
        if conn is not None:
            # 关掉父端: 万一 worker 没收到 stop (管道满/竞态), 它阻塞的
            # recv() 会拿到 EOF, 同样会跳出循环去 tq.close()。
            try:
                conn.close()
            except Exception:
                pass
        if proc is not None:
            # 已回执 = CloseConnect 跑完, 进程只剩收尾, 给足时间不杀;
            # 没回执 = 卡在 DLL 里, 短等即杀。
            proc.join(timeout=5.0 if closed else 2.0)
            if proc.is_alive():
                logger.warning(
                    "tdx_quant instance %s did not close in %.1fs; killing "
                    "(run_id=%s may stay registered in the TQ terminal)",
                    w.index, ack_timeout, w.run_id,
                )
                proc.kill()
                proc.join(timeout=1.0)


def write_strategy_files(base_dir: Path, strategy_id: str, n: int) -> list[str]:
    """为每个实例写一个独立 .py, 作为 tq.initialize(path) 的策略身份。

    initialize 文档用 ``__file__`` 当策略键; 网关以前传入 tdx 安装目录,
    多实例会撞 ErrorId=12 同名策略。各写一个空策略文件可避开。
    """
    base_dir.mkdir(parents=True, exist_ok=True)
    paths: list[str] = []
    safe_id = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in strategy_id) or "gw"
    for i in range(n):
        path = base_dir / f"{safe_id}_{i}.py"
        if not path.exists():
            path.write_text(
                f"# unihive tdx_quant strategy instance {i} ({safe_id})\n",
                encoding="utf-8",
            )
        paths.append(str(path.resolve()))
    return paths
