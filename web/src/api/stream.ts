// 用 fetch 提交 POST 请求。帧读取交给 readSse，页面只消费完整事件。
import { authHeaders } from './headers'
import { chatRequest, type WindowSelection } from './chatRequest'
import { readSse, type SseHandler } from './sse'

export async function streamChat(
  question: string,
  onEvent: SseHandler,
  signal?: AbortSignal,
  // 会话 ID 用于读取历史。告警 ID 还会从服务端恢复该告警的查询范围。
  conversationId?: string,
  requestId?: string,
  alertId?: string,
  scope?: WindowSelection,
): Promise<void> {
  const resp = await fetch('/api/v1/chat/stream', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...authHeaders() },
    body: JSON.stringify(chatRequest(question, conversationId, requestId, alertId, scope)),
    signal,
  })
  if (!resp.ok || !resp.body) throw new Error('HTTP ' + resp.status)

  await readSse(resp.body, onEvent)
}
