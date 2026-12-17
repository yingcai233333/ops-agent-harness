export interface StepRecord {
  tool: string
  args: Record<string, unknown>
  ok: boolean
  summary: string
  evidenceId: string
}

export interface MetricScope {
  cluster: string
  entity_type: string
  entity: string
  metric: string
  window_start: string
  window_end: string
}

export interface MetricObservation extends MetricScope {
  evidence_id: string
  kind: 'peak' | 'last_sample'
  quality_warning?: string
  at_peak?: Record<string, number | null>
  observed_at: string
  value: number
  sampling?: {
    status: 'within_gap' | 'lagging'
    gap_seconds: number
    max_gap_seconds: number
    latest_sample_at: string
  }
}

export interface Conclusion {
  /** 闲聊回复。有这个字段就说明本轮不是诊断，不渲染证据区。 */
  reply?: string
  kind?: string
  root_cause?: string
  reasoning?: string
  actions?: string[]
  evidence?: string[]
  confidence?: string
  metric_observations?: MetricObservation[]
  metric_no_data?: MetricScope[]
}

export type TurnStatus = 'thinking' | 'done' | 'failed'

export interface Turn {
  id: number
  question: string
  steps: StepRecord[]
  conclusion: Conclusion | null
  finalSteps: number
  status: TurnStatus
  failReason: string
  failDetail: string[]
  saved?: boolean
}

/** 会话列表项 */
export interface Conversation {
  id: string
  user_id: string
  title: string
  updated_at: string
}

/** 回放时的单条消息。meta 里带 final 和每步明细，够重建整张卡片。 */
export interface HistoryMessage {
  id: number
  role: 'user' | 'assistant'
  content: string
  meta: Record<string, unknown>
  created_at: string
}

export interface ConversationDetail {
  id: string
  messages: HistoryMessage[]
  next_before?: number | null
}
