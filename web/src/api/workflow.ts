import { authHeaders } from './headers'

const BASE = '/api/v1'

export async function requestJson<T>(path: string, options: RequestInit = {}): Promise<T> {
  const res = await fetch(BASE + path, {
    ...options,
    headers: { ...authHeaders(), ...options.headers },
  })
  const data = await res.json().catch(() => null)
  if (!res.ok) {
    const detail = data?.detail
    if (typeof detail === 'string') throw new Error(detail)
    if (Array.isArray(detail) && detail[0]?.msg) throw new Error(String(detail[0].msg))
    throw new Error('HTTP ' + res.status)
  }
  return data as T
}

export function writeJson<T>(path: string, data: object, method = 'POST'): Promise<T> {
  return requestJson<T>(path, {
    method,
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  })
}

export async function downloadOriginal(id: string, name: string) {
  const res = await fetch(BASE + '/knowledge/versions/' + encodeURIComponent(id) + '/original', {
    headers: authHeaders(),
  })
  if (!res.ok) throw new Error('原件下载失败（HTTP ' + res.status + '）')
  const url = URL.createObjectURL(await res.blob())
  const link = document.createElement('a')
  link.href = url
  link.download = name
  link.click()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}
