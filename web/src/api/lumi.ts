/**
 * LUMI BROKER → 后端 /api/lumi/*。
 *
 * 一次提问是异步任务: POST 只返回 job id (202), 页面轮询 job 直到
 * done/error/timeout。不能同步等 —— 真实链路 20~90s, 远超 axios 的
 * 15s 全局超时。
 */
import { http } from './client'

export type LumiJobStatus = 'queued' | 'running' | 'done' | 'error' | 'timeout'

export interface LumiJob {
  id: string
  question: string
  new_chat: boolean
  status: LumiJobStatus
  answer: string
  error: string
  created_at: number
  started_at: number
  finished_at: number
  elapsed_ms: number
  /** 排队位置, 1 表示下一个; 非 queued 状态为 0。 */
  queue_position: number
}

export interface LumiHistoryItem {
  id: string
  question: string
  answer_md: string
  status: string
  error: string
  new_chat: boolean
  elapsed_ms: number
  created_at: number
}

export interface LumiStatus {
  enabled: boolean
  hermes: { ok: boolean; version: string; error?: string }
  lumi: { running: boolean; minimized: boolean; title: string; error?: string }
  queued: number
  running: number
}

export async function askLumi(question: string, newChat: boolean): Promise<LumiJob> {
  const { data } = await http.post<LumiJob>('/api/lumi/ask', {
    question,
    new_chat: newChat,
  })
  return data
}

export async function getLumiJob(jobId: string): Promise<LumiJob> {
  const { data } = await http.get<LumiJob>(`/api/lumi/jobs/${jobId}`)
  return data
}

export async function getLumiHistory(limit = 20): Promise<LumiHistoryItem[]> {
  const { data } = await http.get<{ items: LumiHistoryItem[] }>('/api/lumi/history', {
    params: { limit },
  })
  return data.items
}

export async function getLumiStatus(): Promise<LumiStatus> {
  const { data } = await http.get<LumiStatus>('/api/lumi/status')
  return data
}
