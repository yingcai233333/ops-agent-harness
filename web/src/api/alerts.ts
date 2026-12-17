import { requestJson, writeJson } from './workflow'

export interface AlertSummary {
  id: string
  cluster: string
  service: string
  role: string
  triggered_at: string
  status: string
  severity: string
  attempts: number
  monitor_state: string
  conversation_id: string | null
  closed_at: string | null
  closed_by: string
  notification: string
}

export interface ActionRecord {
  id: string
  kind: 'action'
  actor: string
  decision: string
  action: string
  acted_at: string
}

export interface RecoveryRecord {
  id: string
  kind: 'recovery'
  actor: string
  start_at: string
  end_at: string
  passed: boolean
  state: string
  samples: number
  peak: number | null
  threshold: number
  evidence_id: string | null
}

interface Check {
  state: string
  summary?: string
  evidence_id?: string
  sample?: { message: string; ts: string; evidence_id: string }
}

export interface AlertDetail extends AlertSummary {
  question: string
  report: { checks?: Record<string, Check>; reason?: string; evidence_source?: string }
  action: ActionRecord | null
  recovery: RecoveryRecord | null
  history: (ActionRecord | RecoveryRecord)[]
  can_operate: boolean
}

const labels: Record<string, string> = {
  queued: '待分析',
  running: '分析中',
  reported: '报告已生成',
  needs_review: '需补查',
  failed: '诊断失败',
}

export function alertStatus(alert: AlertSummary) {
  return alert.closed_at ? '已关闭' : (labels[alert.status] ?? alert.status)
}

export const listAlerts = () => requestJson<{ enabled: boolean; items: AlertSummary[] }>('/alerts')
export const getAlert = (id: string) =>
  requestJson<AlertDetail>('/alerts/' + encodeURIComponent(id))
export const saveAction = (id: string, decision: string, action: string, actedAt: string) =>
  writeJson<ActionRecord>('/alerts/' + id + '/actions', { decision, action, acted_at: actedAt })
export const verifyRecovery = (id: string, startAt: string, endAt: string) =>
  writeJson<RecoveryRecord>('/alerts/' + id + '/recovery', { start_at: startAt, end_at: endAt })
export const closeAlert = (id: string, recoveryId: string) =>
  writeJson('/alerts/' + id + '/close', { recovery_id: recoveryId })
