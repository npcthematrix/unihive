"""OMNI 板块同步的「源 × 类型」作用域 + 缺库读路径 (2026-11-28 控制台审视 H1/H2)。

H1: 同花顺只有行业/概念板块。旧实现把 style/region 原样传给
    sync_fuyao_index, 拿到 "No sectors synced" 后计为失败 —— 一次成功的
    TDX 同步会在控制台显示「同步失败」。
H2: board.db 缺失时读路径经 sqlite3.connect 物化 0 字节空库, 再抛
    "no such table: sectors" → /api/omni 500。控制台应拿到业务失败提示。
"""
from __future__ import annotations

from pathlib import Path

from src.unihive.api.omni_client import (
    BoardDbNotReadyError,
    OmniClient,
    OmniConfig,
)
from src.unihive.sync import board_sync
from src.unihive.utils import console_api as ca


def _client(tmp_path: Path) -> OmniClient:
    """缺库 client —— 构造期不建库, 只用于调用不落盘的同步分发。"""
    return OmniClient(OmniConfig(name="omni", db_path=str(tmp_path / "board.db")))


def _patch_sync(monkeypatch, calls: list[str], *, fuyao_ok: bool = True):
    async def fake_fuyao(board_type: str = "all") -> dict:
        calls.append(f"fuyao:{board_type}")
        if not fuyao_ok:
            return {"status": "failed", "message": "No sectors synced", "stocks": 0}
        return {"status": "success", "message": "ok", "stocks": 10}

    async def fake_tdx(board_type: str = "all") -> dict:
        calls.append(f"tdx:{board_type}")
        return {"status": "success", "message": "ok", "stocks": 120}

    monkeypatch.setattr(board_sync, "sync_fuyao_index", fake_fuyao)
    monkeypatch.setattr(board_sync, "sync_tqquant", fake_tdx)


# ---------------------------------------------------------------------------
# H1: all + style/region 只跑 TDX, 且算成功
# ---------------------------------------------------------------------------


async def test_all_sources_skips_fuyao_for_style(monkeypatch, tmp_path):
    calls: list[str] = []
    _patch_sync(monkeypatch, calls)

    result = await _client(tmp_path)._sync_all_sources("style")

    assert result["status"] == "success"
    assert result["stocks"] == 120
    assert calls == ["tdx:style"], "同花顺不支持风格板块, 不应被调用"
    assert "已跳过" in result["message"]


async def test_all_sources_skips_fuyao_for_region(monkeypatch, tmp_path):
    calls: list[str] = []
    _patch_sync(monkeypatch, calls)

    result = await _client(tmp_path)._sync_all_sources("region")

    assert result["status"] == "success"
    assert calls == ["tdx:region"]


async def test_all_sources_runs_both_for_industry(monkeypatch, tmp_path):
    calls: list[str] = []
    _patch_sync(monkeypatch, calls)

    result = await _client(tmp_path)._sync_all_sources("industry")

    assert result["status"] == "success"
    assert sorted(calls) == ["fuyao:industry", "tdx:industry"]
    assert result["stocks"] == 130


async def test_all_sources_still_reports_real_failure(monkeypatch, tmp_path):
    """同花顺真失败 (行业板块) 仍要体现在 failed 里, 不被裁剪逻辑吞掉。"""
    calls: list[str] = []
    _patch_sync(monkeypatch, calls, fuyao_ok=False)

    result = await _client(tmp_path)._sync_all_sources("industry")

    assert result["status"] == "failed"
    assert "同花顺" in result["message"]
    assert result["stocks"] == 120, "TDX 写入的条数仍要报出来"


async def test_dispatch_fuyao_rejects_unsupported_type(monkeypatch, tmp_path):
    calls: list[str] = []
    _patch_sync(monkeypatch, calls)

    result = await _client(tmp_path)._dispatch_sync("fuyao", "style")

    assert result["status"] == "failed"
    assert "TDX-QUANT" in result["message"]
    assert calls == [], "不支持的类型不应打到上游"


# ---------------------------------------------------------------------------
# H2: 缺库读路径返回业务失败, 不建空库、不抛 500
# ---------------------------------------------------------------------------


def test_stats_missing_db_returns_failed_without_materializing(tmp_path):
    db = tmp_path / "nested" / "board.db"
    client = OmniClient(OmniConfig(name="omni", db_path=str(db)))
    ca.set_omni_client(client)
    try:
        payload = ca.get_omni_stats()
    finally:
        ca.set_omni_client(None)

    assert payload["status"] == "failed"
    assert "同步" in payload["message"]
    assert payload["stats"] == []
    assert payload["recent_logs"] == []
    assert not db.exists(), "读路径不得物化空 board.db"


def test_query_missing_db_returns_failed_shape(tmp_path):
    db = tmp_path / "board.db"
    client = OmniClient(OmniConfig(name="omni", db_path=str(db)))
    ca.set_omni_client(client)
    try:
        payload = ca.query_omni_sectors()
    finally:
        ca.set_omni_client(None)

    assert payload["status"] == "failed"
    assert payload["sectors"] == []
    assert payload["total_count"] == 0
    assert not db.exists()


def test_sector_stocks_missing_db_returns_failed(tmp_path):
    db = tmp_path / "board.db"
    client = OmniClient(OmniConfig(name="omni", db_path=str(db)))
    ca.set_omni_client(client)
    try:
        payload = ca.get_omni_sector_stocks(sector_id="1")
    finally:
        ca.set_omni_client(None)

    assert payload["status"] == "failed"
    assert "同步" in payload["message"]


def test_get_conn_raises_not_ready(tmp_path):
    db = tmp_path / "board.db"
    client = OmniClient(OmniConfig(name="omni", db_path=str(db)))
    try:
        client._get_conn()
    except BoardDbNotReadyError:
        pass
    else:  # pragma: no cover - 明确失败信息
        raise AssertionError("_get_conn must raise BoardDbNotReadyError when DB is absent")


async def test_health_check_false_when_db_missing(tmp_path):
    db = tmp_path / "board.db"
    client = OmniClient(OmniConfig(name="omni", db_path=str(db)))
    try:
        assert await client.health_check() is False
        assert not db.exists()
    finally:
        await client.stop()


# ---------------------------------------------------------------------------
# 边界: board_type 白名单
# ---------------------------------------------------------------------------


class _CountingOmni:
    def __init__(self) -> None:
        self.calls = 0

    async def run_sync(self, source: str, board_type: str) -> dict:
        self.calls += 1
        return {"status": "success", "message": "ok", "record_count": 1}


async def test_sync_rejects_unknown_board_type():
    fake = _CountingOmni()
    ca.set_omni_client(fake)
    try:
        payload = await ca.run_omni_sync("all", "foo")
    finally:
        ca.set_omni_client(None)

    assert payload["status"] == "failed"
    assert "板块类型" in payload["message"]
    assert fake.calls == 0, "非法 board_type 不应进入 run_sync"


async def test_sync_accepts_style(monkeypatch):
    """白名单不能误伤 TDX 独有的 style/region。"""
    fake = _CountingOmni()
    ca.set_omni_client(fake)
    try:
        payload = await ca.run_omni_sync("all", "style")
    finally:
        ca.set_omni_client(None)

    assert payload["status"] == "success"
    assert fake.calls == 1
