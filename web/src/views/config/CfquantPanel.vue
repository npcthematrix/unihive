<template>
  <div class="cfq-panel">
    <div v-if="writeBlocked" class="cfg-banner cfg-banner-warn">
      <span class="cfg-info-icon" aria-hidden="true">i</span>
      <span>
        网关以 <code>UNIHIVE_CONFIG_SOURCE=yaml</code> 逃生模式启动, 目录只读;
        发布入口需以默认 (config.db) 模式重启网关恢复。
      </span>
    </div>

    <div v-if="loadError" class="cfg-banner cfg-banner-warn">
      <span class="cfg-info-icon" aria-hidden="true">i</span>
      <span>目录加载失败: {{ loadError }}</span>
      <el-button size="small" @click="load">重试</el-button>
    </div>

    <div v-if="upstreamWarning" class="cfg-banner cfg-banner-warn">
      <span class="cfg-info-icon" aria-hidden="true">i</span>
      <span>{{ upstreamWarning }}</span>
    </div>

    <div class="cfq-toolbar">
      <div class="cfq-toolbar-left">
        <CfgSearchInput
          v-model="search"
          placeholder="按工具名 / 路径 / 分组 / 描述 / 参数名筛选…"
          aria-label="筛选 CFQuant API"
        />
        <el-select
          v-model="groupFilter"
          size="small"
          class="cfq-group-filter"
          placeholder="全部分组"
          aria-label="按分组筛选"
        >
          <el-option label="全部分组" value="" />
          <el-option v-for="g in groups" :key="g" :label="g" :value="g" />
        </el-select>
        <div class="cfq-toggles">
          <el-checkbox v-model="onlyUsable" size="small">仅可用</el-checkbox>
          <el-checkbox v-model="onlyUnpublished" size="small">仅未发布</el-checkbox>
        </div>
        <div class="cfq-stats">
          <span class="cfq-progress">
            可用 <b>{{ usableCount }}</b> / {{ entries.length }} · 已发布
            <b>{{ publishedCount }}</b>
          </span>
          <el-tooltip v-if="keyScopeText" :content="keyScopeHint" placement="top">
            <el-tag size="small" effect="plain" type="info">{{ keyScopeText }}</el-tag>
          </el-tooltip>
        </div>
      </div>
      <div class="cfq-actions">
        <el-button size="small" :disabled="!selected.size || busy" @click="clearSelection">清空</el-button>
        <el-button
          size="small"
          type="primary"
          :loading="publishing"
          :disabled="!publishReady"
          @click="publishSelected"
        >发布选中 ({{ publishableSelected.length }})</el-button>
        <el-button size="small" :loading="loading" :disabled="busy" @click="load">刷新</el-button>
      </div>
    </div>

    <div class="cfq-note">
      目录收录 CFQuant 文档中的全部 HTTP 接口; 标注「需 trade 权限 / 需管理员 Key /
      需某类账户」的行在当前 Key 或绑定下不可发布 —— 受限 Key 的授权范围由 CFQuant
      服务端决定, 网关不能绕过。发布后接口写入 <code>config.db</code> 并即时注册到
      <code>/mcp</code>; 「下架」只把工具标记为 hidden, 可随时重新发布。账号选择器由
      上游配置注入, 不作为工具参数暴露。
    </div>

    <el-table
      :data="filtered"
      :empty-text="emptyText"
      class="cfq-table"
      row-key="id"
      v-loading="loading && !catalog"
    >
      <el-table-column width="40" align="center">
        <template #header>
          <el-checkbox
            :model-value="allVisibleSelected"
            :indeterminate="partiallySelected"
            :disabled="!editable || !selectable.length"
            aria-label="全选当前可见的可发布接口"
            @change="toggleAllVisible"
          />
        </template>
        <template #default="{ row }">
          <el-checkbox
            :model-value="selected.has(row.id)"
            :disabled="!editable || row.published || !row.publishable"
            :aria-label="`选择 ${row.tool_name}`"
            @change="toggle(row.id)"
          />
        </template>
      </el-table-column>
      <el-table-column label="工具" width="240">
        <template #default="{ row }">
          <div class="cfq-tool">
            <div class="cfq-tool-main">
              <span class="cfq-name" :title="row.tool_name">{{ row.tool_name }}</span>
              <el-tag v-if="row.dangerous" size="small" type="danger" effect="plain">危险</el-tag>
            </div>
            <div class="cfq-tool-sub">
              <span class="cfq-method" :class="row.method.toLowerCase()">{{ row.method }}</span>
              <code class="cfq-path" :title="row.path">{{ row.path }}</code>
              <el-tag size="small" effect="plain" round class="cfq-group">{{ row.group }}</el-tag>
            </div>
          </div>
        </template>
      </el-table-column>
      <el-table-column label="描述" min-width="150" show-overflow-tooltip>
        <template #default="{ row }">
          <span class="cfq-desc">{{ row.description || '-' }}</span>
        </template>
      </el-table-column>
      <el-table-column label="参数" min-width="110">
        <template #default="{ row }">
          <div class="cfq-params">
            <el-tag
              v-if="row.payload_passthrough"
              size="small"
              effect="plain"
              type="info"
              class="cfq-payload"
              title="请求体按 CFQuant 原始结构透传, 不在工具参数里逐个声明"
            >body 透传</el-tag>
            <template v-else>
              <span
                v-for="(p, idx) in paramCells(row)"
                :key="idx"
                class="cfq-param"
                :class="{ required: p.required }"
              >{{ p.required ? '*' : '·' }}{{ p.name }}</span>
              <span v-if="!row.params.length" class="cfq-muted">-</span>
            </template>
            <el-tag v-if="row.account_scoped" size="small" effect="plain" class="cfq-account">账号</el-tag>
          </div>
        </template>
      </el-table-column>
      <el-table-column label="状态" width="130">
        <template #default="{ row }">
          <el-tooltip
            v-if="!row.published && !row.publishable"
            :content="blockedHint(row)"
            placement="top"
          >
            <el-tag size="small" type="info" effect="plain" class="cfq-blocked">
              {{ blockedText(row) }}
            </el-tag>
          </el-tooltip>
          <el-tag
            v-else
            size="small"
            :type="badgeType(row)"
            effect="plain"
            :title="statusHint(row)"
          >{{ badgeFor(row).text }}</el-tag>
        </template>
      </el-table-column>
      <el-table-column label="操作" width="84" align="center">
        <template #default="{ row }">
          <el-button
            v-if="row.published"
            size="small"
            text
            :loading="busyId === row.id"
            :disabled="!editable || (busy && busyId !== row.id)"
            @click="unpublish(row)"
          >下架</el-button>
          <span v-else-if="!row.publishable" class="cfq-na">—</span>
          <el-button
            v-else
            size="small"
            text
            type="primary"
            :loading="busyId === row.id"
            :disabled="!editable || (busy && busyId !== row.id)"
            @click="publishOne(row)"
          >{{ badgeFor(row).kind === 'hidden' ? '重新发布' : '发布' }}</el-button>
        </template>
      </el-table-column>
    </el-table>

    <div
      v-if="search.trim() || onlyUnpublished || onlyUsable || groupFilter"
      class="cfg-filter-count"
    >
      显示 {{ filtered.length }} / {{ entries.length }}
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  getCfquantCatalog,
  publishCfquantTools,
  type CfquantCatalogEntry,
  type CfquantCatalogResponse,
} from '@/api/cfquant'
import { updateToolEntity } from '@/api/config'
import { errorMessage } from '@/api/client'
import { describeEntityEditError } from './entityErrors'
import {
  allSelected,
  badgeFor,
  blockedHint,
  blockedText,
  canPublish,
  dangerousNames,
  filterEntries,
  groupOptions,
  hasDangerousSelection,
  paramCells,
  publishableSelection,
  skippedText,
  toggleAll,
  toggleId,
} from './cfquant'
import CfgSearchInput from './CfgSearchInput.vue'

interface Props {
  /** 该 tab 是否激活 (激活时才拉目录, 避免进入配置页即自发请求)。 */
  active?: boolean
  /** db 实体模式才允许发布/下架。 */
  editable?: boolean
  /** 确定处于 yaml 逃生模式 — 给只读横幅。 */
  writeBlocked?: boolean
}

const props = withDefaults(defineProps<Props>(), {
  active: false,
  editable: false,
  writeBlocked: false,
})
const emit = defineEmits<{ changed: [{ revision: number }] }>()

const catalog = ref<CfquantCatalogResponse | null>(null)
const loading = ref(false)
const loadError = ref('')
const search = ref('')
const onlyUnpublished = ref(false)
const onlyUsable = ref(false)
const groupFilter = ref('')
const selected = ref(new Set<string>())
/** 批量发布进行中 (顶部按钮的 loading 只属于它)。 */
const publishing = ref(false)
/** 行级操作进行中的行 id (发布/下架共用)。 */
const busyId = ref('')
/** 确认弹窗打开中 —— 与 publishing/busyId 分开, 才能在 await 之前就互斥。 */
const confirming = ref(false)

const busy = computed(
  () => publishing.value || confirming.value || !!busyId.value,
)
const entries = computed<CfquantCatalogEntry[]>(() => catalog.value?.entries || [])
const groups = computed(() => groupOptions(entries.value))
const filtered = computed(() =>
  filterEntries(entries.value, search.value, {
    onlyUnpublished: onlyUnpublished.value,
    onlyUsable: onlyUsable.value,
    group: groupFilter.value,
  }),
)
/** 可勾选的行: 已发布或当前不可发布的行勾了也只能空操作, 直接不给勾。 */
const selectable = computed(() =>
  filtered.value.filter((entry) => !entry.published && entry.publishable),
)
const publishableSelected = computed(() =>
  publishableSelection(entries.value, selected.value),
)
const publishedCount = computed(
  () => entries.value.filter((entry) => entry.published).length,
)
const usableCount = computed(
  () => entries.value.filter((entry) => entry.publishable).length,
)
const keyScopeText = computed(() => {
  const up = catalog.value?.upstream
  if (!up || up.scoped_access !== true) return ''
  const perms = up.permissions
  if (!perms || !perms.length) return '受限 Key'
  return `Key: ${perms.join('+')}`
})
const keyScopeHint = computed(() => {
  const up = catalog.value?.upstream
  if (!up) return ''
  const perms = up.permissions?.join('、') || '无'
  return (
    `当前 API Key 是受限 Key, 权限: ${perms}。` +
    '权限范围由 CFQuant 服务端按精确白名单判定, 越界调用会返回 403; ' +
    '需要更多接口时请到 CFQuant「系统设置 → API Key」调整后重启网关。'
  )
})
const allVisibleSelected = computed(() =>
  allSelected(selectable.value, selected.value),
)
/** 表头复选框的半选态: 当前可见项里有勾选但没全选。 */
const partiallySelected = computed(
  () =>
    !allVisibleSelected.value &&
    selectable.value.some((entry) => selected.value.has(entry.id)),
)
const publishReady = computed(() =>
  canPublish({
    editable: props.editable,
    writeBlocked: props.writeBlocked,
    publishableCount: publishableSelected.value.length,
    busy: busy.value,
  }),
)
const emptyText = computed(() => {
  if (loading.value) return '加载中…'
  if (loadError.value) return '目录加载失败'
  if (search.value.trim()) return '没有匹配的接口'
  if (onlyUsable.value && onlyUnpublished.value) return '没有可发布且未发布的接口'
  if (onlyUsable.value) return '当前 Key 与账户绑定下没有可发布的接口'
  if (onlyUnpublished.value) return '没有未发布的接口'
  if (groupFilter.value) return `「${groupFilter.value}」分组下没有接口`
  return '目录为空'
})
const upstreamWarning = computed(() => {
  const up = catalog.value?.upstream
  if (!up) return ''
  if (!up.enabled) {
    return 'CFQuant 上游当前已禁用: 发布只会写入配置库, 不会注册到 /mcp; 启用上游后自动补发。'
  }
  if (!up.connected) {
    return 'CFQuant 上游已启用但未连接: 发布仍会落库, 调用会失败; 请检查 127.0.0.1:8765 与上游配置。'
  }
  if (!up.account_bound) {
    return '账号未绑定: 账户/行情/交易类工具会返回「账号绑定未配置」; 请在「上游」页编辑 cfquant 的 account_id / account_type / bridge_id。'
  }
  return ''
})

function badgeType(row: CfquantCatalogEntry): 'success' | 'info' | 'warning' | 'primary' {
  const kind = badgeFor(row).kind
  if (kind === 'published') return 'success'
  if (kind === 'hidden') return 'warning'
  if (kind === 'configured') return 'primary'
  return 'info'
}

function statusHint(row: CfquantCatalogEntry): string {
  const kind = badgeFor(row).kind
  if (kind === 'published') return '已注册到 /mcp, 调用方可见'
  if (kind === 'hidden') return '已下架: 实体仍在配置库, 但 /mcp 上不可见'
  if (kind === 'configured') return '实体在配置库, 但当前未注册 (上游禁用或缺环境变量)'
  return '尚未写入配置库'
}

async function load(): Promise<void> {
  loading.value = true
  loadError.value = ''
  try {
    const data = await getCfquantCatalog()
    catalog.value = data
    // 目录变了: 丢掉已消失、已发布、当前不可发布的 id, 避免选中集残留空操作目标。
    const byId = new Map(data.entries.map((entry) => [entry.id, entry]))
    selected.value = new Set(
      [...selected.value].filter((id) => {
        const entry = byId.get(id)
        return entry !== undefined && !entry.published && entry.publishable
      }),
    )
  } catch (e) {
    loadError.value = errorMessage(e, 'CFQuant 目录加载失败')
  } finally {
    loading.value = false
  }
}

// 每次激活都重拉: 上游配置 (账号绑定/启用态) 可能在别的 tab 刚被改过,
// 只在首次加载会让横幅一直停在旧状态。
watch(
  () => props.active,
  (active) => {
    if (active && !loading.value) void load()
  },
  { immediate: true },
)

function toggle(id: string): void {
  selected.value = toggleId(selected.value, id)
}

function toggleAllVisible(): void {
  selected.value = toggleAll(selectable.value, selected.value)
}

function clearSelection(): void {
  selected.value = new Set()
}

function reportError(e: unknown, fallback: string): void {
  const info = describeEntityEditError(e)
  if (info.kind === 'revision_conflict') {
    ElMessage.warning('配置已被其他会话修改, 已刷新目录, 请复核后重试')
    void load()
    return
  }
  if (info.kind === 'lint_rejected') {
    const detail = info.issues
      .map((issue) => `${issue.code}: ${issue.message}`)
      .join('\n')
    void ElMessageBox.alert(detail || info.message, '发布被 lint 拒绝', {
      type: 'error',
    })
    return
  }
  if (info.kind === 'store_unavailable') {
    ElMessage.error('配置库不可用 (yaml 逃生模式), 无法发布')
    return
  }
  ElMessage.error(info.message || fallback)
}

async function doPublish(ids: string[], confirmDangerous: boolean): Promise<void> {
  const result = await publishCfquantTools(ids, {
    confirmDangerous,
    revision: catalog.value?.revision,
  })
  if (result.skipped.length) {
    const reasons = result.skipped
      .map((item) => `${item.name}: ${skippedText(item.reason)}`)
      .join('; ')
    const head = result.published.length
      ? `已发布 ${result.published.length} 个, ${result.skipped.length} 个未上架`
      : `已写入配置, 但 ${result.skipped.length} 个未上架`
    ElMessage.warning(`${head}: ${reasons}`)
  } else if (result.published.length) {
    ElMessage.success(`已发布 ${result.published.length} 个工具`)
  } else {
    ElMessage.info('没有需要变更的工具')
  }
  emit('changed', { revision: result.revision })
  await load()
}

async function confirmDangerousIfNeeded(ids: string[]): Promise<boolean> {
  if (!hasDangerousSelection(entries.value, new Set(ids))) return true
  const names = dangerousNames(entries.value, new Set(ids)).join('、')
  try {
    await ElMessageBox.confirm(
      `选中的危险工具会暴露真实交易能力: ${names}。确认发布?`,
      '发布危险工具',
      { type: 'warning', confirmButtonText: '确认发布', cancelButtonText: '取消' },
    )
    return true
  } catch {
    return false
  }
}

async function publishSelected(): Promise<void> {
  const rows = publishableSelected.value
  if (!rows.length || busy.value) return
  const ids = rows.map((row) => row.id)
  // 先置 confirming 再 await 弹窗: 否则双击会开出两个确认框,
  // 两个请求带同一 revision 出去, 后到的必然 revision_conflict。
  confirming.value = true
  try {
    if (!(await confirmDangerousIfNeeded(ids))) return
  } finally {
    confirming.value = false
  }
  publishing.value = true
  try {
    await doPublish(ids, hasDangerousSelection(entries.value, new Set(ids)))
  } catch (e) {
    reportError(e, '发布失败')
  } finally {
    publishing.value = false
  }
}

async function publishOne(row: CfquantCatalogEntry): Promise<void> {
  if (busy.value) return
  confirming.value = true
  try {
    if (!(await confirmDangerousIfNeeded([row.id]))) return
  } finally {
    confirming.value = false
  }
  busyId.value = row.id
  try {
    await doPublish([row.id], row.dangerous)
  } catch (e) {
    reportError(e, '发布失败')
  } finally {
    busyId.value = ''
  }
}

async function unpublish(row: CfquantCatalogEntry): Promise<void> {
  if (busy.value) return
  confirming.value = true
  try {
    await ElMessageBox.confirm(
      `下架后 ${row.tool_name} 会立即从 /mcp 移除, 调用方将收到 unknown tool。可随时重新发布。`,
      '下架工具',
      { type: 'warning', confirmButtonText: '确认下架', cancelButtonText: '取消' },
    )
  } catch {
    return
  } finally {
    confirming.value = false
  }
  busyId.value = row.id
  try {
    const result = await updateToolEntity(
      row.tool_name,
      { publish_mode: 'hidden' },
      { revision: catalog.value?.revision },
    )
    ElMessage.success(`${row.tool_name} 已下架`)
    emit('changed', { revision: result.revision })
    await load()
  } catch (e) {
    reportError(e, '下架失败')
  } finally {
    busyId.value = ''
  }
}
</script>

<style scoped>
.cfq-panel {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.cfq-toolbar {
  display: flex;
  flex-wrap: wrap;
  gap: 10px 12px;
  align-items: center;
  justify-content: space-between;
}
.cfq-toolbar-left {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
  flex: 1 1 320px;
  min-width: 0;
}
.cfq-toolbar-left :deep(.cfg-search-wrap) {
  flex: 1 1 240px;
  max-width: 360px;
}
/* 两个筛选开关与统计信息各自成组: 窄屏换行时不会被拆到两行 */
.cfq-toggles,
.cfq-stats {
  display: flex;
  align-items: center;
  gap: 8px;
  flex: none;
}
.cfq-group-filter {
  width: 118px;
  flex: none;
}
.cfq-progress {
  font-size: 12px;
  color: var(--cfg-text-secondary, #64748b);
  white-space: nowrap;
}
.cfq-progress b {
  color: var(--el-color-primary);
  font-variant-numeric: tabular-nums;
}
.cfq-actions {
  display: flex;
  gap: 8px;
  align-items: center;
  flex: none;
}
.cfq-note {
  font-size: 0.78rem;
  line-height: 1.6;
  color: var(--cfg-text-secondary, #64748b);
  padding: 8px 12px;
  background: var(--cfg-bg-soft);
  border: 1px solid var(--cfg-border);
  border-radius: 6px;
}
/* 工具名 + 接口挤在同一格的两行: 列宽从 190+240 降到 200,
   1024 视口下才放得下「状态 / 操作」两列。 */
.cfq-tool {
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
}
.cfq-tool-main,
.cfq-tool-sub {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}
.cfq-name {
  font-family: 'Space Grotesk', ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 13px;
  font-weight: 600;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  flex: 0 1 auto;
  min-width: 0;
}
.cfq-group {
  flex: none;
  height: 18px;
  padding: 0 6px;
  font-size: 10px;
}
.cfq-method {
  flex: none;
  font-size: 11px;
  font-weight: 700;
  color: #2563eb;
}
.cfq-method.post {
  color: #b45309;
}
.cfq-path {
  font-size: 11px;
  color: var(--cfg-text-secondary, #475569);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  flex: 1 1 auto;
  min-width: 0;
}
.cfq-desc {
  font-size: 12px;
  color: inherit;
}
.cfq-params {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 2px 6px;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 11px;
}
.cfq-param {
  color: var(--text-secondary, #64748b);
}
/* Element Plus danger-dark-2: 比 base danger 更适合小字正文 */
.cfq-param.required {
  color: var(--el-color-danger-dark-2, #c45656);
}
.cfq-muted {
  color: var(--cfg-text-secondary, #94a3b8);
}
.cfq-account {
  flex: none;
}
/* body 透传: 没有具体参数可列, 用一个中性的 chip 代替假的 ·payload */
.cfq-payload {
  flex: none;
  height: 18px;
  padding: 0 6px;
  font-size: 10px;
}
/* 不可发布行没有可执行动作, 用 — 代替灰掉的按钮, 避免死按钮 */
.cfq-na {
  color: var(--cfg-text-secondary, #c0c4cc);
}
/* 不可发布原因: 虚线边框, 与实线的「未发布」区分开 */
.cfq-blocked {
  border-style: dashed;
}
</style>
