"""TDX 策略进程监督器 —— 启动 / 停止 / 状态 / 日志 tail。

职责边界
--------

* 只做 **本机进程** 管理: 一个策略 = 一个 ``python strategy_runner.py`` 子进程。
  TQ 侧没有策略生命周期 API (tqcenter 只有 initialize/close 管 DLL 会话),
  所以"启动/停止"天然落在进程层。
* 策略独立运行, 网关关停不停止策略; 新网关通过持久化 PID 与创建时间接管。
* 状态以内存 Popen 句柄或持久化进程身份为准; 旧版进程显示为 ``orphan``。
* 日志只读。策略进程持有日志句柄时 Windows 不允许 truncate/rename, 所以
  这里不提供"清空", 也不自己写策略日志 (避免与策略的 FileHandler 重复)。
"""
from __future__ import annotations

import csv
import io
import json
import socket
from functools import wraps
import logging
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from ..core.config_db import resolve_project_path
from ..core.entity_edit import DangerousConfirmationRequired
from ..core.strategy_registry import StrategyRegistry, StrategySpec, load_registry

logger = logging.getLogger(__name__)

# 包装器是独立子进程入口 (纯 stdlib), 与 tdx_quant_worker 同属 api 包。
RUNNER_PATH = Path(__file__).resolve().parent.parent / "api" / "strategy_runner.py"

# 一次性 tail 的读取上限 (防止 100MB 日志把控制台拖死)。
_TAIL_BYTES = 256 * 1024
# 增量 tail 单次读取上限。
_INCREMENTAL_BYTES = 512 * 1024
# 文件头指纹长度 (字节): 识别日志被重写。
_SIG_BYTES = 64

_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


class StrategyNotFound(KeyError):
    """策略 id 不在注册表里。"""


class StrategyAlreadyRunning(RuntimeError):
    """该策略已有存活进程 (含 orphan)。"""


class StrategyStopping(StrategyAlreadyRunning):
    """该策略已在停止中。

    继承 StrategyAlreadyRunning: 启动一个正在停止的策略同样要拒绝, 老调用方
    按"已有存活进程"捕获仍然成立; 需要区分文案的地方 (HTTP 层) 先匹配本类。
    """


class StrategyNotRunning(RuntimeError):
    """该策略没有可停止的进程。"""


class StrategyRecoveryBlocked(RuntimeError):
    """终端不可用或旧进程未退出, 拒绝启动新的策略。"""


def _serialized(method):
    """同一策略的启停重启互斥, 不阻塞状态查询。"""
    @wraps(method)
    def wrapped(self, strategy_id, *args, **kwargs):
        with self._lock:
            lock = self._operations.setdefault(strategy_id, threading.RLock())
        if not lock.acquire(blocking=False):
            raise StrategyStopping(f"{strategy_id} is being operated on")
        try:
            return method(self, strategy_id, *args, **kwargs)
        finally:
            lock.release()
    return wrapped


def probe_terminal(port: int = 17709) -> dict[str, Any]:
    """检查终端进程和本地端口; 不初始化 DLL, 避免留下 TQ 会话。"""
    processes = []
    error = None
    if os.name == "nt":
        try:
            for image_name in ("TdxW.exe", "TQCenter.exe"):
                result = subprocess.run(
                    ["tasklist", "/V", "/FI", f"IMAGENAME eq {image_name}", "/FO", "CSV", "/NH"], capture_output=True,
                    text=True, errors="replace", timeout=5,
                    creationflags=_CREATE_NO_WINDOW, check=True,
                )
                for row in csv.reader(io.StringIO(result.stdout)):
                    if len(row) >= 2 and row[0].lower() in ("tqcenter.exe", "tdxw.exe"):
                        status = row[5] if len(row) > 5 else ""
                        responding = status.lower() not in ("not responding", "没有响应", "无响应", "未响应")
                        processes.append({"name": row[0], "pid": int(row[1]),
                                          "responding": responding, "state": status})
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            error = str(exc)
    else:
        error = "终端进程检测仅支持 Windows"
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            reachable = True
    except OSError:
        reachable = False
    unresponsive = any(not proc["responding"] for proc in processes)
    ready = bool(processes) and reachable and error is None and not unresponsive
    return {
        "status": "ok" if ready else "unknown" if error else "error",
        "processes": processes, "port": port, "port_reachable": reachable,
        "error": error,
        "message": (
            "终端进程存在且本地服务端口可达"
            if ready else "终端状态无法确认" if error
            else "终端程序未响应" if unresponsive
            else "未发现 TQCenter/TdxW 进程" if not processes
            else "终端进程存在, 但本地服务端口不可达"
        ),
    }


@dataclass
class _Runtime:
    popen: subprocess.Popen | None = None
    started_at: float | None = None
    exit_code: int | None = None
    exited_at: float | None = None
    stop_requested_at: float | None = None
    # 退出语义: "stop" = 我们叫停的 (含超时强杀), "crash" = 进程自己挂的。
    # 强杀时 taskkill 给的是退出码 1, 只看退出码会误报 crashed。
    exit_reason: str | None = None
    # 上一次停止是否走到了 taskkill (优雅退出超时)。
    stop_forced: bool = False


# ---------------------------------------------------------------------------
# pid 探活
# ---------------------------------------------------------------------------


def pid_alive(pid: int) -> bool:
    """进程是否还活着 (无 psutil 依赖)。

    Windows 用 ``OpenProcess(SYNCHRONIZE)`` + ``WaitForSingleObject(0)``:
    ``os.kill(pid, 0)`` 在 Windows 上不是探活, 会直接发 CTRL_C_EVENT。
    """
    if not pid or pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
    import ctypes  # noqa: PLC0415 - 仅 Windows 路径需要

    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    from ctypes import wintypes

    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    synchronize = 0x00100000
    handle = kernel32.OpenProcess(synchronize, False, int(pid))
    if not handle:
        return False
    try:
        return kernel32.WaitForSingleObject(handle, 0) == 0x102  # WAIT_TIMEOUT
    finally:
        kernel32.CloseHandle(handle)


def pid_create_time(pid: int) -> float | None:
    """进程创建时间 (epoch 秒); 取不到返回 None。

    pid 会被系统复用: 网关重启后状态文件里的 pid 可能已经属于一个毫不相干的
    进程。用 (pid, 创建时间) 一起比对, 才能确认"还是当初拉起的那个进程"。
    """
    if not pid or pid <= 0:
        return None
    if os.name != "nt":
        try:
            stat = Path(f"/proc/{int(pid)}/stat").read_text()
            ticks = int(stat.rsplit(")", 1)[1].split()[19])
            boot = float(Path("/proc/uptime").read_text().split()[0])
            hz = os.sysconf("SC_CLK_TCK")
            return time.time() - boot + ticks / hz
        except (OSError, ValueError, IndexError):
            return None
    import ctypes  # noqa: PLC0415 - 仅 Windows 路径需要
    from ctypes import wintypes  # noqa: PLC0415

    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    query_limited = 0x1000  # PROCESS_QUERY_LIMITED_INFORMATION
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE, *([ctypes.POINTER(wintypes.FILETIME)] * 4),
    ]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.OpenProcess(query_limited, False, int(pid))
    if not handle:
        return None
    try:
        created = wintypes.FILETIME()
        exited = wintypes.FILETIME()
        kernel = wintypes.FILETIME()
        user = wintypes.FILETIME()
        ok = kernel32.GetProcessTimes(
            handle,
            ctypes.byref(created),
            ctypes.byref(exited),
            ctypes.byref(kernel),
            ctypes.byref(user),
        )
        if not ok:
            return None
        ticks = (created.dwHighDateTime << 32) | created.dwLowDateTime
        # FILETIME: 1601-01-01 起的 100ns; 转 Unix epoch。
        return ticks / 10_000_000 - 11_644_473_600
    finally:
        kernel32.CloseHandle(handle)


# 创建时间比对的容差 (秒): 两次读取的浮点/时钟精度差。
_CTIME_TOLERANCE_SEC = 2.0


def _same_process(state: dict[str, Any] | None, pid: int) -> bool:
    """pid 存活, 且创建时间与状态文件记录的一致 (防 pid 复用误认/误杀)。

    状态文件没有 pid_ctime (旧版本写的) 时退回只看存活, 与旧行为一致;
    当前取不到创建时间同理, 不能因为查询失败就把真 orphan 当成已退出。
    """
    if not pid_alive(pid):
        return False
    recorded = state.get("pid_ctime") if state else None
    if recorded is None:
        return True
    actual = pid_create_time(pid)
    if actual is None:
        return True
    try:
        return abs(float(recorded) - actual) <= _CTIME_TOLERANCE_SEC
    except (TypeError, ValueError):
        return True


def _read_state(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _file_info(path: Path | None) -> dict[str, Any]:
    if path is None:
        return {"path": None, "exists": False, "size": 0, "mtime": None}
    try:
        st = path.stat()
    except OSError:
        return {"path": str(path), "exists": False, "size": 0, "mtime": None}
    return {
        "path": str(path),
        "exists": True,
        "size": st.st_size,
        "mtime": st.st_mtime,
    }


def _read_lines(path: Path, max_bytes: int) -> tuple[list[str], int, bool]:
    """读文件末尾 max_bytes 行; 返回 (lines, size, truncated)。"""
    try:
        size = path.stat().st_size
    except OSError:
        return [], 0, False
    start = max(0, size - max_bytes)
    with open(path, "rb") as fh:
        # start > 0 时多读前一个字节: 它是换行说明 start 恰好落在行首,
        # 首行是完整的, 不能丢; 否则首行是被截断的半行, 才丢。
        fh.seek(max(0, start - 1))
        data = fh.read()
    boundary_ok = start == 0 or data[:1] in (b"\n", b"\r")
    if start > 0:
        data = data[1:]
    lines = data.decode("utf-8", errors="replace").splitlines()
    if start > 0 and lines and not boundary_ok:
        lines = lines[1:]  # 首行被截断
    return lines, size, start > 0


def _head_signature(path: Path) -> str:
    """文件头指纹 (前 64 字节的十六进制)。

    用来识别"文件被截断/重写后又长过旧 offset": 此时 offset <= size, 单看
    offset 发现不了, 但文件头已经变了。
    """
    try:
        with open(path, "rb") as fh:
            return fh.read(_SIG_BYTES).hex()
    except OSError:
        return ""


def _read_incremental(
    path: Path, offset: int, max_bytes: int, sig: str | None = None
) -> tuple[list[str], int, int, bool, str]:
    """从 offset 读增量。

    返回 (lines, new_offset, size, reset, sig)。只消费到最后一个换行: 策略
    正在写的半行留到下一轮, 不会把一行切成两截; 多字节 UTF-8 字符也不会被
    切在字节中间。reset=True 表示文件被重写, 本次已从头读起, 前端应整体替换。
    """
    try:
        size = path.stat().st_size
    except OSError:
        return [], offset, 0, False, sig or ""
    current_sig = _head_signature(path)
    reset = False
    if offset > size:  # 文件被策略自己轮转/截断
        offset, reset = 0, True
    elif sig and offset > 0 and current_sig and not (
        current_sig.startswith(sig) or sig.startswith(current_sig)
    ):
        # 文件头变了: 被重写过, 且已经长过旧 offset
        offset, reset = 0, True
    with open(path, "rb") as fh:
        fh.seek(offset)
        data = fh.read(max_bytes)
    consumed = data
    if offset + len(data) < size or not data.endswith((b"\n", b"\r")):
        cut = max(data.rfind(b"\n"), data.rfind(b"\r"))
        if cut >= 0:
            consumed = data[: cut + 1]
        elif len(data) >= max_bytes:
            consumed = data  # 单行超过读取上限: 只能硬切, 否则永远读不动
        else:
            consumed = b""  # 半行, 等下一轮
    return (
        consumed.decode("utf-8", errors="replace").splitlines(),
        offset + len(consumed),
        size,
        reset,
        current_sig,
    )


class StrategySupervisor:
    """策略进程表。所有方法同步, 调用方用 ``asyncio.to_thread`` 包一层。"""

    def __init__(
        self,
        *,
        registry_loader: Callable[[], StrategyRegistry] = load_registry,
        state_dir: Path | None = None,
    ) -> None:
        self._load_registry = registry_loader
        self._lock = threading.RLock()
        self._runtimes: dict[str, _Runtime] = {}
        self._operations: dict[str, threading.RLock] = {}
        # 日志尾行缓存: 路径 → ((大小, mtime_ns), 最后一行)。见 _last_line。
        self._last_line_cache: dict[str, tuple[tuple[int, int], str]] = {}
        self._state_dir = Path(
            state_dir
            if state_dir is not None
            else resolve_project_path(None, "logs/strategies/state")
        )

    # -- 路径 ------------------------------------------------------------

    def _state_path(self, strategy_id: str) -> Path:
        return self._state_dir / f"{strategy_id}.json"

    def _stop_path(self, strategy_id: str) -> Path:
        return self._state_dir / f"{strategy_id}.stop"

    # -- 查询 ------------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        """页面列表: 每条策略的状态、pid、日志源、共享日志告警。"""
        registry = self._load_registry()
        collisions = registry.log_collisions()
        with self._lock:
            for sid in list(self._runtimes):
                self._reap_locked(sid)
            items = [
                self._item_locked(spec, collisions)
                for spec in registry.specs.values()
            ]
        return {
            "strategies": items,
            "errors": registry.errors,
            "scan_dirs": [str(p) for p in registry.scan_dirs],
            # 前端用它写"超时 N 秒后强制结束"的确认文案, 不写死数字。
            "stop_timeout_sec": registry.stop_timeout_sec,
        }

    def get_spec(self, strategy_id: str) -> StrategySpec:
        try:
            return self._load_registry().get(strategy_id)
        except KeyError:
            raise StrategyNotFound(strategy_id) from None

    def config_editor_path(self, strategy_id: str) -> Path | None:
        """策略目录里的 config-editor.html; 没有返回 None。"""
        return self.get_spec(strategy_id).config_editor

    def _item_locked(
        self, spec: StrategySpec, collisions: dict[str, list[str]]
    ) -> dict[str, Any]:
        rt = self._runtimes.get(spec.id) or _Runtime()
        state = _read_state(self._state_path(spec.id))
        orphan_pid: int | None = None
        if rt.popen is None and state is not None:
            candidate = int(state.get("pid") or 0)
            if _same_process(state, candidate):
                orphan_pid = candidate
            elif rt.exit_code is None:
                # 状态文件是上一个网关实例留下的, 进程早没了: 直接清掉,
                # 否则页面上会一直挂着一个不存在的 pid。
                self._cleanup_files(spec.id)
                state = None

        if rt.popen is not None:
            status = "stopping" if rt.stop_requested_at else "running"
        elif orphan_pid is not None:
            status = "stopping" if rt.stop_requested_at else (
                "running" if state.get("independent") else "orphan"
            )
        elif rt.exit_code not in (None, 0) and rt.exit_reason != "stop":
            status = "crashed"
        else:
            status = "stopped"

        started_at = rt.started_at or (
            float(state["started_at"]) if state and state.get("started_at") else None
        )
        uptime = (
            max(0.0, time.time() - started_at)
            if status in ("running", "stopping", "orphan") and started_at
            else None
        )
        shared = collisions.get(str(spec.log_file), []) if spec.log_file else []
        return {
            "id": spec.id,
            "name": spec.name,
            "script": str(spec.script),
            "description": spec.description,
            "status": status,
            "pid": (
                rt.popen.pid
                if rt.popen is not None
                else orphan_pid
            ),
            "started_at": started_at,
            "uptime_sec": uptime,
            "exit_code": rt.exit_code,
            "exited_at": rt.exited_at,
            "stop_forced": rt.stop_forced,
            "dangerous": spec.dangerous,
            "registered": spec.registered,
            "log_file": str(spec.log_file) if spec.log_file else None,
            # 策略目录里的参数编辑器; 前端「策略配置」按钮据此启停。
            "config_editor": (
                str(spec.config_editor) if spec.config_editor else None
            ),
            "log_sources": {
                "file": _file_info(spec.log_file),
                "stdout": _file_info(spec.stdout_file),
            },
            "log_shared_with": [sid for sid in shared if sid != spec.id],
            "last_log_line": self._last_line(spec),
        }

    def _last_line(self, spec: StrategySpec) -> str:
        """最后一个非空日志行 (只读尾部 8KB)。

        监控页每 10 秒拉一次快照, 每次都重读每个策略的日志尾部是纯重复 I/O;
        按 (路径, 大小, mtime) 缓存 —— 文件没变就直接复用上次结果。
        调用点在 ``_item_locked`` 内, 已持有 ``self._lock``。
        """
        for path in (spec.log_file, spec.stdout_file):
            if path is None:
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            if stat.st_size == 0:
                continue
            key = (stat.st_size, stat.st_mtime_ns)
            cache_key = str(path)
            cached = self._last_line_cache.get(cache_key)
            if cached is not None and cached[0] == key:
                line = cached[1]
            else:
                lines, _, _ = _read_lines(path, 8192)
                line = ""
                for candidate in reversed(lines):
                    if candidate.strip():
                        line = candidate.strip()[:200]
                        break
                self._last_line_cache[cache_key] = (key, line)
            if line:
                return line
        return ""
    # -- 启动 / 停止 ------------------------------------------------------

    @_serialized
    def start(self, strategy_id: str, *, confirm_dangerous: bool = False) -> dict[str, Any]:
        spec = self.get_spec(strategy_id)
        if spec.dangerous and not confirm_dangerous:
            raise DangerousConfirmationRequired([spec.id])

        with self._lock:
            rt = self._runtimes.setdefault(spec.id, _Runtime())
            self._reap_locked(spec.id)
            if rt.popen is not None and rt.stop_requested_at:
                raise StrategyStopping(f"{spec.id} is stopping; wait for it to exit")
            if rt.popen is not None or rt.stop_requested_at:
                raise StrategyAlreadyRunning(
                    f"{spec.id} is already running (pid={rt.popen.pid if rt.popen else '?'})"
                )
            state = _read_state(self._state_path(spec.id))
            if state is not None and _same_process(state, int(state.get("pid") or 0)):
                raise StrategyAlreadyRunning(
                    f"{spec.id} is still alive as orphan pid={state.get('pid')}; "
                    "stop it first"
                )
            self._spawn_locked(spec)
            return {"id": spec.id, "status": "running", "pid": rt.popen.pid}

    def _spawn_locked(self, spec: StrategySpec) -> None:
        rt = self._runtimes.setdefault(spec.id, _Runtime())
        self._state_dir.mkdir(parents=True, exist_ok=True)
        if spec.stdout_file is not None:
            spec.stdout_file.parent.mkdir(parents=True, exist_ok=True)
        if spec.log_file is not None:
            spec.log_file.parent.mkdir(parents=True, exist_ok=True)

        stop_file = self._stop_path(spec.id)
        try:
            stop_file.unlink()
        except FileNotFoundError:
            pass

        python = spec.python or sys.executable
        argv = [
            python,
            str(RUNNER_PATH),
            str(spec.script),
            str(stop_file),
            *spec.args,
        ]
        env = os.environ.copy()
        env.update(spec.env)
        env.setdefault("PYTHONUNBUFFERED", "1")
        env.setdefault("PYTHONIOENCODING", "utf-8")

        banner = (
            f"\n===== unihive start {time.strftime('%Y-%m-%d %H:%M:%S')} "
            f"{spec.script.name} =====\n"
        ).encode("utf-8")
        out = open(spec.stdout_file, "ab") if spec.stdout_file else subprocess.DEVNULL
        try:
            if hasattr(out, "write"):
                out.write(banner)
                out.flush()
            proc = subprocess.Popen(
                argv,
                cwd=str(spec.script.parent),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                creationflags=(_CREATE_NO_WINDOW | 0x00000008 | 0x00000200) if os.name == "nt" else 0,
                start_new_session=os.name != "nt",
                close_fds=True,
            )
        finally:
            if hasattr(out, "close"):
                out.close()  # 子进程已继承句柄

        rt.popen = proc
        rt.started_at = time.time()
        rt.exit_code = None
        rt.exited_at = None
        rt.stop_requested_at = None
        rt.exit_reason = None
        rt.stop_forced = False
        self._state_path(spec.id).write_text(
            json.dumps(
                {
                    "pid": proc.pid,
                    "independent": True,
                    "pid_ctime": pid_create_time(proc.pid),
                    "started_at": rt.started_at,
                    "script": str(spec.script),
                }
            ),
            encoding="utf-8",
        )
        logger.info("strategy %s started (pid=%s)", spec.id, proc.pid)

    @_serialized
    def stop(self, strategy_id: str) -> dict[str, Any]:
        registry = self._load_registry()
        try:
            spec = registry.get(strategy_id)
        except KeyError:
            raise StrategyNotFound(strategy_id) from None

        with self._lock:
            rt = self._runtimes.setdefault(spec.id, _Runtime())
            self._reap_locked(spec.id)
            proc = rt.popen
            if proc is None:
                state = _read_state(self._state_path(spec.id))
                pid = int(state.get("pid") or 0) if state else 0
                if not _same_process(state, pid):
                    # pid 已退出, 或已被别的进程复用: 不能误杀, 清掉过期状态文件
                    if state is not None and pid_alive(pid):
                        logger.warning(
                            "strategy %s: pid=%s reused by another process; "
                            "stale state dropped, not killing",
                            spec.id, pid,
                        )
                        self._cleanup_files(spec.id)
                    raise StrategyNotRunning(f"{spec.id} is not running")
            if rt.stop_requested_at:
                raise StrategyStopping(f"{spec.id} is already stopping")
            rt.stop_requested_at = time.time()
            rt.stop_forced = False

        if proc is None:
            return self._stop_reattached(spec, registry, rt, state, pid)

        stop_file = self._stop_path(spec.id)
        try:
            stop_file.touch()
        except OSError as exc:  # 目录被删/只读盘: 直接强杀
            logger.warning("strategy %s: cannot create stop sentinel: %s", spec.id, exc)
            self._kill_tree(proc)
            forced = True
        else:
            try:
                proc.wait(timeout=registry.stop_timeout_sec)
                forced = False
            except subprocess.TimeoutExpired:
                logger.warning(
                    "strategy %s did not stop in %.1fs; taskkill",
                    spec.id, registry.stop_timeout_sec,
                )
                self._kill_tree(proc)
                forced = True

        with self._lock:
            if proc.poll() is None:
                # 强杀也失败: 保留句柄与状态文件, 让用户能再点一次停止,
                # 而不是把进程从视野里抹掉 (那样只剩任务管理器能处理)。
                rt.stop_requested_at = None
                logger.error(
                    "strategy %s (pid=%s) survived taskkill; handle kept",
                    spec.id, proc.pid,
                )
                return {
                    "id": spec.id, "status": "running",
                    "forced": True, "still_alive": True,
                }
            # 等 wait 时不持锁: 快照线程可能已经回收过这条进程 (popen=None),
            # 也可能有人在这条缝里重新启动了策略 (popen=新句柄)。后者绝不能
            # 被这次停止的结论污染。
            if rt.popen is None or rt.popen is proc:
                rt.stop_forced = forced
            if rt.popen is proc:
                self._finalize_locked(spec.id, rt, proc.returncode)
        logger.info("strategy %s stopped (code=%s, forced=%s)", spec.id, proc.returncode, forced)
        return {"id": spec.id, "status": "stopped", "forced": forced}

    def _stop_reattached(self, spec, registry, rt, state, pid) -> dict[str, Any]:
        try:
            return self._stop_reattached_impl(spec, registry, rt, state, pid)
        finally:
            with self._lock:
                rt.stop_requested_at = None

    def _stop_reattached_impl(self, spec, registry, rt, state, pid) -> dict[str, Any]:
        forced = True
        if state.get("independent"):
            try:
                self._stop_path(spec.id).touch()
            except OSError:
                logger.warning("strategy %s: cannot create stop sentinel", spec.id)
            else:
                deadline = time.monotonic() + registry.stop_timeout_sec
                while _same_process(state, pid) and time.monotonic() < deadline:
                    time.sleep(0.05)
                forced = _same_process(state, pid)
        if forced and _same_process(state, pid):
            self._kill_pid(pid)
        deadline = time.monotonic() + 5
        while _same_process(state, pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        if _same_process(state, pid):
            # taskkill 失败: 保留状态文件, 否则这条进程就彻底失联了
            logger.error("strategy %s orphan pid=%s survived taskkill", spec.id, pid)
            return {
                "id": spec.id, "status": "orphan",
                "forced": True, "still_alive": True,
            }
        rt.exit_code = None
        rt.exited_at = time.time()
        rt.exit_reason = "stop"
        rt.stop_forced = forced
        self._cleanup_files(spec.id)
        logger.info("strategy %s reattached pid=%s stopped (forced=%s)", spec.id, pid, forced)
        return {"id": spec.id, "status": "stopped", "forced": forced}

    def diagnose(self, strategy_id: str, *, port: int = 17709) -> dict[str, Any]:
        spec = self.get_spec(strategy_id)
        with self._lock:
            self._reap_locked(spec.id)
            item = self._item_locked(spec, {})
        terminal = probe_terminal(port)
        alive = item["status"] in ("running", "orphan", "stopping")
        return {
            "id": spec.id, "checked_at": time.time(),
            "status": "ok" if alive and terminal["status"] == "ok"
                      else "error" if not alive or terminal["status"] == "error"
                      else "unknown",
            "process": {"status": "ok" if alive else "error",
                        "pid": item["pid"], "state": item["status"],
                        "message": "策略进程存活" if alive else "策略进程未运行"},
            "terminal": terminal,
            "can_restart": terminal["status"] == "ok" and item["status"] != "stopping",
            "note": "进程和端口检查不能确认登录、策略连接或业务线程是否正常; 请结合日志判断。",
        }

    @_serialized
    def restart(
        self, strategy_id: str, *, confirm_dangerous: bool = False,
        port: int = 17709,
    ) -> dict[str, Any]:
        spec = self.get_spec(strategy_id)
        # 确认及终端预检必须发生在停止旧策略之前。
        if spec.dangerous and not confirm_dangerous:
            raise DangerousConfirmationRequired([spec.id])
        diagnosis = self.diagnose(strategy_id, port=port)
        if not diagnosis["can_restart"]:
            raise StrategyRecoveryBlocked("终端不可用或策略正在停止; 请先恢复终端并重新诊断")
        forced = False
        try:
            stopped = self.stop(strategy_id)
            if stopped.get("still_alive"):
                raise StrategyRecoveryBlocked("旧策略进程未退出, 已取消重启")
            forced = stopped.get("forced", False)
        except StrategyNotRunning:
            pass
        if probe_terminal(port)["status"] != "ok":
            raise StrategyRecoveryBlocked("终端已不可用, 策略已停止, 请恢复终端后重新启动")
        result = self.start(strategy_id, confirm_dangerous=confirm_dangerous)
        return {**result, "forced": forced, "diagnosis": self.diagnose(strategy_id, port=port)}

    def stop_all(self) -> list[str]:
        """显式批量停止 (网关关停不调用); 单个失败不影响其余。"""
        with self._lock:
            ids = [
                sid for sid, rt in self._runtimes.items()
                if rt.popen is not None
            ]
        stopped: list[str] = []
        for sid in ids:
            try:
                self.stop(sid)
                stopped.append(sid)
            except (StrategyNotRunning, StrategyNotFound):
                pass
            except Exception as exc:  # noqa: BLE001 - 关停路径不能再抛
                logger.warning("strategy %s stop failed: %s", sid, exc)
        return stopped

    # -- 内部 -------------------------------------------------------------

    def _reap_locked(self, strategy_id: str) -> None:
        rt = self._runtimes.get(strategy_id)
        if rt is None or rt.popen is None:
            return
        code = rt.popen.poll()
        if code is None:
            return
        self._finalize_locked(strategy_id, rt, code)

    def _finalize_locked(self, strategy_id: str, rt: _Runtime, code: int | None) -> None:
        """记录一次进程退出, 并清掉 pid/哨兵文件。

        ``exit_reason`` 只能在这里定: 强杀时 taskkill 给的退出码是 1, 只看
        退出码会把"我们叫停的"误报成 ``crashed``。``stop()`` 等 ``wait`` 时
        不持锁, 快照线程可能已经先回收过一轮, 所以退出原因只写第一次。
        """
        if rt.exit_reason is None:
            rt.exit_reason = "stop" if rt.stop_requested_at is not None else "crash"
        rt.exit_code = code
        rt.exited_at = time.time()
        rt.popen = None
        rt.stop_requested_at = None
        self._cleanup_files(strategy_id)

    def _cleanup_files(self, strategy_id: str) -> None:
        for path in (self._stop_path(strategy_id), self._state_path(strategy_id)):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                pass

    @staticmethod
    def _kill_tree(proc: subprocess.Popen) -> None:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                creationflags=_CREATE_NO_WINDOW,
            )
        else:  # pragma: no cover - CI 在 Windows
            proc.kill()
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:  # pragma: no cover
            pass

    @classmethod
    def _kill_pid(cls, pid: int) -> None:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                creationflags=_CREATE_NO_WINDOW,
            )
        else:  # pragma: no cover
            try:
                os.kill(pid, 15)
            except OSError:
                pass

    # -- 日志 -------------------------------------------------------------

    def log_path(self, strategy_id: str, source: str = "auto") -> tuple[Path | None, str]:
        """解析实际要读的日志文件 (下载接口用, 不读内容)。"""
        spec = self.get_spec(strategy_id)
        return self._pick_source(spec, source)

    def tail(
        self,
        strategy_id: str,
        *,
        source: str = "auto",
        lines: int = 300,
        level: str | None = None,
        offset: int | None = None,
        sig: str | None = None,
    ) -> dict[str, Any]:
        spec = self.get_spec(strategy_id)
        path, resolved = self._pick_source(spec, source)
        if path is None:
            return {
                "source": resolved,
                "path": None,
                "size": 0,
                "offset": 0,
                "lines": [],
                "truncated": False,
                "sig": "",
                "reset": False,
            }
        reset = False
        if offset is not None:
            new_lines, new_offset, size, reset, file_sig = _read_incremental(
                path, max(0, offset), _INCREMENTAL_BYTES, sig
            )
            truncated = size - new_offset > 0
        else:
            new_lines, size, truncated = _read_lines(path, _TAIL_BYTES)
            new_offset = size
            new_lines = new_lines[-max(1, min(lines, 2000)):]
            file_sig = _head_signature(path)
        if level:
            needle = f" {level.upper()} "
            new_lines = [line for line in new_lines if needle in line]
        return {
            "source": resolved,
            "path": str(path),
            "size": size,
            "offset": new_offset,
            "lines": new_lines,
            "truncated": truncated,
            "sig": file_sig,
            "reset": reset,
        }

    @staticmethod
    def _pick_source(spec: StrategySpec, source: str) -> tuple[Path | None, str]:
        if source == "stdout":
            return spec.stdout_file, "stdout"
        if source == "file":
            return spec.log_file, "file"
        # auto: 策略自己的日志有内容就用它, 否则退回进程输出
        if spec.log_file is not None:
            try:
                if spec.log_file.stat().st_size > 0:
                    return spec.log_file, "file"
            except OSError:
                pass
        return spec.stdout_file, "stdout"
