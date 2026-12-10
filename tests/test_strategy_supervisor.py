"""策略监督器: 真实子进程的启停 / 崩溃捕获 / 日志 tail。

用 ``sys.executable`` 起真的子进程 (不 mock Popen) —— 这条链路的坑全在
进程与文件句柄上, mock 掉就测不到: 停止哨兵、KeyboardInterrupt 传递、
Windows 下的 pid 探活、崩溃退出码。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from unihive.core import strategy_supervisor as supervisor_module
from unihive.core.entity_edit import DangerousConfirmationRequired
from unihive.core.strategy_registry import StrategyRegistry, StrategySpec
from unihive.core.strategy_supervisor import (
    StrategyAlreadyRunning,
    StrategyNotFound,
    StrategyNotRunning,
    StrategyStopping,
    StrategySupervisor,
    _same_process,
    pid_alive,
    pid_create_time,
)

LOOP_SCRIPT = '''
import time


def main():
    print("started", flush=True)
    try:
        while True:
            time.sleep(0.05)
    except KeyboardInterrupt:
        print("interrupted", flush=True)
    finally:
        print("cleanup", flush=True)
'''

CRASH_SCRIPT = '''
def main():
    raise RuntimeError("boom")
'''

# 吞掉 KeyboardInterrupt 继续跑: 优雅停止注定超时, 只能强杀。
STUBBORN_SCRIPT = '''
import time


def main():
    print("started", flush=True)
    while True:
        try:
            time.sleep(0.05)
        except KeyboardInterrupt:
            print("ignored", flush=True)
'''


def _wait(predicate, timeout: float = 8.0, interval: float = 0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError("condition not met in time")


def _spec(tmp_path: Path, name: str, body: str, **over) -> StrategySpec:
    script = tmp_path / f"{name}.py"
    script.write_text(body, encoding="utf-8")
    log_dir = tmp_path / "logs"
    # 注册表默认 dangerous=True (fail-safe); 这里的假策略只做进程行为验证。
    over.setdefault("dangerous", False)
    return StrategySpec(
        id=name,
        name=name,
        script=script,
        log_file=log_dir / f"{name}.log",
        stdout_file=log_dir / f"{name}.stdout.log",
        **over,
    )


def _supervisor(tmp_path: Path, *specs: StrategySpec) -> StrategySupervisor:
    registry = StrategyRegistry(
        specs={spec.id: spec for spec in specs},
        stop_timeout_sec=6.0,
        log_dir=tmp_path / "logs",
    )
    return StrategySupervisor(
        registry_loader=lambda: registry,
        state_dir=tmp_path / "state",
    )


def _stdout(spec: StrategySpec) -> str:
    assert spec.stdout_file is not None
    try:
        return spec.stdout_file.read_text(encoding="utf-8")
    except OSError:
        return ""


def test_pid_alive_detects_self_and_bogus_pid():
    assert pid_alive(os.getpid()) is True
    assert pid_alive(0) is False
    assert pid_alive(999_999_9) is False


def _terminal_ok(monkeypatch):
    monkeypatch.setattr(
        "unihive.core.strategy_supervisor.probe_terminal",
        lambda port=17709: {"status": "ok", "port": port},
    )


def test_new_supervisor_reattaches_and_stops_gracefully(tmp_path):
    spec = _spec(tmp_path, "loop", LOOP_SCRIPT)
    original = _supervisor(tmp_path, spec)
    pid = original.start("loop")["pid"]
    try:
        _wait(lambda: "started" in _stdout(spec))
        replacement = _supervisor(tmp_path, spec)
        item = replacement.snapshot()["strategies"][0]
        assert item["status"] == "running"
        assert item["pid"] == pid
        with pytest.raises(StrategyAlreadyRunning):
            replacement.start("loop")
        assert replacement.stop("loop")["forced"] is False
        assert "cleanup" in _stdout(spec)
    finally:
        original.stop_all()


@pytest.mark.asyncio
async def test_registration_keeps_running_process(tmp_path, monkeypatch):
    import yaml
    from unihive.core.strategy_registry import load_registry
    from unihive.gateway_server.strategies import StrategyMixin

    spec = _spec(tmp_path, "loop", LOOP_SCRIPT)
    cfg = tmp_path / "strategies.yaml"
    cfg.write_text(yaml.safe_dump({"scan_dirs": [str(tmp_path)], "log_dir": str(tmp_path / "logs")}), encoding="utf-8")
    monkeypatch.setenv("UNIHIVE_STRATEGIES_YAML", str(cfg))
    sup = StrategySupervisor(registry_loader=lambda: load_registry(cfg), state_dir=tmp_path / "state")
    server = StrategyMixin()
    server._strategy_supervisor = sup
    pid = sup.start("loop", confirm_dangerous=True)["pid"]
    try:
        _wait(lambda: "started" in _stdout(spec))
        await server.register_strategy("loop", name="Registered loop")
        item = sup.snapshot()["strategies"][0]
        assert item["registered"] is True
        assert item["name"] == "Registered loop"
        assert item["pid"] == pid
        assert item["status"] == "running"
        assert not (tmp_path / "state" / "loop.stop").exists()
    finally:
        sup.stop_all()


def test_restart_replaces_process(tmp_path, monkeypatch):
    _terminal_ok(monkeypatch)
    spec = _spec(tmp_path, "loop", LOOP_SCRIPT)
    sup = _supervisor(tmp_path, spec)
    old_pid = sup.start("loop")["pid"]
    try:
        _wait(lambda: "started" in _stdout(spec))
        assert sup.diagnose("loop")["status"] == "ok"
        result = sup.restart("loop")
        assert result["pid"] != old_pid
        assert not pid_alive(old_pid)
        assert result["forced"] is False
        assert result["diagnosis"]["status"] == "ok"
    finally:
        sup.stop_all()


def test_restart_checks_confirmation_before_stopping(tmp_path, monkeypatch):
    _terminal_ok(monkeypatch)
    spec = _spec(tmp_path, "loop", LOOP_SCRIPT, dangerous=True)
    sup = _supervisor(tmp_path, spec)
    pid = sup.start("loop", confirm_dangerous=True)["pid"]
    try:
        with pytest.raises(DangerousConfirmationRequired):
            sup.restart("loop")
        assert pid_alive(pid)
    finally:
        sup.stop_all()


def test_terminal_failure_blocks_restart_without_stopping(tmp_path, monkeypatch):
    from unihive.core.strategy_supervisor import StrategyRecoveryBlocked

    monkeypatch.setattr(
        "unihive.core.strategy_supervisor.probe_terminal",
        lambda port: {"status": "error"},
    )
    spec = _spec(tmp_path, "loop", LOOP_SCRIPT)
    sup = _supervisor(tmp_path, spec)
    pid = sup.start("loop")["pid"]
    try:
        assert sup.diagnose("loop")["can_restart"] is False
        with pytest.raises(StrategyRecoveryBlocked):
            sup.restart("loop")
        assert pid_alive(pid)
    finally:
        sup.stop_all()


def test_failed_kill_cannot_spawn_duplicate(tmp_path, monkeypatch):
    from unihive.core.strategy_supervisor import StrategyRecoveryBlocked

    _terminal_ok(monkeypatch)
    spec = _spec(tmp_path, "loop", LOOP_SCRIPT)
    sup = _supervisor(tmp_path, spec)
    monkeypatch.setattr(sup, "stop", lambda sid: {"still_alive": True})
    with pytest.raises(StrategyRecoveryBlocked):
        sup.restart("loop")
    assert sup.snapshot()["strategies"][0]["pid"] is None


def test_diagnose_stopped_strategy(tmp_path, monkeypatch):
    _terminal_ok(monkeypatch)
    spec = _spec(tmp_path, "loop", LOOP_SCRIPT)
    sup = _supervisor(tmp_path, spec)
    result = sup.diagnose("loop", port=18900)
    assert result["status"] == "error"
    assert result["process"]["status"] == "error"
    assert result["terminal"]["port"] == 18900
    assert result["can_restart"] is True


def test_strategy_survives_launcher_exit(tmp_path):
    spec = _spec(tmp_path, "loop", LOOP_SCRIPT)
    root = Path(__file__).resolve().parents[1]
    launcher = tmp_path / "launcher.py"
    launcher.write_text(
        "import sys\nfrom pathlib import Path\n"
        f"sys.path.insert(0, {str(root / 'src')!r})\n"
        "from unihive.core.strategy_registry import StrategySpec, StrategyRegistry\n"
        "from unihive.core.strategy_supervisor import StrategySupervisor\n"
        f"spec = StrategySpec(id='loop', name='loop', script=Path({str(spec.script)!r}), "
        f"stdout_file=Path({str(spec.stdout_file)!r}), dangerous=False)\n"
        "registry = StrategyRegistry(specs={'loop': spec})\n"
        f"sup = StrategySupervisor(registry_loader=lambda: registry, state_dir=Path({str(tmp_path / 'state')!r}))\n"
        "sup.start('loop')\n",
        encoding="utf-8",
    )
    replacement = _supervisor(tmp_path, spec)
    try:
        subprocess.run([sys.executable, str(launcher)], check=True, timeout=15)
        _wait(lambda: "started" in _stdout(spec))
        item = replacement.snapshot()["strategies"][0]
        assert item["status"] == "running"
        assert pid_alive(item["pid"])
        assert replacement.stop("loop")["forced"] is False
        assert "cleanup" in _stdout(spec)
    finally:
        item = replacement.snapshot()["strategies"][0]
        if item["pid"]:
            replacement.stop("loop")


def test_terminal_probe_detects_unresponsive_program(monkeypatch):
    if os.name != "nt":
        pytest.skip("Windows process inspection")
    from unihive.core.strategy_supervisor import probe_terminal

    result = subprocess.CompletedProcess([], 0, '"TdxW.exe","42","Console","1","1 K","Not Responding"\n')
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: result)
    class Connection:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
    monkeypatch.setattr("socket.create_connection", lambda *args, **kwargs: Connection())
    report = probe_terminal()
    assert report["status"] == "error"
    assert report["processes"][0]["responding"] is False


@pytest.mark.asyncio
async def test_gateway_shutdown_preserves_strategy(tmp_path):
    from unihive.gateway_server.strategies import StrategyMixin

    spec = _spec(tmp_path, "loop", LOOP_SCRIPT)
    sup = _supervisor(tmp_path, spec)
    pid = sup.start("loop")["pid"]
    server = StrategyMixin()
    server._strategy_supervisor = sup
    try:
        await server.stop_all_strategies(preserve_running=True)
        assert pid_alive(pid)
        assert sup.snapshot()["strategies"][0]["status"] == "running"
    finally:
        sup.stop_all()


def test_operation_lock_rejects_concurrent_start(tmp_path):
    spec = _spec(tmp_path, "loop", LOOP_SCRIPT)
    sup = _supervisor(tmp_path, spec)
    held = threading.Event()
    release = threading.Event()
    lock = threading.RLock()
    sup._operations["loop"] = lock
    def hold():
        with lock:
            held.set()
            release.wait(timeout=5)
    thread = threading.Thread(target=hold)
    thread.start()
    try:
        assert held.wait(timeout=3)
        with pytest.raises(StrategyStopping):
            sup.start("loop")
        assert sup.snapshot()["strategies"][0]["pid"] is None
    finally:
        release.set()
        thread.join(timeout=5)


def test_start_stop_is_graceful(tmp_path):
    spec = _spec(tmp_path, "loop", LOOP_SCRIPT)
    sup = _supervisor(tmp_path, spec)

    started = sup.start("loop")
    assert started["status"] == "running"
    assert started["pid"]

    _wait(lambda: "started" in _stdout(spec))
    running = next(i for i in sup.snapshot()["strategies"] if i["id"] == "loop")
    assert running["status"] == "running"
    assert running["pid"] == started["pid"]
    assert running["uptime_sec"] is not None

    result = sup.stop("loop")
    assert result == {"id": "loop", "status": "stopped", "forced": False}

    out = _stdout(spec)
    assert "interrupted" in out
    assert "cleanup" in out

    after = next(i for i in sup.snapshot()["strategies"] if i["id"] == "loop")
    assert after["status"] == "stopped"
    assert after["exit_code"] == 0
    assert after["pid"] is None


def test_second_start_is_rejected_while_running(tmp_path):
    spec = _spec(tmp_path, "loop", LOOP_SCRIPT)
    sup = _supervisor(tmp_path, spec)
    sup.start("loop")
    try:
        with pytest.raises(StrategyAlreadyRunning):
            sup.start("loop")
    finally:
        sup.stop("loop")


def test_stop_without_running_process_is_rejected(tmp_path):
    spec = _spec(tmp_path, "loop", LOOP_SCRIPT)
    sup = _supervisor(tmp_path, spec)
    with pytest.raises(StrategyNotRunning):
        sup.stop("loop")


def test_dangerous_requires_confirmation(tmp_path):
    spec = _spec(tmp_path, "loop", LOOP_SCRIPT, dangerous=True)
    sup = _supervisor(tmp_path, spec)
    with pytest.raises(DangerousConfirmationRequired):
        sup.start("loop")
    # 未确认时不能留下进程
    assert next(i for i in sup.snapshot()["strategies"] if i["id"] == "loop")[
        "status"
    ] == "stopped"

    sup.start("loop", confirm_dangerous=True)
    try:
        assert next(i for i in sup.snapshot()["strategies"] if i["id"] == "loop")[
            "status"
        ] == "running"
    finally:
        sup.stop("loop")


def test_crash_is_reported_with_exit_code(tmp_path):
    spec = _spec(tmp_path, "boom", CRASH_SCRIPT)
    sup = _supervisor(tmp_path, spec)
    sup.start("boom")

    def crashed():
        item = next(i for i in sup.snapshot()["strategies"] if i["id"] == "boom")
        return item if item["status"] == "crashed" else None

    item = _wait(crashed)
    assert item["exit_code"] == 1
    assert item["exited_at"] is not None
    assert "RuntimeError" in _stdout(spec)


def test_unknown_id_raises_not_found(tmp_path):
    sup = _supervisor(tmp_path)
    with pytest.raises(StrategyNotFound):
        sup.start("nope")
    with pytest.raises(StrategyNotFound):
        sup.stop("nope")
    with pytest.raises(StrategyNotFound):
        sup.tail("nope")


def test_tail_reads_file_and_stdout_and_filters_level(tmp_path):
    spec = _spec(tmp_path, "loop", LOOP_SCRIPT)
    assert spec.log_file is not None
    spec.log_file.parent.mkdir(parents=True, exist_ok=True)
    spec.log_file.write_text(
        "2026-11-25 09:31:00 INFO hello\n"
        "2026-11-25 09:31:01 WARNING careful\n"
        "2026-11-25 09:31:02 ERROR boom\n",
        encoding="utf-8",
    )
    sup = _supervisor(tmp_path, spec)

    auto = sup.tail("loop")
    assert auto["source"] == "file"
    assert auto["lines"][-1].endswith("ERROR boom")
    assert auto["offset"] == spec.log_file.stat().st_size

    errors = sup.tail("loop", level="ERROR")
    assert errors["lines"] == ["2026-11-25 09:31:02 ERROR boom"]

    # 增量: 从当前 offset 之后追加的行
    offset = auto["offset"]
    with open(spec.log_file, "a", encoding="utf-8") as fh:
        fh.write("2026-11-25 09:31:03 INFO later\n")
    delta = sup.tail("loop", offset=offset)
    assert delta["lines"] == ["2026-11-25 09:31:03 INFO later"]

    # 策略日志不存在时退回进程输出
    spec.log_file.unlink()
    stdout_only = sup.tail("loop")
    assert stdout_only["source"] == "stdout"


def test_stop_all_stops_every_running_strategy(tmp_path):
    first = _spec(tmp_path, "a", LOOP_SCRIPT)
    second = _spec(tmp_path, "b", LOOP_SCRIPT)
    sup = _supervisor(tmp_path, first, second)
    sup.start("a")
    sup.start("b")
    assert sorted(sup.stop_all()) == ["a", "b"]
    assert all(
        item["status"] == "stopped" for item in sup.snapshot()["strategies"]
    )


def test_orphan_is_detected_and_can_be_killed(tmp_path):
    spec = _spec(tmp_path, "loop", LOOP_SCRIPT)
    sup = _supervisor(tmp_path, spec)

    dummy = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        state_dir = tmp_path / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / "loop.json").write_text(
            json.dumps({"pid": dummy.pid, "started_at": time.time()}),
            encoding="utf-8",
        )

        item = next(i for i in sup.snapshot()["strategies"] if i["id"] == "loop")
        assert item["status"] == "orphan"
        assert item["pid"] == dummy.pid

        # orphan 活着时不允许再起一个同 id 进程
        with pytest.raises(StrategyAlreadyRunning):
            sup.start("loop")

        result = sup.stop("loop")
        assert result["forced"] is True
        _wait(lambda: dummy.poll() is not None, timeout=8.0)
        assert not (state_dir / "loop.json").exists()
    finally:
        if dummy.poll() is None:
            dummy.kill()
            dummy.wait(timeout=5)


def test_snapshot_reports_stop_timeout(tmp_path):
    """页面用这个值写"超时 N 秒后强制结束", 不能只在前端写死。"""
    spec = _spec(tmp_path, "loop", LOOP_SCRIPT)
    sup = _supervisor(tmp_path, spec)
    assert sup.snapshot()["stop_timeout_sec"] == 6.0


def test_snapshot_caches_unchanged_log_tail(tmp_path, monkeypatch):
    """监控页每 10 秒拉一次快照: 日志没变时不该反复读文件尾部。"""
    spec = _spec(tmp_path, "loop", LOOP_SCRIPT)
    log = spec.log_file
    assert log is not None
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("2026-11-30 09:30:00 INFO first\n", encoding="utf-8")
    sup = _supervisor(tmp_path, spec)

    calls: list[str] = []
    real = supervisor_module._read_lines

    def counting(path, limit):
        calls.append(str(path))
        return real(path, limit)

    monkeypatch.setattr(supervisor_module, "_read_lines", counting)

    assert sup.snapshot()["strategies"][0]["last_log_line"].endswith("first")
    assert sup.snapshot()["strategies"][0]["last_log_line"].endswith("first")
    assert len(calls) == 1

    with log.open("a", encoding="utf-8") as fh:
        fh.write("2026-11-30 09:31:00 ERROR second\n")
    assert sup.snapshot()["strategies"][0]["last_log_line"].endswith("second")
    assert len(calls) == 2


def test_stop_sentinel_is_cleaned_up(tmp_path):
    spec = _spec(tmp_path, "loop", LOOP_SCRIPT)
    sup = _supervisor(tmp_path, spec)
    sup.start("loop")
    sup.stop("loop")
    assert not (tmp_path / "state" / "loop.stop").exists()
    assert not (tmp_path / "state" / "loop.json").exists()


def test_forced_stop_is_still_stopped_not_crashed(tmp_path):
    """强杀的退出码是 taskkill 给的 1, 不能因此报 crashed。"""
    spec = _spec(tmp_path, "stubborn", STUBBORN_SCRIPT)
    registry = StrategyRegistry(
        specs={spec.id: spec},
        stop_timeout_sec=0.5,
        log_dir=tmp_path / "logs",
    )
    sup = StrategySupervisor(
        registry_loader=lambda: registry, state_dir=tmp_path / "state"
    )
    sup.start("stubborn")
    _wait(lambda: "started" in _stdout(spec))

    result = sup.stop("stubborn")
    assert result["forced"] is True

    item = next(i for i in sup.snapshot()["strategies"] if i["id"] == "stubborn")
    assert item["status"] == "stopped"
    assert item["stop_forced"] is True
    assert item["exit_code"] not in (None, 0)  # taskkill 的退出码仍然保留
    assert not (tmp_path / "state" / "stubborn.json").exists()
    assert not (tmp_path / "state" / "stubborn.stop").exists()


def test_stale_state_file_from_previous_gateway_is_cleaned(tmp_path):
    """网关被强杀后留下的 pid 文件, 进程早没了: 不该在页面上挂一个假 pid。"""
    spec = _spec(tmp_path, "loop", LOOP_SCRIPT)
    sup = _supervisor(tmp_path, spec)
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "loop.json").write_text(
        json.dumps({"pid": 999_999_9, "started_at": time.time()}),
        encoding="utf-8",
    )

    item = next(i for i in sup.snapshot()["strategies"] if i["id"] == "loop")
    assert item["status"] == "stopped"
    assert item["pid"] is None
    assert not (state_dir / "loop.json").exists()


# -- pid 复用防误杀 (H2) ---------------------------------------------------


def test_pid_create_time_of_self_is_available():
    ctime = pid_create_time(os.getpid())
    assert ctime is not None
    assert ctime <= time.time() + 2.0


def test_same_process_checks_liveness_and_creation_time():
    me = os.getpid()
    actual = pid_create_time(me)
    assert actual is not None

    assert _same_process({"pid_ctime": actual}, me) is True
    # 创建时间对不上 = pid 已被别的进程复用
    assert _same_process({"pid_ctime": actual - 3600}, me) is False
    # 旧版本状态文件没有 pid_ctime / 没有状态: 退回只看存活
    assert _same_process({}, me) is True
    assert _same_process(None, me) is True
    # 进程不存在
    assert _same_process({"pid_ctime": actual}, 999_999_9) is False


def test_spawn_records_pid_ctime_in_state_file(tmp_path):
    spec = _spec(tmp_path, "loop", LOOP_SCRIPT)
    sup = _supervisor(tmp_path, spec)
    result = sup.start("loop")
    try:
        state = json.loads((tmp_path / "state" / "loop.json").read_text(encoding="utf-8"))
        assert state["pid"] == result["pid"]
        actual = pid_create_time(result["pid"])
        assert actual is not None
        assert abs(float(state["pid_ctime"]) - actual) <= 2.0
    finally:
        sup.stop("loop")


def test_stop_does_not_kill_a_reused_pid(tmp_path):
    """状态文件里的 pid 现在属于别的进程: 不能 taskkill 它, 只清掉过期状态。"""
    spec = _spec(tmp_path, "loop", LOOP_SCRIPT)
    sup = _supervisor(tmp_path, spec)

    bystander = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        actual = pid_create_time(bystander.pid)
        assert actual is not None
        state_dir = tmp_path / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
        state_path = state_dir / "loop.json"
        state_path.write_text(
            json.dumps(
                {
                    "pid": bystander.pid,
                    "pid_ctime": actual - 3600,  # 记录的是另一个早已退出的进程
                    "started_at": time.time(),
                }
            ),
            encoding="utf-8",
        )

        with pytest.raises(StrategyNotRunning):
            sup.stop("loop")

        assert bystander.poll() is None  # 旁观进程还活着
        assert not state_path.exists()
    finally:
        if bystander.poll() is None:
            bystander.kill()
            bystander.wait(timeout=5)


# -- 停止中状态 (M11) -------------------------------------------------------


def test_stopping_is_a_distinct_subclass_of_already_running():
    assert issubclass(StrategyStopping, StrategyAlreadyRunning)


def test_start_and_stop_while_stopping_raise_stopping(tmp_path):
    spec = _spec(tmp_path, "stubborn", STUBBORN_SCRIPT)
    registry = StrategyRegistry(
        specs={spec.id: spec},
        stop_timeout_sec=2.0,
        log_dir=tmp_path / "logs",
    )
    sup = StrategySupervisor(
        registry_loader=lambda: registry, state_dir=tmp_path / "state"
    )
    sup.start("stubborn")
    _wait(lambda: "started" in _stdout(spec))

    stopper = threading.Thread(target=sup.stop, args=("stubborn",), daemon=True)
    stopper.start()
    try:
        def is_stopping():
            item = next(i for i in sup.snapshot()["strategies"] if i["id"] == "stubborn")
            return item["status"] == "stopping"

        _wait(is_stopping)
        with pytest.raises(StrategyStopping):
            sup.start("stubborn")
        with pytest.raises(StrategyStopping):
            sup.stop("stubborn")
    finally:
        stopper.join(timeout=15)

    item = next(i for i in sup.snapshot()["strategies"] if i["id"] == "stubborn")
    assert item["status"] == "stopped"


# -- 日志文件被重写 (M8/M9) -------------------------------------------------


def test_tail_returns_signature_and_appends_do_not_reset(tmp_path):
    spec = _spec(tmp_path, "loop", LOOP_SCRIPT)
    assert spec.log_file is not None
    spec.log_file.parent.mkdir(parents=True, exist_ok=True)
    spec.log_file.write_text("2026-11-25 09:31:00 INFO first\n", encoding="utf-8")
    sup = _supervisor(tmp_path, spec)

    first = sup.tail("loop")
    assert first["sig"]
    assert first["reset"] is False

    with open(spec.log_file, "a", encoding="utf-8") as fh:
        fh.write("2026-11-25 09:31:01 INFO second\n")
    delta = sup.tail("loop", offset=first["offset"], sig=first["sig"])
    assert delta["reset"] is False
    assert delta["lines"] == ["2026-11-25 09:31:01 INFO second"]


def test_tail_detects_rewritten_file_even_when_it_grew_past_old_offset(tmp_path):
    """日志被截断重写, 新内容又长过旧 offset: 只看 offset 会漏掉开头, 必须靠文件头指纹发现。"""
    spec = _spec(tmp_path, "loop", LOOP_SCRIPT)
    assert spec.log_file is not None
    spec.log_file.parent.mkdir(parents=True, exist_ok=True)
    spec.log_file.write_text("2026-11-25 09:31:00 INFO old\n", encoding="utf-8")
    sup = _supervisor(tmp_path, spec)
    first = sup.tail("loop")

    rewritten = "".join(
        f"2026-11-26 10:00:{i:02d} ERROR new line number {i}\n" for i in range(10)
    )
    spec.log_file.write_text(rewritten, encoding="utf-8")
    assert spec.log_file.stat().st_size > first["offset"]

    result = sup.tail("loop", offset=first["offset"], sig=first["sig"])
    assert result["reset"] is True
    assert result["lines"][0].endswith("new line number 0")
    assert len(result["lines"]) == 10


def test_tail_without_signature_keeps_legacy_offset_behaviour(tmp_path):
    spec = _spec(tmp_path, "loop", LOOP_SCRIPT)
    assert spec.log_file is not None
    spec.log_file.parent.mkdir(parents=True, exist_ok=True)
    spec.log_file.write_text("2026-11-25 09:31:00 INFO a\n", encoding="utf-8")
    sup = _supervisor(tmp_path, spec)
    first = sup.tail("loop")

    # 文件缩短到 offset 以内: 没有 sig 也要识别为重写
    spec.log_file.write_text("X\n", encoding="utf-8")
    result = sup.tail("loop", offset=first["offset"])
    assert result["reset"] is True
