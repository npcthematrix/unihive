<template>
  <el-card shadow="never" class="panel-card">
    <template #header>
      <div class="pipeline-toolbar">
        <h2 class="card-title">阻塞调用组件
          <small class="sub">容量 · 占用 · 排队 · 等待</small>
        </h2>
        <!-- B1: 排队/等待旧码各给一个色点, 但两点都是 --el-color-warning ——
             图例并排四项里第三、第四项视觉完全相同却标着两个词, 无法区分它声称
             要区分的两件事。这两者在行内本来也不是条形段而是文字, 所以图例直接
             复用行内那两套文字样式, 所见即所得。 -->
        <span class="pipeline-legend">
          <span class="legend-item"><i class="dot dot-active" />执行中</span>
          <span class="legend-item"><i class="dot" />空闲容量</span>
          <span class="legend-item" title="已进入线程池、尚未开始执行的任务数"><span class="bar-queue">+N 排队</span></span>
          <span class="legend-item" title="卡在闸门 (或 THSDK 限频锁) 外、还没进入下一层的请求数"><span class="layer-waiters">N 等待</span></span>
        </span>
      </div>
    </template>

    <p class="pipeline-scope-hint">
      仅展示进程内阻塞调用组件 (MooTDX2 / TDX 量化终端 / THSDK)；
      fuyao (HTTP) 与 omni (SQLite) 为异步 I/O, 不在此列。
    </p>

    <!-- F3: 面板内的采样时刻。页头 refreshLabel 只跟踪 /api/status, 不代表
         组件指标; 关掉自动刷新后本标签只会在切入时补采一次, 必须说清楚。 -->
    <p class="pipeline-fresh">
      {{ sampledAt ? `采样于 ${sampledLabel}` : '尚未取到组件指标' }} · {{ cadenceLabel }}
    </p>

    <!-- M2: 快采/轮询失败时条形图冻结在最后一次成功值上, 告警原先只在页头。
         面板内直接说明, 避免把冻结值当实时数据读。 -->
    <el-alert
      v-if="loadError"
      type="warning"
      title="部分组件指标拉取失败"
      :description="`${loadError}。下方失败组件保留上一次成功读取的值 (从未成功则为未采样), 不是实时数据。`"
      show-icon
      :closable="false"
      class="pipeline-stale-alert"
    />

    <div class="pipeline-list">
      <div v-for="p in pipelines" :key="p.component" class="pipeline-block" :class="{ 'is-primary': p.isPrimary, 'is-disabled': p.disabled }">
        <div class="pipeline-head">
          <span class="pipeline-name">{{ p.component }}</span>
          <!-- F5: 池空闲 ≠ 组件可用。上游状态独立于并发指标展示, 避免把
               离线/降级读成「空闲」。 -->
          <span v-if="p.state" class="pipeline-state">
            <i class="status-dot" :class="`status-${p.state}`" aria-hidden="true" />
            {{ STATUS_TEXT[p.state] ?? '未知' }}
          </span>
          <span class="pipeline-summary" :class="{ 'is-backlogged': p.backlogged }">{{ p.summary }}</span>
        </div>
        <div class="layer-list">
          <div v-for="layer in p.layers" :key="layer.label" class="layer-row">
            <span class="layer-label">{{ layer.label }}</span>
            <div class="layer-bar">
              <!-- 无障碍: 进度条本身是 div, 读屏只会读到文字; 用 meter 语义带出 占用/容量。 -->
              <div
                class="bar-track"
                role="meter"
                :aria-label="`${p.component} ${layer.label}占用`"
                aria-valuemin="0"
                :aria-valuemax="layer.capacity"
                :aria-valuenow="Math.min(layer.active, layer.capacity)"
                :aria-valuetext="`${layer.active}/${layer.capacity}`"
              >
                <div
                  class="bar-active"
                  :class="{ 'is-hot': isHotLayer(layer) }"
                  :style="{ width: `${layer.activePct}%` }"
                />
              </div>
              <!-- L1: 排队 chip 始终占位 (无排队/该层不上报排队时 visibility:hidden),
                   否则 0→N 出现/消失会把轨道挤窄, 2.5s 刷新时条长反复跳动。 -->
              <span class="bar-queue" :class="{ 'is-empty': !layer.queued }">
                +{{ layer.queued ?? 0 }} 排队
              </span>
            </div>
            <span class="layer-num" :class="{ 'is-hot': isHotLayer(layer) }">
              {{ layer.active }}/{{ layer.capacity }}
              <span v-if="layer.waiters > 0" class="layer-waiters">{{ layer.waiters }} 等待</span>
            </span>
            <!-- B2: 累计/峰原来挤在 a/c 那个 max-content 格里, 把中间的进度条
                 压短 —— 只有 MooTDX2 上报累计计数, 于是同一页两个组件的条长不一致。
                 改成独立一行后条宽只受容器决定。 -->
            <span v-if="layer.total != null || layer.peak != null || layer.waitersTotal != null" class="layer-cumul">
              累计 {{ formatCount(layer.total) }} · 峰 {{ formatCount(layer.peak) }}
              <template v-if="layer.waitersTotal != null">
                · 等待 {{ formatCount(layer.waitersTotal) }} 次
              </template>
            </span>
          </div>
        </div>
        <p v-if="p.note" class="pipeline-note" :class="{ 'is-warn': p.noteTone === 'warn' }">{{ p.note }}</p>
      </div>
    </div>
  </el-card>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import type { UpstreamMetrics, ThsdkMetrics } from '@/api/upstream-metrics'
import type { UpstreamStatus, UpstreamStatusValue } from '@/api/status'
import { FAST_POLL_INTERVAL_MS } from '@/constants/time'
import { formatHMS } from '@/utils/time'
import { buildPipelines, isHotLayer, type UpstreamKey } from './pipelineLayers'
import { STATUS_TEXT } from './upstreamTable'

/**
 * 并发面板: 每个组件按 线程池/闸门 层展示容量、占用、排队。
 * 层构造与 summary/note 规则在 pipelineLayers.ts (纯函数, 有单测)。
 */
const props = defineProps<{
  mootdx: UpstreamMetrics | null
  tdxQuant: UpstreamMetrics | null
  thsdk: ThsdkMetrics | null
  /** /api/status 的 upstreams 快照: 用来区分「已停用」与「拉取失败」。 */
  upstreams?: Record<string, UpstreamStatus>
  /** 最近一次组件指标采样时刻 (sec); 0 = 从未采样。 */
  sampledAt?: number
  /** 当前时刻 (sec, 与 sampledAt 同源时钟): 用来判断采样是否已变旧。 */
  nowSec?: number
  /** 页头「自动刷新」开关: 关闭时本标签只在切入时补采一次。 */
  autoRefresh?: boolean
  /** 三个组件指标源的失败汇总; 空串 = 全部正常。 */
  loadError?: string
}>()

/** /api/status 的上游状态; null = 状态尚未加载, 不显示徽标 (不臆造「未知」)。 */
function upstreamState(key: UpstreamKey): UpstreamStatusValue | null {
  const u = props.upstreams?.[key]
  if (!u) return null
  return u.enabled ? u.status : 'disabled'
}

const pipelines = computed(() =>
  buildPipelines({
    mootdx: props.mootdx,
    tdxQuant: props.tdxQuant,
    thsdk: props.thsdk,
    mootdxEnabled: props.upstreams?.mootdx2?.enabled,
    tdxQuantEnabled: props.upstreams?.tdx_quant?.enabled,
    thsdkEnabled: props.upstreams?.thsdk?.enabled,
  }).map((p) => ({
    ...p,
    state: p.disabled ? null : upstreamState(p.upstreamKey),
    // 有排队或有等待者 → 标题行摘要转告警色
    backlogged: p.layers.some((l) => (l.queued ?? 0) > 0 || l.waiters > 0),
  })),
)

/** L7: 累计值加千分位; null 显示占位。 */
function formatCount(n: number | null): string {
  return n == null ? '—' : n.toLocaleString('zh-CN')
}

const sampledLabel = computed(() =>
  props.sampledAt ? formatHMS(props.sampledAt * 1000) : '',
)

/** 超过 3 个快采周期没有新采样, 视为数据变旧 (后台标签页/请求挂起/连续失败)。 */
const STALE_AFTER_CYCLES = 3

/** 距上次采样已过的秒数; 变旧才返回 >0, 否则 0 (从未采样/自动刷新关闭不算变旧)。 */
const staleSec = computed(() => {
  if (!props.sampledAt || !props.nowSec || props.autoRefresh === false) return 0
  const age = props.nowSec - props.sampledAt
  return age > (FAST_POLL_INTERVAL_MS / 1000) * STALE_AFTER_CYCLES ? Math.floor(age) : 0
})

const cadenceLabel = computed(() => {
  if (props.autoRefresh === false) return '自动刷新已关闭, 数据不会自行更新'
  if (staleSec.value > 0) return `已 ${staleSec.value} 秒未更新, 下方可能不是实时数据`
  return `每 ${FAST_POLL_INTERVAL_MS / 1000} 秒快采`
})
</script>

<style scoped>
/* .panel-card 圆角 / .pipeline-toolbar / .card-title / .sub 已收敛到
   styles/main.css (全局)。 */

.pipeline-legend {
  display: inline-flex;
  flex-wrap: wrap; /* L6: 极窄屏 4 项图例不再横向溢出 */
  gap: 14px;
  row-gap: 4px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.legend-item {
  display: inline-flex;
  align-items: center;
  gap: 5px;
}

/* 空闲容量 = 进度条 track 的灰色未占用部分, 色点须与 track 一致 */
.dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--el-fill-color-light);
  border: 1px solid var(--el-border-color-lighter);
}

.dot-active {
  background: var(--el-color-primary);
  border-color: var(--el-color-primary);
}

.pipeline-stale-alert {
  margin-bottom: 12px;
}

.pipeline-list {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

/* L1: 组件块之间加分隔线, 三块不再糊成一片 */
.pipeline-block + .pipeline-block {
  padding-top: 14px;
  border-top: 1px solid var(--el-border-color-lighter);
}

.pipeline-scope-hint {
  margin: 0 2px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
  line-height: 1.6;
}

/* 采样时刻 + 采样节奏: 与 scope 提示同一层级, 但单独一行 (时间会变,
   塞进标题会造成 2.5s 一次的行内抖动)。tabular-nums 让秒数不跳宽。 */
.pipeline-fresh {
  margin: 4px 2px 12px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
  line-height: 1.6;
  font-variant-numeric: tabular-nums;
}

.pipeline-head {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 4px 10px;
  margin-bottom: 8px;
}

.pipeline-name {
  font-size: 13px;
  font-weight: 500;
  color: var(--el-text-color-regular);
}

/* M8: is-primary 绑在 .pipeline-block (模板 :17), 旧选择器 .pipeline-name.is-primary
   永不命中 → 主源强调失效。改后代选择器。 */
.pipeline-block.is-primary .pipeline-name {
  font-size: 14px;
  font-weight: 600;
  color: var(--el-text-color-primary);
}

/* 停用上游: 名字降级为次要色, 与「已停用」摘要同层级 */
.pipeline-block.is-disabled .pipeline-name {
  color: var(--el-text-color-secondary);
}

/* F5: 上游状态 (在线/降级/离线/未知) —— 与并发指标分开读, 避免「空闲」被当成健康。
   状态点复用全局 .status-dot 6 态词汇 (styles/main.css)。 */
.pipeline-state {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

/* 摘要靠右, 与名称/状态拉开层次; 有排队或等待时转告警色 (与 .layer-num.is-hot 同一语义) */
.pipeline-summary {
  margin-left: auto;
  font-size: 12px;
  font-variant-numeric: tabular-nums;
  color: var(--el-text-color-regular);
}

.pipeline-summary.is-backlogged {
  color: var(--el-color-warning-dark-2);
  font-weight: 600;
}

.layer-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

/* B2: 累计/峰独占第二行, 不再和 a/c 抢那个 max-content 列 —— 否则只有上报
   累计计数的组件 (MooTDX2) 会把条压短, 同页两个组件条长不一致。 */
.layer-row {
  display: grid;
  /* L2: 数字列定宽 —— 每行是独立 grid, max-content 会让带「N 等待」的行条更短 */
  grid-template-columns: 108px minmax(0, 1fr) 128px;
  grid-template-areas:
    'label bar num'
    '.     cumul cumul';
  align-items: center;
  column-gap: 12px;
  row-gap: 2px;
}

.layer-label {
  grid-area: label;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.layer-bar {
  grid-area: bar;
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.bar-track {
  flex: 1;
  height: 10px;
  border-radius: 5px;
  background: var(--el-fill-color-light);
  overflow: hidden;
}

.bar-active {
  height: 100%;
  border-radius: 5px;
  background: var(--el-color-primary);
  transition: width 0.3s ease;
}

/* L2: 接近满载或有排队 → 条转告警色, 饱和度不再只能靠长度分辨 */
.bar-active.is-hot {
  background: var(--el-color-warning);
}

.bar-queue {
  /* L1: 固定槽位 —— 排队 chip 出现/消失不能改变轨道宽度, 否则每次快采
     (2.5s) 都可能让同一层的条长跳一下。 */
  flex: none;
  box-sizing: border-box;
  min-width: 64px;
  padding: 0 6px;
  border-radius: 999px;
  /* L4: 琥珀底 + 深棕字。白字压琥珀仅 ~2.2:1, 与 cfg-subtab-count.is-attention
     同款处理; 两套主题下这组前景/背景的对比度都稳定。 */
  background: var(--el-color-warning);
  color: #3a2a00;
  font-size: 11px;
  font-weight: 600;
  line-height: 1.6;
  text-align: center;
  white-space: nowrap;
}

/* 图例里的 "+N 排队" 只是样式示例, 不需要行内那个固定槽位 */
.pipeline-legend .bar-queue {
  min-width: 0;
}

/* 无排队时保留宽度但不显示 (visibility 同时移出无障碍树, 不会读出 +0) */
.bar-queue.is-empty {
  visibility: hidden;
}

.layer-num {
  grid-area: num;
  font-size: 12px;
  text-align: right;
  font-variant-numeric: tabular-nums;
  color: var(--el-text-color-regular);
}

/* 与进度条 is-hot 共用 isHotLayer: 只有接近满载/有排队才变色, 不再 active>0 就加粗 */
.layer-num.is-hot {
  color: var(--el-color-warning-dark-2);
  font-weight: 600;
}

/* L4: 等待数同样用胶囊 (琥珀底 + 深棕字), 不再靠低对比度的琥珀文字 */
.layer-waiters {
  display: inline-block;
  margin-left: 4px;
  padding: 0 6px;
  border-radius: 999px;
  background: var(--el-color-warning);
  color: #3a2a00;
  font-size: 11px;
  font-weight: 600;
  line-height: 1.6;
  white-space: nowrap;
}

.layer-cumul {
  grid-area: cumul;
  text-align: right;
  /* M5/L4: secondary (~2.9:1) 仍不足, 正文级信息提到 regular */
  font-size: 12px;
  font-weight: 400;
  color: var(--el-text-color-regular);
}

/* M4: 默认中性灰 (说明性文字); 只有真异常 (is-warn) 才用告警色 */
.pipeline-note {
  margin: 8px 2px 0;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

/* 琥珀色文字在白底仅 ~2.4:1, 不达 AA: 文字保持正文色, 告警由左侧色条承担 */
.pipeline-note.is-warn {
  padding-left: 8px;
  border-left: 3px solid var(--el-color-warning);
  color: var(--el-text-color-regular);
}

/* L4: 窄屏只把进度条与累计换行, 标签和数字仍同一行 (每层 3 行 → 3 行内紧凑) */
/* 断点按窗口宽度算、没扣侧边栏, 面板实际可用宽度更窄, 故从 700px 提到 900px */
@media (max-width: 900px) {
  .layer-row {
    grid-template-columns: minmax(0, 1fr) auto;
    grid-template-areas:
      'label num'
      'bar   bar'
      'cumul cumul';
    row-gap: 4px;
  }

  .layer-cumul {
    text-align: left;
  }
}
</style>
