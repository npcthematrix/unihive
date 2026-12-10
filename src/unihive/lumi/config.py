"""``config/lumi_broker.yaml`` 的读取与解析。

设计取向: **缺文件/缺字段一律退回默认值**, 不让一个可选的本地桥接功能
把整个网关拖成启动失败。这与 ``config/upstreams.yaml`` 的严格解析相反 ——
上游配置错了会让数据错, 这里错了只是页面用不了。
"""
from __future__ import annotations

import logging
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from ..core.config_db import resolve_project_path

logger = logging.getLogger(__name__)

DEFAULT_CONFIG = "config/lumi_broker.yaml"
ENV_CONFIG_PATH = "UNIHIVE_LUMI_BROKER_YAML"
ENV_HERMES_EXE = "UNIHIVE_HERMES_EXE"

DEFAULT_TIMEOUT_SEC = 180.0
DEFAULT_MAX_QUESTION_CHARS = 2000
DEFAULT_MAX_ANSWER_CHARS = 100_000
DEFAULT_KEEP_JOBS = 50
#: 「新对话」按钮中心相对**窗口左上角**的偏移, 不是屏幕绝对坐标。
#: 2026-11-26 踩过: 早先按绝对坐标写死 (103,73), 窗口从 (0,0) 挪到
#: (223,27) 后, 那一下点在了盖在上面的浏览器窗口上, 整次提问 70 秒后失败。
DEFAULT_NEW_CHAT_OFFSET = (103, 73)


@dataclass(frozen=True)
class HermesSettings:
    """HERMES CLI 调用参数。"""

    exe: str = ""
    timeout_sec: float = DEFAULT_TIMEOUT_SEC
    toolsets: str = "terminal"
    workspace: str = ""


@dataclass(frozen=True)
class LumiSettings:
    """LUMI 桌面应用的定位参数。

    ``new_chat_offset`` 是**窗口内相对坐标**。LUMI 侧栏有三个同名「新对话」
    按钮, 无障碍树里是三胞胎, 语义点击永远 ``AMBIGUOUS_TARGET``, 只能物理
    点击; 而物理点击要绝对坐标, 所以运行时会用 ``list-windows`` 读到的窗口
    原点加上这个偏移现算。窗口移动/换分辨率都不影响, 只有改版改了侧栏布局
    才需要重新标定。
    """

    app: str = "lumi.exe"
    new_chat_offset: tuple[int, int] = DEFAULT_NEW_CHAT_OFFSET
    send_text: str = "发送消息"
    done_text: str = "复制 Markdown"
    #: 发送后立刻把焦点还给用户原来的窗口。写输入框 (set-value / type) 和
    #: 点「新对话」都要求 LUMI 是前台窗口, 做不到零占用; 但可以把占用从
    #: 「整个等待期 ~30s」压到「发送前的 2-3 秒」。
    #: 注意: 回答要能继续跑, LUMI 窗口不能被**完全遮挡**(Chromium 判定为
    #: occluded 后会节流, 实测卡住 5 分钟不动), 露出一点就行。
    restore_focus: bool = True


@dataclass(frozen=True)
class BrokerSettings:
    enabled: bool = True
    concurrency: int = 1
    keep_jobs: int = DEFAULT_KEEP_JOBS
    max_question_chars: int = DEFAULT_MAX_QUESTION_CHARS
    max_answer_chars: int = DEFAULT_MAX_ANSWER_CHARS
    db_path: Path = field(default_factory=lambda: Path("logs/lumi_broker.db"))
    hermes: HermesSettings = field(default_factory=HermesSettings)
    lumi: LumiSettings = field(default_factory=LumiSettings)


def _as_int(value: Any, default: int, *, minimum: int = 1) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed >= minimum else default


def _as_float(value: Any, default: float, *, minimum: float = 1.0) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed >= minimum else default


def _as_xy(value: Any, default: tuple[int, int]) -> tuple[int, int]:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return default
    try:
        return int(value[0]), int(value[1])
    except (TypeError, ValueError):
        return default


def resolve_hermes_exe(configured: str) -> str:
    """定位 HERMES 可执行文件。

    优先级: 配置 → ``UNIHIVE_HERMES_EXE`` → PATH 上的 ``hermes`` →
    ``%LOCALAPPDATA%/hermes/bin/hermes.exe``。最后一条是这台机器的
    安装位置, 让配置文件可以留空而不必把用户目录写进版本库。
    """
    for candidate in (configured, os.environ.get(ENV_HERMES_EXE, "")):
        if candidate and Path(candidate).exists():
            return str(Path(candidate))
    found = shutil.which("hermes")
    if found:
        return found
    local = os.environ.get("LOCALAPPDATA", "")
    if local:
        guess = Path(local) / "hermes" / "bin" / "hermes.exe"
        if guess.exists():
            return str(guess)
    return configured or "hermes"


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        logger.info("lumi_broker: %s 不存在, 使用默认配置", path)
        return {}
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("lumi_broker: 读取 %s 失败 (%s), 使用默认配置", path, exc)
        return {}
    return raw if isinstance(raw, dict) else {}


def config_path(explicit: str | Path | None = None) -> Path:
    raw = explicit or os.environ.get(ENV_CONFIG_PATH) or DEFAULT_CONFIG
    return resolve_project_path(raw, DEFAULT_CONFIG)


def load_settings(explicit: str | Path | None = None) -> BrokerSettings:
    """读配置。任何异常都退回默认值, 只记一条日志。"""
    path = config_path(explicit)
    raw = _read_yaml(path)

    hermes_raw = raw.get("hermes") if isinstance(raw.get("hermes"), dict) else {}
    lumi_raw = raw.get("lumi") if isinstance(raw.get("lumi"), dict) else {}
    limits_raw = raw.get("limits") if isinstance(raw.get("limits"), dict) else {}
    storage_raw = raw.get("storage") if isinstance(raw.get("storage"), dict) else {}

    # agent 的工作目录默认是仓库根: 它要跑 ``python -m src.unihive.lumi.driver``,
    # 模块路径相对仓库根解析。配合 ``--ignore-rules`` 不会注入 AGENTS.md。
    workspace = str(hermes_raw.get("workspace") or ".").strip() or "."
    workspace = str(Path(resolve_project_path(workspace, ".")).resolve())

    db_path = resolve_project_path(
        str(storage_raw.get("db_path") or "logs/lumi_broker.db"),
        "logs/lumi_broker.db",
    )

    return BrokerSettings(
        enabled=raw.get("enabled", True) is not False,
        concurrency=_as_int(raw.get("concurrency"), 1),
        keep_jobs=_as_int(raw.get("keep_jobs"), DEFAULT_KEEP_JOBS),
        max_question_chars=_as_int(
            limits_raw.get("max_question_chars"), DEFAULT_MAX_QUESTION_CHARS
        ),
        max_answer_chars=_as_int(
            limits_raw.get("max_answer_chars"), DEFAULT_MAX_ANSWER_CHARS
        ),
        db_path=db_path,
        hermes=HermesSettings(
            exe=resolve_hermes_exe(str(hermes_raw.get("exe") or "")),
            timeout_sec=_as_float(hermes_raw.get("timeout_sec"), DEFAULT_TIMEOUT_SEC),
            toolsets=str(hermes_raw.get("toolsets") or "terminal"),
            workspace=workspace,
        ),
        lumi=LumiSettings(
            app=str(lumi_raw.get("app") or "lumi.exe"),
            new_chat_offset=_as_xy(
                lumi_raw.get("new_chat_offset"), DEFAULT_NEW_CHAT_OFFSET
            ),
            send_text=str(lumi_raw.get("send_text") or "发送消息"),
            done_text=str(lumi_raw.get("done_text") or "复制 Markdown"),
            restore_focus=lumi_raw.get("restore_focus", True) is not False,
        ),
    )
