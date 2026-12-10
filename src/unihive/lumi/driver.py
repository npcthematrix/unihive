"""确定性驱动: 一步一步调 ``agent-desktop`` 操作 LUMI, 中间不经过模型。

为什么不让模型逐步执行 —— 2026-11-26 实测: 每一步之间都要一次模型往返
(≈2s), 发送阶段七步下来 LUMI 要占着前台 15~20 秒。写死在这里之后,
发送阶段 2~3 秒结束, 焦点可以立刻还给用户。

链路上的角色分工:
    控制台 → LumiBroker → ``hermes -z`` (只负责跑下面这条命令)
           → ``python -m src.unihive.lumi.driver`` → agent-desktop → lumi.exe

几个必须照做的约束 (都是真机上量出来的, 别改回去):

1. **写输入框必须 LUMI 是前台窗口。** 后台调 ``set-value`` 返回
   ``ACTION_FAILED: Post-action state does not match the requested change``,
   ``type`` 返回 ``Target element lost focus before physical input delivery``。
   Windows 前台锁还会让 ``focus-window`` 本身失败 —— 这时不要重试, 直接报错。
2. **「新对话」只能物理点坐标。** 无障碍树里有三个同名按钮, 语义点击永远
   ``AMBIGUOUS_TARGET``。坐标用 ``list-windows`` 读到的窗口原点 + 配置里的
   窗口内偏移现算, 不能写死屏幕坐标 (窗口挪到 (223,27) 后, 写死的 (103,73)
   点在了盖在上面的浏览器上)。
3. **提交用语义点「发送消息」**, 不依赖 ``press return``。
4. **复制回答不需要前台**: 「复制 Markdown」是语义 Invoke, 后台也能点,
   点完读剪贴板。
5. **回答在后台照常生成**, 窗口被完全盖住也不影响 (实测被 Edge 全屏盖住,
   28 秒正常出答案)。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from .config import BrokerSettings, load_settings
from .prompt import resolve_click_point

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

DEFAULT_WAIT_SEC = 120.0
#: 每次等回答的片长。等完还没出、且 LUMI 被完全盖住, 就抬一下前台把
#: 被节流的渲染冲出来。
WAIT_CHUNK_SEC = 6.0
#: 抬到前台停留多久。够 Chromium 把积压的流处理完就行, 越短越好。
PULSE_HOLD_SEC = 0.8
#: 最多抬几次。长回答在后台被盖住时每片都要抬一下, 次数封顶免得反复闪。
MAX_PULSES = 4


class DriverError(RuntimeError):
    """某一步没做成。消息直接给用户看, 要写清楚卡在哪。"""


def _ad_exe() -> str:
    """``agent-desktop`` 在 Windows 上是 .cmd, 必须解析成完整路径。"""
    return shutil.which("agent-desktop") or "agent-desktop"


def _env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return env


def _call(*args: str, stdin: str | None = None, timeout: float = 60.0) -> dict:
    """跑一条 agent-desktop 命令, 返回解析后的 JSON。"""
    argv = [_ad_exe(), *args]
    try:
        proc = subprocess.run(
            argv,
            input=stdin,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=_env(),
            creationflags=_CREATE_NO_WINDOW,
        )
    except FileNotFoundError as exc:
        raise DriverError("找不到 agent-desktop，请确认已全局安装") from exc
    except subprocess.TimeoutExpired as exc:
        raise DriverError(f"agent-desktop {args[0]} 超过 {timeout:.0f}s 未返回") from exc

    try:
        payload = json.loads(proc.stdout or "{}")
    except ValueError as exc:
        tail = (proc.stderr or proc.stdout or "").strip()[-200:]
        raise DriverError(f"agent-desktop {args[0]} 输出无法解析: {tail}") from exc
    if not isinstance(payload, dict):
        raise DriverError(f"agent-desktop {args[0]} 返回了非对象 JSON")
    return payload


def _ok_data(payload: dict, what: str):
    """校验 ``ok``, 返回 ``data`` 原样 —— 注意各命令的 data 形状不一样:
    ``list-windows`` 是数组, ``find`` 是 ``{matches: [...]}``。"""
    if payload.get("ok") is False:
        err = payload.get("error") or {}
        code = err.get("code") or "UNKNOWN"
        msg = str(err.get("message") or "")[:200]
        raise DriverError(f"{what} 失败 ({code}): {msg}" if msg else f"{what} 失败 ({code})")
    return payload.get("data")


def _dict_data(payload: dict, what: str) -> dict:
    data = _ok_data(payload, what)
    return data if isinstance(data, dict) else {}


def _windows(*args: str) -> list[dict]:
    data = _ok_data(_call("list-windows", *args), "读取窗口列表")
    rows = data.get("data") if isinstance(data, dict) else data
    return [w for w in rows if isinstance(w, dict)] if isinstance(rows, list) else []


def _matches(*args: str) -> list[dict]:
    data = _ok_data(_call("find", *args), "查找元素")
    rows = data.get("matches") if isinstance(data, dict) else data
    return [m for m in rows if isinstance(m, dict)] if isinstance(rows, list) else []


class _Session:
    """一次提问的状态: 借来的焦点、LUMI 的窗口 id。"""

    def __init__(self, settings: BrokerSettings) -> None:
        self.settings = settings
        self.app = settings.lumi.app
        self.prev_id = ""
        self.lumi_id = ""
        self.borrowed = False

    # -- 焦点 --------------------------------------------------------------

    def remember_foreground(self) -> None:
        """记下用户当前的前台窗口。

        必须在 ``window_bounds()`` 之前调 —— 那一步可能会 ``restore`` 最小化
        的 LUMI, 一 restore LUMI 就跑到前台, 再记就记成 LUMI 自己了 (焦点
        永远不会还回去)。这里一次 list-windows 同时认出 LUMI 的窗口 id 和
        当前前台窗口, 前台本来就是 LUMI 就不算「借」。
        """
        focused_id = ""
        for win in _windows():
            if str(win.get("app_name") or "").lower() == self.app.lower():
                self.lumi_id = str(win.get("id") or "")
            if win.get("is_focused"):
                focused_id = str(win.get("id") or "")
        if focused_id and focused_id != self.lumi_id:
            self.prev_id = focused_id

    def focus_lumi(self) -> None:
        payload = _call("focus-window", "--app", self.app)
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        focused = data.get("focused") or {}
        if payload.get("ok") is False or not focused.get("is_focused"):
            err = payload.get("error") or {}
            detail = str(err.get("message") or err.get("code") or "")[:120]
            raise DriverError(
                "LUMI 无法切到前台（可能有窗口正在前台操作），请稍后重试"
                + (f"；{detail}" if detail else "")
            )
        self.borrowed = True

    def restore_focus(self) -> None:
        """把焦点还给用户原来的窗口。失败不抛 —— 任务已经做完了。"""
        if not (self.settings.lumi.restore_focus and self.borrowed and self.prev_id):
            return
        try:
            _call("focus-window", "--window-id", self.prev_id, timeout=15)
        except DriverError:
            pass

    # -- 步骤 --------------------------------------------------------------

    def window_bounds(self) -> dict:
        rows = _windows("--app", self.app)
        if not rows:
            raise DriverError(f"没有找到 {self.app} 窗口，请先打开同花顺 LUMI")
        if rows[0].get("minimized"):
            _ok_data(_call("restore", "--app", self.app), "还原 LUMI 窗口")
            rows = _windows("--app", self.app) or rows
        self.lumi_id = str(rows[0].get("id") or "")
        return rows[0].get("bounds") or {}

    def new_chat(self, bounds: dict) -> None:
        point = resolve_click_point(bounds, self.settings)
        if point is None:
            raise DriverError("读不到 LUMI 窗口位置，无法定位「新对话」按钮")
        done = self.settings.lumi.done_text

        _ok_data(
            _call("mouse-click", "--headed", "--xy", f"{point[0]},{point[1]}"),
            "点击「新对话」",
        )
        # 点完必须没有「复制 Markdown」: 还有的话说明上一步点偏了, 还停在
        # 上一轮的答案上 —— 继续走会把上一轮的回答当成这一轮的返回。
        if _matches("--app", self.app, "--role", "button", "--name", done):
            raise DriverError("「新对话」没点中（回答区还留着上一轮的按钮）")

    def type_question(self, question: str) -> None:
        found = _matches("--app", self.app, "--role", "textfield")
        if not found:
            raise DriverError("找不到 LUMI 输入框")
        ref = str(found[0].get("ref_id") or "")
        if not ref:
            raise DriverError("LUMI 输入框没有 ref_id")
        _ok_data(_call("focus", ref, "--headed"), "聚焦输入框")
        _ok_data(
            _call("type", "--headed", ref, "--stdin", stdin=question), "输入问题"
        )

    def submit(self) -> None:
        found = _matches(
            "--app", self.app, "--role", "button", "--name", self.settings.lumi.send_text
        )
        if not found:
            raise DriverError("找不到「发送消息」按钮（输入框可能没写进去）")
        _ok_data(_call("click", str(found[0].get("ref_id") or "")), "提交问题")

    def _wait_text(self, seconds: float) -> bool:
        """等「复制 Markdown」出现。超时返回 False, 其它错误照抛。"""
        payload = _call(
            "wait",
            "--app",
            self.app,
            "--text",
            self.settings.lumi.done_text,
            "--timeout",
            str(max(1, int(seconds * 1000))),
            timeout=seconds + 30,
        )
        if payload.get("ok") is False:
            err = payload.get("error") or {}
            if err.get("code") == "TIMEOUT":
                return False
            raise DriverError(f"等待回答失败: {err.get('code')} {err.get('message')}")
        return True

    def _covered_by_foreground(self) -> bool:
        """LUMI 是否被前台窗口完全盖住。

        被盖住时 Chromium 判定窗口 occluded, 会把渲染节流, 回答卡在那里不动
        (实测卡了 5 分钟; 一抬到前台 4 秒就出来)。所以要判断一下, 别把
        「被遮挡」误当成「LUMI 算得慢」。
        """
        if not self.prev_id:
            return False
        lumi: dict = {}
        fg: dict = {}
        focused_id = ""
        for win in _windows():
            bounds = win.get("bounds") or {}
            wid = str(win.get("id") or "")
            if str(win.get("app_name") or "").lower() == self.app.lower():
                lumi = bounds
            if wid == self.prev_id:
                fg = bounds
            if win.get("is_focused"):
                focused_id = wid
        # LUMI 自己在前台就不可能被遮挡 —— 几何判断不看 z 序, 得单独排除。
        if focused_id and focused_id == self.lumi_id:
            return False
        try:
            return (
                fg["x"] <= lumi["x"]
                and fg["y"] <= lumi["y"]
                and fg["x"] + fg["width"] >= lumi["x"] + lumi["width"]
                and fg["y"] + fg["height"] >= lumi["y"] + lumi["height"]
            )
        except (KeyError, TypeError):
            return False

    def _pulse(self) -> None:
        """把 LUMI 抬到前台一小会儿把积压的流冲出来, 然后立刻还回去。

        这是唯一需要二次抢焦点的地方, 所以只在前台窗口把 LUMI 完全盖住时才做,
        而且只停 ``PULSE_HOLD_SEC`` 秒。
        """
        _ok_data(_call("focus-window", "--app", self.app), "把 LUMI 切到前台")
        time.sleep(PULSE_HOLD_SEC)
        try:
            _call("focus-window", "--window-id", self.prev_id, timeout=15)
        except DriverError:
            pass

    def wait_answer(self, timeout_sec: float) -> None:
        deadline = time.monotonic() + timeout_sec
        pulses = 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise DriverError(
                    f"等待回答超时（{timeout_sec:.0f}s），LUMI 没有给出回答"
                    "（如果 LUMI 窗口一直被别的窗口完全盖住，请把它露出一部分）"
                )
            if self._wait_text(min(WAIT_CHUNK_SEC, remaining)):
                return
            # 还没出回答: 如果是被完全盖住导致的节流, 抬一下就能冲出来。
            if pulses < MAX_PULSES and self._covered_by_foreground():
                pulses += 1
                self._pulse()

    def copy_answer(self) -> str:
        found = _matches(
            "--app", self.app, "--role", "button", "--name", self.settings.lumi.done_text
        )
        if not found:
            raise DriverError("回答区没有「复制 Markdown」按钮")
        _ok_data(_call("click", str(found[0].get("ref_id") or "")), "点击「复制 Markdown」")
        data = _dict_data(_call("clipboard-get", "--format", "text"), "读取剪贴板")
        text = str(data.get("text") or "")
        if not text.strip():
            raise DriverError("剪贴板是空的，没有取到回答")
        return text


def ask(
    question: str,
    settings: BrokerSettings,
    *,
    new_chat: bool = True,
    timeout_sec: float = DEFAULT_WAIT_SEC,
) -> str:
    """把问题交给 LUMI, 返回回答的 Markdown 原文。"""
    session = _Session(settings)
    # 先记前台 (这时 LUMI 可能还是最小化的), 再去读 bounds —— 读 bounds 可能
    # 触发 restore, 把 LUMI 提到前台。
    session.remember_foreground()
    bounds = session.window_bounds()
    try:
        session.focus_lumi()
        if new_chat:
            session.new_chat(bounds)
        session.type_question(question)
        session.submit()
        # 发送完立刻还焦点 —— 后面几十秒不需要它。
        session.restore_focus()
        session.wait_answer(timeout_sec)
        return session.copy_answer()
    finally:
        session.restore_focus()


# ---------------------------------------------------------------------------
# CLI —— HERMES 只负责跑这一条命令
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m src.unihive.lumi.driver",
        description="确定性驱动同花顺 LUMI 提问, 结果写入 --answer-file。",
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--question-file", help="问题文本文件 (UTF-8)")
    source.add_argument("--question", help="问题文本")
    parser.add_argument("--answer-file", required=True, help="回答写入这个文件 (UTF-8)")
    parser.add_argument("--reuse-chat", action="store_true", help="不新建对话")
    parser.add_argument("--timeout-sec", type=float, default=DEFAULT_WAIT_SEC)
    parser.add_argument("--config", help="lumi_broker.yaml 路径")
    args = parser.parse_args(argv)

    # 无论调用方的控制台是什么编码, 都用 UTF-8 写文件 / 输出。
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    if args.question_file:
        question = Path(args.question_file).read_text(encoding="utf-8")
    else:
        question = args.question or ""
    if not question.strip():
        print("ERROR: 问题为空", file=sys.stderr)
        return 2

    settings = load_settings(args.config)
    started = time.time()
    try:
        answer = ask(
            question,
            settings,
            new_chat=not args.reuse_chat,
            timeout_sec=args.timeout_sec,
        )
    except DriverError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    Path(args.answer_file).write_text(answer, encoding="utf-8")
    print(f"OK {len(answer)} chars {time.time() - started:.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
