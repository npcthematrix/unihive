"""CachedExecutionMixin — 路由 + 缓存包装 (_execute_cached)。

2026-09-19 god-module 拆分时从 gateway_server.py 原样迁入 (行为保持)。
只缓存远程 HTTP 同花顺源 (fuyao_*) 的非实时响应, 带 per-key single-flight;
详见方法内历史审计注释。
"""
import asyncio
import logging
import os
import time

from ..core.normalizer import Normalizer
from ..core.error_buffer import ErrorRecord

# /api/runtime 调用时间戳环的回溯窗口
CALL_LOOKBACK_SEC = 300.0

logger = logging.getLogger(__name__)

# 入参快照上限: 单个值字符串截断长度 / 键数上限。
# 入参可能含长文本 (如 wencai 自然语言条件), 截断防错误记录膨胀。
_PARAM_VALUE_MAXLEN = 500
_PARAM_MAX_KEYS = 30


def _safe_params_snapshot(params: dict) -> dict:
    """入参做安全快照: 浅拷贝 + 标量化 + 截断。

    - 不引用原 dict (params 在调用后可能被调用方修改/复用);
    - 值统一转成 JSON 安全的基础类型 (str/int/float/bool/None/list/dict),
      非标量转 str 后截断;
    - 限制键数与单值长度, 防超长入参塞爆内存缓冲/SQLite。
    """
    if not isinstance(params, dict):
        return {}
    snapshot: dict = {}
    for i, (k, v) in enumerate(params.items()):
        if i >= _PARAM_MAX_KEYS:
            snapshot["__truncated_keys__"] = len(params) - _PARAM_MAX_KEYS
            break
        key = str(k)
        try:
            if isinstance(v, (str, int, float, bool)) or v is None:
                val = v
            elif isinstance(v, (list, tuple)):
                val = [_scalar(x) for x in list(v)[:_PARAM_MAX_KEYS]]
            elif isinstance(v, dict):
                val = {str(a): _scalar(b) for a, b in list(v.items())[:_PARAM_MAX_KEYS]}
            else:
                val = _scalar(v)
            if isinstance(val, str) and len(val) > _PARAM_VALUE_MAXLEN:
                val = val[:_PARAM_VALUE_MAXLEN] + "…<truncated>"
            snapshot[key] = val
        except Exception:
            snapshot[key] = f"<unserializable: {type(v).__name__}>"
    return snapshot


def _scalar(v):
    """把任意值转成 JSON 安全标量 (str 截断由调用方处理)。"""
    if isinstance(v, (str, int, float, bool)) or v is None:
        return v
    return repr(v)[:_PARAM_VALUE_MAXLEN]


class CachedExecutionMixin:
    """_execute_cached 方法簇 (GatewayServer 组装时混入)。"""

    async def _execute_cached(
        self,
        name: str,
        params: dict,
        route_key: str,
        ttl_key: str | None = None,
    ) -> dict:
        """路由 + 缓存包装。

        缓存策略：
        - 只缓存"远程 HTTP 同花顺源"(fuyao_*) 的非实时响应。实时行情不缓存；
          本地终端/本地库（mootdx2/tdx_quant/thsdk/omni）数据访问本身够快，
          再套缓存反而多余。
        - 读缓存/单飞前提：该工具路由候选链上存在 fuyao_* 源；实际写缓存还要
          求本次确实命中 fuyao（本地源优先时不写，避免本地结果污染 fuyao 缓存）。
        - 命中路径：直接返回缓存的响应，附 cache_hit=True。
        - 失效路径：调一次路由；失败响应也只算一次，不双倍路由。
        - hops 是请求级元数据，不进缓存。

        M2 (2026-09-07 5th-round audit): _active_requests 计数挪到外层
        (整个 _execute_cached 入口 + 出口), waiter 在 await single-flight
        future 时也算在 _active_requests 里, stop() 优雅关闭会等它们。
        Pre-fix: 计数只在 _route_and_respond 里, waiter 不计。
        """
        async with self._requests_lock:
            self._active_requests += 1
            self._record_tool_call()
        try:
            # 缓存策略判定下沉到 src.core.cache_strategy 纯函数, 见 plan
            # warm-imagining-quilt.md (Refactor 1)。本地 import 避免模块
            # 顶层循环依赖。
            from ..core import cache_strategy
            from ..core.tool_loader import backing_upstreams

            # TTL 解析顺序 (见 cache_strategy.effective_ttl): fuyao_cache 工具
            # 级 override → special_data 传过去日期提升 historical_immutable
            # ≈永久 → ttl_key 全局档: 值 ≤1h 时交易时段用该值、非交易时段
            # 缓存到下一变化边界, 否则原值生效。
            # Round-12 H2 + 簇E: 整段 TTL 解析容错。TTL=0 合同语义是
            # 「显式不缓存」, 旧链路只判 is not None, 0 透传到 Cache.set
            # 被 `if ttl` 判假 → expires_at=NULL → 永久缓存; fuyao override
            # 的非数值 (绕过 PUT pydantic 门的 YAML/手改库行) 会抛带字段
            # 名的 ValueError。两类问题都在此降级为不缓存 + warning, 不把
            # 配置错变成请求 500。
            ttl: int | None = None
            try:
                ttl = cache_strategy.effective_ttl(self.config, name, ttl_key, params)
                if ttl is not None:
                    ttl = cache_strategy.normalize_ttl(ttl)
            except (TypeError, ValueError):
                # 坏值细节 (含字段名) 在异常消息里, exc_info 带进日志
                logger.warning(
                    "[%s] invalid cache TTL config (ttl_key=%r); "
                    "caching disabled for this call",
                    name, ttl_key, exc_info=True,
                )
                ttl = None
            cache_enabled = self.cache is not None and self.cache.enabled
            # 候选路由链与 Router.route 同规则 (显式 chain 优先, 空 chain 回落
            # mapping, 标量 chain 守卫), 单一事实源在 tool_loader.backing_upstreams。
            chain = backing_upstreams(route_key, self.config)
            # 是否走缓存读/单飞：有 TTL、非实时、链上存在远程 fuyao 源，
            # 且不是「免缓存上游」(纯 tdx_quant/thsdk 链一律不缓存)。
            cache_exempt = cache_strategy.chain_is_cache_exempt(chain)
            can_read_cache = (
                ttl is not None
                and cache_enabled
                and not cache_exempt
                and not cache_strategy.is_realtime_ttl(ttl_key)
                and cache_strategy.chain_has_remote_http(chain)
            )

            key: str | None = None
            if can_read_cache:
                key = cache_strategy.cache_key(name, params)
                cached = await self.cache.get(key)
                if cached is not None:
                    # LOW-4 (2026-09-14 audit): hops 不进缓存 (写时清空),
                    # 命中时给一个 cache sentinel hop 让消费者看到响应走了
                    # 缓存而非未配置 routing chain。不可变拷贝避免污染持久化对象。
                    self.cache.record_hit()
                    # DEBUG 而非 INFO: 缓存命中是常态, 每请求刷 INFO 会让 FileHandler
                    # 在事件循环线程同步写盘; 100+ QPS 时放大成可观察的 latency。
                    logger.debug(f"[{name}] cache hit (key={key})")
                    return {
                        **cached,
                        "hops": [
                            {
                                "source": "cache",
                                "tool_name": name,
                                "duration_ms": 0,
                                "success": True,
                                "error": None,
                            }
                        ],
                        "cache_hit": True,
                    }

            # 路由 + 缓存写入的内部闭包 (不再管 _active_requests)
            async def _route_and_respond() -> dict:
                # MED 3 (2026-09-07 4th-round audit): 总超时, 防止上游
                # (特别是 MooTDX2 同步库走 run_in_executor, 0 个内部 timeout)
                # 卡死整个 request。MooTDX2 call_tool 内部无 timeout, executor
                # 任务挂死会拖到 stop() 等不到 _active_requests==0。
                try:
                    result = await asyncio.wait_for(
                        self.router.route(route_key, params),
                        timeout=self.DEFAULT_REQUEST_TIMEOUT,
                    )
                except asyncio.TimeoutError:
                    # 裸 TimeoutError 的 str() 为空, 经 JSON-RPC 边界会变成
                    # 不透明的 {code:0, message:""}; 补明确的超时消息
                    raise RuntimeError(
                        f"请求总超时: {self.DEFAULT_REQUEST_TIMEOUT}s 内上游链未返回 "
                        f"(tool={name})"
                    ) from None
                # hops 是请求级诊断信息，留在响应里随返回消费者；
                # 进缓存的副本中我们设 []，避免历史 hops 被复用。
                logger.debug(
                    f"[{name}] route result: success={result.success} "
                    f"source={result.source} hops={[h.source for h in result.hops]}"
                )
                resp = Normalizer.to_gateway_response(
                    success=result.success,
                    data=result.data,
                    error=result.error,
                    source=result.source,
                    hops=[h.source for h in result.hops],  # 真实 hops 留给消费者
                    # 成功路径的非阻断提示（消歧/no_data/truncated）随信封透传，
                    # 并随 {**resp} 一起进入缓存，命中路径经 **cached 自动带回。
                    warn=getattr(result, "warn", None),
                    error_kind=getattr(result, "error_kind", None),
                )
                # 仅当本次实际命中远程 fuyao 源才写缓存：若链上本地源优先并成功，
                # 不能把本地结果按 fuyao 的 key 缓存，否则后续 fuyao 直查会误命中。
                if (
                    can_read_cache
                    and key is not None
                    and result.success
                    and result.data is not None
                    and cache_strategy.is_fuyao_source(result.source)
                ):
                    # 缓存里只存稳定数据：hops（请求级）入空，cache_hit 在 setdefault 之前写
                    await self.cache.set(key, {**resp, "hops": []}, ttl=ttl)
                # 标记 miss，让消费者区分"缓存端点本次未命中"与"无缓存端点"
                resp.setdefault("cache_hit", False)
                return resp

            async def _route_then_capture() -> dict:
                """路由 + 失败时捕获错误记录 (错误跟踪页数据源)。

                仅当 ``resp['success'] is False`` 才入缓冲 (成功路径不记录,
                避免噪音)。记录附传入参数, 便于复现。wrapper 在 single-flight
                leader / 直查两条路径共用, 保证所有失败都捕获一次。
                """
                resp = await _route_and_respond()
                if not resp.get("success"):
                    self._record_error_entry(name, route_key, resp, params)
                return resp

            # HIGH 1 (2026-09-07 4th-round audit): cache miss 后到 route 之间
            # 必须 per-key single-flight, 否则同 key 并发 miss 让 router 被调
            # N 次、上游负载翻倍。_execute_cached 走 cache.get + cache.set
            # 直接路径, 这一段没有 in-flight 保护, 必须在 gateway 层补。
            # waiter 复用 leader 的 future, leader 失败则 waiter 升级为
            # 新 leader 自己再试一次 (fallback 行为).
            if can_read_cache and key is not None:
                existing = self._in_flight_requests.get(key)
                if existing is not None and not existing.done():
                    try:
                        cached_resp = await existing
                        # leader 的 resp 已含真实 hops; waiter 只标记自身未命中缓存。
                        return {**cached_resp, "cache_hit": False}
                    except asyncio.CancelledError:
                        # waiter 自身被取消 (客户端断连/关停): 必须重新抛出,
                        # 否则会继续升级为僵尸 leader, 空跑整条路由并拖慢关停
                        raise
                    except Exception:
                        pass  # leader 业务失败, 自己升级为新 leader
                # leader: 跑路由 + 写缓存, 失败要传播给 waiter
                future = asyncio.get_running_loop().create_future()
                self._in_flight_requests[key] = future
                # miss 只对发起者记一次, waiter 复用 leader 的 future 不重复计
                self.cache.record_miss()
                try:
                    resp = await _route_then_capture()
                    future.set_result(resp)
                    return resp
                except BaseException as exc:
                    future.set_exception(exc)
                    raise
                finally:
                    # 先 set_result/set_exception 再 pop, waiter 拿到结果时
                    # in_flight 已清理, 下次同 key 是新 leader.
                    self._in_flight_requests.pop(key, None)

            # can_cache=False 走无单飞直接路径
            return await _route_then_capture()
        finally:
            async with self._requests_lock:
                self._active_requests -= 1

    # ------------------------------------------------------------------
    # /api/runtime 运行态统计
    # ------------------------------------------------------------------

    def _record_tool_call(self) -> None:
        """记一次工具调用并修剪回溯窗口外的时间戳。

        调用方须持 _requests_lock (与 _active_requests 同锁, 口径一致)。
        """
        now_mono = time.monotonic()
        self._call_timestamps.append(now_mono)
        cutoff = now_mono - CALL_LOOKBACK_SEC
        while self._call_timestamps and self._call_timestamps[0] < cutoff:
            self._call_timestamps.popleft()

    def _record_error_entry(
        self, name: str, route_key: str, resp: dict, params: dict,
    ) -> None:
        """失败响应入错误缓冲 (错误跟踪页数据源)。

        从 resp 取 hops/source/error 构造 ``ErrorRecord``, 并附传入参数
        (2026-09-29 应需求加入, 便于复现)。``_error_buffer`` 可能为 None
        (init 失败/测试旁路), 优雅跳过。
        """
        buf = getattr(self, "_error_buffer", None)
        if buf is None:
            return
        hops_raw = resp.get("hops") or []
        # hops 在响应信封里是 source 名字符串列表 (Normalizer.to_gateway_response);
        # 若上游返回的是 RouteHop 列表则取结构化字段。两者都容错。
        hops: list[dict] = []
        for h in hops_raw:
            if isinstance(h, dict):
                hops.append({
                    "source": h.get("source"),
                    "success": h.get("success"),
                    "error": h.get("error"),
                    "duration_ms": h.get("duration_ms"),
                })
            else:
                hops.append({"source": str(h), "success": None, "error": None})
        buf.append(ErrorRecord(
            ts=time.time(),
            tool=name,
            route_key=route_key,
            source=resp.get("source"),
            success=bool(resp.get("success")),
            error=str(resp.get("error") or "")[:1000],  # 截断防超长错误塞爆缓冲
            duration_ms=0,  # _execute_cached 不持单调用计时; hops 内有逐跳耗时
            hops=hops,
            # 安全拷贝 + 截断, 避免引用可变 params 被后续修改 / 超长值塞爆缓冲
            params=_safe_params_snapshot(params),
            error_kind=resp.get("error_kind"),
        ))

    def get_runtime_snapshot(self) -> dict:
        """运行态快照 (供 console_api GET /api/runtime)。

        active_requests 无锁读 int (GIL 下一致), 近似值足够展示。
        """
        now_mono = time.monotonic()
        calls_1m = 0
        calls_5m = 0
        for ts in self._call_timestamps:
            if ts >= now_mono - 60.0:
                calls_1m += 1
            if ts >= now_mono - CALL_LOOKBACK_SEC:
                calls_5m += 1
        started = self._started_monotonic
        uptime = now_mono - started if started is not None else None
        return {
            "pid": os.getpid(),
            "uptime_seconds": round(uptime, 1) if uptime is not None else None,
            "active_requests": self._active_requests,
            "tool_count": len(self.tool_specs) if self.tool_specs else 0,
            "calls_last_1m": calls_1m,
            "calls_last_5m": calls_5m,
        }

    def get_pool_config_snapshot(self) -> dict | None:
        """启动期 pool 配置快照 (供 console_api GET /api/runtime/pool-config)。

        仅展示, 不修改 — 池/Reader 闸门是 Semaphore/ThreadPool, 运行时改
        需重启。sources 字段标识每个值来源 (cfg/env/default) 供控制台
        标注用。返回 None 表示网关未初始化 (极端: yaml 模式预检失败)。
        """
        pool_cfg = getattr(self, "_pool_config", None)
        if pool_cfg is None:
            return None
        # dataclass 已 frozen, 直接 dict() 拷一份; sources 也是 dict。
        return {
            "mootdx2_reader_limit": pool_cfg.mootdx2_reader_limit,
            "mootdx2_worker_threads": pool_cfg.mootdx2_worker_threads,
            "tdx_quant_worker_threads": pool_cfg.tdx_quant_worker_threads,
            "tdx_quant_strategy_instances": pool_cfg.tdx_quant_strategy_instances,
            "sources": dict(pool_cfg.sources),
        }
