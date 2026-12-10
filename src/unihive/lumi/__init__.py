"""LUMI BROKER —— 把控制台问句转交给本机 LUMI (同花顺AI), 取回 Markdown 回答。

链路: 控制台 → 本包 → ``hermes -z`` (只负责跑一条命令) → ``driver`` → agent-desktop → lumi.exe。

拆成几个模块, 各自只有一件事:

* :mod:`config`  —— 读 ``config/lumi_broker.yaml``, 解析可执行文件与路径
* :mod:`driver`  —— 确定性驱动: 借焦点、写输入框、点发送、等回答、取剪贴板
* :mod:`prompt`  —— 给 HERMES 的一句话指令 (跑驱动 + 报告成功与否)
* :mod:`hermes`  —— 子进程封装: 超时 / 编码 / 日志
* :mod:`broker`  —— 单飞队列、任务状态机、SQLite 落库

这里不 import 任何 HTTP 框架: 路由装配在 ``utils/console_api.py``。
"""
from .broker import Job, JobStatus, LumiBroker, get_broker, set_broker
from .config import BrokerSettings, load_settings

__all__ = [
    "BrokerSettings",
    "Job",
    "JobStatus",
    "LumiBroker",
    "get_broker",
    "load_settings",
    "set_broker",
]
