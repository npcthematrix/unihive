<template>
  <div class="md-content" v-html="html" />
</template>

<script setup lang="ts">
import { computed } from 'vue'
import DOMPurify from 'dompurify'
import { marked } from 'marked'
import { wrapTables } from '@/views/lumi-broker/view'

/**
 * 通用 Markdown 展示组件。
 *
 * 来源文本可能带内联 HTML (如 LUMI 的回答), 所以先 marked 渲染, 再用
 * DOMPurify 清洗, 最后给表格套横向滚动容器。
 */
interface Props {
  source: string
}

const props = defineProps<Props>()

marked.setOptions({ gfm: true, breaks: true })

const html = computed(() => {
  const raw = props.source ?? ''
  if (!raw) return ''
  return wrapTables(DOMPurify.sanitize(marked.parse(raw) as string))
})
</script>

<style scoped>
.md-content {
  font-size: 13.5px;
  line-height: 1.75;
  color: var(--cfg-text-primary, #0f172a);
  overflow-wrap: anywhere;
}
.md-content :deep(> :first-child) {
  margin-top: 0;
}
.md-content :deep(> :last-child) {
  margin-bottom: 0;
}
.md-content :deep(h1),
.md-content :deep(h2),
.md-content :deep(h3),
.md-content :deep(h4) {
  margin: 16px 0 8px;
  font-size: 15px;
  font-weight: 600;
}
.md-content :deep(p) {
  margin: 8px 0;
}
.md-content :deep(ul),
.md-content :deep(ol) {
  margin: 8px 0;
  padding-left: 22px;
}
.md-content :deep(blockquote) {
  margin: 8px 0;
  padding: 2px 12px;
  border-left: 3px solid var(--cfg-border, #e2e8f0);
  color: var(--cfg-text-secondary, #64748b);
}
.md-content :deep(hr) {
  margin: 14px 0;
  border: none;
  border-top: 1px solid var(--cfg-border, #e2e8f0);
}
/* 宽表: 表格按内容撑开, 超出就横向滚, 不把单元格压成竖排单字。 */
.md-content :deep(.lb-table-wrap) {
  overflow-x: auto;
  margin: 10px 0;
}
.md-content :deep(.lb-table-wrap > table) {
  margin: 0;
  width: max-content;
  min-width: 100%;
}
.md-content :deep(table) {
  border-collapse: collapse;
  font-size: 12.5px;
}
.md-content :deep(th),
.md-content :deep(td) {
  border: 1px solid var(--cfg-border, #e2e8f0);
  padding: 6px 8px;
  text-align: left;
}
.md-content :deep(th) {
  background: var(--cfg-bg-soft, #f8fafc);
}
.md-content :deep(pre) {
  overflow-x: auto;
  padding: 10px 12px;
  border-radius: 6px;
  background: var(--cfg-bg-soft, #f1f5f9);
}
.md-content :deep(code) {
  padding: 1px 4px;
  border-radius: 3px;
  background: var(--cfg-bg-soft, #f1f5f9);
  font-size: 12px;
}
.md-content :deep(pre code) {
  padding: 0;
  background: none;
}
.md-content :deep(a) {
  color: var(--el-color-primary);
}
</style>
