// 常规会话明确选择后才传 scope。告警追问的范围必须由服务端从告警记录恢复。
export interface WindowSelection {
  cluster: string
  minutes: number
}

export function chatRequest(
  question: string,
  conversationId = '',
  requestId = '',
  alertId = '',
  scope?: WindowSelection,
) {
  const base = {
    question,
    conversation_id: conversationId,
    request_id: requestId,
    alert_id: alertId,
  }
  if (alertId || !scope) return base
  const cluster = scope.cluster.trim()
  if (
    !cluster ||
    cluster.length > 128 ||
    !Number.isInteger(scope.minutes) ||
    scope.minutes < 1 ||
    scope.minutes > 120
  ) {
    throw new Error('请填写集群名并选择 1 至 120 分钟的查询范围')
  }
  return { ...base, scope: { cluster, minutes: scope.minutes } }
}
