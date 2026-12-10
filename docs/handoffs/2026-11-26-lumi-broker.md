# LUMI BROKER：控制台问句 → HERMES → 同花顺 LUMI

日期：2026-11-26

## 目标

在控制台加一个页面：输入问句，点发送，把问句交给本机同花顺 LUMI
（`lumi.exe`），等回答生成后取回 Markdown 原文展示，并落库保留历史。

**核心诉求是「不要占着用户的焦点窗口」。** 实测下来做不到零占用，但可以
把占用压到每次 3~5 秒（分几小段），剩下的时间焦点都在用户自己那边。

## 链路

```
LumiBrokerView.vue
  │ POST /api/lumi/ask            → 202 {job_id}
  ▼
UniHive LumiBroker（单飞队列，concurrency=1）
  │ 写 question.txt → subprocess:
  │   hermes.exe --in <repo> -t terminal --ignore-rules -z "<一句话指令>"
  ▼
HERMES agent（只做一件事：跑命令、报成败）
  │ "python -m src.unihive.lumi.driver --question-file … --answer-file …"
  ▼
lumi/driver.py（确定性驱动，十几步写死在这里）
  1. list-windows              → 记 PREV（用户前台窗口）、LUMI 窗口 id
  2. list-windows --app lumi   → minimized 就 restore；取 bounds
  3. focus-window --app lumi   → 借焦点（这一步之后 2~3 秒内要还）
  4. mouse-click --xy 窗口原点+偏移 → 新对话
  5. find --role button --name "复制 Markdown" 必须为空（否则点偏了）
  6. find --role textfield → focus <ref> --headed → type --headed <ref> --stdin
  7. find --role button --name "发送消息" → click
  8. focus-window --window-id PREV            ← 焦点还回去
  9. wait --text "复制 Markdown"（6s 一片；被遮挡就抬一下前台把流冲出来）
 10. find --role button --name "复制 Markdown" → click
 11. clipboard-get --format text
 12. focus-window --window-id PREV
  │ 写 answer.md
  ▼
broker 读 answer.md → 落库
GET /api/lumi/jobs/{id}  ← 前端 1.2s 轮询
```

**为什么 HERMES 只跑一条命令**：让模型逐步执行时，每一步之间都有一次模型
往返（≈2s），发送阶段七步下来 LUMI 要占着前台 15~20 秒。把步骤写死在
`driver.py` 之后，发送阶段 2~3 秒结束。HERMES 仍在链路上（发起 + 报错），
但不再决定每一步怎么走。

**为什么问题和回答都走文件**：中文经两跳 shell（HERMES → cmd → 驱动）很容易
被 GBK 转码。`question.txt` 进、`answer.md` 出，prompt 里只有一条命令。

## 真机验证出的硬约束

这些不是设计选择，是试出来的；改代码时别绕开：

1. **写输入框必须 LUMI 是前台窗口。** 后台调 `set-value` 返回
   `ACTION_FAILED: Post-action state does not match the requested change`，
   `type` 返回 `Target element lost focus before physical input delivery`。
   连 `focus-window` 都可能因为 Windows 前台锁直接失败（用户正在别的窗口
   打字时）—— 这时不要重试，直接报错让用户过会儿再试。
2. **「新对话」只能坐标点击。** 侧栏有三个同名按钮，无障碍树里是三胞胎，
   语义点击永远 `AMBIGUOUS_TARGET`。坐标必须用 `list-windows` 读到的窗口
   原点 + 窗口内偏移（`lumi.new_chat_offset`，默认 `[103,73]`）现算 ——
   早先写死屏幕绝对坐标 `(103,73)`，窗口从 `(0,0)` 挪到 `(223,27)` 后那一下
   点在了盖在上面的浏览器上，整次提问 70 秒后失败。
3. **`type` 必须带 `--headed`**，且打之前要 `focus <ref> --headed`。
   默认无头模式报 `POLICY_DENIED: focus fallback is denied`。
4. **提交用语义点「发送消息」**，不用 `press return`。输入框有内容后这个
   按钮才出现在树里。
5. **复制回答不需要前台。** 「复制 Markdown」是语义 Invoke，后台也能点。
   （点完窗口会被抬到前台，所以最后还要再还一次焦点。）
6. **窗口被完全盖住时回答会卡住。** Chromium 判定窗口 occluded 后节流渲染，
   实测卡了 5 分钟不动；一抬到前台 4 秒就出来。驱动会判断「前台窗口是否
   完全包住 LUMI」，是的话每 6 秒抬 0.8 秒把流冲出来（最多 4 次）。

另外：`snapshot` 有时整棵树里没有输入框（`complete: true` 也会漏），
所以定位输入框一律用 `find --role textfield`。

## 实测数据

| 指标 | 旧（模型逐步执行） | 新（确定性驱动） |
| --- | --- | --- |
| 端到端 | 27–50s | 19–27s |
| 占前台 | 15–20s（连续） | 3–5s（分 2~3 小段） |
| token | ≈6.3k 输入 + 1.0k 输出 | 一条命令，≈1k 输入 |
| 单次成本 | ≈ $0.002 | ≈ $0.0002 |

驱动本身只花约 3 秒（十几条 agent-desktop 调用，每条 0.2~0.5s）；剩下的
时间是 LUMI 自己在生成。HERMES 那一次 `-z` 往返约 5s。

## 文件

后端：

- `src/unihive/lumi/config.py` — 读 `config/lumi_broker.yaml`，缺字段回默认
- `src/unihive/lumi/driver.py` — **确定性驱动**（核心），也能单独跑：
  `python -m src.unihive.lumi.driver --question-file q.txt --answer-file a.md`
- `src/unihive/lumi/prompt.py` — 给 HERMES 的一句话指令 + 命令行拼装
- `src/unihive/lumi/hermes.py` — 子进程、UTF-8、超时、日志
- `src/unihive/lumi/store.py` — SQLite 历史（独立库，不挤 `cache.db`）
- `src/unihive/lumi/broker.py` — 单飞队列、状态机、进程内单例
- `src/unihive/utils/console_api.py` — `build_lumi_routes()` 四个端点
- `src/unihive/gateway_server/http.py` — 挂载

前端：

- `web/src/views/LumiBrokerView.vue`
- `web/src/views/lumi-broker/view.ts` — 状态文案 / 时间格式 / 错误翻译（纯函数）
- `web/src/api/lumi.ts`
- `web/src/constants/menu.ts` + `web/src/router/index.ts`

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/lumi/ask` | `{question, new_chat}` → 202 `Job`；LUMI 未开 → 503 `lumi_not_running` |
| GET | `/api/lumi/jobs/{id}` | 轮询任务；内存里只留最近 50 条 |
| GET | `/api/lumi/history?limit=20` | 落库历史 |
| GET | `/api/lumi/status` | HERMES / LUMI 探活 + 队列深度 |

只接受回环来源（403 `loopback_only`）：这个接口能驱动桌面、消耗模型额度。

## 已知边界

- **做不到零占用。** 写输入框必须前台，Windows 前台锁也不允许后台进程随便
  抢。能做的只是「借几秒、马上还」。
- **LUMI 窗口被完全盖住时回答会延迟。** 驱动会抬一下前台把流冲出来，但
  如果用户正好在打字，那一下会把按键打进 LUMI —— 介意就把
  `lumi.restore_focus` 关掉（那样会一直占着前台）。
- **超时只停客户端。** `hermes -z` 是连本机网关的 WebSocket 客户端，agent
  那一轮跑在网关进程里；kill CLI 不保证网关侧立刻停手。超时的语义是
  「页面不再等」。
- **每次提问都会新建一个 LUMI 对话**（默认）。想复用当前对话，把页面上的
  「每次新建对话」取消勾选。
- 网关重启会丢内存里未结束的任务；已落库的历史不受影响。

## 验证

- `pytest tests/test_lumi_driver.py`：15 passed（步骤顺序、焦点归还时机、
  坐标换算、新对话点偏检测、被遮挡时的冲流、CLI 行为）
- `pytest tests/test_lumi_broker.py`：18 passed（队列、超时、错误映射、
  落库字段、非回环拒绝、LUMI 未启动 503）
- 全量 `pytest tests`：2065 passed, 2 skipped
- 真机（LUMI 被 Edge 全屏盖住、焦点在 Edge）：
  端到端 19.1s，LUMI 累计占前台 3.0s；6s 后没出回答，抬了一次前台（0.6s）
  把流冲出来；回答 54 字，正确。
