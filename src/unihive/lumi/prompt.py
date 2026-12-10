"""给 HERMES 的指令模板。

现在 HERMES 只做一件事: 跑一条命令, 报告成功与否。真正的十几步在
:mod:`unihive.lumi.driver` 里写死 —— 让模型逐步执行时, 每一步之间都有
一次模型往返 (≈2s), 发送阶段七步下来 LUMI 要占着前台 15~20 秒。

问题**不进 prompt**: 它走 ``--question-file``, 免得被模型转述或改写。
回答也**不走 stdout**: 驱动写进 ``--answer-file``, 绕开两跳 shell 的编码
问题 (GBK 控制台把中文答案变成乱码是真实踩过的坑)。

命令里用 ``-m src.unihive.lumi.driver``, 所以 agent 的工作目录必须是仓库根
(见 ``config/lumi_broker.yaml`` 的 ``hermes.workspace``), 并且必须带
``--ignore-rules``, 否则仓库的 AGENTS.md 会被注入到这个「跑一条命令」的
任务里, 既费 token 又干扰判断。
"""
from __future__ import annotations

import shlex

from .config import BrokerSettings

_HEADER = """你是命令执行代理。

任务：运行下面这一条命令，然后按规则回复。不要做命令以外的任何事 ——
不要探索目录、不要读别的文件、不要截图、不要自己回答问题。

命令（原样执行，不要改动任何字符）：
{command}

"""

_RULES = """规则：
- 命令退出码为 0 时，只输出 OK 两个字符，不要输出任何其他内容。
- 命令退出码非 0 时，只输出一行：ERROR: <stderr 的最后一行>。
- 命令可能要跑十几秒，不要中途打断，也不要重复执行。
"""


def build_command(
    *,
    python_exe: str,
    question_file: str,
    answer_file: str,
    config_path: str,
    new_chat: bool = True,
    timeout_sec: float | None = None,
) -> str:
    """拼出驱动命令行。

    命令最终会被 HERMES 的 terminal 工具塞进 bash 脚本执行, 所以路径统一
    换成正斜杠 (Windows 的 Python 也认), 再用 ``shlex.quote`` 处理空格等
    特殊字符。双引号里夹着反斜杠的 Windows 路径, 经模型转述 + bash 解析后
    会出现 ``unexpected EOF while looking for matching`` 之类的报错。
    """

    def _arg(value: str) -> str:
        return shlex.quote(str(value).replace("\\", "/"))

    parts = [
        _arg(python_exe),
        "-m",
        "src.unihive.lumi.driver",
        "--question-file",
        _arg(question_file),
        "--answer-file",
        _arg(answer_file),
        "--config",
        _arg(config_path),
    ]
    if not new_chat:
        parts.append("--reuse-chat")
    if timeout_sec is not None:
        parts += ["--timeout-sec", f"{timeout_sec:g}"]
    return " ".join(parts)


def build_prompt(command: str) -> str:
    return _HEADER.format(command=command) + _RULES


def resolve_click_point(
    bounds: dict | None, settings: BrokerSettings
) -> tuple[int, int] | None:
    """把「新对话」的窗口内偏移换算成屏幕绝对坐标。

    ``bounds`` 是 ``agent-desktop list-windows`` 里那个窗口的
    ``{"x","y","width","height"}``。缺字段就返回 None, 由调用方决定报错。
    """
    if not isinstance(bounds, dict):
        return None
    try:
        origin_x = float(bounds["x"])
        origin_y = float(bounds["y"])
    except (KeyError, TypeError, ValueError):
        return None
    dx, dy = settings.lumi.new_chat_offset
    return round(origin_x + dx), round(origin_y + dy)
