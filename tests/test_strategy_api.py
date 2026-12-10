"""策略管理 HTTP handler: 参数校验与状态码契约 (不起 server)。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from unihive.core.entity_edit import DangerousConfirmationRequired
from unihive.core.strategy_supervisor import (
    StrategyAlreadyRunning,
    StrategyNotFound,
    StrategyNotRunning,
    StrategyStopping,
)
from unihive.utils import console_api as ca


class _Req:
    """最小 Request 替身: body()/json()/query_params/path_params。"""

    def __init__(self, *, path_params=None, query=None, body=None):
        self.path_params = path_params or {}
        self.query_params = query or {}
        self._has_body = body is not None
        self._raw = b"" if body is None else json.dumps(body).encode("utf-8")
        self._body = body

    async def body(self):
        return self._raw

    async def json(self):
        if not self._has_body:
            raise ValueError("no json body")
        return self._body


class _Srv:
    def __init__(self, log_path: Path | None = None, config_editor: Path | None = None):
        self.exc: Exception | None = None
        self.calls: list[tuple] = []
        self._log_path = log_path
        self._config_editor = config_editor

    async def list_strategies(self):
        if self.exc is not None:
            raise self.exc
        return {"strategies": [{"id": "a"}], "errors": [], "scan_dirs": ["D:/x"]}

    async def start_strategy(self, sid, *, confirm_dangerous=False):
        self.calls.append(("start", sid, confirm_dangerous))
        if self.exc is not None:
            raise self.exc
        return {"id": sid, "status": "running", "pid": 42}

    async def register_strategy(self, sid, *, name=None):
        self.calls.append(("register", sid, name))
        if self.exc is not None:
            raise self.exc
        return {"id": sid, "registered": True}

    async def stop_strategy(self, sid):
        self.calls.append(("stop", sid))
        if self.exc is not None:
            raise self.exc
        return {"id": sid, "status": "stopped", "forced": False}

    async def diagnose_strategy(self, sid):
        self.calls.append(("diagnose", sid))
        if self.exc is not None:
            raise self.exc
        return {"id": sid, "status": "error", "can_restart": True}

    async def restart_strategy(self, sid, *, confirm_dangerous=False):
        self.calls.append(("restart", sid, confirm_dangerous))
        if self.exc is not None:
            raise self.exc
        return {"id": sid, "status": "running", "pid": 43}

    async def strategy_logs(self, sid, **kwargs):
        self.calls.append(("logs", sid, kwargs))
        if self.exc is not None:
            raise self.exc
        return {
            "source": "stdout",
            "path": None,
            "size": 0,
            "offset": 0,
            "lines": [],
            "truncated": False,
        }

    def strategy_supervisor(self):
        return self

    def log_path(self, sid, source="auto"):
        if self._log_path is None:
            raise KeyError(sid)
        return self._log_path, "file"

    def config_editor_path(self, sid):
        self.calls.append(("config_editor", sid))
        if self._config_editor is None:
            raise KeyError(sid)
        return self._config_editor


@pytest.fixture
def server(monkeypatch):
    srv = _Srv()
    monkeypatch.setattr(ca, "_gateway_server", srv)
    return srv


def test_list_requires_gateway(monkeypatch):
    monkeypatch.setattr(ca, "_gateway_server", None)
    resp = asyncio_run(ca.strategies_list_api(_Req()))
    assert resp.status_code == 503


def test_register_saves_metadata_only(server):
    req = _Req(path_params={"strategy_id": "a"}, body={"name": "Alpha"})
    resp = asyncio_run(ca.strategies_register_api(req))
    assert resp.status_code == 201
    assert server.calls == [("register", "a", "Alpha")]


@pytest.mark.parametrize("body", [
    {"script": "C:/arbitrary.py"}, {"dangerous": False},
    {"name": None}, {"name": 123}, {"auto_start": False},
    [],
])
def test_register_rejects_invalid_fields(server, body):
    req = _Req(path_params={"strategy_id": "a"}, body=body)
    assert asyncio_run(ca.strategies_register_api(req)).status_code == 400
    assert server.calls == []


def test_register_duplicate_is_conflict(server):
    from unihive.core.strategy_registry import StrategyAlreadyRegistered

    server.exc = StrategyAlreadyRegistered("a")
    resp = asyncio_run(ca.strategies_register_api(_Req(path_params={"strategy_id": "a"}, body={})))
    assert resp.status_code == 409


def test_register_unknown_id_is_not_found(server):
    server.exc = StrategyNotFound("missing")
    resp = asyncio_run(ca.strategies_register_api(_Req(path_params={"strategy_id": "missing"}, body={})))
    assert resp.status_code == 404


def test_diagnose_and_restart_contract(server):
    req = _Req(path_params={"strategy_id": "a"}, body={"confirm_dangerous": True})
    assert asyncio_run(ca.strategies_diagnose_api(req)).status_code == 200
    assert server.calls[-1] == ("diagnose", "a")
    assert asyncio_run(ca.strategies_restart_api(req)).status_code == 202
    assert server.calls[-1] == ("restart", "a", True)


@pytest.mark.parametrize("body", [[], "bad", 12])
def test_restart_rejects_non_object_json(server, body):
    req = _Req(path_params={"strategy_id": "a"}, body=body)
    assert asyncio_run(ca.strategies_restart_api(req)).status_code == 400
    assert not server.calls


def test_restart_blocked_response(server):
    from unihive.core.strategy_supervisor import StrategyRecoveryBlocked

    server.exc = StrategyRecoveryBlocked("terminal offline")
    resp = asyncio_run(ca.strategies_restart_api(_Req(path_params={"strategy_id": "a"})))
    assert resp.status_code == 409
    assert json.loads(resp.body)["error"] == "strategy_recovery_blocked"


def test_list_returns_payload(server):
    resp = asyncio_run(ca.strategies_list_api(_Req()))
    assert resp.status_code == 200
    assert json.loads(resp.body)["scan_dirs"] == ["D:/x"]


def test_list_failure_is_500(server):
    server.exc = RuntimeError("registry exploded")
    resp = asyncio_run(ca.strategies_list_api(_Req()))
    assert resp.status_code == 500
    assert json.loads(resp.body)["error"] == "strategies_list_failed"


def test_start_passes_confirm_flag(server):
    resp = asyncio_run(
        ca.strategies_start_api(
            _Req(path_params={"strategy_id": "a"}, body={"confirm_dangerous": True})
        )
    )
    assert resp.status_code == 202
    assert server.calls[-1] == ("start", "a", True)


def test_start_without_body_defaults_to_no_confirm(server):
    resp = asyncio_run(ca.strategies_start_api(_Req(path_params={"strategy_id": "a"})))
    assert resp.status_code == 202
    assert server.calls[-1] == ("start", "a", False)


def test_start_rejects_broken_json(server):
    req = _Req(path_params={"strategy_id": "a"})
    req._raw = b"{not json"
    resp = asyncio_run(ca.strategies_start_api(req))
    assert resp.status_code == 400


def test_start_maps_unknown_id_to_404(server):
    server.exc = StrategyNotFound("ghost")
    resp = asyncio_run(ca.strategies_start_api(_Req(path_params={"strategy_id": "ghost"})))
    assert resp.status_code == 404
    assert json.loads(resp.body)["error"] == "strategy_not_found"


def test_start_maps_already_running_to_409(server):
    server.exc = StrategyAlreadyRunning("a is already running")
    resp = asyncio_run(ca.strategies_start_api(_Req(path_params={"strategy_id": "a"})))
    assert resp.status_code == 409
    assert json.loads(resp.body)["error"] == "strategy_already_running"


def test_start_maps_stopping_to_409_with_own_code(server):
    # StrategyStopping 是 StrategyAlreadyRunning 的子类, 必须先匹配, 否则会被吞成 already_running
    server.exc = StrategyStopping("a is stopping; wait for it to exit")
    resp = asyncio_run(ca.strategies_start_api(_Req(path_params={"strategy_id": "a"})))
    assert resp.status_code == 409
    assert json.loads(resp.body)["error"] == "strategy_stopping"


def test_stop_maps_stopping_to_409_with_own_code(server):
    server.exc = StrategyStopping("a is already stopping")
    resp = asyncio_run(ca.strategies_stop_api(_Req(path_params={"strategy_id": "a"})))
    assert resp.status_code == 409
    assert json.loads(resp.body)["error"] == "strategy_stopping"


def test_start_maps_missing_confirmation_to_400(server):
    server.exc = DangerousConfirmationRequired(["a"])
    resp = asyncio_run(ca.strategies_start_api(_Req(path_params={"strategy_id": "a"})))
    assert resp.status_code == 400
    body = json.loads(resp.body)
    assert body["error"] == "dangerous_confirmation_required"
    assert body["contract_fields"] == ["a"]


def test_stop_ok_and_not_running(server):
    resp = asyncio_run(ca.strategies_stop_api(_Req(path_params={"strategy_id": "a"})))
    assert resp.status_code == 200
    server.exc = StrategyNotRunning("a is not running")
    resp = asyncio_run(ca.strategies_stop_api(_Req(path_params={"strategy_id": "a"})))
    assert resp.status_code == 409


def test_logs_defaults_and_passthrough(server):
    resp = asyncio_run(ca.strategies_logs_api(_Req(path_params={"strategy_id": "a"})))
    assert resp.status_code == 200
    assert server.calls[-1][2] == {
        "source": "auto",
        "lines": 300,
        "level": None,
        "offset": None,
        "sig": None,
    }

    resp = asyncio_run(
        ca.strategies_logs_api(
            _Req(
                path_params={"strategy_id": "a"},
                query={
                    "source": "stdout",
                    "lines": "50",
                    "level": "error",
                    "offset": "12",
                    "sig": "abc123",
                },
            )
        )
    )
    assert resp.status_code == 200
    assert server.calls[-1][2] == {
        "source": "stdout",
        "lines": 50,
        "level": "ERROR",
        "offset": 12,
        "sig": "abc123",
    }


@pytest.mark.parametrize(
    "query",
    [
        {"source": "stderr"},
        {"level": "TRACE"},
        {"lines": "abc"},
        {"offset": "abc"},
    ],
)
def test_logs_rejects_bad_params(server, query):
    resp = asyncio_run(
        ca.strategies_logs_api(_Req(path_params={"strategy_id": "a"}, query=query))
    )
    assert resp.status_code == 400


def test_logs_clamps_lines(server):
    resp = asyncio_run(
        ca.strategies_logs_api(
            _Req(path_params={"strategy_id": "a"}, query={"lines": "999999"})
        )
    )
    assert resp.status_code == 200
    assert server.calls[-1][2]["lines"] == 2000


def test_download_404_when_unknown(monkeypatch, tmp_path):
    monkeypatch.setattr(ca, "_gateway_server", _Srv(log_path=None))
    resp = asyncio_run(
        ca.strategies_log_download_api(_Req(path_params={"strategy_id": "ghost"}))
    )
    assert resp.status_code == 404


def test_download_404_when_file_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(ca, "_gateway_server", _Srv(log_path=tmp_path / "nope.log"))
    resp = asyncio_run(
        ca.strategies_log_download_api(_Req(path_params={"strategy_id": "a"}))
    )
    assert resp.status_code == 404


def test_download_serves_file(monkeypatch, tmp_path):
    log = tmp_path / "a.log"
    log.write_text("hello\n", encoding="utf-8")
    monkeypatch.setattr(ca, "_gateway_server", _Srv(log_path=log))
    resp = asyncio_run(
        ca.strategies_log_download_api(_Req(path_params={"strategy_id": "a"}))
    )
    assert resp.status_code == 200
    assert Path(resp.path) == log


def test_config_editor_404_when_unknown(monkeypatch):
    monkeypatch.setattr(ca, "_gateway_server", _Srv())
    resp = asyncio_run(
        ca.strategies_config_editor_api(_Req(path_params={"strategy_id": "ghost"}))
    )
    assert resp.status_code == 404
    assert json.loads(resp.body)["error"] == "strategy_not_found"


def test_config_editor_404_when_file_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(
        ca, "_gateway_server", _Srv(config_editor=tmp_path / "config-editor.html")
    )
    resp = asyncio_run(
        ca.strategies_config_editor_api(_Req(path_params={"strategy_id": "a"}))
    )
    assert resp.status_code == 404
    assert json.loads(resp.body)["error"] == "config_editor_not_found"


def test_config_editor_serves_html(monkeypatch, tmp_path):
    editor = tmp_path / "config-editor.html"
    editor.write_text("<!doctype html><title>editor</title>", encoding="utf-8")
    monkeypatch.setattr(ca, "_gateway_server", _Srv(config_editor=editor))
    resp = asyncio_run(
        ca.strategies_config_editor_api(_Req(path_params={"strategy_id": "a"}))
    )
    assert resp.status_code == 200
    assert Path(resp.path) == editor
    assert resp.media_type == "text/html"
    assert resp.headers["cache-control"] == "no-store"


# ---------------------------------------------------------------------------


def asyncio_run(coro):
    """跑协程 (pytest-asyncio 的 auto 模式也支持, 但这里显式更直观)。"""
    import asyncio

    return asyncio.run(coro)
