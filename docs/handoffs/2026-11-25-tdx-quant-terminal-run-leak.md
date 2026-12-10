# tdx_quant 上游交互审视 · 终端「TQ 策略管理」记录泄漏

> 范围：`TdxQuantClient` → `TdxQuantInstancePool` → `tdx_quant_worker` → `tqcenter` → `TPythClient.dll` → `TdxW.exe:17709`
> 审视日期：2026-11-25
> 触发现象：量化终端「TQ 策略管理」里出现 `unihive_gateway_1.py`、`unihive_gateway_1.py-1` … `-7`，全部「运行」、各 1 次数据调用、间隔约 63 秒；而 OS 侧只有 2 个 `spawn_main` 子进程。

---

## 1. 结论先行

- 终端里那几十行**不是进程**，是 TQ 的 *run 记录*：一次 `dll.InitConnect` 一行，只有对应 `run_id` 的 `dll.CloseConnect` 才能删除。
- 泄漏源是**健康探针本身**：旧探针 `get_user_sector` 在 tqcenter 内部异常时会 `_reInitialize()`（把 `_initialized` 置 False）并吞掉异常返回 `[]`；下一次任何 TQ 调用都会在 `_auto_initialize()` 里静默 `InitConnect` —— 新 `run_id`、新终端记录，旧 `run_id` 永远不会被 `CloseConnect`。探针每 60s 一次 = 每分钟一条，与截图的 ~63s 间距完全吻合。
- 已修复：探针换成 `get_sector_list`（实测稳定），并在父进程侧对每次连接/每次回包做 `run_id` 审计，任何"背着父进程重连"都会留下 WARNING。
- 历史遗留行**无法由代码清理**：实测对过期 `run_id` 调 `CloseConnect` 返回 `None` 且后续调用报「与通达信客户端建立连接失败」。只能由用户在终端 UI 里手工删除。

## 2. 实测依据（2026-11-25，本机）

| 观测 | 结果 |
| --- | --- |
| `run_id` 分配粒度 | 按策略路径，不按连接。同一 `.py` 重连复用原号（44 → 44）；换路径给新号（45 → 47） |
| `CloseConnect` 返回值 | `None`（不是 JSON 指针），调用成功与否只能看后续调用是否正常 |
| `get_user_sector` 失败行为 | `ret_len=0 exc=None`，`_initialized` True→False，`run_id` 不变；**下一次调用**静默重连，`run_id` 53→55/56→57 |
| `get_sector_list` | 587 字节正常返回，`_initialized` 保持 True，`run_id` 不变 → 安全探针 |
| `py_strategy.cfg` / `poolinfo.ini` | 无 unihive 条目 → 终端记录不落这两个文件，无法离线改写 |

## 3. 一并修掉的可用性问题（同一次审视，用户确认 F1–F6）

| # | 问题 | 处理 |
| --- | --- | --- |
| F1 | `call_limit` 闸门饱和被当成故障，第三个请求立刻熔断整个上游 | 闸门满只做背压：`_GATE_WAIT_SEC` 0.05 → 0.5s 排队窗口，等不到抛 `_TdxQuantDraining` 快速失败，**不** `_trip_unavailable` |
| F2 | `CancelledError` 走 `finally` 立刻释放槽位，DLL 还在跑 → `call_limit` 失真 | 取消与超时共用延迟释放：`add_done_callback` + `call_soon_threadsafe`，线程真返回才还槽位 |
| F3 | `per_upstream_timeout=10` 与客户端预算 (`call_timeout+2`) 相等，路由先取消，客户端自己的失败记账/重生从不执行 | 路由取 `max(config, upstream.call_budget_sec)`，客户端永远先超时 |
| F4 | sticky（公式/交易）与行情抢 0 号实例，行情占住时公式直接 busy | 非 sticky 从 1 号开始扫，0 号留给 sticky；sticky 等 3s 而不是 50ms 就报错 |
| F5 | 子进程 EOF / BrokenPipe 未归类为链路故障 | `classify_exception` 归入 `UPSTREAM_UNAVAILABLE`，计入失败与重生 |
| F6 | 探针在闸门满时也会被拒，健康检查形同虚设 | `probe=True` 绕过闸门（池模式下） |

**未做**：F7 —— 57 个 tdx_quant 原生工具没有 fallback 源（只有 8 个被 proxy 覆盖的工具能落 mootdx2）。需要产品决策。

## 4. 现在的可观测性

`GET /api/upstreams/tdx_quant/metrics` → `strategy_pool.instances[].run_id`，配合 `logs/gateway.log` 里三类 WARNING：

```
tdx_quant instance 0 connected (run_id=2, pid=34620)
tdx_quant instance 0 disconnected (run_id=2, CloseConnect acked)
tdx_quant instance 0 re-registered behind our back (run_id 2 -> 44): ...
tdx_quant instance 0 did not close in 5.0s; killing (run_id=2 may stay registered ...)
```

排查口径：`grep "tdx_quant instance" logs/gateway.log`，每次 `connected` 必须有配对的 `disconnected`；出现 `re-registered` 或 `did not close` 就是又有终端行要清理。

> 注意：`pytest` 也写同一份 `logs/gateway.log`（logger 名带 `src.` 前缀），看到 `src.unihive.api.tdx_quant_instance_pool` 的审计行是测试产物，不是网关行为。

## 5. 运维提醒

- 历史遗留的 `unihive_gateway_1.py-N` 只能在 TQ 终端「策略管理」里删除；删除后重启网关，新记录从 1 条重新开始。
- 停网关请走 `scripts/stop_gateway.ps1`（先 `POST /api/gateway/shutdown` 优雅关停），`taskkill` 会跳过 `atexit`，`CloseConnect` 发不出去，每次强杀多两条僵尸记录。
- `logs/tdx_quant_instances/unihive_gateway_2.py`、`_3.py` 是历史残留策略文件（`strategy_instances` 曾为 4），无害；不要删正在使用的 `_0.py` / `_1.py`。
