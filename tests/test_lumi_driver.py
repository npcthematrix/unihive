"""确定性驱动的单测: 步骤顺序、焦点归还时机、失败文案。

全部走假的 ``_call``, 不会真的去点桌面。
"""
from __future__ import annotations

import time

import pytest

from src.unihive.lumi import driver
from src.unihive.lumi.config import BrokerSettings, HermesSettings, LumiSettings


def _settings(tmp_path) -> BrokerSettings:
    return BrokerSettings(
        db_path=tmp_path / "lumi.db",
        hermes=HermesSettings(exe="hermes", timeout_sec=180, workspace=str(tmp_path)),
        lumi=LumiSettings(new_chat_offset=(10, 20)),
    )


class FakeDesktop:
    """按命令分发, 记录调用顺序。"""

    def __init__(self, *, answer: str = "# 答案", done_after_click: bool = False,
                 focus_denied: bool = False, lumi_minimized: bool = False,
                 wait_failures: int = 0, cover_lumi: bool = False) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.stdin: list[str | None] = []
        self.answer = answer
        self.done_after_click = done_after_click
        self.focus_denied = focus_denied
        self.clicked_new_chat = False
        self.waited = False
        self.lumi_minimized = lumi_minimized
        self.restored = False
        self.wait_failures = wait_failures
        self.cover_lumi = cover_lumi

    # -- 调用入口 ----------------------------------------------------------

    def __call__(self, *args, stdin=None, timeout=60.0):
        self.calls.append(args)
        self.stdin.append(stdin)
        handler = getattr(self, f"_{args[0].replace('-', '_')}", None)
        assert handler is not None, f"未预期的命令: {args}"
        return handler(args)

    # -- 各命令 ------------------------------------------------------------

    def _list_windows(self, args):
        # 真实形状: data 是数组 (find 的 data 才是 {matches: [...]})
        if "--app" in args:
            minimized = self.lumi_minimized and not self.restored
            bounds = (
                {"x": -32000, "y": -32000, "width": 176, "height": 30}
                if minimized
                else {"x": 200, "y": 30, "width": 1474, "height": 981}
            )
            return {
                "ok": True,
                "data": [
                    {
                        "id": "w-lumi",
                        "app_name": "lumi.exe",
                        "title": "同花顺AI",
                        "minimized": minimized,
                        "is_focused": self.restored,
                        "bounds": bounds,
                    }
                ],
            }
        return {
            "ok": True,
            "data": [
                {
                    "id": "w-prev",
                    "app_name": "msedge.exe",
                    "title": "Edge",
                    "is_focused": True,
                    # 最大化把 LUMI 完全盖住
                    "bounds": (
                        {"x": -8, "y": -8, "width": 1936, "height": 1043}
                        if self.cover_lumi
                        else {"x": 0, "y": 0, "width": 800, "height": 900}
                    ),
                },
                {
                    "id": "w-lumi",
                    "app_name": "lumi.exe",
                    "title": "同花顺AI",
                    "is_focused": False,
                    "bounds": {"x": 200, "y": 30, "width": 1474, "height": 981},
                },
            ],
        }

    def _restore(self, args):
        self.restored = True
        return {"ok": True, "data": {}}

    def _focus_window(self, args):
        if "--app" in args and self.focus_denied:
            return {"ok": False, "error": {"code": "ACTION_FAILED", "message": "not foreground"}}
        return {"ok": True, "data": {"focused": {"is_focused": True}}}

    def _mouse_click(self, args):
        self.clicked_new_chat = True
        return {"ok": True, "data": {}}

    def _find(self, args):
        role = args[args.index("--role") + 1]
        name = args[args.index("--name") + 1] if "--name" in args else ""
        if role == "textfield":
            return {"ok": True, "data": {"matches": [{"ref_id": "@s1:e1"}]}}
        if name == "发送消息":
            return {"ok": True, "data": {"matches": [{"ref_id": "@s1:e2"}]}}
        if name == "复制 Markdown":
            # 新对话之后、等待之前必须为空; 等到回答后才有这个按钮。
            # done_after_click=True 模拟「点偏了, 还停在上一轮答案上」。
            if self.done_after_click or self.waited:
                return {"ok": True, "data": {"matches": [{"ref_id": "@s1:e9"}]}}
            return {"ok": True, "data": {"matches": []}}
        return {"ok": True, "data": {"matches": []}}

    def _focus(self, args):
        return {"ok": True, "data": {}}

    def _type(self, args):
        return {"ok": True, "data": {}}

    def _click(self, args):
        return {"ok": True, "data": {}}

    def _wait(self, args):
        if self.wait_failures > 0:
            self.wait_failures -= 1
            # 真的 wait 会阻塞到超时, 这里睡一点, 否则循环空转几千次
            time.sleep(0.02)
            return {"ok": False, "error": {"code": "TIMEOUT", "message": "no match"}}
        self.waited = True
        return {"ok": True, "data": {}}

    def _clipboard_get(self, args):
        return {"ok": True, "data": {"text": self.answer}}

    # -- 断言辅助 ----------------------------------------------------------

    def names(self) -> list[str]:
        return [c[0] for c in self.calls]

    def index_of(self, name: str, *, needle: str | None = None) -> int:
        for i, call in enumerate(self.calls):
            if call[0] == name and (needle is None or needle in call):
                return i
        raise AssertionError(f"没有找到调用 {name} {needle}")


@pytest.fixture
def fake(monkeypatch):
    desktop = FakeDesktop()
    monkeypatch.setattr(driver, "_call", desktop)
    return desktop


def test_ask_returns_clipboard_answer(tmp_path, fake):
    assert driver.ask("量比是什么", _settings(tmp_path)) == "# 答案"


def test_ask_sends_question_through_stdin(tmp_path, fake):
    driver.ask("量比是什么", _settings(tmp_path))
    assert "量比是什么" in [s for s in fake.stdin if s]


def test_new_chat_uses_window_origin_plus_offset(tmp_path, fake):
    """窗口在 (200,30) + 偏移 (10,20) → 点 (210,50)。写死坐标就会点偏。"""
    driver.ask("q", _settings(tmp_path))
    call = fake.calls[fake.index_of("mouse-click")]
    assert call[-1] == "210,50"


def test_focus_is_returned_before_waiting(tmp_path, fake):
    """等待回答那几十秒不该占着用户的前台窗口。"""
    driver.ask("q", _settings(tmp_path))
    restore = fake.index_of("focus-window", needle="w-prev")
    assert restore < fake.index_of("wait")
    # 复制完再确认一次
    assert fake.names().count("focus-window") >= 3


def test_focus_denied_reports_actionable_error(tmp_path, monkeypatch):
    desktop = FakeDesktop(focus_denied=True)
    monkeypatch.setattr(driver, "_call", desktop)
    with pytest.raises(driver.DriverError) as exc:
        driver.ask("q", _settings(tmp_path))
    assert "无法切到前台" in str(exc.value)
    # 没借到焦点就不该去归还, 更不该继续往下点
    assert "mouse-click" not in desktop.names()


def test_missed_new_chat_is_detected(tmp_path, monkeypatch):
    """点偏了还停在上一轮答案上时, 不能把上一轮的回答当成这一轮的。"""
    desktop = FakeDesktop(done_after_click=True)
    monkeypatch.setattr(driver, "_call", desktop)
    with pytest.raises(driver.DriverError) as exc:
        driver.ask("q", _settings(tmp_path))
    assert "没点中" in str(exc.value)


def test_reuse_chat_skips_new_chat_click(tmp_path, fake):
    driver.ask("q", _settings(tmp_path), new_chat=False)
    assert "mouse-click" not in fake.names()


def test_minimized_lumi_still_returns_focus(tmp_path, monkeypatch):
    """restore 会把 LUMI 提到前台 —— 记 PREV 必须在 restore 之前, 否则记成
    LUMI 自己, 焦点永远还不回去。"""
    desktop = FakeDesktop(lumi_minimized=True)
    monkeypatch.setattr(driver, "_call", desktop)
    driver.ask("q", _settings(tmp_path))
    assert "restore" in desktop.names()
    assert desktop.index_of("focus-window", needle="w-prev") < desktop.index_of("wait")
    # 最小化时读到的 -32000 不能用来算点击坐标
    assert desktop.calls[desktop.index_of("mouse-click")][-1] == "210,50"


def test_empty_clipboard_is_an_error(tmp_path, monkeypatch):
    desktop = FakeDesktop(answer="   ")
    monkeypatch.setattr(driver, "_call", desktop)
    with pytest.raises(driver.DriverError) as exc:
        driver.ask("q", _settings(tmp_path))
    assert "剪贴板" in str(exc.value)


def test_wait_timeout_reports_timeout(tmp_path, monkeypatch):
    desktop = FakeDesktop(wait_failures=99)
    monkeypatch.setattr(driver, "_call", desktop)
    with pytest.raises(driver.DriverError) as exc:
        driver.ask("q", _settings(tmp_path), timeout_sec=0.3)
    assert "超时" in str(exc.value)


def test_covered_lumi_gets_a_short_pulse(tmp_path, monkeypatch):
    """窗口被前台完全盖住时, 回答会被节流 —— 抬一下前台把流冲出来再还回去。"""
    desktop = FakeDesktop(wait_failures=1, cover_lumi=True)
    monkeypatch.setattr(driver, "_call", desktop)
    monkeypatch.setattr(driver, "PULSE_HOLD_SEC", 0)

    assert driver.ask("q", _settings(tmp_path), timeout_sec=5) == "# 答案"
    # 一次是发送前借焦点, 一次是冲流
    assert len([c for c in desktop.calls if c[0] == "focus-window" and "--app" in c]) == 2


def test_uncovered_lumi_is_not_pulsed(tmp_path, monkeypatch):
    """LUMI 没被盖住时不要乱抢焦点 —— 等不到就一直等, 最后报超时。"""
    desktop = FakeDesktop(wait_failures=99, cover_lumi=False)
    monkeypatch.setattr(driver, "_call", desktop)
    with pytest.raises(driver.DriverError):
        driver.ask("q", _settings(tmp_path), timeout_sec=0.3)
    assert len([c for c in desktop.calls if c[0] == "focus-window" and "--app" in c]) == 1


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_cli_writes_answer_file(tmp_path, monkeypatch):
    monkeypatch.setattr(driver, "ask", lambda *a, **kw: "# 回答")
    q = tmp_path / "q.txt"
    q.write_text("量比是什么", encoding="utf-8")
    a = tmp_path / "a.md"

    code = driver.main(
        ["--question-file", str(q), "--answer-file", str(a), "--config", str(tmp_path / "c.yaml")]
    )
    assert code == 0
    assert a.read_text(encoding="utf-8") == "# 回答"


def test_cli_reports_driver_error_on_stderr(tmp_path, monkeypatch, capsys):
    def boom(*a, **kw):
        raise driver.DriverError("LUMI 无法切到前台")

    monkeypatch.setattr(driver, "ask", boom)
    q = tmp_path / "q.txt"
    q.write_text("q", encoding="utf-8")
    code = driver.main(
        ["--question-file", str(q), "--answer-file", str(tmp_path / "a.md"),
         "--config", str(tmp_path / "c.yaml")]
    )
    assert code == 2
    assert "ERROR: LUMI 无法切到前台" in capsys.readouterr().err


def test_cli_rejects_empty_question(tmp_path, capsys):
    q = tmp_path / "q.txt"
    q.write_text("   ", encoding="utf-8")
    code = driver.main(
        ["--question-file", str(q), "--answer-file", str(tmp_path / "a.md"),
         "--config", str(tmp_path / "c.yaml")]
    )
    assert code == 2
    assert "问题为空" in capsys.readouterr().err
