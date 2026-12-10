"""单飞队列 + 任务状态机。

LUMI 只有一个前台窗口, 两个提问并发必然互相打断 (第二个 ``type`` 会插到
第一个还没发送完的输入框里)。所以这里的并发上限默认 1, 超出的排队。

任务只存在内存里 (最近 ``keep_jobs`` 条), 结束才落库 —— 页面轮询读内存,
历史页读库。网关重启时正在跑的任务会丢, 这是可接受的: 那种情况下
LUMI 那边要么已经收到问题, 要么本来就没发出去。
"""
from __future__ import annotations

import asyncio
import logging
import sys
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Awaitable, Callable

from .config import BrokerSettings, config_path
from .hermes import HermesError, HermesTimeout, run_oneshot
from .prompt import build_command, build_prompt
from .store import LumiStore

logger = logging.getLogger(__name__)


class JobStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    ERROR = "error"
    TIMEOUT = "timeout"


_TERMINAL = {JobStatus.DONE, JobStatus.ERROR, JobStatus.TIMEOUT}


@dataclass
class Job:
    id: str
    question: str
    new_chat: bool
    created_at: float
    status: JobStatus = JobStatus.QUEUED
    answer: str = ""
    error: str = ""
    started_at: float = 0.0
    finished_at: float = 0.0
    queue_position: int = 0

    @property
    def elapsed_ms(self) -> int:
        if not self.started_at:
            return 0
        end = self.finished_at or time.time()
        return int((end - self.started_at) * 1000)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "question": self.question,
            "new_chat": self.new_chat,
            "status": self.status.value,
            "answer": self.answer,
            "error": self.error,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "elapsed_ms": self.elapsed_ms,
            "queue_position": self.queue_position,
        }


Runner = Callable[[Job], Awaitable[str]]


class LumiBroker:
    def __init__(
        self,
        settings: BrokerSettings,
        *,
        runner: Runner | None = None,
        store: LumiStore | None = None,
    ) -> None:
        self.settings = settings
        self._runner = runner or self._default_runner
        self._store = store or LumiStore(settings.db_path)
        self._sem = asyncio.Semaphore(max(1, settings.concurrency))
        self._jobs: "OrderedDict[str, Job]" = OrderedDict()
        self._tasks: set[asyncio.Task] = set()

    # -- 对外 ----------------------------------------------------------------

    async def submit(self, question: str, *, new_chat: bool = True) -> Job:
        text = (question or "").strip()
        if not text:
            raise ValueError("问题不能为空")
        if len(text) > self.settings.max_question_chars:
            raise ValueError(
                f"问题过长 ({len(text)} 字)，上限 {self.settings.max_question_chars} 字"
            )

        job = Job(
            id=uuid.uuid4().hex,
            question=text,
            new_chat=new_chat,
            created_at=time.time(),
        )
        self._jobs[job.id] = job
        self._prune()
        self._refresh_queue_positions()

        task = asyncio.create_task(self._run(job))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return job

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def counts(self) -> dict[str, int]:
        queued = sum(1 for j in self._jobs.values() if j.status is JobStatus.QUEUED)
        running = sum(1 for j in self._jobs.values() if j.status is JobStatus.RUNNING)
        return {"queued": queued, "running": running}

    async def history(self, limit: int = 20) -> list[dict[str, Any]]:
        return await self._store.history(limit)

    # -- 内部 ----------------------------------------------------------------

    async def _run(self, job: Job) -> None:
        async with self._sem:
            job.status = JobStatus.RUNNING
            job.started_at = time.time()
            self._refresh_queue_positions()
            try:
                answer = await self._runner(job)
                job.answer = answer[: self.settings.max_answer_chars]
                job.status = JobStatus.DONE
            except HermesTimeout as exc:
                job.status = JobStatus.TIMEOUT
                job.error = str(exc)
            except HermesError as exc:
                job.status = JobStatus.ERROR
                job.error = str(exc)
            except asyncio.CancelledError:
                job.status = JobStatus.ERROR
                job.error = "任务被取消"
                raise
            except Exception as exc:  # noqa: BLE001
                job.status = JobStatus.ERROR
                job.error = f"{type(exc).__name__}: {exc}"
                logger.exception("lumi_broker: 任务 %s 失败", job.id)
            finally:
                job.finished_at = time.time()
                # 显式构造落库行: Job.to_dict() 的字段名 (answer) 与表列名
                # (answer_md) 不同, 直接透传会把回答写成空串。
                await self._store.save(
                    {
                        "id": job.id,
                        "question": job.question,
                        "answer_md": job.answer,
                        "status": job.status.value,
                        "error": job.error,
                        "new_chat": job.new_chat,
                        "elapsed_ms": job.elapsed_ms,
                        "created_at": job.created_at,
                    }
                )

    async def _default_runner(self, job: Job) -> str:
        """准备问题文件 → 让 HERMES 跑一条命令 → 读回答文件。

        坐标、前台校验、剪贴板这些全在 :mod:`unihive.lumi.driver` 里,
        这里不碰 agent-desktop。问题/回答都走文件, 不经过 prompt 和 stdout,
        免得中文在两跳 shell 里被转码。
        """
        job_dir = Path(self.settings.db_path).parent / "lumi_broker" / job.id
        job_dir.mkdir(parents=True, exist_ok=True)
        question_file = job_dir / "question.txt"
        answer_file = job_dir / "answer.md"
        question_file.write_text(job.question, encoding="utf-8")

        command = build_command(
            python_exe=sys.executable,
            question_file=str(question_file),
            answer_file=str(answer_file),
            config_path=str(config_path()),
            new_chat=job.new_chat,
            # 驱动自己要在 HERMES 的墙钟上限之前放弃, 否则只会看到
            # 「超过 180s 未返回」, 分不清是等待超时还是进程被砍。
            timeout_sec=max(30.0, self.settings.hermes.timeout_sec - 45.0),
        )
        stdout = await run_oneshot(
            self.settings, build_prompt(command), log_path=job_dir / "hermes.log"
        )
        if not answer_file.exists():
            raise HermesError(f"驱动没有写出回答: {stdout[:200]}")
        return answer_file.read_text(encoding="utf-8")

    def _prune(self) -> None:
        """只裁掉已结束的旧任务; 排队/运行中的一条都不能丢。"""
        overflow = len(self._jobs) - self.settings.keep_jobs
        if overflow <= 0:
            return
        for job_id in list(self._jobs.keys()):
            if overflow <= 0:
                break
            if self._jobs[job_id].status in _TERMINAL:
                del self._jobs[job_id]
                overflow -= 1

    def _refresh_queue_positions(self) -> None:
        position = 0
        for job in self._jobs.values():
            if job.status is JobStatus.QUEUED:
                position += 1
                job.queue_position = position
            else:
                job.queue_position = 0


_broker: LumiBroker | None = None


def get_broker() -> LumiBroker:
    """进程内单例。网关是单进程 asyncio, 这里没有 await, 不存在竞态。"""
    global _broker
    if _broker is None:
        from .config import load_settings

        _broker = LumiBroker(load_settings())
    return _broker


def set_broker(broker: LumiBroker | None) -> None:
    """测试注入用。"""
    global _broker
    _broker = broker
