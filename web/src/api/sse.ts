export type SseHandler = (event: string, data: Record<string, unknown>) => void

function dispatchFrame(frame: string, onEvent: SseHandler): boolean {
  let event = ''
  const lines: string[] = []
  for (const line of frame.split(/\r?\n/)) {
    if (line.startsWith('event:')) event = line.slice(6).trim()
    if (line.startsWith('data:')) lines.push(line.slice(5).replace(/^ /, ''))
  }
  if (!event || !lines.length) return false
  let decoded: unknown
  try {
    decoded = JSON.parse(lines.join('\n'))
  } catch {
    // 坏帧跳过，继续等下一条完整事件。
    return false
  }
  if (!decoded || typeof decoded !== 'object' || Array.isArray(decoded)) return false
  onEvent(event, decoded as Record<string, unknown>)
  return event === 'done'
}

export async function readSse(
  body: ReadableStream<Uint8Array>,
  onEvent: SseHandler,
): Promise<void> {
  const reader = body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  try {
    for (;;) {
      const { done, value } = await reader.read()
      if (done) return
      // 一次读到的字节可能结束在半个汉字或半个分隔符处。保留两种余量等下一次读取。
      buffer += decoder.decode(value, { stream: true })
      let separator = /\r?\n\r?\n/.exec(buffer)
      while (separator) {
        const frame = buffer.slice(0, separator.index)
        buffer = buffer.slice(separator.index + separator[0].length)
        // done 携带最终状态和保存结果。之后的连接关闭不再影响这轮。
        if (dispatchFrame(frame, onEvent)) return
        separator = /\r?\n\r?\n/.exec(buffer)
      }
    }
  } finally {
    // 网络出错时 cancel 本身也可能失败，保留最初的读取错误。
    void reader.cancel().catch(() => {})
    reader.releaseLock()
  }
}
