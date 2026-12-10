"""策略包装器 —— 网关拉起策略子进程时的入口 (纯 stdlib, 任意解释器可跑)。

为什么需要这一层
----------------

策略脚本自己的 ``main()`` 里通常写了 ``except KeyboardInterrupt`` +
``finally: tq.close()`` (见 TDXTKING.py)。但 Windows 上没有可靠的跨进程
Ctrl+C: 网关是 detached 进程, 没有控制台, ``GenerateConsoleCtrlEvent``
拿不到对方。``TerminateProcess`` 又会跳过 ``atexit`` —— tqcenter 的
``atexit`` 清理不跑, TdxW.exe 里可能残留策略注册, 下次启动撞 ErrorId=12。

所以用一个 **停止哨兵文件** + ``_thread.interrupt_main()``:

1. 网关在 ``<state>/<id>.stop`` 创建文件;
2. 本模块的看门线程发现文件 → 在主线程抛 ``KeyboardInterrupt``;
3. 策略自己的 ``except/finally`` 正常收尾, ``tq.close()`` 照常执行。

策略代码零改动。停止超时后网关仍会 ``taskkill /T /F`` 兜底。

用法 (由 ``StrategySupervisor`` 构造, 不面向用户)::

    python strategy_runner.py <script.py> <stop_file> [-- strategy args...]
"""
from __future__ import annotations

import _thread
import importlib.util
import sys
import threading
import time
import traceback
from pathlib import Path

POLL_SEC = 0.2
BANNER = "[unihive-strategy]"


def _watch_stop(stop_file: Path, done: threading.Event) -> None:
    """轮询停止哨兵; 命中后中断主线程。"""
    while not done.is_set():
        try:
            if stop_file.exists():
                print(f"{BANNER} stop requested ({stop_file.name})", flush=True)
                _thread.interrupt_main()
                return
        except OSError:  # 文件被删/权限抖动, 下一轮再试
            pass
        time.sleep(POLL_SEC)


def _load_module(script: Path):
    """按文件路径加载模块, 保证模块内 ``__file__`` 仍是策略自己的路径。

    ``tq.initialize(__file__)`` 用 ``__file__`` 当策略身份, 这里必须与直接
    ``python TDXTKING.py`` 完全一致, 否则会变成另一条策略注册。
    """
    module_name = f"unihive_strategy_{script.stem}"
    spec = importlib.util.spec_from_file_location(module_name, script)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {script}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def run(script: Path, stop_file: Path, extra_args: list[str]) -> int:
    if not script.is_file():
        print(f"{BANNER} script not found: {script}", flush=True)
        return 2

    sys.argv = [str(script), *extra_args]
    script_dir = str(script.parent)
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)

    try:
        module = _load_module(script)
    except SystemExit as exc:  # 模块顶层 sys.exit()
        return int(exc.code) if isinstance(exc.code, int) else 0
    except BaseException:  # noqa: BLE001 - 必须把 traceback 留给进程输出
        traceback.print_exc()
        return 1

    entry = getattr(module, "main", None)
    if not callable(entry):
        print(f"{BANNER} {script.name} has no callable main()", flush=True)
        return 2

    done = threading.Event()
    threading.Thread(
        target=_watch_stop, args=(stop_file, done), name="unihive-strategy-stop",
        daemon=True,
    ).start()

    code = 0
    try:
        entry()
    except KeyboardInterrupt:
        print(f"{BANNER} interrupted by stop request", flush=True)
    except SystemExit as exc:
        code = int(exc.code) if isinstance(exc.code, int) else 0
    except BaseException:  # noqa: BLE001
        traceback.print_exc()
        code = 1
    finally:
        done.set()
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.flush()
            except Exception:  # noqa: BLE001 - 退出路径不能再抛
                pass
    return code


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print(
            "usage: strategy_runner.py <script.py> <stop_file> [args...]",
            file=sys.stderr,
        )
        return 2
    script = Path(argv[1]).resolve()
    stop_file = Path(argv[2]).resolve()
    return run(script, stop_file, argv[3:])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
