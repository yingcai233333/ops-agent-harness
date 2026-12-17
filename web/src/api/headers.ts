// 统一的请求头。
//
// 为什么需要：后端支持 apikey 鉴权（OPS_AUTH_MODE=apikey），但前端之前没带这个头，
// 一旦切过去界面会全部 401。这里集中一处，两个调用点共用。
//
// key 的来源优先级：
//   1. localStorage（部署后由管理员在浏览器里设置，或由登录流程写入）
//   2. 构建期环境变量 VITE_API_KEY
// 本地开发默认 none 模式，两个都没有也能正常用。

const STORAGE_KEY = 'ops_agent_api_key'

export function apiKey(): string {
  try {
    const fromStore = localStorage.getItem(STORAGE_KEY)
    if (fromStore) return fromStore
  } catch {
    // 隐私模式下 localStorage 可能不可用，忽略即可
  }
  return (import.meta.env.VITE_API_KEY as string | undefined) ?? ''
}

export function authHeaders(): Record<string, string> {
  const key = apiKey()
  return key ? { 'X-API-Key': key } : {}
}

/** 供调试用：在浏览器控制台设置 key，例如 opsSetApiKey('k-abc') */
export function setApiKey(key: string): void {
  try {
    if (key) localStorage.setItem(STORAGE_KEY, key)
    else localStorage.removeItem(STORAGE_KEY)
  } catch {
    // 忽略
  }
}

declare global {
  interface Window {
    opsSetApiKey?: (key: string) => void
  }
}

if (typeof window !== 'undefined') {
  window.opsSetApiKey = setApiKey
}
