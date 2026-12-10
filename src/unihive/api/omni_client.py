"""OMNIDATA 上游客户端 - 从本地 SQLite 读取板块数据"""

import asyncio
import logging
import sqlite3
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from .upstream_client import ToolResult, UpstreamClient, UpstreamStatus

logger = logging.getLogger(__name__)


# Timeout for sync operations (seconds)
SYNC_TIMEOUT_SECONDS = 300


SOURCE_ALIASES = {
    "fuyao": ("THS", "fuyao"),
    "tqquant": ("TDX", "tqquant"),
    "TDX": ("TDX",),
    "tdxquant": ("TDX", "tdxquant"),
}

# MCP 对外接口的 source 严格对应 SECTORS.source 列，数据库里只有 THS / TDX。
# fuyao / tqquant 是同步时选用的上游服务名，不属于查询接口的取值。
MCP_VALID_SOURCES = ("THS", "TDX")
MCP_VALID_BOARD_TYPES = ("industry", "concept", "region", "style")

# 同花顺只提供行业/概念板块 (见 board_sync.sync_fuyao_index 的 tag_map);
# 风格/地域只有 TDX-QUANT 有。把 style/region 传给同花顺只会得到
# "No sectors synced" —— 若当成失败, 一次成功的 TDX 同步会被整体误报。
FUYAO_BOARD_TYPES = ("all", "industry", "concept")


class BoardDbNotReadyError(RuntimeError):
    """board.db 不存在或未建表 —— 还没执行过同步。

    读路径不复用 sqlite3.connect 的「缺文件即建空库」副作用: 控制台在
    未预同步时打开 OMNI 页, 旧实现会顺手物化 0 字节 board.db, 再抛
    "no such table: sectors" → 500。这里显式失败, 由调用方翻译成提示。
    """


def validate_mcp_source(source: str | None) -> str | None:
    """校验 MCP 查询入参 source。空或 all → None(不过滤)；THS/TDX 原样返回。

    其它取值（含 fuyao/tqquant 等上游服务名）抛 ValueError，由 call_tool 兜底为失败响应。
    """
    source = (source or "").strip()
    if not source or source == "all":
        return None
    if source not in MCP_VALID_SOURCES:
        raise ValueError(
            f"source 仅支持 THS / TDX / all，收到: {source!r}"
        )
    return source


def normalize_security_code(raw: str) -> str:
    """归一化证券代码: '600519.SH' / 'sh600519' / '600519' -> '600519'。"""
    code = str(raw or "").strip().upper()
    if "." in code:
        code = code.split(".", 1)[0]
    for prefix in ("SH", "SZ", "BJ"):
        if code.startswith(prefix):
            code = code[len(prefix):]
            break
    return code.strip()


@dataclass
class OmniConfig:
    """OMNIDATA 配置"""
    name: str = "omni"
    db_path: str = "./data/board.db"
    enabled: bool = True


class OmniClient:
    """OMNIDATA 上游客户端 - 从 SQLite 读取板块数据"""

    def __init__(self, config: OmniConfig):
        self.config = config
        self.name = config.name
        self._status = UpstreamStatus.UNKNOWN
        self._db_path = config.db_path
        # 线程本地 SQLite 连接池：sqlite3 连接非线程安全，每次调用新开连接
        # 既慢又浪费句柄。改用 threading.local 每线程缓存一个长连接，
        # 查询路径零 connect/disconnect 开销。
        self._tls = threading.local()
        # L10 (round 9 audit): threading.local 无法跨线程枚举 → stop() 只
        # 关得到当前线程的连接, worker thread (asyncio.to_thread) 缓存的
        # 连接留在 tls 永不关 (句柄泄漏)。用 _all_conns 登记每条已开连接,
        # stop() 统一关闭。
        self._all_conns: list[sqlite3.Connection] = []
        self._conns_lock = threading.Lock()
        # L2 (round 10 audit): stop() 后 _close_all_conns() 会换新 threading.local,
        # _get_conn() 的 tls 复检由此失效 → stop 后的 health_check/在途调用会重开
        # 并重新登记一条永远没人关的连接 (句柄泄漏)。_stopped 闸在 stop 后直接
        # 拒绝开新连接, start() 复位以支持 stop/start 循环。
        self._stopped = False
        # M2 (round 10 audit): 仅在库文件**已存在**时补表 (CREATE TABLE IF NOT
        # EXISTS 对老库无损)。旧实现无条件 _ensure_db() 会 mkdir + 物化一个空
        # board.db → start() 的 "文件缺失 → UNAVAILABLE" 分支永不触发, 且拼错
        # 路径时会在错误位置静默建空库。缺库的建表由写路径 run_sync() 负责
        # (board_sync CLI 本来就在构造 client 前先 init_db)。
        if Path(self._db_path).exists():
            self._ensure_db()

        # 指标收集
        self._metrics = {
            "total_requests": 0,
            "total_errors": 0,
        }

    def _get_conn(self) -> sqlite3.Connection:
        """获取当前线程的 SQLite 连接（懒初始化）。"""
        # L2 (round 10 audit): stop() 之后拒绝重开。health_check 以
        # except Exception: return False 兜底, 捕获 RuntimeError 后返回不健康。
        if self._stopped:
            raise RuntimeError("OmniClient has been stopped; call start() first")
        if not Path(self._db_path).exists():
            # 缺库时不 connect: sqlite3 会建一个 0 字节文件, 随后 SELECT 抛
            # "no such table" —— 既污染磁盘又让控制台拿到 500 而非"请先同步"。
            # 建库只由写路径 (_ensure_db / run_sync) 负责。
            raise BoardDbNotReadyError(
                f"board data DB not found at {self._db_path}; run a sync first"
            )
        conn = getattr(self._tls, "conn", None)
        if conn is None:
            conn = sqlite3.connect(
                self._db_path,
                check_same_thread=False,
                timeout=10.0,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA temp_store=MEMORY")
            self._tls.conn = conn
            # L10: 登记新连接供 stop() 统一关闭 (threading.local 不可枚举)。
            with self._conns_lock:
                self._all_conns.append(conn)
        return conn

    def _close_thread_conn(self) -> None:
        """关闭当前线程缓存的连接（清理用）。"""
        conn = getattr(self._tls, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            self._tls.conn = None

    def _close_all_conns(self) -> None:
        """L10 (round 9 audit): 关闭所有已登记连接 (含 worker thread 的)。

        threading.local 无法跨线程枚举, stop() 单靠 _close_thread_conn 只
        关得到当前线程的连接, asyncio.to_thread 跑过的 worker thread 连接
        会泄漏。这里遍历 _all_conns 统一关闭, 再重置 tls 让任何线程下次
        调用 _get_conn 时重开新连接 (而非复用已关连接对象)。
        """
        with self._conns_lock:
            conns = list(self._all_conns)
            self._all_conns.clear()
        for conn in conns:
            try:
                conn.close()
            except Exception:
                pass
        # 重置 tls: 各线程 tls 里残留的 conn 引用已 close, 下次 _get_conn
        # 会因 getattr(...) is None 复检——但 tls 旧对象仍持有 stale 引用,
        # 不会被 None。直接换一个新 threading.local 让 per-thread slot 失效。
        self._tls = threading.local()

    def _sector_count(self) -> int:
        """H3 (round 9 audit): 独立短连接探测 sectors 行数。

        不复用 _get_conn (会污染事件循环线程的 tls 长连接), 开一条专用
        连接查完即关。返回值: >=0 为行数; -1 表示表缺失 / DB 不可读。
        """
        try:
            conn = sqlite3.connect(self._db_path, timeout=5.0)
            try:
                cur = conn.execute("SELECT COUNT(*) FROM sectors")
                row = cur.fetchone()
                return int(row[0]) if row else 0
            except sqlite3.OperationalError:
                # sectors 表不存在或 DB 损坏
                return -1
            finally:
                conn.close()
        except sqlite3.OperationalError:
            return -1

    def _ensure_db(self) -> None:
        """确保数据库和表结构存在"""
        db_path = Path(self._db_path)
        db_path.parent.mkdir(parents=True, exist_ok=True)

        conn = sqlite3.connect(self._db_path)
        try:
            # sectors 表
            conn.execute("""
                CREATE TABLE IF NOT EXISTS sectors (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL,
                    board_type TEXT NOT NULL,
                    code TEXT NOT NULL,
                    name TEXT NOT NULL,
                    stock_count INTEGER DEFAULT 0,
                    update_time DATETIME DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(source, code)
                )
            """)

            # sector_stocks 表
            conn.execute("""
                CREATE TABLE IF NOT EXISTS sector_stocks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sector_id INTEGER NOT NULL,
                    stock_code TEXT NOT NULL,
                    stock_name TEXT,
                    rank INTEGER,
                    update_time DATETIME DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(sector_id, stock_code),
                    FOREIGN KEY (sector_id) REFERENCES sectors(id) ON DELETE CASCADE
                )
            """)

            # sector_sync_log 表
            conn.execute("""
                CREATE TABLE IF NOT EXISTS sector_sync_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL,
                    board_type TEXT,
                    status TEXT NOT NULL,
                    message TEXT,
                    start_time DATETIME DEFAULT CURRENT_TIMESTAMP,
                    end_time DATETIME,
                    record_count INTEGER DEFAULT 0
                )
            """)

            # 创建索引
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sectors_source_type ON sectors(source, board_type)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sectors_name ON sectors(name)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sector_stocks_sector ON sector_stocks(sector_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sector_stocks_code ON sector_stocks(stock_code)"
            )

            # WAL 模式：读成分股与 board_sync 同步写库不再互斥（持久属性，幂等）。
            conn.execute("PRAGMA journal_mode=WAL")
            conn.commit()
        finally:
            conn.close()

    def _insert_running_log(self, source: str, board_type: str) -> int:
        """Insert a new running log entry, return log_id."""
        conn = self._get_conn()
        cursor = conn.execute(
            "INSERT INTO sector_sync_log (source, board_type, status, start_time) VALUES (?, ?, 'running', datetime('now'))",
            (source, board_type),
        )
        conn.commit()
        return cursor.lastrowid

    def _update_log(self, log_id: int, status: str, message: str, record_count: int) -> None:
        """Update log entry with result."""
        conn = self._get_conn()
        conn.execute(
            "UPDATE sector_sync_log SET status = ?, message = ?, end_time = datetime('now'), record_count = ? WHERE id = ?",
            (status, message, record_count, log_id),
        )
        conn.commit()

    def get_stats(self) -> list[dict]:
        """Get sector statistics grouped by (source, board_type)."""
        conn = self._get_conn()
        conn.row_factory = sqlite3.Row
        cursor = conn.execute("""
            SELECT source, board_type, COUNT(*) as sector_count, SUM(stock_count) as total_stocks
            FROM sectors GROUP BY source, board_type
        """)
        return [dict(row) for row in cursor.fetchall()]

    # running 超过该分钟数即视为进程被杀/请求崩溃的残留（正常同步上限 5 分钟）。
    STALE_RUNNING_MINUTES = 10

    def _reconcile_stale_running(self, conn: sqlite3.Connection) -> None:
        """把历史遗留 running（进程被强杀/异常穿透未写收尾日志）收敛为 failed。"""
        conn.execute(
            """
            UPDATE sector_sync_log
            SET status = 'failed',
                message = '同步中断（网关进程退出或未正常收尾）',
                end_time = datetime('now')
            WHERE status = 'running'
              AND start_time < datetime('now', ?)
            """,
            (f"-{self.STALE_RUNNING_MINUTES} minutes",),
        )
        conn.commit()

    def get_recent_logs(self, limit: int = 10) -> list[dict]:
        """Get recent sync logs."""
        conn = self._get_conn()
        conn.row_factory = sqlite3.Row
        # 读前先收敛残留 running，前端拿到的列表不会再有"永久进行中"。
        self._reconcile_stale_running(conn)
        cursor = conn.execute("""
            SELECT * FROM sector_sync_log ORDER BY start_time DESC LIMIT ?
        """, (limit,))
        return [dict(row) for row in cursor.fetchall()]

    def query_sectors(
        self,
        source: str = "",
        board_type: str = "",
        keyword: str = "",
        page: int = 1,
        page_size: int = 50,
    ) -> dict:
        """Query sectors with pagination and keyword search."""
        # Validate pagination parameters
        if page < 1:
            page = 1
        if page_size < 1:
            page_size = 1
        if page_size > 500:
            page_size = 500

        # Source aliases: 外部 API 名 -> 数据库存储值
        # board_sync.py 实际写入: fuyao -> THS, tqquant -> TDX
        # 兼容历史数据: 数据库可能也有 tqquant / tdxquant 老值
        conn = self._get_conn()
        conn.row_factory = sqlite3.Row
        conditions = []
        params = []
        if source:
            aliases = SOURCE_ALIASES.get(source, (source,))
            if len(aliases) == 1:
                conditions.append("source = ?")
                params.append(aliases[0])
            else:
                placeholders = " OR ".join(["source = ?"] * len(aliases))
                conditions.append(f"({placeholders})")
                params.extend(aliases)
        if board_type:
            conditions.append("board_type = ?")
            params.append(board_type)
        if keyword:
            conditions.append("(name LIKE ? OR code LIKE ?)")
            params.extend([f"%{keyword}%", f"%{keyword}%"])

        where_clause = " AND ".join(conditions) if conditions else "1=1"

        # Total count
        cursor = conn.execute(f"SELECT COUNT(*) as cnt FROM sectors WHERE {where_clause}", params)
        total_count = cursor.fetchone()["cnt"]

        # Pagination
        offset = (page - 1) * page_size
        cursor = conn.execute(f"""
            SELECT id, source, board_type, code, name, stock_count, update_time
            FROM sectors WHERE {where_clause}
            ORDER BY name LIMIT ? OFFSET ?
        """, params + [page_size, offset])

        sectors = [dict(row) for row in cursor.fetchall()]
        return {
            "sectors": sectors,
            "total": len(sectors),
            "total_count": total_count,
            "page": page,
            "page_size": page_size,
        }

    async def run_sync(self, source: str = "all", board_type: str = "all") -> dict:
        """Execute sync as the single entry point for both HTTP and CLI.

        Returns:
            {"status": "success"|"failed", "message": str, "record_count": int, "log_id": int}
        """
        # M2 (round 10 audit): 写路径自建表 —— __init__ 不再为缺库物化空文件,
        # 控制台在未预同步 (board.db 不存在) 时触发同步必须能落 sync_log;
        # board_sync CLI 在构造 client 前已 init_db, 重复 ensure 是 IF NOT EXISTS 幂等。
        # Round-12 簇H: mkdir + sqlite connect/DDL 是同步文件 IO, 经 to_thread
        # 执行, 缺库首同步时不冻结事件循环。
        await asyncio.to_thread(self._ensure_db)
        log_id = self._insert_running_log(source, board_type)

        try:
            # 超时按源在 _dispatch_sync 内分别施加（all 时两源各自独立预算）。
            result = await self._dispatch_sync(source, board_type)
        except Exception as e:
            result = {"status": "failed", "message": str(e)[:200], "record_count": 0, "stocks": 0}

        # Update log with result。防御归一：任何同步实现漏发 status/message
        # 都按 failed 处理，不再因 KeyError 击穿 500 并留下永久 running 日志。
        status = result.get("status") if result.get("status") in ("success", "failed") else "failed"
        message = result.get("message") or result.get("error", "") or ""
        record_count = result.get("stocks", 0)
        self._update_log(log_id, status, message, record_count)

        return {
            "status": status,
            "message": message,
            "record_count": record_count,
            "log_id": log_id,
        }

    async def _run_source_sync(
        self, label: str, coro_factory: "Callable[[], Awaitable[dict]]"
    ) -> tuple[dict, str | None]:
        """单个源同步，独立超时预算。返回 (归一结果, 错误简述)。

        all 模式下旧实现两源共享一个 5 分钟 wait_for，fuyao 全量可能耗尽
        预算连累 tqquant；这里每个源各自计时。
        """
        try:
            raw = await asyncio.wait_for(coro_factory(), timeout=SYNC_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            return {"status": "failed", "message": "同步超时 (5分钟)", "stocks": 0}, f"{label}: 超时"
        except Exception as e:  # 单源异常不应拖垮另一源
            return {"status": "failed", "message": str(e)[:200], "stocks": 0}, f"{label}: {str(e)[:100]}"

        status = raw.get("status") if raw.get("status") in ("success", "failed") else "failed"
        result = {
            "status": status,
            "message": raw.get("message") or raw.get("error", "") or "",
            "stocks": raw.get("stocks", 0),
        }
        err = None if status == "success" else f"{label}: {result['message'] or '失败'}"
        return result, err

    async def _sync_all_sources(self, board_type: str) -> dict:
        """all：两源独立超时并发执行，任一失败在 message 中体现。

        同花顺只有行业/概念板块 (FUYAO_BOARD_TYPES)，传 style/region 过去
        必然 "No sectors synced"。这类组合只跑 TDX 并在 message 里说明跳过，
        否则一次成功的 TDX 同步会被计为失败、控制台弹红字。
        """
        from ..sync.board_sync import sync_fuyao_index, sync_tqquant

        run_fuyao = board_type in FUYAO_BOARD_TYPES
        if run_fuyao:
            (fuyao_result, fuyao_err), (tdx_result, tdx_err) = await asyncio.gather(
                self._run_source_sync("同花顺", lambda: sync_fuyao_index(board_type)),
                self._run_source_sync("TDX-QUANT", lambda: sync_tqquant(board_type)),
            )
        else:
            fuyao_result, fuyao_err = {"stocks": 0}, None
            tdx_result, tdx_err = await self._run_source_sync(
                "TDX-QUANT", lambda: sync_tqquant(board_type)
            )

        errors = [e for e in (fuyao_err, tdx_err) if e]
        stocks = fuyao_result["stocks"] + tdx_result["stocks"]
        if errors:
            # 至少一源成功 → failed 但 message 完整列出，不再静默吞掉 fuyao 失败。
            return {"status": "failed", "message": "; ".join(errors), "stocks": stocks}
        if not run_fuyao:
            return {
                "status": "success",
                "message": (
                    f"TDX-QUANT 同步成功，共 {stocks} 条"
                    f"（同花顺不提供该板块类型, 已跳过）"
                ),
                "stocks": stocks,
            }
        return {"status": "success", "message": f"两源均成功，共 {stocks} 条", "stocks": stocks}

    async def _dispatch_sync(self, source: str, board_type: str) -> dict:
        """Dispatch sync to appropriate source."""
        from ..sync.board_sync import sync_fuyao_index, sync_tqquant

        if source == "all":
            return await self._sync_all_sources(board_type)
        if source == "fuyao":
            # 显式拒绝, 而不是让它落到 "No sectors synced" (含义不清, 且看起来
            # 像上游故障而非"这个源没有该类板块")。
            if board_type not in FUYAO_BOARD_TYPES:
                return {
                    "status": "failed",
                    "message": f"同花顺不提供「{board_type}」板块, 请改用 TDX-QUANT",
                    "stocks": 0,
                }
            result, _ = await self._run_source_sync("同花顺", lambda: sync_fuyao_index(board_type))
            return result
        if source in ("TDX", "tdxquant", "tqquant"):
            result, _ = await self._run_source_sync("TDX-QUANT", lambda: sync_tqquant(board_type))
            return result
        return {"status": "failed", "message": f"Unknown source: {source}", "stocks": 0}

    @property
    def status(self) -> UpstreamStatus:
        return self._status

    @property
    def is_available(self) -> bool:
        return self._status in (UpstreamStatus.HEALTHY, UpstreamStatus.DEGRADED)

    async def start(self) -> bool:
        """初始化客户端。

        MED-3 (2026-09-14 round 8 audit): DB 文件缺失时, 此上游完全无数据可返,
        设为 UNAVAILABLE (而非 DEGRADED), 配合 is_available=False 让 router 跳过
        fallback, 也避免 console status 误显示"degraded 但可用"。DEGRADED 留给
        "部分可用" 场景 (DB 有但同步未跑完整)。

        H3 (round 9 audit): 探测 SELECT COUNT(*) FROM sectors: 文件缺失 →
        UNAVAILABLE; 0 行 → DEGRADED; 表缺失/DB 损坏 → UNAVAILABLE; >0 → HEALTHY。
        M2 (round 10 audit): __init__ 不再物化缺库, 文件缺失分支由此真正可达。
        L2 (round 10 audit): 复位 stopped 闸, 允许 stop() 后的同实例重启。
        """
        self._stopped = False
        db_path = Path(self._db_path)
        if not db_path.exists():
            self._status = UpstreamStatus.UNAVAILABLE
            logger.warning(
                f"OmniClient: board data DB not found at {db_path}; "
                f"status=UNAVAILABLE. Run `python -m src.unihive.sync.board_sync` "
                f"to populate."
            )
            return True
        count = await asyncio.to_thread(self._sector_count)
        if count < 0:
            self._status = UpstreamStatus.UNAVAILABLE
            logger.warning(
                f"OmniClient: sectors table missing or DB unreadable at "
                f"{db_path}; status=UNAVAILABLE."
            )
        elif count == 0:
            self._status = UpstreamStatus.DEGRADED
            logger.warning(
                f"OmniClient: board data DB empty at {db_path} "
                f"(sectors=0, sync not run); status=DEGRADED. "
                f"Run `python -m src.unihive.sync.board_sync` to populate."
            )
        else:
            self._status = UpstreamStatus.HEALTHY
        return True

    async def stop(self) -> None:
        """关闭客户端"""
        # L2 (2026-09-15 MCP 二次审视): 关闭当前线程的 SQLite 长连接
        # L10 (round 9 audit): 仅关当前线程会泄漏 worker thread 的连接;
        # 改为关闭所有已登记连接。
        # L2 (round 10 audit): 先置 stopped 闸再关连接, 杜绝 stop 后的
        # health_check / 在途查询经 _get_conn 重开并登记无人关闭的连接。
        self._stopped = True
        self._close_all_conns()
        self._status = UpstreamStatus.UNKNOWN

    async def call_tool(self, tool_name: str, params: dict[str, Any]) -> ToolResult:
        """调用工具"""
        self._metrics["total_requests"] += 1

        try:
            method = getattr(self, f"_tool_{tool_name}", None)
            if not method:
                return ToolResult(
                    success=False,
                    error=f"Unknown tool: {tool_name}",
                )
            return await method(params)
        except Exception as e:
            self._metrics["total_errors"] += 1
            return ToolResult(
                success=False,
                error=str(e)[:200],
            )

    async def list_tools(self) -> list[dict]:
        """列出可用工具"""
        return [
            {"name": "omni_list_sectors", "description": "获取板块列表"},
            {"name": "omni_list_tdx_sectors", "description": "获取通达信板块列表"},
            {"name": "omni_list_ths_sectors", "description": "获取同花顺板块列表"},
            {"name": "omni_get_sector_stocks", "description": "获取板块成分股"},
            {"name": "omni_get_stock_sectors", "description": "获取股票所属板块"},
            {"name": "omni_search_board", "description": "搜索板块"},
        ]

    async def health_check(self) -> bool:
        """健康检查"""
        try:
            conn = self._get_conn()
            conn.execute("SELECT 1").fetchone()
            return True
        except Exception:
            return False

    # ========== 工具实现 ==========

    async def _tool_omni_list_sectors(
        self, params: dict[str, Any]
    ) -> ToolResult:
        """获取板块列表。source 严格对应 SECTORS.source 列 (THS/TDX)，缺省 TDX。"""
        source = validate_mcp_source(params.get("source", "TDX"))
        board_type = (params.get("board_type", "all") or "all").strip()
        if board_type not in ("all",) + MCP_VALID_BOARD_TYPES:
            raise ValueError(
                f"board_type 仅支持 industry / concept / region / style / all，"
                f"收到: {board_type!r}"
            )
        keyword = params.get("keyword", "")

        data = await asyncio.to_thread(
            self._query_sectors_sync, source, board_type, keyword
        )
        return ToolResult(success=True, data=data, source=self.name)

    async def _list_sectors_fixed_source(
        self,
        params: dict[str, Any],
        source: str,
        allowed_board_types: tuple[str, ...],
    ) -> ToolResult:
        """来源焊死的板块列表共用体（omni_list_tdx/ths_sectors 的薄别名）。

        - 来源不在参数里：调用方硬传 source 一律 400（比静默忽略更防误用）；
        - board_type 仅接受该来源支持的类型（THS 在 schema/实现两侧都没有
          region/style）。查询本身复用 _query_sectors_sync，不复制 SQL。
        """
        if "source" in params:
            raise ValueError(
                f"本工具来源已固定为 {source}，不接受 source 参数；"
                f"如需切换来源请用 omni_list_sectors"
            )
        board_type = (params.get("board_type", "all") or "all").strip()
        if board_type not in ("all",) + allowed_board_types:
            raise ValueError(
                f"{source} 板块仅支持 {' / '.join(allowed_board_types)} / all，"
                f"收到: {board_type!r}"
            )
        keyword = params.get("keyword", "")
        data = await asyncio.to_thread(
            self._query_sectors_sync, source, board_type, keyword
        )
        return ToolResult(success=True, data=data, source=self.name)

    async def _tool_omni_list_tdx_sectors(
        self, params: dict[str, Any]
    ) -> ToolResult:
        """获取通达信板块列表（来源固定 TDX，四类齐全）。"""
        return await self._list_sectors_fixed_source(
            params, "TDX", MCP_VALID_BOARD_TYPES
        )

    async def _tool_omni_list_ths_sectors(
        self, params: dict[str, Any]
    ) -> ToolResult:
        """获取同花顺板块列表（来源固定 THS，仅行业/概念）。"""
        return await self._list_sectors_fixed_source(
            params, "THS", ("industry", "concept")
        )

    def _query_sectors_sync(
        self, source: str | None, board_type: str, keyword: str
    ) -> list[dict]:
        """同步查询体：在线程池执行，避免阻塞事件循环。"""
        conn = self._get_conn()
        conn.row_factory = sqlite3.Row
        query = "SELECT id, source, board_type, code, name, stock_count FROM sectors WHERE 1=1"
        args: list[Any] = []

        if source:
            query += " AND source = ?"
            args.append(source)

        if board_type != "all":
            query += " AND board_type = ?"
            args.append(board_type)

        if keyword:
            query += " AND (name LIKE ? OR code LIKE ?)"
            args.extend([f"%{keyword}%", f"%{keyword}%"])

        query += " ORDER BY source, board_type, name"

        cursor = conn.execute(query, args)
        return [dict(row) for row in cursor.fetchall()]

    async def _tool_omni_get_sector_stocks(
        self, params: dict[str, Any]
    ) -> ToolResult:
        """获取板块成分股 (MCP 工具入口, 内部走 get_sector_stocks 统一查询)"""
        sector_code = params.get("sector_code", "")
        sector_name = params.get("sector_name", "")
        source = validate_mcp_source(params.get("source", "all"))

        if not sector_code and not sector_name:
            return ToolResult(
                success=False,
                error="sector_code or sector_name is required",
            )

        stocks = await asyncio.to_thread(
            self._resolve_sector_stocks_sync, sector_code, sector_name, source
        )
        if stocks is None:
            # None=板块不存在, 与"板块存在但成分股为空"([]) 区分; 挂 no_data
            # 标记让 router 把 "Sector not found" 提升为信封 warn, 否则
            # success=true + data=null + error 被吞, 调用方无法区分两种空。
            return ToolResult(
                success=True,
                data=None,
                error="Sector not found",
                error_detail={"error_type": "no_data"},
            )
        return ToolResult(success=True, data=stocks, source=self.name)

    def _resolve_sector_stocks_sync(
        self, sector_code: str, sector_name: str, source: str | None
    ) -> list[dict] | None:
        """同步体：name→code 解析 + 成分股查询 + TDX 后缀兜底。线程池执行。"""
        if not sector_code:
            # 按 name 查: 先把 name 转成 code/source, 再走统一查询
            conn = self._get_conn()
            conn.row_factory = sqlite3.Row
            cursor = conn.execute(
                "SELECT code, source FROM sectors WHERE name = ? LIMIT 1",
                (sector_name,),
            )
            row = cursor.fetchone()
            if not row:
                return None
            sector_code = row["code"]
            source = row["source"]

        result = self.get_sector_stocks(sector_code=sector_code, source=source)
        # 兼容 TDX 板块代码省略 .SH 后缀：纯数字精确查不到时，仅在非 THS 范围补后缀重试。
        if (
            result is None
            and source != "THS"
            and "." not in sector_code
            and sector_code.isdigit()
        ):
            result = self.get_sector_stocks(
                sector_code=f"{sector_code}.SH", source="TDX"
            )
        if result is None:
            return None
        return result["stocks"]

    def get_sector_stocks(
        self,
        sector_id: int | None = None,
        sector_code: str | None = None,
        source: str | None = None,
    ) -> dict[str, Any] | None:
        """公开查询入口: 板块元数据 + 成分股列表

        Args:
            sector_id: 板块主键 (推荐, 无歧义)
            sector_code: 板块代码 (需配合 source 消歧)
            source: 数据源 (fuyao / TDX 等), 用 code 查询时必填

        Returns:
            {"sector": {...}, "stocks": [...]} 或 None (板块不存在).
            sector 字段: id / source / board_type / code / name / stock_count.
            stocks 字段: [{stock_code, stock_name, rank}, ...]

        Raises:
            ValueError: sector_id 和 sector_code 都未提供.
        """
        if not sector_id and not sector_code:
            raise ValueError("sector_id or sector_code is required")

        conn = self._get_conn()
        conn.row_factory = sqlite3.Row
        if sector_id:
            cursor = conn.execute(
                "SELECT id, source, board_type, code, name, stock_count "
                "FROM sectors WHERE id = ?",
                (sector_id,),
            )
        else:
            query = (
                "SELECT id, source, board_type, code, name, stock_count "
                "FROM sectors WHERE code = ?"
            )
            args: list[Any] = [sector_code]
            if source:
                query += " AND source = ?"
                args.append(source)
            cursor = conn.execute(query, args)

        sector = cursor.fetchone()
        if not sector:
            return None

        cursor = conn.execute(
            "SELECT stock_code, stock_name, rank FROM sector_stocks "
            "WHERE sector_id = ? ORDER BY rank ASC, stock_name ASC",
            (sector["id"],),
        )
        stocks = [dict(row) for row in cursor.fetchall()]
        return {"sector": dict(sector), "stocks": stocks}

    async def _tool_omni_get_stock_sectors(
        self, params: dict[str, Any]
    ) -> ToolResult:
        """获取股票所属板块"""
        stock_code = params.get("stock_code", "")

        if not stock_code:
            return ToolResult(
                success=False,
                error="stock_code is required",
            )

        # 归一化股票代码：支持 600519 / 600519.SH / sh600519
        stock_code = normalize_security_code(stock_code)

        data = await asyncio.to_thread(self._query_stock_sectors_sync, stock_code)
        return ToolResult(success=True, data=data, source=self.name)

    def _query_stock_sectors_sync(self, stock_code: str) -> list[dict]:
        """同步体：查询个股所属板块。线程池执行。"""
        conn = self._get_conn()
        conn.row_factory = sqlite3.Row
        cursor = conn.execute(
            """
            SELECT s.source, s.board_type, s.code, s.name
            FROM sectors s
            INNER JOIN sector_stocks ss ON s.id = ss.sector_id
            WHERE ss.stock_code = ?
            ORDER BY s.source, s.board_type, s.name
            """,
            (stock_code,),
        )
        return [dict(row) for row in cursor.fetchall()]

    async def _tool_omni_search_board(
        self, params: dict[str, Any]
    ) -> ToolResult:
        """搜索板块"""
        keyword = params.get("keyword", "")

        if not keyword:
            return ToolResult(
                success=False,
                error="keyword is required",
            )

        data = await asyncio.to_thread(self._search_board_sync, keyword)
        return ToolResult(success=True, data=data, source=self.name)

    def _search_board_sync(self, keyword: str) -> list[dict]:
        """同步体：模糊搜索板块。线程池执行。"""
        conn = self._get_conn()
        conn.row_factory = sqlite3.Row
        cursor = conn.execute(
            """
            SELECT id, source, board_type, code, name, stock_count
            FROM sectors
            WHERE name LIKE ? OR code LIKE ?
            ORDER BY name
            LIMIT 50
            """,
            (f"%{keyword}%", f"%{keyword}%"),
        )
        return [dict(row) for row in cursor.fetchall()]
