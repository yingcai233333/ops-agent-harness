import { authHeaders } from './headers'
import type { Conversation, ConversationDetail } from './types'

// 会话接口和流式接口走同一个后端，路径前缀一致。
// 注意：如果以后开了鉴权（apikey 模式），这里要带上 X-API-Key 请求头。
const BASE = '/api/v1'

export async function listConversations(
  limit = 20,
  cursor = '',
): Promise<{
  items: Conversation[]
  next_cursor?: string | null
}> {
  const params = new URLSearchParams({ limit: String(limit) })
  if (cursor) params.set('cursor', cursor)
  const res = await fetch(BASE + '/conversations?' + params, { headers: authHeaders() })
  if (!res.ok) throw new Error('HTTP ' + res.status)
  return await res.json()
}

export async function getConversation(
  id: string,
  before?: number,
  alertId?: string,
): Promise<ConversationDetail> {
  const params = new URLSearchParams({ limit: '40' })
  if (before != null) params.set('before', String(before))
  if (alertId) params.set('alert_id', alertId)
  const res = await fetch(BASE + '/conversations/' + encodeURIComponent(id) + '?' + params, {
    headers: authHeaders(),
  })
  if (!res.ok) throw new Error('HTTP ' + res.status)
  return (await res.json()) as ConversationDetail
}
