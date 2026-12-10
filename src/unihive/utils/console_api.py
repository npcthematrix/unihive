"""
Console HTTP API — 纯函数，无 HTTP 框架依赖。
被 gateway_server 在 /api/* 路由下调用，也被原 console_server 直接 serve。
"""
from __future__ import annotations

import asyncio
import atexit
import ipaddress
import json
import logging
import os
import re
import socket
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from starlette.requests import Request
    from starlette.responses import JSONResponse

import httpx
import yaml
from cachetools import TTLCache

from ..core.cfquant_catalog import CATALOG_SOURCE_FILE as _CFQUANT_CATALOG_SOURCE
from ..core.config_merge import apply_config_overlays
from ..storage.config_store import (
    RevisionConflict as _StoreRevisionConflict,
    validate_path as _validate_overlay_path,
)
from ..api.omni_client import BoardDbNotReadyError, MCP_VALID_BOARD_TYPES
from ..api.upstream_client import UpstreamStatus

logger = logging.getLogger(__name__)

# 运行时资源根 (布局感知):
# - dev / editable: <repo>/src/unihive/utils/console_api.py → 向上 4 层 = repo 根
#   (标记: 该目录下有 console.html);
# - installed (非 editable wheel): site-packages/unihive/utils/console_api.py,
#   console.html + static/ 经 hatchling force-include 落在 site-packages (向上 3 层)。
# M1 (round 10 audit): 旧实现固定 4 parents, installed 下指向 venv 根 (多爬一层),
# 与网关侧 config_db.project_root() 不同根 → cache.db/config 读写 split-brain。
def resolve_runtime_root(file_path: Path) -> Path:
    """定位运行时资源根, dev 与 installed 两布局。以 console.html 为布局标记。"""
    f = Path(file_path).resolve()
    dev_root = f.parent.parent.parent.parent
    if (dev_root / "console.html").exists():
        return dev_root
    # installed: site-packages 根 (向上 3 层)
    return f.parent.parent.parent


_RUNTIME_ROOT = resolve_runtime_root(Path(__file__))
# 向后兼容别名 (旧消费方直接读 _PROJECT_ROOT)。
_PROJECT_ROOT = _RUNTIME_ROOT


def resolve_console_html_path(file_path: Path) -> Path:
    """L13 (round 9 audit): 定位 console.html, 兼容 dev 与 installed 布局。

    环境变量 UNIHIVE_CONSOLE_HTML 覆盖 (隔离实例)。
    """
    env = os.getenv("UNIHIVE_CONSOLE_HTML")
    if env:
        return Path(env)
    return resolve_runtime_root(file_path) / "console.html"


def resolve_static_dir(file_path: Path) -> Path:
    """H1 (round 10 audit): 定位 static/ 目录, 与 console.html 同一个运行时根。

    旧实现 gateway 挂载写死 ``_PROJECT_ROOT / 'static'`` (4 parents),
    installed 布局下目录不存在 → Starlette StaticFiles 构造期 raise, 网关拒启。
    环境变量 UNIHIVE_STATIC_DIR 覆盖。
    """
    env = os.getenv("UNIHIVE_STATIC_DIR")
    if env:
        return Path(env)
    return resolve_runtime_root(file_path) / "static"


STATIC_DIR = str(resolve_static_dir(Path(__file__)))
CONSOLE_HTML_PATH = str(resolve_console_html_path(Path(__file__)))
# 可经环境变量指向替代配置 (隔离实例/验证脚本用); 默认锚定运行时根, 与网关
# resolve_project_path / project_root 同根, 否则 PUT 落盘与运行态脱节。
GATEWAY_CONFIG_PATH = os.getenv(
    "UNIHIVE_UPSTREAMS_CONFIG",
    str(_RUNTIME_ROOT / "config" / "upstreams.yaml"),
)
CACHE_DB_PATH = str(_RUNTIME_ROOT / "logs" / "cache.db")

# 从配置文件读取，避免硬编码
_GW_CFG: dict | None = None
_INJECTED: bool = False

# SQLite 配置库 (data/config.db), 由 GatewayServer._load_db_config 装配后注入。
# 两种模式:
# - v2 实体模式 (_db_mode=True): DB 是配置事实源, 同步读路径直接用 gateway
#   注入的 live 装配 config (_GW_CFG, 同一引用), 写路径走实体 CRUD;
# - P1 薄覆盖层模式 (set_config_store 注入, 现仅测试/yaml 逃生模式使用):
#   YAML 是基线, 同步读路径合并 _overlay_rows 行镜像。
# None + 空镜像 = UNIHIVE_CONFIG_SOURCE=yaml 逃生模式, 配置写接口返回 503。
_config_store: Any = None
_db_mode: bool = False
_db_revision: int = 0
_overlay_rows: list = []
_overlay_revision: int = 0

# OmniClient instance (injected by gateway_server)
_OMNI_CLIENT: "OmniClient | None" = None

# OMNI 全量同步 in-flight 互斥: run_sync 最长约 300s 且写同一个 board.db,
# 并发 (双击/旧客户端超时重发) 会触发 SQLite locked 与重复入库。
_omni_sync_lock = asyncio.Lock()


def set_omni_client(client: "OmniClient | None") -> None:
    """GatewayServer injects OmniClient after initialization."""
    global _OMNI_CLIENT
    _OMNI_CLIENT = client


def _omni() -> "OmniClient | None":
    return _OMNI_CLIENT


_upstream_registry: dict[str, object] = {}


def set_upstream_registry(registry: dict[str, object]) -> None:
    """注入 gateway 的 upstreams dict。

    必须传**同一引用**而非拷贝: 热开关 (set_upstream_enabled) 通过
    pop/新 client 赋值实时改这个 dict, metrics / 状态叠加都经
    _get_upstream_client 解析, 快照拷贝会在禁用→重新启用后仍指向
    已 stop 的旧 client (对比 proxy_api 也是别名化 live dict)。
    """
    global _upstream_registry
    _upstream_registry = registry


def _get_upstream_client(name: str) -> object | None:
    return _upstream_registry.get(name)


def set_config(config: dict) -> None:
    """由 GatewayServer.__init__ 注入已加载的 config。

    注入后，_GW_CFG 会被标记为「外部传入」，不再被 _load_gateway_config 覆盖。
    这样 GatewayServer 和 console_api 共用同一份 config，避免双轨不一致。
    """
    global _GW_CFG, _INJECTED
    _GW_CFG = config
    _INJECTED = True


def set_config_store(store: Any, rows: list | None = None, revision: int = 0) -> None:
    """注入 P1 薄覆盖层 ConfigStore 与 overlay 行镜像 (测试/兼容入口)。

    rows 元素只需有 ``.path`` / ``.value`` (ConfigStore.OverlayRow)。
    传 ``store=None`` 进入 yaml 逃生模式 (stop/重置)。运行时网关改走
    :func:`set_config_db` (v2 实体模式); 两者互斥, 本函数会复位实体模式。
    """
    global _config_store, _overlay_rows, _overlay_revision, _db_mode, _db_revision
    _config_store = store
    _overlay_rows = list(rows or [])
    _overlay_revision = int(revision)
    _db_mode = False
    _db_revision = 0


def set_config_db(store: Any, revision: int = 0) -> None:
    """注入 v2 实体模式 ConfigStore (Gateway 启动时) 或复位 (store=None)。

    实体模式下 DB 是事实源: 同步读路径用 gateway 注入的 live 装配 config,
    写路径走 ``update_upstream_enabled`` / ``upsert_section`` 实体 CRUD。
    """
    global _config_store, _db_mode, _db_revision, _overlay_rows, _overlay_revision
    _config_store = store
    _db_mode = store is not None
    _db_revision = int(revision)
    # 实体模式不允许混入 P1 行镜像 (两套写路径互斥)。
    _overlay_rows = []
    _overlay_revision = int(revision)


def invalidate_config_caches() -> None:
    """实体热编辑/出厂更新后丢弃派生缓存 (interfaces 5s / mcp tools 30s)。

    与 5 个既有写站点同手法, 集中成一个入口供 GatewayServer 热编辑调用,
    避免新写路径漏清导致控制台/浏览器看到旧工具集。
    """
    _interfaces_cache.clear()


async def _refresh_overlay_snapshot() -> None:
    """写操作后重新拉全量行 + revision, 更新同步读路径镜像。"""
    global _overlay_rows, _overlay_revision
    if _config_store is None:
        return
    _overlay_rows = list(await _config_store.list_overlays())
    _overlay_revision = int(await _config_store.revision())


def _load_gateway_config() -> dict:
    global _GW_CFG
    if _INJECTED and _GW_CFG is not None:
        return _GW_CFG
    if _GW_CFG is None:
        try:
            from .config_loader import load_config as _load
            _GW_CFG = _load(Path(GATEWAY_CONFIG_PATH), strict_env=False) or {}
        except Exception:
            _GW_CFG = {}
    return _GW_CFG

def _gateway_port() -> int:
    return _load_gateway_config().get("gateway", {}).get("port", 18080)

def _gateway_host() -> str:
    return _load_gateway_config().get("gateway", {}).get("host", "127.0.0.1")


def gateway_http_port() -> int:
    """每次现取, 避免 set_config() 注入晚于模块级常量求值时的 stale 值。"""
    return _gateway_port()


def gateway_host() -> str:
    return _gateway_host()


def mcp_url() -> str:
    return f"http://{gateway_host()}:{gateway_http_port()}/mcp"

# ---------------------------------------------------------------------------
# Masking
# ---------------------------------------------------------------------------

# 精确匹配（大小写不敏感）：字段名本身就是密钥词
_SECRET_EXACT: frozenset[str] = frozenset({
    "key", "token", "secret", "password", "credential",
    "apikey", "authorization", "auth",
})

# 后缀匹配（大小写不敏感）：字段名以 _key / _token 等收尾
_SECRET_SUFFIX = re.compile(r'_(key|token|secret|password|credential)s?$', re.IGNORECASE)


def _is_secret_field(name: str) -> bool:
    """判定字段名是否为密钥字段。

    使用精确匹配 + 后缀匹配, 避免子串匹配把 `keyword` / `token_count` /
    `tokenwave_tdx` 等无关字段误判为密钥。
    """
    if not name:
        return False
    if name.lower() in _SECRET_EXACT:
        return True
    return bool(_SECRET_SUFFIX.search(name))


def mask_sensitive(value: str, show_chars: int = 2) -> str:
    if not value or len(value) <= show_chars * 2:
        return "***"
    return value[:show_chars] + "***" + value[-show_chars:]


def _mask_config_secrets(node: Any) -> Any:
    """递归扫描 config 节点，对密钥类字段打码。返回深拷贝（不修改原对象）。"""
    import copy
    node = copy.deepcopy(node)
    if isinstance(node, dict):
        for k, v in list(node.items()):
            if isinstance(v, str) and _is_secret_field(k):
                node[k] = mask_sensitive(v)
            elif isinstance(v, (dict, list)):
                # 必须把递归返回值回赋, 否则内层 mask 后的新 dict 被丢弃,
                # 外层仍指向原 dict (未 mask 的副本)
                node[k] = _mask_config_secrets(v)
    elif isinstance(node, list):
        for i, item in enumerate(node):
            if isinstance(item, (dict, list)):
                node[i] = _mask_config_secrets(item)
    return node


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


def _read_yaml_config() -> dict:
    """读 YAML 出厂基线 (upstreams.yaml + config.yaml), 未脱敏、不含 overlay。

    每次现取现读盘 — 不复用 GatewayServer.set_config() 注入的 _GW_CFG,
    因为:
    - /api/config / /api/upstreams / /api/interfaces 的语义是「当前配置快照」,
      而非 GatewayServer 进程内经过 load_all_tools mutation 的运行时副本
      (mutation 写在 get_interfaces 自己内部, 不应泄漏到 /api/config)。
    - 测试 fixture 用 monkeypatch.setattr(GATEWAY_CONFIG_PATH, …) 时必须
      看到自己写入的 yaml, 否则断言拿不到期望的 upstream。

    不缓存: 见上面的「每次现取现读盘」理由。
    """
    config_path = Path(GATEWAY_CONFIG_PATH)
    if not config_path.exists():
        return {}
    try:
        from .config_loader import load_config as _shared_load_config

        config = _shared_load_config(config_path, strict_env=False)

        # Merge config.yaml (gateway runtime config)
        config_yaml_path = config_path.parent / "config.yaml"
        if config_yaml_path.exists():
            try:
                config_yaml = _shared_load_config(str(config_yaml_path), strict_env=False)
                for key, value in config_yaml.items():
                    if key not in config:
                        config[key] = value
                    elif isinstance(config[key], dict) and isinstance(value, dict):
                        config[key].update(value)
                    else:
                        config[key] = value
            except Exception as e:
                logger.warning(f"Failed to load config.yaml: {e}")
    except Exception as e:
        logger.warning(f"Shared config loader failed ({e}), falling back to raw YAML")
        with open(config_path, encoding="utf-8") as f:
            config = yaml.safe_load(f) or {}

    return config


def _effective_runtime_config() -> dict | None:
    """v2 实体模式下 gateway 注入的 live 装配 config (同一引用), 否则 None。

    热开关/TTL 热改直接作用在这份 dict 上, 因此读它即读当前生效配置,
    零文件/DB IO; 未注入 (stdio 独立调用/单元测试) 时回落 None。
    """
    if _db_mode and _INJECTED and isinstance(_GW_CFG, dict):
        return _GW_CFG
    return None


def load_config() -> dict:
    """当前生效配置快照, 已脱敏, 带乐观锁 version。

    - v2 实体模式: gateway 启动时装配的 live config (库内实体 + config.yaml
      bootstrap) 即生效配置, 不回读 YAML。293 条 tool spec 由
      /api/interfaces 提供, /api/config 快照不重复携带 ``tools``。
      version 是 config.db 的整数 revision。
    - P1/yaml 模式: YAML 出厂基线 + overlay 行镜像, 零 DB IO; yaml 逃生
      模式 (store=None) version 回落到文件元信息 hash。
    """
    runtime = _effective_runtime_config()
    if runtime is not None:
        snapshot = {k: v for k, v in runtime.items() if k != "tools"}
        masked = _mask_config_secrets(snapshot)
        masked["version"] = _db_revision
        return masked

    config = _read_yaml_config()
    if _overlay_rows:
        config = apply_config_overlays(config, _overlay_rows)
    masked = _mask_config_secrets({**config})
    masked["version"] = (
        _overlay_revision if _config_store is not None else _compute_config_version()
    )
    return masked


def _compute_config_version() -> str:
    """两 yaml 文件 (size, mtime) 的 sha256, 用于乐观锁。

    元信息变更即视为版本变更 — 与 GET / PUT 走的文件完全一致。
    """
    import hashlib

    files = [Path(GATEWAY_CONFIG_PATH), Path(GATEWAY_CONFIG_PATH).parent / "config.yaml"]
    parts: list[str] = []
    for p in files:
        try:
            stat = p.stat()
            parts.append(f"{p.name}:{stat.st_size}:{int(stat.st_mtime)}")
        except OSError:
            parts.append(f"{p.name}:missing")
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]


# ---------------------------------------------------------------------------
# FUYAO cache 运行时热同步
#
# fuyao_cache.tools 工具级 TTL 覆盖的编辑端点已于 2026-09-21 下线 (控制台
# 标签页移除); 配置段仍由 YAML 出厂模板/config.db 提供, 运行时经
# cache_strategy.fuyao_ttl_for 生效。
# ---------------------------------------------------------------------------


def _sync_runtime_fuyao_tools(tools: dict) -> None:
    """overlay 写入后热改 GatewayServer 注入的运行时 config (同一引用)。"""
    cfg = _GW_CFG if _INJECTED and isinstance(_GW_CFG, dict) else None
    if cfg is None:
        return
    fc = cfg.get("fuyao_cache")
    if not isinstance(fc, dict):
        fc = {}
        cfg["fuyao_cache"] = fc
    fc["tools"] = dict(tools)


class ConfigStoreUnavailable(RuntimeError):
    """overlay store 未注入 (UNIHIVE_CONFIG_SOURCE=yaml / 未启动) — 只读模式。"""


def _require_store() -> Any:
    if _config_store is None:
        raise ConfigStoreUnavailable(
            "配置覆盖层未启用 (UNIHIVE_CONFIG_SOURCE=yaml 或网关未初始化)"
        )
    return _config_store


def _coerce_revision(raw: int | str | None) -> int | None:
    """乐观锁 revision: None/空串跳过校验; 接受 int 与纯数字字符串。"""
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        raise ValueError("version 必须是整数 revision")
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and re.fullmatch(r"\d+", raw):
        return int(raw)
    raise ValueError(f"无法识别的 version: {raw!r}; 请刷新页面后重试")


class VersionConflict(Exception):
    """PUT 时客户端 version 与服务端不一致。"""


# ---------------------------------------------------------------------------
# 上游启用/禁用热开关 (2026-09-18)
# ---------------------------------------------------------------------------

# GatewayServer 实例, _do_initialize 后注入、stop() 置 None。
# 仅 /api/config/upstreams/<name>/enabled 回调使用; stdio 模式下无路由可达。
_gateway_server: Any = None


def set_gateway_server(server: Any) -> None:
    """GatewayServer 初始化完成后注入自身。"""
    global _gateway_server
    _gateway_server = server


async def save_upstream_enabled(
    name: str, enabled: bool, *, expected_version: int | str | None = None
) -> dict:
    """持久化某上游 enabled 位。

    v2 实体模式: 直接更新 ``upstream`` 实体行 (DB 是事实源, 同值不 bump,
    未知上游 KeyError), 整数 revision 乐观锁。
    P1 薄覆盖层模式 (兼容/测试): 与出厂值相同 → 删除覆盖行 (恢复出厂),
    不同 → upsert ``upstreams.<name>.enabled``。
    两种模式都只落库; HTTP handler 随后调 GatewayServer.set_upstream_enabled()
    完成热增删 / 断连。
    """
    global _db_revision

    if not isinstance(enabled, bool):
        raise ValueError("'enabled' must be a boolean")
    store = _require_store()
    expected = _coerce_revision(expected_version)

    if _db_mode:
        try:
            revision = await store.update_upstream_enabled(
                name, bool(enabled), expected_revision=expected
            )
        except _StoreRevisionConflict as e:
            raise VersionConflict(
                f"config revision 不一致 (expected={e.expected}, actual={e.actual}); "
                "请刷新页面后重试"
            ) from e
        _db_revision = int(revision)
        _interfaces_cache.clear()
        return {"version": revision}

    upstreams = _read_yaml_config().get("upstreams") or {}
    cfg = upstreams.get(name)
    if not isinstance(cfg, dict):
        raise KeyError(f"Unknown upstream: {name}")
    path = f"upstreams.{name}.enabled"
    _validate_overlay_path(path)
    factory_enabled = bool(cfg.get("enabled", False))
    try:
        if enabled == factory_enabled:
            revision = await store.delete_overlay(
                path, expected_revision=expected
            )
        else:
            revision = await store.upsert_overlay(
                path, enabled, expected_revision=expected
            )
    except _StoreRevisionConflict as e:
        raise VersionConflict(
            f"config revision 不一致 (expected={e.expected}, actual={e.actual}); "
            "请刷新页面后重试"
        ) from e

    await _refresh_overlay_snapshot()
    _interfaces_cache.clear()
    return {"version": revision}


async def save_disable_dangerous(
    disabled: bool, *, expected_version: int | str | None = None
) -> dict:
    """持久化 dangerous kill switch (``disable_dangerous`` 标量 config_section)。

    db 实体模式: 作为顶层标量段入库 (db_assembler 装配时回铺顶层); 仅支持
    db 模式 —— yaml 逃生模式下该开关无实体可写。随后 HTTP handler 调
    GatewayServer.set_disable_dangerous() 完成热摘除/补回。
    """
    global _db_revision

    if not isinstance(disabled, bool):
        raise ValueError("'disabled' must be a boolean")
    store = _require_store()
    if not _db_mode:
        raise ConfigStoreUnavailable(
            "disable_dangerous kill switch 仅支持 config.db 实体模式 "
            "(UNIHIVE_CONFIG_SOURCE=yaml 逃生模式不可用)"
        )
    expected = _coerce_revision(expected_version)
    try:
        revision = await store.upsert_section(
            "disable_dangerous",
            bool(disabled),
            origin="user",
            expected_revision=expected,
        )
    except _StoreRevisionConflict as e:
        raise VersionConflict(
            f"config revision 不一致 (expected={e.expected}, actual={e.actual}); "
            "请刷新页面后重试"
        ) from e
    _db_revision = int(revision)
    _interfaces_cache.clear()
    return {"version": revision}


async def _after_overlay_write() -> None:
    """任意 overlay 写操作后的统一收尾: 刷新镜像 + fuyao TTL 热同步 + 清缓存。"""
    await _refresh_overlay_snapshot()
    effective = load_config()
    effective_tools = (effective.get("fuyao_cache") or {}).get("tools") or {}
    _sync_runtime_fuyao_tools(effective_tools)
    _interfaces_cache.clear()


async def _reconcile_enabled_overlays(paths: list[str]) -> list[str]:
    """覆盖行删除后, 对 ``upstreams.<name>.enabled`` 路径做运行时热收敛。

    行被删 = 恢复 YAML 出厂值, 据此调 GatewayServer.set_upstream_enabled。
    GatewayServer 未注入 (stdio) 时跳过并登记提示; 运行时热改失败不阻断
    请求 (行已落库, 重启后启动链按 overlay 收敛)。
    """
    warnings_list: list[str] = []
    server = _gateway_server
    for raw_path in paths:
        m = re.fullmatch(r"upstreams\.([A-Za-z0-9_-]+)\.enabled", raw_path)
        if m is None:
            continue
        if server is None:
            warnings_list.append(f"{raw_path}: 运行时未注入, 重启后生效")
            continue
        name = m.group(1)
        factory = bool(
            ((_read_yaml_config().get("upstreams") or {}).get(name) or {}).get(
                "enabled", False
            )
        )
        try:
            await server.set_upstream_enabled(name, factory)
        except Exception as e:  # noqa: BLE001 - 行已落库, 重启收敛
            logger.warning("enabled overlay reconcile failed for %s: %s", raw_path, e)
            warnings_list.append(f"{raw_path}: {type(e).__name__}: {e}"[:200])
    return warnings_list


def _require_overlay_mode() -> None:
    """v2 实体模式下停用 P1 覆盖行接口 (config_overlay 表已与运行时解耦)。

    覆盖管理 UI 在 v2 切换时一并退役; 保留这层守卫避免旧前端/脚本误写
    一张运行时不再读取的表。
    """
    if _db_mode:
        raise ConfigStoreUnavailable(
            "v2 实体模式下覆盖行接口已停用, 配置事实源为实体表"
        )


def list_config_overlays() -> dict:
    """覆盖层全量行 (同步读镜像, 零 DB IO)。

    返回 ``{"revision": int, "overlays": [{path, value, revision, updated_at}]}``。
    """
    _require_overlay_mode()
    _require_store()
    return {
        "revision": _overlay_revision,
        "overlays": [
            {
                "path": row.path,
                "value": row.value,
                "revision": row.revision,
                "updated_at": row.updated_at,
            }
            for row in _overlay_rows
        ],
    }


async def delete_config_overlay(
    path: str, *, expected_version: int | str | None = None
) -> dict:
    """删除单行覆盖 (恢复该路径出厂值), 返回 ``{"path", "version", "warnings"}``。"""
    _require_overlay_mode()
    store = _require_store()
    _validate_overlay_path(path)
    expected = _coerce_revision(expected_version)
    try:
        revision = await store.delete_overlay(path, expected_revision=expected)
    except _StoreRevisionConflict as e:
        raise VersionConflict(
            f"config revision 不一致 (expected={e.expected}, actual={e.actual}); "
            "请刷新页面后重试"
        ) from e

    await _after_overlay_write()
    warnings_list = await _reconcile_enabled_overlays([path])
    return {"path": path, "version": revision, "warnings": warnings_list}


async def reset_config_overlays(
    *, expected_version: int | str | None = None
) -> dict:
    """清空全部覆盖行 (一键恢复出厂), 返回 ``{"version", "warnings"}``。"""
    _require_overlay_mode()
    store = _require_store()
    affected = [row.path for row in _overlay_rows]
    expected = _coerce_revision(expected_version)
    try:
        revision = await store.reset(expected_revision=expected)
    except _StoreRevisionConflict as e:
        raise VersionConflict(
            f"config revision 不一致 (expected={e.expected}, actual={e.actual}); "
            "请刷新页面后重试"
        ) from e

    await _after_overlay_write()
    warnings_list = await _reconcile_enabled_overlays(affected)
    return {"version": revision, "warnings": warnings_list}


# ---------------------------------------------------------------------------
# Cache stats
# ---------------------------------------------------------------------------


def _cache_stats_path() -> Path:
    """cache_stats.json 锚定运行时根 (与 Cache._stats_path 的 project_root
    同根)。旧实现写死 CWD 相对路径, CWD 变化时读不到网关写入的统计 →
    命中率静默变 None (裂脑)。"""
    return _RUNTIME_ROOT / "logs" / "cache_stats.json"


def _query_cache_row_counts(cur, now_ts: int) -> dict:
    """条目聚合: 总数 / 活跃 / 过期 / 无过期行 / 最快到期 / 最旧写入。"""
    cur.execute(
        """
        SELECT
            COUNT(*),
            COALESCE(SUM(CASE WHEN expires_at IS NOT NULL AND expires_at > :now
                              THEN 1 ELSE 0 END), 0),
            COALESCE(SUM(CASE WHEN expires_at IS NOT NULL AND expires_at < :now
                              THEN 1 ELSE 0 END), 0),
            COALESCE(SUM(CASE WHEN expires_at IS NULL
                              THEN 1 ELSE 0 END), 0),
            MIN(CASE WHEN expires_at > :now THEN expires_at END),
            MIN(created_at)
        FROM cache
        """,
        {"now": now_ts},
    )
    (
        total,
        live,
        expired,
        null_expiry,
        nearest_expiry,
        oldest_created,
    ) = cur.fetchone()
    return {
        "entries": total,
        "live_entries": live,
        "expired_entries": expired,
        "null_expiry_entries": null_expiry,
        "nearest_expiry": nearest_expiry,
        "oldest_created": oldest_created,
    }


def get_cache_breakdown(limit: int = 20) -> dict:
    """按工具 (cache key 的 ``name:`` 前缀) 聚合条目数, 降序 Top N。

    返回 ``{"tools": Top N 行, "total_tools": 有缓存条目的工具总数}`` —
    占比分母要用全库总条目, 截断提示要用工具总数, 都不能从 Top N 行反推。

    每行含 ``entries`` / ``live`` / ``expired``: 三者口径与
    ``_query_cache_row_counts`` 一致 (expired 只统计 expires_at 已过期的行,
    不含 null_expiry 的历史冻结行), 前端据此排序列出"过期最多的工具"。
    """
    import sqlite3

    now_ts = int(time.time())
    conn = sqlite3.connect(CACHE_DB_PATH, timeout=5)
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT
                CASE WHEN instr(key, ':') > 0
                     THEN substr(key, 1, instr(key, ':') - 1)
                     ELSE key END AS tool,
                COUNT(*) AS entries,
                COALESCE(SUM(CASE WHEN expires_at IS NOT NULL AND expires_at > :now
                                  THEN 1 ELSE 0 END), 0) AS live,
                COALESCE(SUM(CASE WHEN expires_at IS NOT NULL AND expires_at < :now
                                  THEN 1 ELSE 0 END), 0) AS expired
            FROM cache
            GROUP BY tool
            ORDER BY entries DESC
            LIMIT :lim
            """,
            {"now": now_ts, "lim": limit},
        )
        tools = [
            {
                "tool": tool,
                "entries": entries,
                "live": live,
                "expired": expired,
            }
            for tool, entries, live, expired in cur.fetchall()
        ]
        cur.execute(
            """
            SELECT COUNT(*) FROM (
                SELECT 1 FROM cache GROUP BY
                    CASE WHEN instr(key, ':') > 0
                         THEN substr(key, 1, instr(key, ':') - 1)
                         ELSE key END
            )
            """
        )
        total_tools = int(cur.fetchone()[0])
        return {"tools": tools, "total_tools": total_tools}
    finally:
        conn.close()


def get_cache_stats() -> dict:
    cache_path = Path(CACHE_DB_PATH)
    stats_path = _cache_stats_path()
    if not cache_path.exists():
        return {"enabled": False, "error": "Cache DB not found", "timestamp": int(time.time())}
    try:
        size_bytes = cache_path.stat().st_size
        row_counts: dict = {
            "entries": None,
            "live_entries": None,
            "expired_entries": None,
            "null_expiry_entries": None,
            "nearest_expiry": None,
            "oldest_created": None,
        }
        freelist_count = None
        page_count = None
        page_size = None
        try:
            import sqlite3

            conn = sqlite3.connect(CACHE_DB_PATH, timeout=5)
            try:
                cursor = conn.cursor()
                row_counts = _query_cache_row_counts(cursor, int(time.time()))
                # 存储健康度: freelist 是 DELETE 后未回收的死页, VACUUM 可回收
                cursor.execute("PRAGMA freelist_count")
                freelist_count = cursor.fetchone()[0]
                cursor.execute("PRAGMA page_count")
                page_count = cursor.fetchone()[0]
                cursor.execute("PRAGMA page_size")
                page_size = cursor.fetchone()[0]
            finally:
                conn.close()
        except Exception:
            pass
        # WAL 增量页: checkpoint 前先落 cache.db-wal
        wal_path = cache_path.with_name(cache_path.name + "-wal")
        wal_size_bytes = wal_path.stat().st_size if wal_path.exists() else 0
        hits = None
        misses = None
        hit_rate = None
        stats_updated_at = None
        stats_pid = None
        if stats_path.exists():
            try:
                with open(stats_path, encoding="utf-8") as f:
                    s = json.load(f)
                hits = int(s.get("hits", 0))
                misses = int(s.get("misses", 0))
                total = hits + misses
                hit_rate = (hits / total) if total > 0 else None
                stats_updated_at = s.get("updated_at")
                stats_pid = s.get("pid")
            except Exception:
                pass
        return {
            "enabled": True,
            **row_counts,
            "db_size_mb": round(size_bytes / (1024 * 1024), 3),
            "wal_size_bytes": wal_size_bytes,
            "freelist_count": freelist_count,
            "page_count": page_count,
            "page_size": page_size,
            "hits": hits,
            "misses": misses,
            "hit_rate": hit_rate,
            "stats_updated_at": stats_updated_at,
            "stats_pid": stats_pid,
            "timestamp": int(time.time()),
        }
    except Exception as e:
        return {"enabled": False, "error": str(e), "timestamp": int(time.time())}


# ---------------------------------------------------------------------------
# Cache management
# ---------------------------------------------------------------------------


def _live_cache() -> Any:
    """网关活实例上的 Cache (经注入的 gateway_server 解析)。"""
    server = _gateway_server
    return getattr(server, "cache", None) if server is not None else None


async def run_cache_cleanup() -> int:
    """立即触发过期条目清理, 返回删除条数。"""
    cache = _live_cache()
    if cache is None:
        raise RuntimeError("live cache unavailable")
    return int(await cache.cleanup_expired())


async def run_cache_clear() -> bool:
    """清空全部缓存条目。"""
    cache = _live_cache()
    if cache is None:
        raise RuntimeError("live cache unavailable")
    return bool(await cache.clear())


def _vacuum_cache_sync(db_path: str) -> None:
    """VACUUM 回收死页 (sqlite3 直连)。

    VACUUM 不能在事务内执行: isolation_level=None 走 autocommit;
    先 wal_checkpoint(TRUNCATE) 把 WAL 收回主库再 VACUUM。
    """
    import sqlite3

    conn = sqlite3.connect(db_path, timeout=5)
    try:
        conn.isolation_level = None
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("VACUUM")
    finally:
        conn.close()


async def run_cache_vacuum() -> dict:
    """整理缓存数据库, 返回新的文件大小。"""
    if not Path(CACHE_DB_PATH).exists():
        raise RuntimeError("cache db not found")
    await asyncio.to_thread(_vacuum_cache_sync, CACHE_DB_PATH)
    size_bytes = Path(CACHE_DB_PATH).stat().st_size
    wal_path = Path(CACHE_DB_PATH + "-wal")
    return {
        "db_size_mb": round(size_bytes / (1024 * 1024), 3),
        "wal_size_bytes": wal_path.stat().st_size if wal_path.exists() else 0,
    }


# ---------------------------------------------------------------------------
# Upstream probing
# ---------------------------------------------------------------------------

import threading

_probe_cache: TTLCache = TTLCache(maxsize=256, ttl=5.0)
# LOW-5 (2026-09-14 audit): 同 key 并发折叠。get_upstream_status 给每个
# upstream 都 submit 一次 _probe_upstream, 启动瞬间 N 个 worker 同时探活
# 会触发上游 429。in-flight dict 让同 (name, type, base_url) 只跑一次,
# 其他 worker 等结果 (leader 写完 _probe_cache 后 set event)。Event + lock
# 跨线程同步 (follower 在不同 worker 里 wait)。
_probe_in_flight: dict[tuple, threading.Event] = {}
_probe_in_flight_lock = threading.Lock()
_PROBE_ERROR_MAX_CHARS = 200
_PROBE_TIMEOUT = httpx.Timeout(connect=2.0, read=3.0, write=2.0, pool=2.0)


def _probe_upstream(name: str, cfg: dict) -> dict:
    upstream_type = cfg.get("type", "")
    base_url = cfg.get("base_url", "")
    cache_key = (name, upstream_type, base_url)

    payload = _probe_cache.get(cache_key)
    if payload is not None:
        return payload

    # LOW-5: 同 key 已在跑 -> 等结果而非新起一个网络请求
    is_leader = False
    wait_event: threading.Event | None = None
    with _probe_in_flight_lock:
        existing = _probe_in_flight.get(cache_key)
        if existing is not None:
            wait_event = existing
        else:
            wait_event = threading.Event()
            _probe_in_flight[cache_key] = wait_event
            is_leader = True

    if not is_leader:
        # follower: 等 leader 完成, 取它写入 _probe_cache 的结果
        assert wait_event is not None
        wait_event.wait(timeout=_PROBE_TIMEOUT.connect + _PROBE_TIMEOUT.read + 2.0)
        cached_after = _probe_cache.get(cache_key)
        if cached_after is not None:
            return cached_after
        # leader 失败 / 超时: 返回兜底, 不让 follower 永远等
        return {
            "enabled": cfg.get("enabled", False),
            "type": upstream_type,
            "description": cfg.get("description", ""),
            "status": "unknown",
            "latency_ms": None,
            "last_error": "probe coalesce timeout",
        }

    # leader: 真正跑探活
    try:
        result = _do_probe(upstream_type, base_url, cfg)
        _probe_cache[cache_key] = result
        return result
    finally:
        # 唤醒 follower + 清理 in-flight
        with _probe_in_flight_lock:
            _probe_in_flight.pop(cache_key, None)
        wait_event.set()


def _do_probe(upstream_type: str, base_url: str, cfg: dict) -> dict:
    """执行单次 upstream 探活。LOW-5 抽出便于 leader/follower 共享。"""
    result = {
        "enabled": cfg.get("enabled", False),
        "type": upstream_type,
        "description": cfg.get("description", ""),
        "status": "unknown",
        "latency_ms": None,
        "last_error": None,
    }
    # enabled=False 的上游一律直接判 disabled, 不发探活请求。
    # 旧码只在末尾 else 分支 (非 http/http_jsonrpc) 才看 enabled, 于是被禁用的
    # HTTP 上游照样打 /health: 探得通就报 online, 而 get_upstream_status 的汇总
    # 按 enabled 把它计入 disabled, 前端 isUsableUpstream 也按 enabled 判不可用
    # —— 同一行三个口径互相矛盾, 还白白发流量。
    if not result["enabled"]:
        result["status"] = "disabled"
        return result
    if upstream_type == "http" and base_url:
        health_url = base_url.rstrip("/") + "/health"
        try:
            t0 = time.monotonic()
            resp = httpx.get(health_url, timeout=_PROBE_TIMEOUT)
            result["latency_ms"] = round((time.monotonic() - t0) * 1000)
            if resp.status_code == 200:
                result["status"] = "online"
            else:
                result["status"] = "degraded"
        except httpx.TimeoutException:
            result["status"] = "offline"
            result["last_error"] = f"连接超时 ({_PROBE_TIMEOUT.connect}s connect)"
        except Exception as e:
            result["status"] = "offline"
            result["last_error"] = str(e)[:_PROBE_ERROR_MAX_CHARS]
    elif upstream_type == "http_jsonrpc" and base_url:
        try:
            t0 = time.monotonic()
            resp = httpx.post(base_url, json={"jsonrpc": "2.0", "method": "server.info", "id": 1}, timeout=_PROBE_TIMEOUT)
            result["latency_ms"] = round((time.monotonic() - t0) * 1000)
            data: dict = {}
            try:
                data = resp.json()
            except Exception:
                pass
            rpc_err = data.get("error") if isinstance(data, dict) else None
            if rpc_err is not None:
                result["status"] = "degraded"
                result["last_error"] = f"RPC error: {str(rpc_err)[:_PROBE_ERROR_MAX_CHARS]}"
            else:
                result["status"] = "online"
        except httpx.TimeoutException:
            result["status"] = "offline"
            result["last_error"] = f"连接超时 ({_PROBE_TIMEOUT.connect}s connect)"
        except Exception as e:
            result["status"] = "offline"
            result["last_error"] = str(e)[:_PROBE_ERROR_MAX_CHARS]
    elif upstream_type == "cfquant" and base_url:
        # CFQuant: /api/health 是公开端点, 不消耗账号权限。
        health_url = base_url.rstrip("/") + "/api/health"
        try:
            t0 = time.monotonic()
            resp = httpx.get(health_url, timeout=_PROBE_TIMEOUT)
            result["latency_ms"] = round((time.monotonic() - t0) * 1000)
            if resp.status_code < 400:
                result["status"] = "online"
            else:
                result["status"] = "degraded"
        except httpx.TimeoutException:
            result["status"] = "offline"
            result["last_error"] = f"连接超时 ({_PROBE_TIMEOUT.connect}s connect)"
        except Exception as e:
            result["status"] = "offline"
            result["last_error"] = str(e)[:_PROBE_ERROR_MAX_CHARS]
    else:
        # 走到这里 enabled 必为 True (禁用已在函数开头早退)。
        result["status"] = "configured"
    return result


# L9 (round 9 audit): probe executor 改惰性单例 (仿 blocking_pool)。
# 旧实现在模块级 eager 构造 + _shutdown_probe_executor 不置 None →
# stop() 关掉后 get_upstream_status 仍向已关闭的 executor submit, 抛
# RuntimeError; 同进程 restart 后状态页直接崩。惰性 getter 关后置 None,
# 下次取重建。
_probe_executor: ThreadPoolExecutor | None = None


def _get_probe_executor() -> ThreadPoolExecutor:
    """返回进程内共享的 probe executor (惰性创建, 关后可重建)。"""
    global _probe_executor
    if _probe_executor is None:
        _probe_executor = ThreadPoolExecutor(
            max_workers=8, thread_name_prefix="upstream-probe"
        )
    return _probe_executor


def _shutdown_probe_executor() -> None:
    """进程退出 / GatewayServer.stop() 时关掉 probe executor, 避免 worker 线程泄漏。

    LOW-1 (2026-09-14 audit): 之前挂在 atexit 上, 但 stdio transport
    下 FastMCP 可能拦截退出流程, atexit 不保证触发。GatewayServer.stop()
    现在显式调一次, 保证 worker 线程在正常退出路径下被关掉。
    L9 (round 9 audit): 关后置 None, 让 _get_probe_executor 下次惰性重建,
    支持同进程 stop/start 循环。
    """
    global _probe_executor
    if _probe_executor is not None:
        try:
            _probe_executor.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
        _probe_executor = None


# 保留 atexit 兜底: standalone 使用 (无 gateway_server) 仍依赖它。
atexit.register(_shutdown_probe_executor)


def _client_status_bucket(client) -> str:
    """把运行时 client 的状态枚举映射为状态桶, 保留 degraded。

    healthy→online / degraded→degraded / unavailable→offline / unknown→unknown。
    枚举不可读时回退 is_available 二值 (兼容裸测试双)。
    """
    status = getattr(client, "status", None)
    value = getattr(status, "value", status)
    mapping = {
        "healthy": "online",
        "degraded": "degraded",
        "unavailable": "offline",
        "unknown": "unknown",
    }
    if isinstance(value, str) and value in mapping:
        return mapping[value]
    return "online" if getattr(client, "is_available", False) else "offline"


def get_upstream_status() -> dict:
    config = load_config()
    upstreams_cfg = {
        name: cfg for name, cfg in config.get("upstreams", {}).items() if isinstance(cfg, dict)
    }
    futures = {name: _get_probe_executor().submit(_probe_upstream, name, cfg) for name, cfg in upstreams_cfg.items()}
    upstreams_status = {}
    summary = {"total": 0, "online": 0, "degraded": 0, "offline": 0, "disabled": 0, "configured": 0}
    for name, fut in futures.items():
        try:
            info = fut.result(timeout=_PROBE_TIMEOUT.connect + _PROBE_TIMEOUT.read + 1.0)
        except Exception as e:
            logger.warning(f"[{name}] probe executor raised: {e}")
            info = {
                "enabled": True,
                "type": "",
                "status": "offline",
                "latency_ms": None,
                "last_error": str(e)[:_PROBE_ERROR_MAX_CHARS],
                "description": "",
            }
        # 2026-09-17: 覆盖运行时 client 状态 (mootdx2/tdx_quant 等非 HTTP 上游)
        client = _get_upstream_client(name)
        # 刷新时对本地客户端做端口实时检测，避免状态滞后最多 60 秒
        if client is not None and hasattr(client, "_probe_port_sync"):
            try:
                port_reachable = client._probe_port_sync()
                if not port_reachable:
                    # 端口不可达，强制更新状态为 offline
                    if hasattr(client, "_status"):
                        client._status = UpstreamStatus.UNAVAILABLE
            except Exception:
                pass  # 检测失败时跳过，不影响原有状态逻辑
        if client is not None and hasattr(client, "is_available"):
            # 读真实状态枚举而非 is_available 二值折叠:
            # tdx_quant 的 is_available 对 DEGRADED 也返回 True, 旧逻辑会把
            # 「终端在但 TQ 接口未激活」的降级态误报成 online。
            client_status = getattr(client, "status", None)
            info["status"] = _client_status_bucket(client)
        upstreams_status[name] = info
        summary["total"] += 1
        if not info.get("enabled", False):
            summary["disabled"] += 1
        else:
            bucket = info.get("status", "unknown")
            summary[bucket] = summary.get(bucket, 0) + 1
    return {
        "timestamp": int(time.time()),
        "pid": os.getpid(),
        "summary": summary,
        "upstreams": upstreams_status,
        "cache": get_cache_stats(),
    }


# ---------------------------------------------------------------------------
# Interfaces / tool specs
# ---------------------------------------------------------------------------


def _derive_source(spec: dict, upstream_tool_mapping: dict) -> str:
    routing = spec.get("routing") or spec.get("name")
    mapping = upstream_tool_mapping.get(routing) or {}
    sources = list(mapping.keys())
    if sources:
        return sources[0]
    return spec.get("source") or spec.get("upstream") or ""


_interfaces_cache: TTLCache = TTLCache(maxsize=1, ttl=5.0)
_INTERFACES_CACHE_KEY = "interfaces"


def get_interfaces() -> dict:
    """返回工具清单 + routing chain + cache TTL。

    5s TTL 缓存: yaml 模式下 load_all_tools 要遍历 YAML + 跑 codegen,
    每次 /api/interfaces 都重跑是浪费; db 模式只读 live 装配 config。
    前端每几秒轮询时尤其明显。
    """
    cached = _interfaces_cache.get(_INTERFACES_CACHE_KEY)
    if cached is not None:
        return cached  # type: ignore[return-value]

    config_path = Path(GATEWAY_CONFIG_PATH)
    runtime = _effective_runtime_config()
    from ..core.tool_loader import (
        filter_specs_by_env,
        get_cache_ttl,
        derive_routing_chain,
        load_all_tools,
    )

    if runtime is not None:
        # v2 实体模式: 293 条 spec 已在装配 config 中, 只补运行时 env 门控,
        # 不回读 tools_*.yaml; 用未脱敏 live config 算 TTL/chain。
        config = runtime
        tools = filter_specs_by_env(list(runtime.get("tools") or []))
    else:
        config = load_config()
        tools = load_all_tools(config_path, config)
    upstream_tool_mapping = config.get("upstream_tool_mapping", {}) or {}
    result = []
    for spec in tools:
        routing_key = spec.get("routing")
        chain = derive_routing_chain(config, routing_key) if routing_key else []
        cache_ttl_key = spec.get("cache_ttl_key")
        # realtime_quote 是实时接口，不缓存，过滤掉缓存配置
        if cache_ttl_key == "realtime_quote":
            cache_ttl_key = None
            cache_ttl_seconds = None
        else:
            cache_ttl_seconds = get_cache_ttl(config, cache_ttl_key) if cache_ttl_key else None
        params = spec.get("params") or []
        result.append({
            "name": spec.get("name"),
            "description": spec.get("description", ""),
            "source": _derive_source(spec, upstream_tool_mapping),
            "dangerous": bool(spec.get("dangerous", False)),
            "cache_ttl_key": cache_ttl_key,
            "cache_ttl_seconds": cache_ttl_seconds,
            "data_source_type": spec.get("data_source_type"),
            "routing": routing_key,
            "chain": chain,
            "params": params,
        })
    out = {"timestamp": int(time.time()), "tools": result}
    _interfaces_cache[_INTERFACES_CACHE_KEY] = out
    return out


# ---------------------------------------------------------------------------
# Health check (for /health)
# ---------------------------------------------------------------------------

_gateway_health_cache: dict[str, tuple[float, bool]] = {}
_GATEWAY_HEALTH_CACHE_TTL = 1.0
_GATEWAY_HEALTH_TIMEOUT = 1.5


def is_gateway_reachable() -> bool:
    """快速探 gateway /mcp 端口是否在监听。1s 缓存。"""
    cached = _gateway_health_cache.get("gateway")
    if cached is not None:
        ts, val = cached
        if (time.monotonic() - ts) < _GATEWAY_HEALTH_CACHE_TTL:
            return val
    reachable = False
    try:
        with socket.create_connection(("127.0.0.1", gateway_http_port()), timeout=_GATEWAY_HEALTH_TIMEOUT):
            reachable = True
    except (OSError, socket.timeout):
        reachable = False
    _gateway_health_cache["gateway"] = (time.monotonic(), reachable)
    return reachable


def get_health() -> dict:
    reachable = is_gateway_reachable()
    return {
        "status": "ok" if reachable else "degraded",
        "mcp_url": mcp_url(),
        "gateway_reachable": reachable,
        "timestamp": int(time.time()),
    }


# ---------------------------------------------------------------------------
# OMNI Board Sync API
# ---------------------------------------------------------------------------

_BOARD_DB_HINT = "板块库未初始化或不可读, 请先在「同步管理」执行一次同步"


def _board_db_error_message(exc: Exception) -> str:
    """板块库异常 → 控制台可读提示。

    锁冲突是暂时的 (同步正在写), 不能劝用户去同步; 其余 (缺库/表缺失/
    损坏) 统一引导执行一次同步。
    """
    if isinstance(exc, sqlite3.OperationalError) and "locked" in str(exc).lower():
        return "板块库正被同步任务占用, 请稍后重试"
    return _BOARD_DB_HINT


def get_omni_stats() -> dict[str, Any]:
    """Get stats + recent logs."""
    omni = _omni()
    if omni is None:
        return {"status": "failed", "message": "OMNI 客户端未初始化", "stats": [], "recent_logs": []}
    try:
        stats = omni.get_stats()
        logs = omni.get_recent_logs(limit=10)
    except (BoardDbNotReadyError, sqlite3.OperationalError) as e:
        # 缺库/表缺失/被锁 → 业务失败而非 500: 控制台首屏要能提示「请先同步」,
        # 而不是一句 axios 的 "Request failed with status code 500"。
        logger.warning(f"OMNI 板块库读取失败: {e}")
        return {
            "status": "failed",
            "message": _board_db_error_message(e),
            "stats": [],
            "recent_logs": [],
        }
    return {
        # 与 sync 接口词表统一（success/failed）；前端类型按此声明。
        "status": "success",
        "stats": stats,
        "recent_logs": logs,
    }


def query_omni_sectors(
    source: str = "",
    board_type: str = "",
    keyword: str = "",
    page: int = 1,
    page_size: int = 50,
) -> dict[str, Any]:
    """Query sectors with pagination."""
    omni = _omni()
    if omni is None:
        return {"status": "failed", "message": "OMNI 客户端未初始化", "sectors": [], "total": 0, "total_count": 0}
    try:
        return omni.query_sectors(source, board_type, keyword, page, page_size)
    except (BoardDbNotReadyError, sqlite3.OperationalError) as e:
        logger.warning(f"OMNI 板块查询失败: {e}")
        return {
            "status": "failed",
            "message": _board_db_error_message(e),
            "sectors": [],
            "total": 0,
            "total_count": 0,
            "page": page,
            "page_size": page_size,
        }


async def run_omni_sync(source: str = "all", board_type: str = "all") -> dict[str, Any]:
    """Trigger sync with source / board_type whitelist validation."""
    # Source whitelist (business boundary)
    allowed_sources = {"all", "fuyao", "TDX", "tdxquant", "tqquant"}
    if source not in allowed_sources:
        return {"status": "failed", "message": f"不支持的数据源: {source}", "record_count": 0}
    # board_type 白名单与 MCP 工具共用一套取值: 任意字符串透传到 board_sync
    # 只会得到 "No sectors synced" 这类含义不清的失败。
    if board_type not in ("all", *MCP_VALID_BOARD_TYPES):
        return {
            "status": "failed",
            "message": f"不支持的板块类型: {board_type}",
            "record_count": 0,
        }

    omni = _omni()
    if omni is None:
        return {"status": "failed", "message": "OMNI 客户端未初始化", "record_count": 0}

    # 快速失败, 不排队等待: 前端按钮在 running 期间本就禁用, 走到这里说明
    # 是并发/重放请求, 直接告知即可。
    if _omni_sync_lock.locked():
        return {
            "status": "failed",
            "message": "已有同步任务在执行, 请等待当前同步完成",
            "record_count": 0,
        }
    async with _omni_sync_lock:
        return await omni.run_sync(source, board_type)


def get_omni_sector_stocks(
    sector_id: str = "",
    code: str = "",
    source: str = "",
) -> dict[str, Any]:
    """Get stocks in a sector."""
    omni = _omni()
    if omni is None:
        return {"status": "failed", "message": "OMNI 客户端未初始化"}

    if not sector_id and not code:
        return {"status": "failed", "message": "sector_id 或 code 必填"}

    try:
        result = omni.get_sector_stocks(
            sector_id=int(sector_id) if sector_id else None,
            sector_code=code or None,
            source=source or None,
        )
    except ValueError as e:
        return {"status": "failed", "message": str(e)}
    except (BoardDbNotReadyError, sqlite3.OperationalError) as e:
        logger.warning(f"OMNI 成分股查询失败: {e}")
        return {"status": "failed", "message": _board_db_error_message(e)}

    if result is None:
        return {"status": "failed", "message": f"未找到板块: code={code} source={source}"}
    return result


async def _read_json_object(req: "Request"):
    """边界解析 POST JSON 体。

    返回 ``(obj, None)`` 或 ``(None, JSONResponse)``:
    坏 JSON / 非对象 (数组、字符串、数字、null) 一律 400,
    不让 ``body.get`` 的 AttributeError 以 500 漏出去。
    """
    from starlette.responses import JSONResponse

    try:
        body = await req.json()
    except Exception:
        return None, JSONResponse({"error": "请求体必须是 JSON"}, status_code=400)
    if not isinstance(body, dict):
        return None, JSONResponse(
            {"error": "请求体必须是 JSON 对象"}, status_code=400
        )
    return body, None


# 查询参数整数上限: 超大值 (如 999999999999999999999) 过了 int() 后会在
# sqlite 绑定阶段溢出 int64 变成 500; 在边界直接 400。2^31-1 对任何分页/
# 页码场景都绰绰有余。
_MAX_POSITIVE_INT_PARAM = 2_147_483_647


def _positive_int_param(params, key: str, default: int):
    """解析正整数查询参数。返回 ``(value, None)`` 或 ``(None, JSONResponse)``。"""
    from starlette.responses import JSONResponse

    raw = params.get(key)
    if raw is None:
        return default, None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None, JSONResponse(
            {"error": f"{key} 必须是正整数"}, status_code=400
        )
    if value < 1 or value > _MAX_POSITIVE_INT_PARAM:
        return None, JSONResponse(
            {
                "error": (
                    f"{key} 必须是 1..{_MAX_POSITIVE_INT_PARAM} 之间的正整数"
                )
            },
            status_code=400,
        )
    return value, None


def build_omni_routes() -> list:
    """Build OMNI routes for gateway to mount."""
    from starlette.routing import Route
    from starlette.responses import JSONResponse
    from starlette.requests import Request

    async def omni_stats_api(req: Request):
        return JSONResponse(get_omni_stats())

    async def omni_query_api(req: Request):
        params = req.query_params
        page, bad = _positive_int_param(params, "page", 1)
        if bad is not None:
            return bad
        page_size, bad = _positive_int_param(params, "page_size", 50)
        if bad is not None:
            return bad
        return JSONResponse(query_omni_sectors(
            source=params.get("source", ""),
            board_type=params.get("board_type", ""),
            keyword=params.get("keyword", ""),
            page=page,
            page_size=page_size,
        ))

    async def omni_sync_api(req: Request):
        body, bad = await _read_json_object(req)
        if bad is not None:
            return bad
        result = await run_omni_sync(
            source=body.get("source", "all"),
            board_type=body.get("board_type", "all"),
        )
        return JSONResponse(result)

    async def omni_sector_stocks_api(req: Request):
        params = req.query_params
        # 同步 SQLite 查询必须丢线程池：board.db 默认 delete 模式下读会等
        # 同步写锁，在事件循环线程直跑会冻结整个 loop（弹窗长时间转圈）。
        return JSONResponse(await asyncio.to_thread(
            get_omni_sector_stocks,
            params.get("sector_id", ""),
            params.get("code", ""),
            params.get("source", ""),
        ))

    return [
        Route("/api/omni", omni_stats_api),
        Route("/api/omni/sync", omni_sync_api, methods=["POST"]),
        Route("/api/omni/query", omni_query_api),
        Route("/api/omni/sector-stocks", omni_sector_stocks_api),
        # L5 (round 9 audit): 删除死路由 "/api/upstreams/<name>/metrics"
        # (Flask 语法 <name>, Starlette 1.6 编译出 params={} 永不匹配)。
        # 真正工作的是 gateway_server 里 {name} 那条; handler 保留供其挂载。
    ]


# Module-level handler for /api/upstreams/<name>/metrics (importable for testing)
async def upstream_metrics_api(req: "Request") -> "JSONResponse":
    """返回某个上游 client 的运行时指标 (目前仅 mootdx2 实现 get_metrics())。

    状态码:
      200: 正常返回 metrics dict
      404: 上游名未在 registry 注册
      501: 上游客户端未实现 get_metrics() (例如 tdx_quant / fuyao / omni)
      500: 读取 metrics 时内部异常
    """
    from starlette.responses import JSONResponse
    from starlette.requests import Request as StarletteRequest

    name = req.path_params["name"]
    client = _get_upstream_client(name)
    if client is None:
        return JSONResponse(
            {"error": f"upstream '{name}' not registered"},
            status_code=404,
        )
    getter = getattr(client, "get_metrics", None)
    if not callable(getter):
        return JSONResponse(
            {"error": f"upstream '{name}' does not expose metrics"},
            status_code=501,
        )
    try:
        # get_metrics() 是同步方法, 且 tdx_quant 的实现里含一次同步 socket
        # 探测 (0.5s 超时)。直接 await getter() 会在事件循环线程上跑 ——
        # 控制台每 2.5s 轮询一次该接口, 只要 TdxW.exe 的端口处于「丢包而非
        # 拒连」状态, 每次轮询都会把整个网关冻结 0.5s。挪进线程即可。
        metrics = await asyncio.to_thread(getter)
    except Exception:
        # 细节 (可能含内部路径/连接串) 只进日志, 对外固定错误码。
        logger.exception("upstream_metrics_api(%s) raised", name)
        return JSONResponse(
            {"error": "metrics_read_failed"},
            status_code=500,
        )
    return JSONResponse({
        "upstream": name,
        "metrics": metrics,
        "timestamp": int(time.time()),
    })


async def upstream_l1_reset_api(req: "Request") -> "JSONResponse":
    """POST /api/upstreams/<name>/l1/reset — 手动清空上游 L1 内存缓存。

    状态码语义同 upstream_metrics_api: 200 已清 / 404 上游未注册 /
    501 客户端未实现 reset_l1_caches() / 500 内部异常。
    """
    from starlette.responses import JSONResponse

    name = req.path_params["name"]
    client = _get_upstream_client(name)
    if client is None:
        return JSONResponse(
            {"error": f"upstream '{name}' not registered"},
            status_code=404,
        )
    reset = getattr(client, "reset_l1_caches", None)
    if not callable(reset):
        return JSONResponse(
            {"error": f"upstream '{name}' does not expose L1 reset"},
            status_code=501,
        )
    try:
        result = reset()
    except Exception:
        # 细节只进日志, 对外固定错误码
        logger.exception("upstream_l1_reset_api(%s) raised", name)
        return JSONResponse(
            {"error": "l1_reset_failed"},
            status_code=500,
        )
    return JSONResponse({
        "upstream": name,
        "result": result,
        "timestamp": int(time.time()),
    })


async def runtime_stats_api(req: "Request") -> "JSONResponse":
    """GET /api/runtime — 网关进程运行态。

    返回 pid / uptime_seconds / active_requests / tool_count /
    calls_last_1m / calls_last_5m; 计数在 gateway_server._execute_cached
    入口累计。503 = 网关活实例未注入 (控制台进程与网关分离的极端情形)。
    """
    from starlette.responses import JSONResponse

    server = _gateway_server
    if server is None:
        return JSONResponse({"error": "gateway unavailable"}, status_code=503)
    try:
        snapshot = server.get_runtime_snapshot()
    except Exception:
        logger.exception("runtime_stats_api raised")
        return JSONResponse({"error": "runtime_read_failed"}, status_code=500)
    return JSONResponse({**snapshot, "timestamp": int(time.time())})


async def pool_config_api(req: "Request") -> "JSONResponse":
    """GET /api/runtime/pool-config — per-source 池配置 (启动期一次性)。

    返回 mootdx2_reader_limit / mootdx2_worker_threads /
    tdx_quant_worker_threads / tdx_quant_strategy_instances + sources
    (每字段 cfg/env/default 来源标注);
    控制台配置信息页"全局池参数"卡片只读展示用, 运行时改需重启。
    503 = 网关未初始化 (yaml 预检失败等极端情形); 404 = 池配置尚未装配。
    """
    from starlette.responses import JSONResponse

    server = _gateway_server
    if server is None:
        return JSONResponse({"error": "gateway unavailable"}, status_code=503)
    try:
        snapshot = server.get_pool_config_snapshot()
    except Exception:
        logger.exception("pool_config_api raised")
        return JSONResponse({"error": "pool_config_read_failed"}, status_code=500)
    if snapshot is None:
        return JSONResponse({"error": "pool_config_not_available"}, status_code=404)
    return JSONResponse({**snapshot, "timestamp": int(time.time())})


async def config_pool_update_api(req: "Request") -> "JSONResponse":
    """PUT /api/config/pool — 写池容量/Reader 闸门/策略实例数到 config.db (需重启生效)。

    body: ``{"fields": {"mootdx2_reader_limit": int,
                        "mootdx2_worker_threads": int,
                        "tdx_quant_worker_threads": int,
                        "tdx_quant_strategy_instances": int},
            "revision"?: int}``

    状态码:
      200: 落库成功 (changed=false 为 no-op, body 含 persisted/running/pending_restart)
      400: fields 形态/范围错 (缺键 / 非 int / <1 / 策略实例数 > 上限)
      404: mootdx2 或 tdx_quant 上游缺失
      409: revision 过期 (与并发编辑冲突)
      503: yaml 模式 / GatewayServer 未注入
    """
    from starlette.responses import JSONResponse

    # yaml 逃生模式拒写
    if not _db_mode or _config_store is None:
        return JSONResponse(
            {"error": "config_store_unavailable",
             "message": "UNIHIVE_CONFIG_SOURCE=yaml, pool config is read-only"},
            status_code=503,
        )
    server = _gateway_server
    if server is None:
        return JSONResponse({"error": "gateway unavailable"}, status_code=503)

    try:
        body = await req.json()
    except Exception:
        return JSONResponse({"error": "invalid json body"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "body must be a JSON object"}, status_code=400)
    fields = body.get("fields")
    if not isinstance(fields, dict):
        return JSONResponse({"error": "fields must be an object"}, status_code=400)

    revision, rev_err = _parse_revision(body)
    if rev_err is not None:
        return rev_err

    try:
        result = await server.apply_pool_config_edit(
            fields, expected_revision=revision,
        )
    except Exception as e:
        # _entity_edit_error_response 映射 KeyError→404, ValueError→400,
        # RevisionConflict→409, "config.db" in RuntimeError→503; 其余 500
        return _entity_edit_error_response(e)

    return JSONResponse(result)


# ---------------------------------------------------------------------------
# 上游启用/禁用热开关 HTTP 层 (2026-09-18)
# ---------------------------------------------------------------------------


def _validate_toggle_enabled_body(body: object) -> tuple[bool | None, str | None]:
    """校验热开关请求体。成功返 (enabled, None), 失败返 (None, error_msg)。"""
    if not isinstance(body, dict):
        return None, "body must be a JSON object"
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        return None, "'enabled' must be a boolean (true/false)"
    return enabled, None


async def upstream_enabled_api(req: "Request") -> "JSONResponse":
    """PUT /api/config/upstreams/{name}/enabled

    body: ``{"enabled": bool, "version": int}`` —— 先写 config.db overlay, 再调
    GatewayServer 热改 /mcp 发布集与运行时连接。

    状态码:
      200: 成功 (body 含 enabled/connected/tools_added/tools_removed/version;
           部分失败后的同态重试由运行时 reconcile 自愈, 同样返回 200)
      400: body 非法或 enabled 非布尔
      404: 上游不存在
      409: 乐观锁 version 不匹配
      500: 运行时热切换部分失败 (overlay 已落库, body 带 version; 原样重试可自愈)
      503: config.db overlay 未启用 (UNIHIVE_CONFIG_SOURCE=yaml)
      503: GatewayServer 未注入 (stdio 模式不可达, 防御性)
    """
    from starlette.responses import JSONResponse

    name = req.path_params["name"]
    try:
        body = await req.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)

    enabled, body_error = _validate_toggle_enabled_body(body)
    if enabled is None:
        return JSONResponse({"error": body_error}, status_code=400)

    try:
        persisted = await save_upstream_enabled(
            name, enabled, expected_version=body.get("version")
        )
    except VersionConflict as e:
        return JSONResponse(
            {"error": "version_conflict", "message": str(e)},
            status_code=409,
        )
    except ConfigStoreUnavailable as e:
        return JSONResponse(
            {"error": "config_store_unavailable", "message": str(e)},
            status_code=503,
        )
    except KeyError:
        return JSONResponse(
            {"error": f"unknown upstream: {name}"},
            status_code=404,
        )
    except ValueError as e:
        # revision 格式非法 / 点路径含非法字符
        logger.warning("save_upstream_enabled(%r, %s) bad request: %s", name, enabled, e)
        msg = f"invalid request: {type(e).__name__}: {e}"[:300]
        return JSONResponse({"error": msg}, status_code=400)

    server = _gateway_server
    if server is None:
        return JSONResponse(
            {"error": "gateway runtime not available", "version": persisted["version"]},
            status_code=503,
        )

    try:
        runtime = await server.set_upstream_enabled(name, enabled)
    except KeyError:
        # 磁盘有但运行态 config 没有 (极端双轨), 按未知上游处理
        return JSONResponse(
            {"error": f"unknown upstream: {name}", "version": persisted["version"]},
            status_code=404,
        )
    except Exception:
        # overlay 已落库但热切换失败: 不回滚 (重启即收敛到目标态),
        # 返回 500 + 新 version, 让前端提示用户可重试或重启。
        # 异常文本可能含内部路径/连接细节, 只进日志, 对外固定错误码。
        logger.exception("set_upstream_enabled(%r, %s) failed", name, enabled)
        return JSONResponse(
            {
                "error": "runtime_toggle_failed",
                "version": persisted["version"],
            },
            status_code=500,
        )

    return JSONResponse({**runtime, "version": persisted["version"]})


async def disable_dangerous_api(req: "Request") -> "JSONResponse":
    """PUT /api/config/disable-dangerous

    body: ``{"disabled": bool, "version": int}`` —— 先把标量段写 config.db,
    再调 GatewayServer 热摘除/补回全部 dangerous 工具。

    状态码:
      200: 成功 (body 含 disabled/tools_added/tools_removed/version)
      400: body 非法或 disabled 非布尔
      409: 乐观锁 version 不匹配
      500: 运行时热切换部分失败 (已落库, body 带 version; 重试可自愈)
      503: config.db 实体模式未启用 / GatewayServer 未注入
    """
    from starlette.responses import JSONResponse

    try:
        body = await req.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "body must be a JSON object"}, status_code=400)
    disabled = body.get("disabled")
    if not isinstance(disabled, bool):
        return JSONResponse(
            {"error": "'disabled' must be a boolean (true/false)"},
            status_code=400,
        )

    try:
        persisted = await save_disable_dangerous(
            disabled, expected_version=body.get("version")
        )
    except VersionConflict as e:
        return JSONResponse(
            {"error": "version_conflict", "message": str(e)},
            status_code=409,
        )
    except ConfigStoreUnavailable as e:
        return JSONResponse(
            {"error": "config_store_unavailable", "message": str(e)},
            status_code=503,
        )
    except ValueError as e:
        logger.warning("save_disable_dangerous(%s) bad request: %s", disabled, e)
        msg = f"invalid request: {type(e).__name__}: {e}"[:300]
        return JSONResponse({"error": msg}, status_code=400)

    server = _gateway_server
    if server is None:
        return JSONResponse(
            {"error": "gateway runtime not available", "version": persisted["version"]},
            status_code=503,
        )

    try:
        runtime = await server.set_disable_dangerous(disabled)
    except Exception:
        # 已落库但热切换失败: 不回滚 (重启即收敛), 对外固定错误码。
        logger.exception("set_disable_dangerous(%s) failed", disabled)
        return JSONResponse(
            {"error": "runtime_toggle_failed", "version": persisted["version"]},
            status_code=500,
        )

    return JSONResponse({**runtime, "version": persisted["version"]})


async def config_entities_api(req: "Request") -> "JSONResponse":
    """GET /api/config/entities — v2 实体表只读浏览摘要。

    db 模式: revision / 出厂模板版本与导入时间 / 每个 upstream 实体行的
    origin+updated_at / section 列表 / 工具按 origin 聚合计数。
    yaml 逃生模式: 200 + ``{"source": "yaml"}`` (前端只渲染提示横幅)。
    """
    from starlette.responses import JSONResponse

    if not _db_mode or _config_store is None:
        return JSONResponse({"source": "yaml"})
    try:
        summary = await _config_store.entities_summary()
    except Exception:  # noqa: BLE001 - 只读浏览接口, 错误不外泄堆栈/路径
        logger.exception("config entities summary failed")
        return JSONResponse({"error": "entities_load_failed"}, status_code=500)
    return JSONResponse({"source": "db", **summary})


async def config_tool_detail_api(req: "Request") -> "JSONResponse":
    """GET /api/config/tools/{name} — 单个工具实体详情 (编辑表单数据源)。

    200: ``{"source":"db","revision":N,"tool":{...完整行...}}``
    200: ``{"source":"yaml"}`` (逃生模式, 前端不打开编辑入口)
    404: 工具名不存在
    """
    from starlette.responses import JSONResponse

    if not _db_mode or _config_store is None:
        return JSONResponse({"source": "yaml"})
    name = req.path_params["name"]
    try:
        tool = await _config_store.get_tool(name)
        revision = await _config_store.revision()
    except Exception:  # noqa: BLE001 - 不外泄堆栈/内部路径或 SQL
        logger.exception("config tool detail failed: %s", name)
        return JSONResponse({"error": "tool_load_failed"}, status_code=500)
    if tool is None:
        return JSONResponse({"error": f"unknown tool: {name}"}, status_code=404)
    return JSONResponse({"source": "db", "revision": revision, "tool": tool})


async def config_upstream_detail_api(req: "Request") -> "JSONResponse":
    """GET /api/config/upstreams/{name} — 单个上游实体详情 (编辑表单数据源)。

    与 /api/config 快照不同, 这里回 config_json **实体原值** (密钥是
    ``${VAR}`` 占位符, 不脱敏) — 连接块整体替换编辑必须基于实体值,
    否则会把脱敏串当明文密钥写回并被写入门拒绝。

    200: ``{"source":"db","revision":N,"upstream":{...完整行...}}``
    200: ``{"source":"yaml"}`` (逃生模式, 前端不打开编辑入口)
    404: 上游名不存在
    """
    from starlette.responses import JSONResponse

    if not _db_mode or _config_store is None:
        return JSONResponse({"source": "yaml"})
    name = req.path_params["name"]
    try:
        upstream = await _config_store.get_upstream(name)
        revision = await _config_store.revision()
    except Exception:  # noqa: BLE001 - 不外泄堆栈/内部路径或 SQL
        logger.exception("config upstream detail failed: %s", name)
        return JSONResponse({"error": "upstream_load_failed"}, status_code=500)
    if upstream is None:
        return JSONResponse({"error": f"unknown upstream: {name}"}, status_code=404)
    return JSONResponse({"source": "db", "revision": revision, "upstream": upstream})


def _parse_revision(body: dict):
    """从请求体取可选乐观锁 revision; 返回 (revision, error_response)。"""
    from starlette.responses import JSONResponse

    revision = body.get("revision")
    if revision is None:
        return None, None
    if isinstance(revision, bool) or not isinstance(revision, int):
        return None, JSONResponse(
            {"error": "revision must be an integer when provided"}, status_code=400
        )
    return revision, None


def _entity_edit_error_response(exc: Exception) -> "JSONResponse":
    """热编辑异常 → HTTP 状态码映射 (tool / upstream 两个写接口共用)。"""
    from starlette.responses import JSONResponse

    from ..core.config_lint import LintRejected
    from ..core.entity_edit import DangerousConfirmationRequired, ToolNameConflict

    if isinstance(exc, DangerousConfirmationRequired):
        return JSONResponse(
            {
                "error": "dangerous_confirmation_required",
                "message": str(exc),
                "contract_fields": list(exc.contract_fields),
            },
            status_code=400,
        )
    if isinstance(exc, LintRejected):
        return JSONResponse(
            {
                "error": "lint_rejected",
                "message": str(exc),
                "issues": [
                    {
                        "severity": issue.severity,
                        "code": issue.code,
                        "message": issue.message,
                    }
                    for issue in exc.issues
                ],
            },
            status_code=422,
        )
    if isinstance(exc, _StoreRevisionConflict):
        return JSONResponse(
            {
                "error": "revision_conflict",
                "message": str(exc),
                "expected": exc.expected,
                "actual": exc.actual,
            },
            status_code=409,
        )
    if isinstance(exc, ToolNameConflict):
        return JSONResponse(
            {
                "error": "tool_name_conflict",
                "message": str(exc),
                "conflicts": list(exc.conflicts),
            },
            status_code=409,
        )
    if isinstance(exc, KeyError):
        return JSONResponse({"error": f"unknown entity: {exc}"[:300]}, status_code=404)
    if isinstance(exc, ValueError):
        # EntityEditError / LintRejected 之外的形态错误 (明文密钥等)。
        logger.warning("entity edit rejected: %s: %s", type(exc).__name__, exc)
        return JSONResponse(
            {"error": f"invalid request: {type(exc).__name__}: {exc}"[:300]},
            status_code=400,
        )
    if isinstance(exc, RuntimeError) and "config.db" in str(exc):
        return JSONResponse(
            {"error": "config_store_unavailable", "message": str(exc)},
            status_code=503,
        )
    logger.exception("entity edit failed")
    # M2: 热路径 500 (运行态切换/回滚失败等) 带上库内当前 revision, 前端据此
    # 判断是否需要整表刷新 —— 此时库通常未变, 但调用方持有的可能是旧快照。
    envelope = {"error": f"runtime failure: {type(exc).__name__}: {exc}"[:300]}
    if _db_mode:
        envelope["revision"] = _db_revision
    return JSONResponse(envelope, status_code=500)


async def config_tool_update_api(req: "Request") -> "JSONResponse":
    """PUT /api/config/tools/{name} — 单工具白名单编辑 + 热重注册。

    body: ``{"patch": {字段白名单}, "confirm_dangerous"?: bool,
    "revision"?: int}``

    状态码:
      200: 成功 (body 为 apply_tool_edit 结果; changed=false 为 no-op)
      400: JSON/body 非法, 或契约层字段缺 confirm (带 contract_fields)
      404: 工具不存在
      409: revision 过期
      422: lint 门拒绝 (body.issues 列出全部 error)
      503: yaml 逃生模式 / GatewayServer 未注入
    """
    from starlette.responses import JSONResponse

    name = req.path_params["name"]
    try:
        body = await req.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "body must be a JSON object"}, status_code=400)
    patch = body.get("patch")
    if not isinstance(patch, dict) or not patch:
        return JSONResponse(
            {"error": "patch must be a non-empty object of whitelisted fields"},
            status_code=400,
        )
    revision, error_response = _parse_revision(body)
    if error_response is not None:
        return error_response
    if not _db_mode or _config_store is None:
        return JSONResponse(
            {"error": "config_store_unavailable (UNIHIVE_CONFIG_SOURCE=yaml)"},
            status_code=503,
        )
    server = _gateway_server
    if server is None:
        return JSONResponse(
            {"error": "gateway runtime not available (stdio mode)"}, status_code=503
        )

    try:
        result = await server.apply_tool_edit(
            name,
            patch,
            confirm_dangerous=bool(body.get("confirm_dangerous")),
            expected_revision=revision,
        )
    except Exception as e:  # noqa: BLE001 - 统一映射见 _entity_edit_error_response
        return _entity_edit_error_response(e)
    return JSONResponse(result)


async def config_upstream_update_api(req: "Request") -> "JSONResponse":
    """PUT /api/config/upstreams/{name} — 整体替换上游连接块 (热重连)。

    body: ``{"config": {异型连接块, 不含 enabled/type}, "type"?: str,
    "confirm_dangerous": bool, "revision"?: int}``。连接块是建连契约,
    本接口始终要求确认; 明文密钥字段 400 拒绝。
    """
    from starlette.responses import JSONResponse

    name = req.path_params["name"]
    try:
        body = await req.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "body must be a JSON object"}, status_code=400)
    config = body.get("config")
    if not isinstance(config, dict):
        return JSONResponse(
            {"error": "config must be an object of connection settings"},
            status_code=400,
        )
    upstream_type = body.get("type")
    if upstream_type is not None and (
        not isinstance(upstream_type, str) or not upstream_type
    ):
        return JSONResponse(
            {"error": "type must be a non-empty string when provided"},
            status_code=400,
        )
    revision, error_response = _parse_revision(body)
    if error_response is not None:
        return error_response
    if not _db_mode or _config_store is None:
        return JSONResponse(
            {"error": "config_store_unavailable (UNIHIVE_CONFIG_SOURCE=yaml)"},
            status_code=503,
        )
    server = _gateway_server
    if server is None:
        return JSONResponse(
            {"error": "gateway runtime not available (stdio mode)"}, status_code=503
        )

    try:
        result = await server.apply_upstream_edit(
            name,
            config,
            type=upstream_type,
            confirm_dangerous=bool(body.get("confirm_dangerous")),
            expected_revision=revision,
        )
    except Exception as e:  # noqa: BLE001 - 统一映射见 _entity_edit_error_response
        return _entity_edit_error_response(e)
    return JSONResponse(result)


async def config_template_status_api(req: "Request") -> "JSONResponse":
    """GET /api/config/template-status — 出厂 YAML 模板相对库内快照是否已变化。

    只给信号 (hash 比对), **不**自动升级: 是否吸收出厂更新由用户在
    「出厂更新中心」审阅字段级 diff 后决定 (设计决策④)。

    200: db 模式 ``{source, revision, seeded_version, current_version,
    template_changed, factory_counts}``; YAML 重建失败 (语法/明文密钥)
    时 200 带 ``build_error``, 由面板提示; yaml 逃生模式回 ``{source:"yaml"}``。
    """
    from starlette.responses import JSONResponse

    if not _db_mode or _config_store is None:
        return JSONResponse({"source": "yaml"})

    def _build_factory() -> tuple[str, int, int, int]:
        from ..core.config_db import build_template
        from ..core.template_normalize import template_version as _tv

        template = build_template(GATEWAY_CONFIG_PATH)
        return (
            _tv(template),
            len(template.upstreams),
            len(template.tools),
            len(template.sections),
        )

    try:
        revision = await _config_store.revision()
        seeded_version = await _config_store.template_version_seeded()
        current_version, n_upstreams, n_tools, n_sections = await asyncio.to_thread(
            _build_factory
        )
    except Exception as e:  # noqa: BLE001 - 不外泄堆栈, 面板内展示
        logger.exception("template-status: factory template build failed")
        return JSONResponse(
            {
                "source": "db",
                "revision": locals().get("revision"),
                "seeded_version": locals().get("seeded_version"),
                "current_version": None,
                "template_changed": False,
                "build_error": f"{type(e).__name__}: {e}"[:300],
            }
        )
    return JSONResponse(
        {
            "source": "db",
            "revision": revision,
            "seeded_version": seeded_version,
            "current_version": current_version,
            "template_changed": seeded_version != current_version,
            "factory_counts": {
                "upstreams": n_upstreams,
                "tools": n_tools,
                "sections": n_sections,
            },
        }
    )


def _parse_resolutions(body: dict):
    """从请求体取 resolutions 并交核心层校验形态; 返回 (dict, error_response)。"""
    from starlette.responses import JSONResponse

    resolutions = body.get("resolutions")
    if resolutions is None:
        return {}, None
    if not isinstance(resolutions, dict):
        return None, JSONResponse(
            {"error": "resolutions must be an object keyed by conflict path"},
            status_code=400,
        )
    try:
        from ..core.config_db import validate_resolutions

        return validate_resolutions(resolutions), None
    except ValueError as e:
        return None, JSONResponse({"error": str(e)[:300]}, status_code=400)


async def config_upgrade_dry_run_api(req: "Request") -> "JSONResponse":
    """POST /api/config/upgrade/dry-run — 出厂更新字段级三方合并预览 (零写入)。

    body: ``{"resolutions"?: {"<kind>:<name>:<path>": "keep_cur"|"accept_new"}}``

    返回 server.preview_config_upgrade 结果: 逐实体台账 + 冲突三向值
    (old/cur/new) + lint + 运行态影响面 (热增删/重注册工具、重连上游)。
    """
    from starlette.responses import JSONResponse

    try:
        body = await req.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        return JSONResponse({"error": "body must be a JSON object"}, status_code=400)
    resolutions, error_response = _parse_resolutions(body)
    if error_response is not None:
        return error_response
    if not _db_mode or _config_store is None:
        return JSONResponse(
            {"error": "config_store_unavailable (UNIHIVE_CONFIG_SOURCE=yaml)"},
            status_code=503,
        )
    server = _gateway_server
    if server is None:
        return JSONResponse(
            {"error": "gateway runtime not available (stdio mode)"}, status_code=503
        )
    try:
        result = await server.preview_config_upgrade(resolutions)
    except Exception as e:  # noqa: BLE001 - 统一映射见 _entity_edit_error_response
        return _entity_edit_error_response(e)
    return JSONResponse(result)


async def config_upgrade_apply_api(req: "Request") -> "JSONResponse":
    """POST /api/config/upgrade/apply — 热应用出厂更新 (需显式确认)。

    body: ``{"confirm": true, "resolutions"?: {...}, "revision"?: int}``。
    未裁决冲突 400、lint 不过 422、revision 过期 409; 成功体附带备份文件路径。
    """
    from starlette.responses import JSONResponse

    try:
        body = await req.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "body must be a JSON object"}, status_code=400)
    if body.get("confirm") is not True:
        return JSONResponse(
            {
                "error": "dangerous_confirmation_required",
                "message": (
                    "factory upgrade rewrites config entities and hot re-registers "
                    "tools; resend with {\"confirm\": true} after reviewing the dry-run"
                ),
            },
            status_code=400,
        )
    resolutions, error_response = _parse_resolutions(body)
    if error_response is not None:
        return error_response
    revision, error_response = _parse_revision(body)
    if error_response is not None:
        return error_response
    if not _db_mode or _config_store is None:
        return JSONResponse(
            {"error": "config_store_unavailable (UNIHIVE_CONFIG_SOURCE=yaml)"},
            status_code=503,
        )
    server = _gateway_server
    if server is None:
        return JSONResponse(
            {"error": "gateway runtime not available (stdio mode)"}, status_code=503
        )
    try:
        result = await server.apply_config_upgrade(
            resolutions=resolutions,
            expected_revision=revision,
        )
    except Exception as e:  # noqa: BLE001 - 统一映射见 _entity_edit_error_response
        return _entity_edit_error_response(e)
    return JSONResponse(result)


async def config_upgrade_backup_api(req: "Request") -> "JSONResponse":
    """GET /api/config/upgrade/backup/latest — 下载最近一份升级前 JSON 备份。

    备份目录固定为 config.db 同级 ``backups/`` (不从请求取路径, 杜绝目录穿越);
    无备份 404。
    """
    from starlette.responses import FileResponse, JSONResponse

    if not _db_mode or _config_store is None:
        return JSONResponse(
            {"error": "config_store_unavailable (UNIHIVE_CONFIG_SOURCE=yaml)"},
            status_code=503,
        )
    backup_dir = Path(str(_config_store.db_path)).parent / "backups"
    try:
        files = sorted(
            backup_dir.glob("config-upgrade-*.json"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        files = []
    if not files:
        return JSONResponse({"error": "no upgrade backup found"}, status_code=404)
    latest = files[0]
    return FileResponse(
        str(latest), media_type="application/json", filename=latest.name
    )


def _cfquant_entry_payload(
    entry,
    row: dict | None,
    published: set[str],
    blocked_reason: str | None = None,
) -> dict:
    """目录条目 → 控制台响应 (含已配置/已发布/可发布状态)。"""
    return {
        "id": entry.id,
        "tool_name": entry.tool_name,
        "method": entry.method,
        "path": entry.path,
        "description": entry.description,
        "group": entry.group,
        "scope": entry.scope,
        "dangerous": entry.dangerous,
        "account_scoped": entry.account_scoped,
        "account_type": entry.account_type,
        "payload_passthrough": entry.payload_passthrough,
        "params": [
            {
                "name": p.name,
                "type": p.type,
                "required": p.required,
                "description": p.description,
                "placement": p.placement,
            }
            for p in entry.params
        ],
        "configured": bool(
            row is not None
            and row.get("source_file") == _CFQUANT_CATALOG_SOURCE
        ),
        "published": entry.tool_name in published,
        "publish_mode": (row or {}).get("publish_mode"),
        # 当前 Key 权限 / 绑定账户类型下的可发布性 (None = 可发布)。
        "publishable": blocked_reason is None,
        "blocked_reason": blocked_reason,
    }


async def _cfquant_key_capabilities() -> dict:
    """读当前 Key 的授权域; 失败返回空字典 (前端按未知处理)。"""
    client = _get_upstream_client("cfquant")
    if client is None or not hasattr(client, "capabilities"):
        return {}
    try:
        caps = await client.capabilities()
    except Exception:  # noqa: BLE001 - 探测失败不影响目录读取
        logger.warning("cfquant catalog: capabilities probe failed", exc_info=True)
        return {}
    return caps or {}


async def config_cfquant_catalog_api(req: "Request") -> "JSONResponse":
    """GET /api/config/cfquant/catalog — CFQuant API 目录 + 发布状态。

    yaml 逃生模式下仍返回目录 (只读), 由前端禁用发布按钮。
    每个条目带 ``publishable`` / ``blocked_reason``: 由当前 API Key 的授权域
    (query/trade/admin) 与上游绑定的账户类型算出, 与发布接口的校验同源。
    """
    from starlette.responses import JSONResponse

    from ..core.cfquant_catalog import CATALOG, UPSTREAM_NAME, blocked_reason

    if not _db_mode or _config_store is None:
        entries = [
            _cfquant_entry_payload(entry, None, set()) for entry in CATALOG
        ]
        return JSONResponse({"source": "yaml", "entries": entries})

    try:
        bundle, revision = await _config_store.read_bundle()
    except Exception:  # noqa: BLE001 - 不外泄堆栈
        logger.exception("cfquant catalog: read_bundle failed")
        return JSONResponse({"error": "catalog_load_failed"}, status_code=500)

    rows = {row["name"]: row for row in bundle.get("tools") or []}
    server = _gateway_server
    published = set(getattr(server, "_published_tools", set()) or set())
    upstream_row = next(
        (
            row
            for row in bundle.get("upstreams") or []
            if row.get("name") == UPSTREAM_NAME
        ),
        None,
    )
    live_cfg = {}
    if server is not None:
        live_cfg = (
            (getattr(server, "config", {}) or {}).get("upstreams") or {}
        ).get(UPSTREAM_NAME) or {}
    client = _get_upstream_client(UPSTREAM_NAME)
    account_bound = all(
        live_cfg.get(key)
        for key in ("account_id", "account_type", "bridge_id")
    )
    caps = await _cfquant_key_capabilities()
    account_type = str(live_cfg.get("account_type") or "").strip().upper() or None
    scoped_access = caps.get("scoped_access")
    permissions = caps.get("permissions")
    return JSONResponse(
        {
            "source": "db",
            "revision": revision,
            "upstream": {
                "name": UPSTREAM_NAME,
                "enabled": bool((upstream_row or {}).get("enabled", False)),
                "connected": bool(
                    client is not None
                    and getattr(client, "is_available", False)
                ),
                "account_bound": account_bound,
                "account_type": account_type,
                # None = 管理员 Key 或探测失败; True = 受限 Key。
                "scoped_access": scoped_access,
                "permissions": permissions,
            },
            "entries": [
                _cfquant_entry_payload(
                    entry,
                    rows.get(entry.tool_name),
                    published,
                    blocked_reason(
                        entry,
                        scoped_access=scoped_access,
                        permissions=permissions,
                        account_type=account_type,
                    ),
                )
                for entry in CATALOG
            ],
        }
    )


async def config_cfquant_publish_api(req: "Request") -> "JSONResponse":
    """POST /api/config/cfquant/publish — 把选中目录条目发布为 MCP 工具。

    body: ``{"ids": [目录 id...], "confirm_dangerous"?: bool,
    "revision"?: int}``

    状态码: 200 成功; 400 参数/未知 id/危险项未确认/上游缺失;
    409 工具名冲突或 revision 过期; 422 lint 拒绝; 503 非 db 模式。
    """
    from starlette.responses import JSONResponse

    try:
        body = await req.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "body must be a JSON object"}, status_code=400)
    ids = body.get("ids")
    if not isinstance(ids, list) or not ids:
        return JSONResponse(
            {"error": "ids must be a non-empty array of catalog ids"},
            status_code=400,
        )
    revision, error_response = _parse_revision(body)
    if error_response is not None:
        return error_response
    if not _db_mode or _config_store is None:
        return JSONResponse(
            {"error": "config_store_unavailable (UNIHIVE_CONFIG_SOURCE=yaml)"},
            status_code=503,
        )
    server = _gateway_server
    if server is None:
        return JSONResponse(
            {"error": "gateway runtime not available (stdio mode)"},
            status_code=503,
        )

    try:
        result = await server.publish_cfquant_tools(
            ids,
            confirm_dangerous=bool(body.get("confirm_dangerous")),
            expected_revision=revision,
        )
    except Exception as e:  # noqa: BLE001 - 统一映射见 _entity_edit_error_response
        return _entity_edit_error_response(e)
    return JSONResponse(result)


# ---------------------------------------------------------------------------
# TDX 交易策略管理 (本地策略进程的启停与日志)
# ---------------------------------------------------------------------------


def _strategy_error_response(exc: BaseException):
    """策略操作异常 → HTTP 状态码契约 (与实体编辑同风格)。"""
    from starlette.responses import JSONResponse

    from ..core.entity_edit import DangerousConfirmationRequired
    from ..core.strategy_registry import StrategyAlreadyRegistered, StrategyRegistrationError
    from ..core.strategy_supervisor import (
        StrategyAlreadyRunning,
        StrategyRecoveryBlocked,
        StrategyNotFound,
        StrategyNotRunning,
        StrategyStopping,
    )

    if isinstance(exc, StrategyAlreadyRegistered):
        return JSONResponse(
            {"error": "strategy_already_registered", "message": "策略已登记，请刷新列表"},
            status_code=409,
        )
    if isinstance(exc, StrategyRegistrationError):
        return JSONResponse(
            {"error": "strategy_registration_invalid", "message": str(exc)},
            status_code=400,
        )
    if isinstance(exc, StrategyNotFound):
        return JSONResponse(
            {"error": "strategy_not_found", "message": str(exc.args[0])},
            status_code=404,
        )
    # StrategyStopping 是 StrategyAlreadyRunning 的子类, 必须先匹配
    if isinstance(exc, StrategyStopping):
        return JSONResponse(
            {"error": "strategy_stopping", "message": str(exc)},
            status_code=409,
        )
    if isinstance(exc, StrategyAlreadyRunning):
        return JSONResponse(
            {"error": "strategy_already_running", "message": str(exc)},
            status_code=409,
        )
    if isinstance(exc, StrategyRecoveryBlocked):
        return JSONResponse(
            {"error": "strategy_recovery_blocked", "message": str(exc)}, status_code=409,
        )
    if isinstance(exc, StrategyNotRunning):
        return JSONResponse(
            {"error": "strategy_not_running", "message": str(exc)},
            status_code=409,
        )
    if isinstance(exc, DangerousConfirmationRequired):
        return JSONResponse(
            {
                "error": "dangerous_confirmation_required",
                "message": str(exc),
                "contract_fields": list(exc.contract_fields),
            },
            status_code=400,
        )
    logger.exception("strategy operation failed", exc_info=exc)
    return JSONResponse(
        {"error": "strategy_operation_failed", "message": str(exc)},
        status_code=500,
    )


# ---------------------------------------------------------------------------
# 网关自身生命周期
# ---------------------------------------------------------------------------

# 关停任务挂在模块上, 避免 create_task 的返回值被 GC 提前回收。
_shutdown_task: "asyncio.Task | None" = None


def _is_loopback_request(req: "Request") -> bool:
    """是否来自本机 (127.0.0.1 / ::1)。测试桩没有 client, 视为本机。"""
    client = getattr(req, "client", None)
    host = getattr(client, "host", None)
    return host is None or host in ("127.0.0.1", "::1", "localhost")


async def _shutdown_gateway(server: Any) -> None:
    """先让 202 回到客户端, 再触发优雅退出。

    ``should_exit`` 只是让 uvicorn 的 serve() 返回; 真正的清理在
    ``serve_http`` 的 finally 里调 ``server.stop()``: 独立策略继续运行,
    网关上游 → ``client.close()``, tq 池 → worker 的
    ``CloseConnect``。taskkill 会跳过全部这些, 在 TQ 里留下僵尸 run。
    """
    await asyncio.sleep(0.3)
    uvicorn_server = getattr(server, "_uvicorn_server", None)
    if uvicorn_server is not None:
        logger.warning("gateway shutdown requested via /api/gateway/shutdown")
        uvicorn_server.should_exit = True
        return
    # stdio 模式 / 测试实例: 没有 uvicorn, 直接跑 stop()。
    try:
        await server.stop()
    except Exception:  # noqa: BLE001 - 关停路径不能再抛
        logger.exception("gateway stop failed on shutdown request")


async def gateway_shutdown_api(req: "Request") -> "JSONResponse":
    """POST /api/gateway/shutdown — 优雅关停网关 (仅限本机)。

    存在的理由: ``stop_gateway.ps1`` 现在用 ``taskkill /T /F`` 整树强杀,
    ``atexit`` 不执行 → tqcenter 的 CloseConnect 不执行 → 量化终端里每次
    重启都多两条僵尸 run。有了这个入口, 脚本可以先优雅停、再强杀兜底。

    只接受回环地址: 控制台未启用鉴权时, 这等于"一键杀网关"。
    """
    global _shutdown_task
    from starlette.responses import JSONResponse

    if not _is_loopback_request(req):
        return JSONResponse({"error": "loopback_only"}, status_code=403)
    server = _gateway_server
    if server is None:
        return JSONResponse({"error": "gateway_not_ready"}, status_code=503)
    if _shutdown_task is None or _shutdown_task.done():
        _shutdown_task = asyncio.create_task(_shutdown_gateway(server))
    return JSONResponse({"status": "shutting_down"}, status_code=202)


def _strategy_server():
    server = _gateway_server
    if server is None or not hasattr(server, "list_strategies"):
        return None
    return server


async def strategies_list_api(req: "Request") -> "JSONResponse":
    """GET /api/strategies — 策略列表 + 扫描目录 + 注册表错误。"""
    from starlette.responses import JSONResponse

    server = _strategy_server()
    if server is None:
        return JSONResponse({"error": "gateway_not_ready"}, status_code=503)
    try:
        return JSONResponse(await server.list_strategies())
    except Exception:  # noqa: BLE001 - 注册表坏了只影响这一页
        logger.exception("strategies list failed")
        return JSONResponse({"error": "strategies_list_failed"}, status_code=500)


async def strategies_register_api(req: "Request") -> "JSONResponse":
    """POST /api/strategies/{strategy_id}/register — 仅登记已发现策略。"""
    from starlette.responses import JSONResponse
    from ..core.strategy_registry import StrategyRegistrationError

    server = _strategy_server()
    if server is None:
        return JSONResponse({"error": "gateway_not_ready"}, status_code=503)
    body, err = await _read_json_object(req)
    if err is not None:
        return err
    if set(body) - {"name"}:
        return _strategy_error_response(StrategyRegistrationError("仅可设置显示名称"))
    if "name" in body and not isinstance(body["name"], str):
        return _strategy_error_response(StrategyRegistrationError("显示名称须为字符串"))
    try:
        result = await server.register_strategy(
            req.path_params["strategy_id"], name=body.get("name"),
        )
        return JSONResponse(result, status_code=201)
    except Exception as exc:
        return _strategy_error_response(exc)


async def strategies_start_api(req: "Request") -> "JSONResponse":
    """POST /api/strategies/{strategy_id}/start — 起一个策略进程。"""
    from starlette.responses import JSONResponse

    server = _strategy_server()
    if server is None:
        return JSONResponse({"error": "gateway_not_ready"}, status_code=503)
    body: dict = {}
    if (await req.body()).strip():
        body, err = await _read_json_object(req)
        if err is not None:
            return err
    try:
        result = await server.start_strategy(
            req.path_params.get("strategy_id", ""),
            confirm_dangerous=body.get("confirm_dangerous") is True,
        )
    except Exception as e:  # noqa: BLE001
        return _strategy_error_response(e)
    return JSONResponse(result, status_code=202)


async def strategies_stop_api(req: "Request") -> "JSONResponse":
    """POST /api/strategies/{strategy_id}/stop — 优雅停止, 超时强杀。"""
    from starlette.responses import JSONResponse

    server = _strategy_server()
    if server is None:
        return JSONResponse({"error": "gateway_not_ready"}, status_code=503)
    try:
        result = await server.stop_strategy(req.path_params.get("strategy_id", ""))
    except Exception as e:  # noqa: BLE001
        return _strategy_error_response(e)
    return JSONResponse(result)


async def strategies_diagnose_api(req: "Request") -> "JSONResponse":
    from starlette.responses import JSONResponse

    server = _strategy_server()
    if server is None:
        return JSONResponse({"error": "gateway_not_ready"}, status_code=503)
    try:
        return JSONResponse(await server.diagnose_strategy(req.path_params["strategy_id"]))
    except Exception as exc:
        return _strategy_error_response(exc)


async def strategies_restart_api(req: "Request") -> "JSONResponse":
    from starlette.responses import JSONResponse

    server = _strategy_server()
    if server is None:
        return JSONResponse({"error": "gateway_not_ready"}, status_code=503)
    body: dict = {}
    if (await req.body()).strip():
        body, err = await _read_json_object(req)
        if err is not None:
            return err
    try:
        result = await server.restart_strategy(
            req.path_params["strategy_id"],
            confirm_dangerous=body.get("confirm_dangerous") is True,
        )
        return JSONResponse(result, status_code=202)
    except Exception as exc:
        return _strategy_error_response(exc)


async def strategies_logs_api(req: "Request") -> "JSONResponse":
    """GET /api/strategies/{strategy_id}/logs — tail 或增量 (offset)。"""
    from starlette.responses import JSONResponse

    server = _strategy_server()
    if server is None:
        return JSONResponse({"error": "gateway_not_ready"}, status_code=503)

    params = req.query_params
    source = (params.get("source") or "auto").lower()
    if source not in ("auto", "file", "stdout"):
        return JSONResponse(
            {"error": "source must be auto|file|stdout"}, status_code=400
        )
    level = (params.get("level") or "").strip().upper() or None
    if level is not None and level not in ("DEBUG", "INFO", "WARNING", "ERROR"):
        return JSONResponse(
            {"error": "level must be DEBUG|INFO|WARNING|ERROR"}, status_code=400
        )
    try:
        lines = max(1, min(2000, int(params.get("lines") or 300)))
    except (TypeError, ValueError):
        return JSONResponse({"error": "lines must be an integer"}, status_code=400)
    offset_raw = params.get("offset")
    offset: int | None = None
    if offset_raw not in (None, ""):
        try:
            offset = max(0, int(offset_raw))
        except (TypeError, ValueError):
            return JSONResponse({"error": "offset must be an integer"}, status_code=400)
    sig = (params.get("sig") or "").strip() or None

    try:
        payload = await server.strategy_logs(
            req.path_params.get("strategy_id", ""),
            source=source,
            lines=lines,
            level=level,
            offset=offset,
            sig=sig,
        )
    except Exception as e:  # noqa: BLE001
        return _strategy_error_response(e)
    return JSONResponse(payload)


async def strategies_log_download_api(req: "Request"):
    """GET /api/strategies/{strategy_id}/logs/download — 原样下载日志。"""
    from starlette.responses import FileResponse, JSONResponse

    server = _strategy_server()
    if server is None:
        return JSONResponse({"error": "gateway_not_ready"}, status_code=503)
    source = (req.query_params.get("source") or "auto").lower()
    if source not in ("auto", "file", "stdout"):
        return JSONResponse(
            {"error": "source must be auto|file|stdout"}, status_code=400
        )
    strategy_id = req.path_params.get("strategy_id", "")
    try:
        path, _resolved = server.strategy_supervisor().log_path(strategy_id, source)
    except KeyError:
        return JSONResponse(
            {"error": "strategy_not_found", "message": strategy_id},
            status_code=404,
        )
    if path is None or not path.is_file():
        return JSONResponse({"error": "log_not_found"}, status_code=404)
    return FileResponse(
        str(path), media_type="text/plain", filename=f"{strategy_id}.log"
    )


async def strategies_config_editor_api(req: "Request"):
    """GET /api/strategies/{strategy_id}/config-editor — 打开策略自带的参数编辑器。

    返回策略目录里的 config-editor.html 本身 (新标签页打开)。路径只由注册表
    推导, 不接受调用方传路径, 与日志下载同一套边界。
    """
    from starlette.responses import FileResponse, JSONResponse

    server = _strategy_server()
    if server is None:
        return JSONResponse({"error": "gateway_not_ready"}, status_code=503)
    strategy_id = req.path_params.get("strategy_id", "")
    try:
        path = server.strategy_supervisor().config_editor_path(strategy_id)
    except KeyError:
        return JSONResponse(
            {"error": "strategy_not_found", "message": strategy_id},
            status_code=404,
        )
    if path is None or not path.is_file():
        return JSONResponse(
            {"error": "config_editor_not_found",
             "message": "该策略目录没有 config-editor.html"},
            status_code=404,
        )
    # 文件内容随策略目录变化, 不能缓存; 页面自带样式/脚本, 不需要额外 CSP。
    return FileResponse(
        str(path), media_type="text/html", headers={"Cache-Control": "no-store"}
    )


# ---------------------------------------------------------------------------
# LUMI BROKER —— 问句转交本机 HERMES, 由它操作同花顺 LUMI
# ---------------------------------------------------------------------------

# 这个接口能驱动桌面应用、消耗模型额度, 只对本机开放。网关默认绑
# 127.0.0.1, 但用户可能显式绑 0.0.0.0 —— 那时不能靠绑定地址兜底。
_LUMI_HISTORY_DEFAULT = 20
_LUMI_HISTORY_MAX = 100


def _lumi_broker():
    from ..lumi import get_broker

    return get_broker()


def _is_loopback(req: "Request") -> bool:
    """直接 ASGI 调用 (测试) 没有 client, 视为本机。"""
    client = getattr(req, "client", None)
    host = getattr(client, "host", None) if client is not None else None
    if not host:
        return True
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


async def lumi_ask_api(req: "Request") -> "JSONResponse":
    """POST /api/lumi/ask — 提交一个问题, 立即返回 job_id。"""
    from starlette.responses import JSONResponse

    from ..lumi.hermes import probe_lumi

    if not _is_loopback(req):
        return JSONResponse(
            {"error": "loopback_only", "message": "该接口只允许本机访问"},
            status_code=403,
        )

    broker = _lumi_broker()
    if not broker.settings.enabled:
        return JSONResponse(
            {"error": "disabled", "message": "lumi_broker 已在配置里关闭"},
            status_code=503,
        )

    body, err = await _read_json_object(req)
    if err is not None:
        return err
    question = body.get("question")
    if not isinstance(question, str) or not question.strip():
        return JSONResponse({"error": "question 必须是非空字符串"}, status_code=400)

    info = await probe_lumi(broker.settings)
    if not info.get("running"):
        return JSONResponse(
            {
                "error": "lumi_not_running",
                "message": f"没有找到 {broker.settings.lumi.app} 窗口，请先打开同花顺 LUMI",
            },
            status_code=503,
        )

    try:
        job = await broker.submit(question, new_chat=body.get("new_chat", True) is not False)
    except ValueError as exc:
        return JSONResponse({"error": "invalid_question", "message": str(exc)}, status_code=400)
    return JSONResponse(job.to_dict(), status_code=202)


async def lumi_job_api(req: "Request") -> "JSONResponse":
    """GET /api/lumi/jobs/{job_id} — 轮询任务状态。"""
    from starlette.responses import JSONResponse

    job = _lumi_broker().get(req.path_params.get("job_id", ""))
    if job is None:
        return JSONResponse({"error": "job_not_found"}, status_code=404)
    return JSONResponse(job.to_dict())


async def lumi_history_api(req: "Request") -> "JSONResponse":
    """GET /api/lumi/history?limit=20 — 落库的提问历史。"""
    from starlette.responses import JSONResponse

    limit, err = _positive_int_param(
        req.query_params, "limit", _LUMI_HISTORY_DEFAULT
    )
    if err is not None:
        return err
    limit = min(limit, _LUMI_HISTORY_MAX)
    items = await _lumi_broker().history(limit)
    return JSONResponse({"items": items, "limit": limit})


async def lumi_status_api(req: "Request") -> "JSONResponse":
    """GET /api/lumi/status — HERMES / LUMI 是否就绪 + 队列深度。"""
    from starlette.responses import JSONResponse

    from ..lumi.hermes import probe_hermes, probe_lumi

    broker = _lumi_broker()
    settings = broker.settings
    hermes_info, lumi_info = await asyncio.gather(
        probe_hermes(settings),
        probe_lumi(settings),
    )
    counts = broker.counts()
    return JSONResponse(
        {
            "enabled": settings.enabled,
            "hermes": hermes_info,
            "lumi": lumi_info,
            "queued": counts["queued"],
            "running": counts["running"],
        }
    )


def build_lumi_routes() -> list:
    """LUMI BROKER 路由 (挂载进 gateway_server, 鉴权随 /api/* 中间件继承)。"""
    from starlette.routing import Route

    return [
        Route("/api/lumi/ask", lumi_ask_api, methods=["POST"]),
        Route("/api/lumi/jobs/{job_id}", lumi_job_api),
        Route("/api/lumi/history", lumi_history_api),
        Route("/api/lumi/status", lumi_status_api),
    ]


def build_strategy_routes() -> list:
    """策略管理路由 (挂载进 gateway_server, 鉴权随 /api/* 中间件继承)。"""
    from starlette.routing import Route

    return [
        Route("/api/strategies", strategies_list_api),
        Route("/api/strategies/{strategy_id}/register", strategies_register_api, methods=["POST"]),
        Route("/api/strategies/{strategy_id}/diagnose", strategies_diagnose_api),
        Route("/api/strategies/{strategy_id}/restart", strategies_restart_api, methods=["POST"]),
        # download 必须在 /logs 之前, 避免 {strategy_id} 之外的路径被误匹配。
        Route(
            "/api/strategies/{strategy_id}/logs/download",
            strategies_log_download_api,
        ),
        Route("/api/strategies/{strategy_id}/logs", strategies_logs_api),
        Route(
            "/api/strategies/{strategy_id}/config-editor",
            strategies_config_editor_api,
        ),
        Route(
            "/api/strategies/{strategy_id}/start",
            strategies_start_api,
            methods=["POST"],
        ),
        Route(
            "/api/strategies/{strategy_id}/stop",
            strategies_stop_api,
            methods=["POST"],
        ),
    ]


def build_upstream_routes() -> list:
    """配置写路由 (挂载进 gateway_server)。路径参数用 {name}/{path} (Starlette 1.6)。"""
    from starlette.routing import Route

    return [
        # 网关进程运行态 (PID/运行时长/在途/工具数/近期调用)
        Route("/api/runtime", runtime_stats_api),
        # 启动期 per-source 池容量 + Reader 闸门 (cfg > env > default 来源标注)
        Route("/api/runtime/pool-config", pool_config_api),
        # 全局池参数 PUT (落 config.db, 需重启生效)
        Route("/api/config/pool", config_pool_update_api, methods=["PUT"]),
        Route(
            "/api/config/upstreams/{name}/enabled",
            upstream_enabled_api,
            methods=["PUT"],
        ),
        # dangerous kill switch (顶层标量段, 热批量摘除/补回)
        Route(
            "/api/config/disable-dangerous",
            disable_dangerous_api,
            methods=["PUT"],
        ),
        # P3: 单实体编辑 (工具白名单热编辑 + 上游连接块热重连)
        Route(
            "/api/config/tools/{name}",
            config_tool_detail_api,
            methods=["GET"],
        ),
        Route(
            "/api/config/tools/{name}",
            config_tool_update_api,
            methods=["PUT"],
        ),
        Route(
            "/api/config/upstreams/{name}",
            config_upstream_detail_api,
            methods=["GET"],
        ),
        Route(
            "/api/config/upstreams/{name}",
            config_upstream_update_api,
            methods=["PUT"],
        ),
        # CFQuant API 目录 → 勾选发布为 MCP 工具
        Route(
            "/api/config/cfquant/catalog",
            config_cfquant_catalog_api,
            methods=["GET"],
        ),
        Route(
            "/api/config/cfquant/publish",
            config_cfquant_publish_api,
            methods=["POST"],
        ),
        # P3: 出厂更新中心 (模板 hash 信号 / dry-run 三方合并 / 热 apply / 备份)
        Route(
            "/api/config/template-status",
            config_template_status_api,
            methods=["GET"],
        ),
        Route(
            "/api/config/upgrade/dry-run",
            config_upgrade_dry_run_api,
            methods=["POST"],
        ),
        Route(
            "/api/config/upgrade/apply",
            config_upgrade_apply_api,
            methods=["POST"],
        ),
        Route(
            "/api/config/upgrade/backup/latest",
            config_upgrade_backup_api,
            methods=["GET"],
        ),
        # v2: 实体表只读浏览 (P1 /api/config/overlays 路由随覆盖管理 UI 一并退役)
        Route(
            "/api/config/entities",
            config_entities_api,
            methods=["GET"],
        ),
    ]


# ---------------------------------------------------------------------------
# Cache monitor / management HTTP handlers
# ---------------------------------------------------------------------------


async def cache_tool_breakdown_api(req: "Request") -> "JSONResponse":
    """GET /api/cache/tool-breakdown — 各工具缓存条目 Top N (?limit=, 默认20)。"""
    from starlette.responses import JSONResponse

    value, error_resp = _positive_int_param(req.query_params, "limit", 20)
    if error_resp is not None:
        return error_resp
    try:
        result = await asyncio.to_thread(get_cache_breakdown, value)
    except Exception:
        logger.exception("cache_tool_breakdown_api raised")
        return JSONResponse({"error": "breakdown_read_failed"}, status_code=500)
    return JSONResponse({
        "tools": result["tools"],
        "total_tools": result["total_tools"],
        "timestamp": int(time.time()),
    })


async def cache_cleanup_api(req: "Request") -> "JSONResponse":
    """POST /api/cache/cleanup — 立即清理过期条目, 返回删除条数。"""
    from starlette.responses import JSONResponse

    try:
        deleted = await run_cache_cleanup()
    except RuntimeError:
        return JSONResponse({"error": "live cache unavailable"}, status_code=503)
    except Exception:
        logger.exception("cache_cleanup_api raised")
        return JSONResponse({"error": "cleanup_failed"}, status_code=500)
    return JSONResponse({"deleted": deleted, "timestamp": int(time.time())})


async def cache_clear_api(req: "Request") -> "JSONResponse":
    """POST /api/cache/clear — 清空全部缓存 (强确认: body {"confirm": true})。"""
    from starlette.responses import JSONResponse

    body, bad_request = await _read_json_object(req)
    if bad_request is not None:
        return bad_request
    if body.get("confirm") is not True:
        return JSONResponse(
            {"error": "需 confirm: true 强确认"}, status_code=400
        )
    try:
        await run_cache_clear()
    except RuntimeError:
        return JSONResponse({"error": "live cache unavailable"}, status_code=503)
    except Exception:
        logger.exception("cache_clear_api raised")
        return JSONResponse({"error": "clear_failed"}, status_code=500)
    return JSONResponse({"cleared": True, "timestamp": int(time.time())})


async def cache_vacuum_api(req: "Request") -> "JSONResponse":
    """POST /api/cache/vacuum — VACUUM 回收死页, 返回新的 DB 大小。"""
    from starlette.responses import JSONResponse

    try:
        result = await run_cache_vacuum()
    except RuntimeError as exc:
        return JSONResponse({"error": str(exc)}, status_code=409)
    except Exception:
        logger.exception("cache_vacuum_api raised")
        return JSONResponse({"error": "vacuum_failed"}, status_code=500)
    return JSONResponse({**result, "timestamp": int(time.time())})


def build_cache_routes() -> list:
    """响应缓存监控 + 管理路由 (挂载进 gateway_server http app)。"""
    from starlette.routing import Route

    return [
        Route("/api/cache/tool-breakdown", cache_tool_breakdown_api),
        Route("/api/cache/cleanup", cache_cleanup_api, methods=["POST"]),
        Route("/api/cache/clear", cache_clear_api, methods=["POST"]),
        Route("/api/cache/vacuum", cache_vacuum_api, methods=["POST"]),
        Route(
            "/api/upstreams/{name}/l1/reset",
            upstream_l1_reset_api,
            methods=["POST"],
        ),
    ]


async def errors_api(req: "Request") -> "JSONResponse":
    """GET /api/errors — MCP 工具调用错误跟踪 (错误跟踪页数据源)。

    query:
      - limit (默认 50): 返回条数上限
      - history (默认 false): true 时返回 SQLite 历史 + 内存近期合并去重;
        false 仅内存近期 (秒级轮询零 I/O); 查询本身不会清空内存缓冲
      - tool (可选): 仅返回该工具的错误 (精确匹配, 服务端筛选)
      - kind (可选): 仅返回该错误类别 (error_kind 精确匹配, 服务端筛选)

    响应另含 ``tools``: 可筛选的工具名全集 (history=true 时含库内), 供下拉使用。
    """
    from starlette.responses import JSONResponse

    value, error_resp = _positive_int_param(req.query_params, "limit", 50)
    if error_resp is not None:
        return error_resp
    history = req.query_params.get("history", "false").strip().lower() in ("1", "true", "yes")
    filter_max_len = 200
    tool = (req.query_params.get("tool") or "").strip()[:filter_max_len] or None
    kind = (req.query_params.get("kind") or "").strip()[:filter_max_len] or None
    server = _gateway_server
    buf = getattr(server, "_error_buffer", None) if server else None
    if buf is None:
        return JSONResponse({
            "items": [],
            "in_memory": 0,
            "in_db": 0,
            "latest_ts": None,
            "history_available": False,
            "memory_cap": 200,
            "flush_threshold": 150,
            "db_cap": 5000,
            "tools": [],
            "timestamp": int(time.time()),
        })
    try:
        items = await buf.query(limit=value, history=history, tool=tool, kind=kind)
        tools = await buf.tool_options(history=history)
    except Exception:
        logger.exception("errors_api raised")
        return JSONResponse({"error": "errors_read_failed"}, status_code=500)
    stats = buf.stats()
    return JSONResponse({
        "items": items,
        "in_memory": stats["in_memory"],
        "in_db": stats["in_db"],
        "latest_ts": stats["latest_ts"],
        "history_available": stats["in_db"] > 0 or history,
        "memory_cap": stats["memory_cap"],
        "flush_threshold": stats["flush_threshold"],
        "db_cap": stats["db_cap"],
        "tools": tools,
        "timestamp": int(time.time()),
    })


def build_error_routes() -> list:
    """错误跟踪路由 (挂载进 gateway_server http app)。"""
    from starlette.routing import Route

    return [
        Route("/api/errors", errors_api),
    ]
