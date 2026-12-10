"""子进程封装: 跑 ``hermes -z`` 与 ``agent-desktop``。

两个坑写在实现里, 别改回去:

1. **编码**。Windows 控制台默认 GBK, 子进程 stdout 会带 locale 编码。
   统一注入 ``PYTHONIOENCODING=utf-8`` + ``PYTHONUTF8=1``, 再按 utf-8
   解码 (``errors="replace"``), 否则中文答案会变成乱码或直接抛
   ``UnicodeDecodeError``。
2. **超时只能停客户端**。``hermes -z`` 是连到本机网关的 WebSocket 客户端,
   agent 那一轮跑在网关进程里; kill 掉 CLI 不保证网关侧立刻停手。所以
   超时的语义是「页面不再等」, 不是「LUMI 那边一定停下了」。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
from pathlib import Path

from .config import BrokerSettings

logger = logging.getLogger(__name__)

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class HermesError(RuntimeError):
    """HERMES 没跑通 (退出码非 0 / 可执行文件缺失)。"""


class HermesTimeout(HermesError):
    """超过墙钟上限。"""


def _env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return env


async def _run(
    argv: list[str],
    *,
    timeout: float,
    cwd: str | None = None,
    stdin_data: bytes | None = None,
) -> tuple[str, str]:
    """跑一个子进程, 返回 (stdout, stderr), 均为 utf-8 解码后的文本。"""
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE if stdin_data is not None else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=_env(),
            creationflags=_CREATE_NO_WINDOW,
        )
    except FileNotFoundError as exc:
        raise HermesError(f"找不到可执行文件: {argv[0]}") from exc

    try:
        out, err = await asyncio.wait_for(proc.communicate(stdin_data), timeout=timeout)
    except asyncio.TimeoutError:
        with _suppress():
            proc.kill()
        with _suppress():
            await proc.wait()
        raise HermesTimeout(f"超过 {timeout:.0f}s 未返回") from None

    return (
        (out or b"").decode("utf-8", errors="replace"),
        (err or b"").decode("utf-8", errors="replace"),
    )


class _suppress:
    """吞掉清理阶段的异常 (进程已退出 / 句柄已关)。"""

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return True


async def run_oneshot(
    settings: BrokerSettings,
    prompt: str,
    *,
    log_path: Path | None = None,
) -> str:
    """跑 ``hermes -z``, 返回最终回答 (stdout)。"""
    workspace = Path(settings.hermes.workspace)
    workspace.mkdir(parents=True, exist_ok=True)

    argv = [
        settings.hermes.exe,
        "--in",
        str(workspace),
        "-t",
        settings.hermes.toolsets,
        # 不注入 AGENTS.md / SOUL.md / 记忆 / 预加载技能。HERMES 会从 CWD
        # 向上找 AGENTS.md, 而 workspace 在仓库内 —— 不加这个开关, 网关
        # 的仓库规范会被塞进这个"点桌面"的任务里, 既费 token 又干扰判断。
        "--ignore-rules",
        "-z",
        prompt,
    ]
    logger.info("lumi_broker: 调用 HERMES (timeout=%.0fs)", settings.hermes.timeout_sec)
    out, err = await _run(argv, timeout=settings.hermes.timeout_sec)

    if log_path is not None:
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_path.write_text(
                "=== prompt ===\n" + prompt + "\n=== stderr ===\n" + err + "\n=== stdout ===\n" + out,
                encoding="utf-8",
            )
        except OSError as exc:  # 日志失败不能影响主流程
            logger.warning("lumi_broker: 写日志失败 %s (%s)", log_path, exc)

    text = out.strip()
    if not text:
        tail = err.strip()[-500:] or "stdout 为空"
        raise HermesError(f"HERMES 没有返回内容: {tail}")
    if text.startswith("ERROR:"):
        raise HermesError(text[:500])
    return text


async def probe_lumi(settings: BrokerSettings, *, timeout: float = 8.0) -> dict:
    """查 LUMI 是否在跑、是否最小化。返回 ``{running, minimized, title}``。"""
    exe = shutil.which("agent-desktop") or "agent-desktop"
    try:
        out, _ = await _run(
            [exe, "list-windows", "--app", settings.lumi.app], timeout=timeout
        )
    except (HermesError, HermesTimeout) as exc:
        return {"running": False, "minimized": False, "title": "", "error": str(exc)}

    try:
        payload = json.loads(out)
        windows = payload.get("data") or []
    except (ValueError, AttributeError):
        return {"running": False, "minimized": False, "title": "", "error": "无法解析 list-windows 输出"}

    if not windows:
        return {"running": False, "minimized": False, "title": "", "bounds": None}
    first = windows[0] if isinstance(windows[0], dict) else {}
    return {
        "running": True,
        "minimized": bool(first.get("minimized")),
        "title": str(first.get("title") or ""),
        # 屏幕坐标, 用来把「新对话」的窗口内偏移换算成绝对坐标。
        "bounds": first.get("bounds"),
    }


async def probe_hermes(settings: BrokerSettings, *, timeout: float = 8.0) -> dict:
    """``hermes --version`` 探活。约 1.7s, 只给 /status 用, 不进提问路径。"""
    try:
        out, _ = await _run([settings.hermes.exe, "--version"], timeout=timeout)
    except (HermesError, HermesTimeout) as exc:
        return {"ok": False, "version": "", "error": str(exc)}
    return {"ok": True, "version": out.strip().splitlines()[0] if out.strip() else ""}
