import { authHeaders } from './headers'

export interface MetricRankResult {
  status: 'ok' | 'no_data'
  message: string
  cluster: string
  metric: string
  minutes: number
  window_start: string
  window_end: string
  latest_sample_at: string | null
  ranking: { entity: string; max: number; min: number }[]
  evidence_id: string | null
}

export async function getMetricRank(
  cluster: string,
  metric: string,
  minutes: number,
): Promise<MetricRankResult> {
  const response = await fetch('/api/v1/skills/metric-rank', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...authHeaders() },
    body: JSON.stringify({ cluster, metric, minutes }),
  })
  if (!response.ok) {
    const error = await response.json().catch(() => null)
    if (typeof error?.detail === 'string') throw new Error(error.detail)
    if (response.status === 422) throw new Error('请填写集群、指标和 5–120 分钟的整数窗长')
    throw new Error(`指标查询失败（HTTP ${response.status}）`)
  }
  return response.json()
}
