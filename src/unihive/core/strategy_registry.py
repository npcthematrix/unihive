"""TDX 交易策略注册表: 扫描 ``PYPlugins/user`` + YAML 覆盖。

设计要点
--------

* **不是白名单**。扫描目录下所有带顶层 ``main()`` 的 .py 都会出现在页面上,
  YAML 只覆盖元数据 (显示名 / env / dangerous)。新增脚本丢进
  目录即可见, 不用改配置。
* **安全边界在注册表**。前端只能传 id, 脚本路径与解释器只从扫描结果和
  ``config/strategies.yaml`` 来 —— 不存在「把任意路径交给 Popen」的入口。
* **日志路径三级回退**: YAML ``log_file`` → 脚本源码里的字面量 ``*.log``
  (TDXTKING.py 命中 ``TKING.runtime.log``) → ``<log_dir>/<id>.runtime.log``。
  推断只认第一个匹配, 因为策略里通常只有一个日志文件名常量。
* 每次调用重新读盘 (文件很小), 所以改 YAML / 改脚本不用重启网关。
  单文件 AST 结果按 (mtime, size) 记忆化, 避免轮询页面时反复解析 50KB 源码。
"""
from __future__ import annotations

import ast
import logging
import os
import re
import tempfile
import textwrap
import threading
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import yaml

from .config_db import resolve_project_path

logger = logging.getLogger(__name__)

DEFAULT_CONFIG = "config/strategies.yaml"
ENV_CONFIG_PATH = "UNIHIVE_STRATEGIES_YAML"
DEFAULT_LOG_DIR = "logs/strategies"
DEFAULT_STOP_TIMEOUT = 20.0
_REGISTER_LOCK = threading.Lock()


class StrategyAlreadyRegistered(RuntimeError):
    """策略已登记, 禁止覆盖现有配置。"""


class StrategyRegistrationError(ValueError):
    """登记内容或配置文件无效。"""


def _registry_path(config_path: str | Path | None = None) -> Path:
    raw_path = config_path or os.environ.get(ENV_CONFIG_PATH) or DEFAULT_CONFIG
    return _anchor(raw_path, Path(DEFAULT_CONFIG))

# 与 TQ SDK 同目录的支撑文件/自测脚本, 不是策略。
_EXCLUDED_STEMS = frozenset({
    "tqcenter",
    "tqserver",
    "tqs_test",
    "tdxdata_test",
})

# 策略里 "xxx.log" 形式的字面量 (单双引号都收)。只取第一个匹配。
_LOG_LITERAL_RE = re.compile(r"""["']([A-Za-z0-9_.\-]+\.log)["']""")

# 策略自带的参数编辑器 (页面「策略配置」按钮打开)。
CONFIG_EDITOR_NAME = "config-editor.html"


@dataclass(frozen=True)
class StrategySpec:
    """一个可管理的策略。``log_file`` 为空表示推断失败, 页面退回进程输出。"""

    id: str
    name: str
    script: Path
    enabled: bool = True
    # 默认危险: 扫描到但没登记过的脚本启动前也要二次确认 (fail-safe)。
    dangerous: bool = True
    python: str = ""
    args: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    log_file: Path | None = None
    stdout_file: Path | None = None
    # 策略自带的参数编辑器 (页面「策略配置」按钮打开); 为空 = 没有。
    config_editor: Path | None = None
    # 是否在 strategies.yaml 里登记过 (未登记 = 纯扫描发现)。
    registered: bool = False
    description: str = ""


@dataclass
class StrategyRegistry:
    specs: dict[str, StrategySpec] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    scan_dirs: list[Path] = field(default_factory=list)
    python: str = ""
    stop_timeout_sec: float = DEFAULT_STOP_TIMEOUT
    log_dir: Path = Path(DEFAULT_LOG_DIR)

    def get(self, strategy_id: str) -> StrategySpec:
        try:
            return self.specs[strategy_id]
        except KeyError:
            raise KeyError(f"unknown strategy id: {strategy_id!r}") from None

    def log_collisions(self) -> dict[str, list[str]]:
        """日志路径 → 共享该路径的策略 id 列表 (只返回 >1 的组)。"""
        groups: dict[str, list[str]] = {}
        for spec in self.specs.values():
            if spec.log_file is None:
                continue
            groups.setdefault(str(spec.log_file), []).append(spec.id)
        return {path: ids for path, ids in groups.items() if len(ids) > 1}


# ---------------------------------------------------------------------------
# 源码探测
# ---------------------------------------------------------------------------

# path → (mtime, size, (name, description) | None)
_INSPECT_CACHE: dict[str, tuple[float, int, tuple[str, str] | None]] = {}


def inspect_script(path: Path) -> tuple[str, str] | None:
    """返回 ``(显示名, 描述)``; 没有顶层 ``main()`` 则返回 None。

    用 AST 而不是 import: 策略模块顶层会 import numpy/pandas 甚至加载 DLL,
    页面列个表不该有副作用。
    """
    try:
        st = path.stat()
    except OSError:
        return None
    key = str(path)
    cached = _INSPECT_CACHE.get(key)
    if cached is not None and cached[0] == st.st_mtime and cached[1] == st.st_size:
        return cached[2]
    result: tuple[str, str] | None = None
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        has_main = any(
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "main"
            for node in tree.body
        )
        if has_main:
            doc = (ast.get_docstring(tree) or "").strip()
            first = doc.splitlines()[0].strip() if doc else ""
            first = first.rstrip("。.;；")
            result = (first or path.stem, first)
    except (OSError, SyntaxError, ValueError):
        result = None
    _INSPECT_CACHE[key] = (st.st_mtime, st.st_size, result)
    return result


def infer_log_file(script: Path, strategy_id: str, log_dir: Path) -> Path:
    """三级回退里的后两级: 源码字面量 → ``<log_dir>/<id>.runtime.log``。"""
    try:
        text = script.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    match = _LOG_LITERAL_RE.search(text)
    if match:
        return (script.parent / match.group(1)).resolve()
    return (log_dir / f"{strategy_id}.runtime.log").resolve()


def default_config_editor(script: Path) -> Path | None:
    """脚本同目录的 config-editor.html, 没有返回 None。

    入口脚本与编辑器不在同一目录时 (如 tstar.py + intrada_t_universal/),
    用 strategies.yaml 的 ``config_editor`` 显式指定, 不做子目录猜测 ——
    一个扫描目录下多个策略共用一个子目录时猜错会把别人的编辑器打开。
    """
    direct = script.parent / CONFIG_EDITOR_NAME
    return direct.resolve() if direct.is_file() else None


# ---------------------------------------------------------------------------
# 配置解析
# ---------------------------------------------------------------------------


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("1", "true", "yes", "on"):
            return True
        if lowered in ("0", "false", "no", "off"):
            return False
    if isinstance(value, int):
        return bool(value)
    return default


def _as_str_list(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(str(item) for item in value if str(item).strip())


def _as_env(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    return {str(k): str(v) for k, v in value.items() if str(k).strip()}


def _anchor(raw: Any, default: Path) -> Path:
    """相对路径锚定项目根 (与 cache.db / strategy_id 同一套语义)。"""
    return resolve_project_path(raw if raw is not None else None, str(default))


def _anchor_under(base: Path, raw: Any) -> Path:
    """config_editor 的相对路径锚定策略脚本目录, 写引擎子目录即可。"""
    path = Path(str(raw))
    return (path if path.is_absolute() else base / path).resolve()


def _anchor_env(value: str) -> str:
    """env 值看起来像相对路径时锚定项目根 (如 TKING_LOG_FILE: logs/x.log)。

    非路径值 (数字/开关/代码) 原样保留, 不能被拼成 ``<root>/1``。
    """
    if not value or Path(value).is_absolute():
        return value
    looks_like_path = (
        value.endswith((".log", ".txt", ".json", ".yaml", ".yml"))
        or "/" in value
        or "\\" in value
    )
    return str(resolve_project_path(value, value)) if looks_like_path else value


def _scan_dir(path: Path, errors: list[str]) -> list[Path]:
    if not path.is_dir():
        errors.append(f"scan dir not found: {path}")
        return []
    try:
        entries = sorted(path.glob("*.py"))
    except OSError as exc:  # pragma: no cover - 权限/磁盘异常
        errors.append(f"scan dir unreadable: {path}: {exc}")
        return []
    out: list[Path] = []
    for entry in entries:
        stem = entry.stem
        if stem.startswith("_") or stem.lower() in _EXCLUDED_STEMS:
            continue
        # "TDXTKING - 副本.py" 这类手工备份副本不是入口, 按空白字符排除。
        if any(ch.isspace() for ch in stem):
            continue
        out.append(entry)
    return out


def load_registry(config_path: str | Path | None = None) -> StrategyRegistry:
    """读 YAML + 扫描目录, 返回合并后的注册表 (失败时返回空表 + errors)。"""
    path = _registry_path(config_path)

    registry = StrategyRegistry()
    data: dict[str, Any] = {}
    if path.is_file():
        try:
            loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            if not isinstance(loaded, dict):
                registry.errors.append(f"{path}: top level must be a mapping")
                loaded = {}
            data = loaded
        except (OSError, yaml.YAMLError) as exc:
            registry.errors.append(f"{path}: {exc}")
            data = {}
    else:
        registry.errors.append(f"registry not found: {path}")

    registry.log_dir = _anchor(data.get("log_dir"), Path(DEFAULT_LOG_DIR))
    registry.python = str(data.get("python") or "")
    try:
        registry.stop_timeout_sec = max(
            1.0, float(data.get("stop_timeout_sec", DEFAULT_STOP_TIMEOUT))
        )
    except (TypeError, ValueError):
        registry.errors.append("stop_timeout_sec must be a number; using default")
        registry.stop_timeout_sec = DEFAULT_STOP_TIMEOUT

    overrides = data.get("strategies") or {}
    if not isinstance(overrides, dict):
        registry.errors.append("strategies must be a mapping")
        overrides = {}

    # 1) 扫描发现的脚本作为基线
    for raw_dir in data.get("scan_dirs") or []:
        scan_dir = _anchor(raw_dir, Path("."))
        registry.scan_dirs.append(scan_dir)
        for script in _scan_dir(scan_dir, registry.errors):
            sid = script.stem.lower()
            if sid in registry.specs:
                registry.errors.append(
                    f"duplicate strategy id {sid!r}: "
                    f"{registry.specs[sid].script} vs {script}"
                )
                continue
            inspected = inspect_script(script)
            if inspected is None:
                continue
            name, description = inspected
            registry.specs[sid] = StrategySpec(
                id=sid,
                name=name,
                script=script.resolve(),
                description=description,
                stdout_file=(registry.log_dir / f"{sid}.stdout.log").resolve(),
            )

    # 2) YAML 覆盖 (也可登记扫描目录外的脚本)
    explicit_editors: set[str] = set()
    for sid, raw in overrides.items():
        sid = str(sid)
        if not isinstance(raw, dict):
            registry.errors.append(f"strategies.{sid} must be a mapping")
            continue
        base = registry.specs.get(sid)
        script_raw = raw.get("script")
        if script_raw:
            script = _anchor(script_raw, Path("."))
        elif base is not None:
            script = base.script
        else:
            registry.errors.append(
                f"strategies.{sid}: 'script' is required for a script that is "
                "not discovered by scan_dirs"
            )
            continue
        if not script.is_file():
            registry.errors.append(f"strategies.{sid}: script not found: {script}")
            continue
        inspected = inspect_script(script)
        if inspected is None:
            registry.errors.append(
                f"strategies.{sid}: {script.name} has no top-level main()"
            )
            continue
        default_name, description = inspected
        env = {key: _anchor_env(value) for key, value in _as_env(raw.get("env")).items()}
        explicit_log = raw.get("log_file")
        editor_raw = raw.get("config_editor")
        config_editor: Path | None = None
        if editor_raw:
            explicit_editors.add(sid)
            candidate = _anchor_under(script.parent, editor_raw)
            if candidate.is_file():
                config_editor = candidate
            else:
                registry.errors.append(
                    f"strategies.{sid}: config_editor not found: {candidate}"
                )
        registry.specs[sid] = StrategySpec(
            id=sid,
            name=str(raw.get("name") or (base.name if base else default_name)),
            script=script.resolve(),
            enabled=_as_bool(raw.get("enabled"), True),
            dangerous=_as_bool(raw.get("dangerous"), True),
            python=str(raw.get("python") or registry.python or ""),
            args=_as_str_list(raw.get("args")),
            env=env,
            log_file=(
                _anchor(explicit_log, registry.log_dir)
                if explicit_log
                else None
            ),
            stdout_file=(registry.log_dir / f"{sid}.stdout.log").resolve(),
            config_editor=config_editor,
            registered=True,
            description=description,
        )

    # 3) 补全扫描项的日志路径与解释器, 过滤 enabled: false
    for sid, spec in list(registry.specs.items()):
        if not spec.enabled:
            del registry.specs[sid]
            continue
        patch: dict[str, Any] = {}
        if spec.log_file is None:
            patch["log_file"] = infer_log_file(spec.script, sid, registry.log_dir)
        if not spec.python:
            patch["python"] = registry.python
        if spec.config_editor is None and sid not in explicit_editors:
            patch["config_editor"] = default_config_editor(spec.script)
        if patch:
            registry.specs[sid] = replace(spec, **patch)

    return registry


def register_strategy(
    strategy_id: str, *, name: str | None = None,
    config_path: str | Path | None = None,
) -> dict[str, Any]:
    """登记已扫描发现的策略, 保留 YAML 注释并原子写盘; 不操作进程。"""
    if name is not None and (
        not isinstance(name, str) or not name.strip() or len(name.strip()) > 200
    ):
        raise StrategyRegistrationError("显示名称须为 1–200 个字符")
    path = _registry_path(config_path)
    with _REGISTER_LOCK:
        try:
            source = path.read_text(encoding="utf-8")
            data = yaml.safe_load(source)
            root = yaml.compose(source)
        except (OSError, yaml.YAMLError) as exc:
            raise StrategyRegistrationError("策略配置无法读取，请先修复配置文件") from exc
        if not isinstance(data, dict) or not isinstance(root, yaml.MappingNode):
            raise StrategyRegistrationError("策略配置须为 YAML 对象")
        overrides = data.get("strategies")
        if overrides is not None and not isinstance(overrides, dict):
            raise StrategyRegistrationError("strategies 须为 YAML 对象")
        if strategy_id in (overrides or {}):
            raise StrategyAlreadyRegistered(strategy_id)
        # ID 必须来自扫描清单; 不接受调用方提交脚本路径。
        spec = load_registry(path).get(strategy_id)
        entry = {
            "name": name.strip() if name is not None else spec.name,
            "script": spec.script.as_posix(),
            "dangerous": True,
        }
        updated = {**(overrides or {}), strategy_id: entry}
        expected = {**data, "strategies": updated}
        strategy_node = next(
            (value for key, value in root.value if key.value == "strategies"), None,
        )
        if root.flow_style:
            replacement = yaml.safe_dump(
                expected, allow_unicode=True, sort_keys=False,
                default_flow_style=True, width=1000000,
            ).strip()
            candidate = source[:root.start_mark.index] + replacement + source[root.end_mark.index:]
        elif isinstance(strategy_node, yaml.MappingNode) and not strategy_node.flow_style:
            addition = textwrap.indent(
                yaml.safe_dump({strategy_id: entry}, allow_unicode=True, sort_keys=False),
                " " * strategy_node.start_mark.column,
            )
            at = strategy_node.end_mark.index
            prefix = "" if not source[:at] or source[at - 1] == "\n" else "\n"
            candidate = source[:at] + prefix + addition + source[at:]
        elif strategy_node is not None:
            replacement = yaml.safe_dump(
                updated, allow_unicode=True, sort_keys=False,
                default_flow_style=True, width=1000000,
            ).strip()
            at = strategy_node.start_mark.index
            prefix = " " if source[:at].endswith(":") else ""
            candidate = source[:at] + prefix + replacement + source[strategy_node.end_mark.index:]
        else:
            addition = yaml.safe_dump({"strategies": updated}, allow_unicode=True, sort_keys=False)
            at = root.end_mark.index
            prefix = "" if not source[:at] or source[at - 1] == "\n" else "\n"
            candidate = source[:at] + prefix + addition + source[at:]
        try:
            if yaml.safe_load(candidate) != expected:
                raise StrategyRegistrationError("配置结构无法安全更新，请手动登记")
        except yaml.YAMLError as exc:
            raise StrategyRegistrationError("配置结构无法安全更新，请手动登记") from exc
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent,
                prefix=f".{path.name}.", suffix=".tmp", delete=False,
            ) as fh:
                temporary = Path(fh.name)
                fh.write(candidate)
                fh.flush()
                os.fsync(fh.fileno())
            if path.read_text(encoding="utf-8") != source:
                raise StrategyRegistrationError("配置已被其他操作修改，请刷新后重试")
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return {"id": strategy_id, "registered": True, **entry}
