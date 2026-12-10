"""LUMI BROKER 单测: 队列、超时、错误映射、HTTP 边界。

不碰真实 HERMES、不碰桌面: runner 注入假实现, 探活用 monkeypatch。
这样测试进程永远不会去点 LUMI 的窗口。
"""
from __future__ import annotations

import asyncio
import json

import pytest
from starlette.requests import Request as StarletteRequest

from src.unihive.lumi import set_broker
from src.unihive.lumi.broker import JobStatus, LumiBroker
from src.unihive.lumi.config import BrokerSettings, HermesSettings, LumiSettings
from src.unihive.lumi.hermes import HermesError, HermesTimeout
from src.unihive.lumi.prompt import build_command, build_prompt, resolve_click_point
from src.unihive.lumi.store import LumiStore
from src.unihive.utils import console_api


def _settings(tmp_path, **overrides) -> BrokerSettings:
    return BrokerSettings(
        db_path=tmp_path / "lumi.db",
        hermes=HermesSettings(
            exe="hermes", timeout_sec=5, workspace=str(tmp_path / "ws")
        ),
        lumi=LumiSettings(new_chat_offset=(10, 20)),
        **overrides,
    )


def _request(
    *,
    method: str = "GET",
    body: bytes = b"",
    path_params: dict | None = None,
    query: str = "",
    client: tuple[str, int] | None = ("127.0.0.1", 5000),
) -> StarletteRequest:
    scope = {
        "type": "http",
        "method": method,
        "path": "/",
        "headers": [],
        "query_string": query.encode(),
        "path_params": path_params or {},
        "client": client,
    }

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    return StarletteRequest(scope, receive)


async def _ok_runner(job) -> str:
    await asyncio.sleep(0.01)
    return f"# 回答\n\n{job.question}"


@pytest.fixture
def broker(tmp_path):
    instance = LumiBroker(
        _settings(tmp_path), runner=_ok_runner, store=LumiStore(tmp_path / "lumi.db")
    )
    set_broker(instance)
    yield instance
    set_broker(None)


async def _wait(job, timeout: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while job.status not in (JobStatus.DONE, JobStatus.ERROR, JobStatus.TIMEOUT):
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(f"job 未在 {timeout}s 内结束: {job.status}")
        await asyncio.sleep(0.01)


# ---------------------------------------------------------------------------
# 提示词 / 命令行
# ---------------------------------------------------------------------------


def test_command_points_at_driver_module(tmp_path):
    """问题与回答都走文件, prompt 里只留一条命令。"""
    cmd = build_command(
        python_exe="C:/venv/python.exe",
        question_file="D:/jobs/q.txt",
        answer_file="D:/jobs/a.md",
        config_path="D:/repo/config/lumi_broker.yaml",
    )
    assert "-m src.unihive.lumi.driver" in cmd
    assert cmd.startswith("C:/venv/python.exe ")
    assert "--question-file D:/jobs/q.txt" in cmd
    assert "--answer-file D:/jobs/a.md" in cmd
    assert "--reuse-chat" not in cmd


def test_command_converts_backslashes_to_forward_slashes():
    """反斜杠路径经模型转述 + bash 解析会坏 (unexpected EOF), 统一换成正斜杠。"""
    cmd = build_command(
        python_exe=r"C:\Users\admin\Python313\python.exe",
        question_file=r"D:\repo\logs\q.txt",
        answer_file=r"D:\repo\logs\a.md",
        config_path=r"D:\repo\config\lumi_broker.yaml",
    )
    assert "\\" not in cmd
    assert "C:/Users/admin/Python313/python.exe" in cmd
    assert "--config D:/repo/config/lumi_broker.yaml" in cmd


def test_command_quotes_paths_with_spaces():
    cmd = build_command(
        python_exe=r"C:\Program Files\Python\python.exe",
        question_file="q.txt",
        answer_file="a.md",
        config_path="c.yaml",
    )
    assert "'C:/Program Files/Python/python.exe'" in cmd


def test_command_can_reuse_chat(tmp_path):
    cmd = build_command(
        python_exe="python",
        question_file="q.txt",
        answer_file="a.md",
        config_path="c.yaml",
        new_chat=False,
    )
    assert "--reuse-chat" in cmd


def test_prompt_keeps_question_out_of_it():
    """问题走文件, 不能让模型转述 —— 转述就会走样。"""
    prompt = build_prompt('"python" -m src.unihive.lumi.driver --question-file "q.txt"')
    assert "src.unihive.lumi.driver" in prompt
    assert "只输出 OK" in prompt
    assert "ERROR: <stderr 的最后一行>" in prompt


def test_click_point_comes_from_window_bounds(tmp_path):
    """窗口挪了坐标就得跟着挪 —— 早先写死绝对坐标就是这么翻车的。"""
    settings = _settings(tmp_path)
    point = resolve_click_point({"x": 223, "y": 27, "width": 1474, "height": 981}, settings)
    assert point == (233, 47)


def test_click_point_requires_usable_bounds(tmp_path):
    settings = _settings(tmp_path)
    assert resolve_click_point(None, settings) is None
    assert resolve_click_point({}, settings) is None
    assert resolve_click_point({"x": "n/a", "y": 0}, settings) is None


# ---------------------------------------------------------------------------
# 队列与状态机
# ---------------------------------------------------------------------------


async def test_job_runs_and_persists(tmp_path):
    store = LumiStore(tmp_path / "lumi.db")
    b = LumiBroker(_settings(tmp_path), runner=_ok_runner, store=store)
    job = await b.submit("问题一")
    await _wait(job)

    assert job.status is JobStatus.DONE
    assert "问题一" in job.answer
    history = await store.history()
    assert [row["question"] for row in history] == ["问题一"]
    # 落库必须带回答正文 (字段名 answer vs answer_md 曾经对不上)
    assert history[0]["answer_md"] == job.answer
    assert history[0]["elapsed_ms"] >= 0


async def test_single_flight_queues_second_job(tmp_path):
    """并发上限 1: 第二个任务必须等第一个结束, 不能同时操作 LUMI。"""
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow(job):
        started.set()
        await release.wait()
        return "ok"

    b = LumiBroker(_settings(tmp_path), runner=slow, store=LumiStore(tmp_path / "lumi.db"))
    first = await b.submit("一")
    await started.wait()
    second = await b.submit("二")

    assert first.status is JobStatus.RUNNING
    assert second.status is JobStatus.QUEUED
    assert second.queue_position == 1

    release.set()
    await _wait(first)
    await _wait(second)
    assert second.status is JobStatus.DONE


async def test_timeout_maps_to_timeout_status(tmp_path):
    async def slow(job):
        raise HermesTimeout("超过 180s 未返回")

    b = LumiBroker(_settings(tmp_path), runner=slow, store=LumiStore(tmp_path / "lumi.db"))
    job = await b.submit("q")
    await _wait(job)

    assert job.status is JobStatus.TIMEOUT
    assert "180" in job.error


async def test_hermes_error_maps_to_error_status(tmp_path):
    async def boom(job):
        raise HermesError("HERMES 没有返回内容")

    b = LumiBroker(_settings(tmp_path), runner=boom, store=LumiStore(tmp_path / "lumi.db"))
    job = await b.submit("q")
    await _wait(job)

    assert job.status is JobStatus.ERROR
    assert "HERMES" in job.error


async def test_empty_and_oversized_question_rejected(tmp_path):
    b = LumiBroker(_settings(tmp_path), runner=_ok_runner, store=LumiStore(tmp_path / "lumi.db"))
    with pytest.raises(ValueError):
        await b.submit("   ")
    with pytest.raises(ValueError):
        await b.submit("x" * 2001)


async def test_answer_truncated_to_limit(tmp_path):
    async def long_answer(job):
        return "y" * 500

    b = LumiBroker(
        _settings(tmp_path, max_answer_chars=100),
        runner=long_answer,
        store=LumiStore(tmp_path / "lumi.db"),
    )
    job = await b.submit("q")
    await _wait(job)
    assert len(job.answer) == 100


# ---------------------------------------------------------------------------
# HTTP 边界
# ---------------------------------------------------------------------------


async def test_ask_rejects_non_loopback(broker):
    req = _request(
        method="POST",
        body=b'{"question": "q"}',
        client=("192.168.1.20", 5000),
    )
    resp = await console_api.lumi_ask_api(req)
    assert resp.status_code == 403


async def test_ask_rejects_bad_body(broker):
    resp = await console_api.lumi_ask_api(_request(method="POST", body=b"[]"))
    assert resp.status_code == 400
    resp = await console_api.lumi_ask_api(_request(method="POST", body=b'{"question": ""}'))
    assert resp.status_code == 400


async def test_ask_returns_503_when_lumi_missing(broker, monkeypatch):
    async def missing(settings, timeout=8.0):
        return {"running": False, "minimized": False, "title": ""}

    monkeypatch.setattr("src.unihive.lumi.hermes.probe_lumi", missing)
    resp = await console_api.lumi_ask_api(
        _request(method="POST", body=b'{"question": "q"}')
    )
    assert resp.status_code == 503
    assert "lumi_not_running" in resp.body.decode()


async def test_ask_creates_job_and_poll_returns_done(broker, monkeypatch):
    async def present(settings, timeout=8.0):
        return {"running": True, "minimized": False, "title": "同花顺AI"}

    monkeypatch.setattr("src.unihive.lumi.hermes.probe_lumi", present)
    resp = await console_api.lumi_ask_api(
        _request(method="POST", body='{"question": "什么是涨停板？"}'.encode())
    )
    assert resp.status_code == 202
    payload = json.loads(resp.body)
    job_id = payload["id"]

    job = broker.get(job_id)
    await _wait(job)

    poll = await console_api.lumi_job_api(_request(path_params={"job_id": job_id}))
    assert poll.status_code == 200
    assert json.loads(poll.body)["status"] == "done"


async def test_job_not_found(broker):
    resp = await console_api.lumi_job_api(_request(path_params={"job_id": "nope"}))
    assert resp.status_code == 404


async def test_status_reports_probes(broker, monkeypatch):
    async def present(settings, timeout=8.0):
        return {"running": True, "minimized": False, "title": "同花顺AI"}

    async def hermes_ok(settings, timeout=8.0):
        return {"ok": True, "version": "Hermes Agent v0.23.4"}

    monkeypatch.setattr("src.unihive.lumi.hermes.probe_lumi", present)
    monkeypatch.setattr("src.unihive.lumi.hermes.probe_hermes", hermes_ok)

    resp = await console_api.lumi_status_api(_request())
    payload = json.loads(resp.body)
    assert payload["hermes"]["ok"] is True
    assert payload["lumi"]["running"] is True
    assert payload["queued"] == 0


async def test_history_endpoint_returns_items(broker):
    job = await broker.submit("历史问题")
    await _wait(job)

    resp = await console_api.lumi_history_api(_request(query="limit=5"))
    payload = json.loads(resp.body)
    assert payload["items"][0]["question"] == "历史问题"
