<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref } from 'vue'
import AlertCard from './components/AlertCard.vue'
import ArchivePanel from './components/ArchivePanel.vue'
import TurnCard from './components/TurnCard.vue'
import MetricRankCard from './components/MetricRankCard.vue'
import { streamChat } from './api/stream'
import { getConversation, listConversations } from './api/conversations'
import { alertStatus, getAlert, listAlerts } from './api/alerts'
import type { AlertDetail, AlertSummary } from './api/alerts'
import type { DraftOrigin } from './api/knowledge'
import type { Conclusion, Conversation, HistoryMessage, StepRecord, Turn } from './api/types'

const turns = ref<Turn[]>([])
const input = ref('')
const rangeMinutes = ref(0)
const rangeCluster = ref('')
const missingCluster = computed(
  () => !activeAlert.value && rangeMinutes.value > 0 && !rangeCluster.value.trim(),
)

function clearRange() {
  rangeMinutes.value = 0
  rangeCluster.value = ''
}
const busy = ref(false)
const loadingConversation = ref(false)
const historyError = ref('')
const streamEl = ref<HTMLElement | null>(null)
// 侧边栏：会话列表 + 当前会话 id
const historyList = ref<Conversation[]>([])
const historyCursor = ref('')
const loadingHistory = ref(false)
const currentCid = ref('')
const olderBefore = ref<number | null>(null)
const tab = ref<'history' | 'alerts' | 'knowledge'>('history')
const alertItems = ref<AlertSummary[]>([])
const activeAlert = ref<AlertDetail | null>(null)
const alertsEnabled = ref(false)
const alertError = ref('')
const seenAlerts = ref(new Set<string>())
const unread = computed(
  () => alertItems.value.filter((item) => !item.closed_at && !seenAlerts.value.has(item.id)).length,
)
const archiveOrigin = computed<DraftOrigin | null>(() => {
  if (activeAlert.value)
    return activeAlert.value.closed_at ? { alert_id: activeAlert.value.id } : null
  return currentCid.value ? { conversation_id: currentCid.value } : null
})
let alertTimer: number | undefined
let loadingAlerts = false
let seq = 0

// 分两类，让用户一眼看出「诊断」和「查知识库」是两种问法。
// 诊断类会调集群工具，知识类主要调 kb_search，也可能两者都调。
const samples = [
  {
    tag: '诊断',
    label: 'HBase 写入变慢',
    q: 'demo-hot 集群 HBase 的写入最近变得很慢，帮我看下是什么原因',
  },
  { tag: '诊断', label: 'HBase 健康总览', q: 'demo-hot 的 HBase 有什么异常' },
  { tag: '诊断', label: 'Impala 慢查询', q: 'demo-archive 集群 Impala 有没有慢查询' },
  {
    tag: '诊断',
    label: 'HDFS 写块慢',
    q: 'demo-hot 最近60分钟哪个 DataNode 写块最慢？核对峰值时的 ACK 耗时与同一窗口的 HDFS 日志，比较 YARN 队列有无资源等待。只报告观测结果。',
  },
  {
    tag: '诊断',
    label: 'YARN 队列等待',
    q: 'demo-archive 最近60分钟哪个 YARN 队列等待内存最多？核对同一采样点的可用内存和待分配容器数，回查同窗 ResourceManager 日志，区分 Impala 准入排队。',
  },
  {
    tag: '知识',
    label: 'RegionTooBusy 怎么处理',
    q: 'RegionTooBusy 报错官方推荐怎么处理？只答知识库里的处置步骤',
  },
  {
    tag: '知识',
    label: 'HBase 预分区怎么设计',
    q: 'HBase 建表时预分区和 rowkey 应该怎么设计才不会有写入热点？',
  },
  {
    tag: '知识',
    label: 'Impala 内存超限怎么办',
    q: 'Impala 查询报 memory limit exceeded 并发生 spill，运维上该怎么处理？',
  },
]

function scrollToBottom() {
  nextTick(() => {
    const el = streamEl.value
    if (el) el.scrollTop = el.scrollHeight
  })
}

async function ask(question: string) {
  const q = question.trim()
  if (!q || busy.value || loadingConversation.value || missingCluster.value) return
  if (activeAlert.value && !activeAlert.value.conversation_id) return
  const scope =
    !activeAlert.value && rangeMinutes.value
      ? { cluster: rangeCluster.value.trim(), minutes: rangeMinutes.value }
      : undefined
  busy.value = true
  input.value = ''

  // 先建草稿再 push：Vue 3 的坑是 push 进 ref 数组的是「原始对象」，
  // 之后改它不会触发渲染。必须从数组里取回代理引用再改。
  const draft: Turn = {
    id: ++seq,
    question: q,
    steps: [],
    conclusion: null,
    finalSteps: 0,
    status: 'thinking',
    failReason: '',
    failDetail: [],
  }
  turns.value.push(draft)
  const turn = turns.value[turns.value.length - 1] as Turn
  scrollToBottom()

  // tool_call 和 tool_result 是两条事件，用待办表把参数临时存起来
  const pending = new Map<string, Record<string, unknown>>()

  try {
    await streamChat(
      q,
      (event, data) => {
        if (event === 'tool_call') {
          const callId = String(data.call_id ?? data.tool)
          pending.set(callId, (data.args as Record<string, unknown>) ?? {})
        } else if (event === 'tool_result') {
          const tool = String(data.tool)
          const callId = String(data.call_id ?? tool)
          const rec: StepRecord = {
            tool,
            args: pending.get(callId) ?? {},
            ok: Boolean(data.ok),
            summary: String(data.summary ?? ''),
            evidenceId: String(data.evidence_id ?? ''),
          }
          pending.delete(callId)
          turn.steps.push(rec)
          scrollToBottom()
        } else if (event === 'final') {
          turn.conclusion = (data.conclusion as Conclusion) ?? null
          turn.finalSteps = Number(data.steps ?? 0)
        } else if (event === 'done') {
          // 后端跑完才落库，所以这里才拿得到会话 id
          if (data.conversation_id) currentCid.value = String(data.conversation_id)
          turn.saved = data.saved !== false
          if (data.replayed && data.final) {
            turn.conclusion = data.final as Conclusion
            turn.finalSteps = Number(data.steps ?? 0)
          }
          turn.status = data.ok ? 'done' : 'failed'
          if (!data.ok) {
            turn.failReason = String(data.reason ?? '')
            turn.failDetail = (data.problems as string[]) ?? []
          }
        } else if (event === 'error') {
          turn.status = 'failed'
          turn.failReason = String(data.code ?? 'ERROR')
          turn.failDetail = [String(data.message ?? '')]
        }
        scrollToBottom()
      },
      undefined,
      currentCid.value,
      crypto.randomUUID?.(),
      activeAlert.value?.id,
      scope,
    )
  } catch (err) {
    // 已收到服务端错误时保留具体原因。传输异常只用于说明尚无终态的请求。
    if (turn.status === 'thinking') {
      turn.status = 'failed'
      turn.failReason = 'NETWORK'
      turn.failDetail = [String(err)]
    }
  } finally {
    // 流结束了但没收到 done：说明连接中途断了（网关超时、服务重启）。
    // 这里必须显式标失败，否则卡片停在「诊断中」或者变成一张空白卡。
    if (turn.status === 'thinking') {
      turn.status = 'failed'
      turn.failReason = 'STREAM_INTERRUPTED'
    }
    busy.value = false
    scrollToBottom()
    // 一轮问答结束后刷新历史，新会话会出现在列表顶部
    loadHistory()
  }
}

// ---- 会话历史 ----------------------------------------------------------
async function loadHistory(more = false) {
  if (loadingHistory.value || (more && !historyCursor.value)) return
  loadingHistory.value = true
  try {
    const page = await listConversations(30, more ? historyCursor.value : '')
    if (more) {
      const known = new Set(historyList.value.map((item) => item.id))
      historyList.value.push(...page.items.filter((item) => !known.has(item.id)))
    } else {
      historyList.value = page.items
    }
    historyCursor.value = page.next_cursor ?? ''
  } catch {
    historyError.value = '会话列表加载失败，请重试。'
  } finally {
    loadingHistory.value = false
  }
}

function newConversation() {
  if (busy.value || loadingConversation.value) return
  clearRange()
  tab.value = 'history'
  activeAlert.value = null
  setAlertLink()
  historyError.value = ''
  currentCid.value = ''
  olderBefore.value = null
  turns.value = []
}

/** 列表里只显示「时:分」或「月/日」，避免一行被时间挤满 */
function shortTime(iso: string): string {
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return ''
  const now = new Date()
  if (d.toDateString() === now.toDateString()) {
    return d.toTimeString().slice(0, 5)
  }
  return d.getMonth() + 1 + '/' + d.getDate()
}

/** 把落库的消息还原成卡片。meta 里存了完整结论和每步明细，所以能原样重建。 */
function rebuildTurns(messages: HistoryMessage[]) {
  const rebuilt: Turn[] = []
  let question = ''
  for (const m of messages) {
    if (m.role === 'user') {
      // 先暂存这一轮的问题。读到助手消息时再把问题、结论和步骤合成一张卡片。
      question = m.content
      continue
    }
    const meta = (m.meta ?? {}) as Record<string, unknown>
    const final = (meta.final as Conclusion) ?? null
    rebuilt.push({
      id: ++seq,
      question,
      steps: (meta.step_records as StepRecord[]) ?? [],
      conclusion: final,
      finalSteps: Number(meta.steps ?? 0),
      status: final ? 'done' : 'failed',
      failReason: final ? '' : String(meta.reason ?? ''),
      failDetail: (meta.problems as string[]) ?? [],
    })
    question = ''
  }
  return rebuilt
}

async function openConversation(id: string) {
  if (busy.value || loadingConversation.value) return
  if (id === currentCid.value && !activeAlert.value) {
    tab.value = 'history'
    return
  }
  loadingConversation.value = true
  historyError.value = ''
  try {
    const data = await getConversation(id)
    clearRange()
    tab.value = 'history'
    activeAlert.value = null
    setAlertLink()
    turns.value = rebuildTurns(data.messages)
    // next_before 由服务器给出，里面是向前翻页用的消息 ID。
    olderBefore.value = data.next_before ?? null
    currentCid.value = id
    scrollToBottom()
  } catch (err) {
    historyError.value = '会话加载失败，请重试。'
  } finally {
    loadingConversation.value = false
  }
}

async function loadOlderTurns() {
  if (!currentCid.value || !olderBefore.value || busy.value || loadingConversation.value) return
  loadingConversation.value = true
  historyError.value = ''
  const element = streamEl.value
  const previousHeight = element?.scrollHeight ?? 0
  const previousTop = element?.scrollTop ?? 0
  try {
    const data = await getConversation(currentCid.value, olderBefore.value, activeAlert.value?.id)
    turns.value.unshift(...rebuildTurns(data.messages))
    olderBefore.value = data.next_before ?? null
    // 旧卡片插在顶部。等 DOM 更新后把新增高度补到滚动偏移，视线仍留在原来的消息上。
    await nextTick()
    if (element) element.scrollTop = previousTop + element.scrollHeight - previousHeight
  } catch {
    historyError.value = '更早的消息加载失败，请重试。'
  } finally {
    loadingConversation.value = false
  }
}

function setAlertLink(id?: string) {
  const url = new URL(window.location.href)
  if (id) url.searchParams.set('alert', id)
  else url.searchParams.delete('alert')
  window.history.replaceState(null, '', url)
}

async function openAlert(id: string) {
  if (busy.value || loadingConversation.value) return
  loadingConversation.value = true
  alertError.value = ''
  try {
    const data = await getAlert(id)
    clearRange()
    const cid = data.conversation_id ?? ''
    // 轮询只更新告警状态。首次拿到新会话时再载入卡片，避免覆盖已经翻开的历史。
    if (activeAlert.value?.id !== data.id || currentCid.value !== cid) {
      const history = cid ? await getConversation(cid, undefined, data.id) : null
      turns.value = history ? rebuildTurns(history.messages) : []
      olderBefore.value = history?.next_before ?? null
      currentCid.value = cid
    }
    activeAlert.value = data
    tab.value = 'alerts'
    seenAlerts.value.add(id)
    setAlertLink(id)
  } catch (err) {
    alertError.value = err instanceof Error ? err.message : String(err)
  } finally {
    loadingConversation.value = false
  }
}

async function loadAlerts() {
  if (loadingAlerts) return
  loadingAlerts = true
  try {
    const page = await listAlerts()
    alertsEnabled.value = page.enabled
    alertItems.value = page.items
    const active = activeAlert.value
    const current = page.items.find((item) => item.id === active?.id)
    if (
      tab.value === 'alerts' &&
      active &&
      current &&
      (current.status !== active.status ||
        current.monitor_state !== active.monitor_state ||
        current.closed_at !== active.closed_at ||
        current.notification !== active.notification)
    ) {
      await openAlert(active.id)
    }
  } catch {
    alertError.value = '告警列表加载失败，请刷新。'
  } finally {
    loadingAlerts = false
  }
}

function chooseTab(next: typeof tab.value) {
  if (next === 'history' && activeAlert.value) newConversation()
  tab.value = next
  if (next === 'alerts') void loadAlerts()
}

onMounted(() => {
  void loadHistory()
  void loadAlerts()
  const requested = new URL(window.location.href).searchParams.get('alert')
  if (requested && /^[0-9a-f]{64}$/.test(requested)) {
    tab.value = 'alerts'
    void openAlert(requested)
  }
  alertTimer = window.setInterval(() => {
    if (alertsEnabled.value || tab.value === 'alerts') void loadAlerts()
  }, 5000)
})

onUnmounted(() => window.clearInterval(alertTimer))

function submit() {
  ask(input.value)
}

function onKey(e: KeyboardEvent) {
  if (e.key === 'Enter' && !e.shiftKey) {
    e.preventDefault()
    submit()
  }
}
</script>

<template>
  <div class="shell">
    <header class="topbar">
      <span class="brand">ops-agent</span>
      <span class="sub">HBase · Impala · HDFS · YARN</span>
      <span class="spacer" />
      <span class="sub"><span class="dot" /> 只读 · 结论可溯源</span>
    </header>

    <div class="body">
      <aside class="sidebar">
        <button class="new-btn" :disabled="busy || loadingConversation" @click="newConversation">
          ＋ 新对话
        </button>
        <nav class="workflow-nav" aria-label="工作区">
          <button
            class="new-btn"
            :class="{ selected: tab === 'history' }"
            :disabled="busy || loadingConversation"
            @click="chooseTab('history')"
          >
            最近会话
          </button>
          <button
            class="new-btn"
            :class="{ selected: tab === 'alerts' }"
            :disabled="busy || loadingConversation"
            @click="chooseTab('alerts')"
          >
            告警{{ unread ? ' ' + unread : '' }}
          </button>
          <button
            class="new-btn"
            :class="{ selected: tab === 'knowledge' }"
            :disabled="busy || loadingConversation"
            @click="chooseTab('knowledge')"
          >
            知识归档
          </button>
        </nav>
        <template v-if="tab === 'history'">
          <div v-if="historyError" class="hist-empty" role="alert">{{ historyError }}</div>
          <div class="hist">
            <button
              v-for="c in historyList"
              :key="c.id"
              class="hist-item"
              :class="{ active: c.id === currentCid }"
              :disabled="busy || loadingConversation"
              @click="openConversation(c.id)"
            >
              <span class="hist-title">{{ c.title || '(无标题)' }}</span>
              <span class="hist-time">{{ shortTime(c.updated_at) }}</span>
            </button>
            <div v-if="!historyList.length" class="hist-empty">还没有历史会话</div>
            <button
              v-if="historyCursor"
              class="hist-item"
              :disabled="loadingHistory"
              @click="loadHistory(true)"
            >
              加载更多会话
            </button>
          </div>
        </template>
        <template v-else-if="tab === 'alerts'">
          <div v-if="alertError" class="hist-empty" role="alert">{{ alertError }}</div>
          <div class="hist">
            <button
              v-for="item in alertItems"
              :key="item.id"
              class="hist-item"
              :class="{ active: activeAlert?.id === item.id }"
              :disabled="busy || loadingConversation"
              @click="openAlert(item.id)"
            >
              <span class="hist-title">{{ item.role }}</span>
              <span class="hist-time"
                >{{ shortTime(item.triggered_at) }} · {{ alertStatus(item) }}</span
              >
            </button>
            <div v-if="!alertItems.length" class="hist-empty">
              {{ alertsEnabled ? '暂无重要告警' : '告警接入未启用' }}
            </div>
            <button class="hist-item" @click="loadAlerts">刷新告警</button>
          </div>
        </template>
      </aside>

      <main ref="streamEl" class="stream">
        <ArchivePanel v-if="tab === 'knowledge'" :origin="archiveOrigin" />
        <template v-else>
          <AlertCard
            v-if="activeAlert && tab === 'alerts'"
            :alert="activeAlert"
            :busy="busy || loadingConversation"
            @refresh="openAlert(activeAlert.id)"
            @archive="chooseTab('knowledge')"
          />
          <MetricRankCard v-if="!activeAlert && tab === 'history'" />
          <div v-if="!turns.length && tab === 'history'" class="empty">
            <h2>描述你遇到的集群问题</h2>
            <p>它会自己去查指标、翻日志，再把带证据的结论给你。</p>
            <div class="chips">
              <button
                v-for="s in samples"
                :key="s.q"
                class="chip"
                :disabled="busy || loadingConversation"
                @click="ask(s.q)"
              >
                <span class="tag" :class="s.tag === '知识' ? 'kb' : 'ops'">{{ s.tag }}</span>
                {{ s.label }}
              </button>
            </div>
          </div>
          <div v-if="tab === 'alerts' && !activeAlert" class="empty">
            <p>从侧栏选择一条告警。</p>
          </div>

          <button
            v-if="olderBefore && (tab === 'history' || activeAlert)"
            class="chip"
            :disabled="busy || loadingConversation"
            @click="loadOlderTurns"
          >
            加载更早的消息
          </button>
          <template v-if="tab === 'history' || activeAlert">
            <TurnCard v-for="t in turns" :key="t.id" :turn="t" />
          </template>
        </template>
      </main>
    </div>

    <footer
      v-if="tab === 'history' || (tab === 'alerts' && activeAlert?.conversation_id)"
      class="composer"
    >
      <div v-if="!activeAlert" class="query-range">
        <label for="range-minutes">集群查询范围</label>
        <select
          id="range-minutes"
          v-model.number="rangeMinutes"
          :disabled="busy || loadingConversation"
        >
          <option :value="0">按问题查询</option>
          <option v-for="minutes in [15, 30, 60, 120]" :key="minutes" :value="minutes">
            限定最近 {{ minutes }} 分钟
          </option>
        </select>
        <template v-if="rangeMinutes">
          <input
            v-model="rangeCluster"
            aria-label="限定集群"
            placeholder="填写集群名"
            maxlength="128"
            :disabled="busy || loadingConversation"
          />
          <span>{{
            missingCluster ? '填入集群名后可发送' : '每次发送时锁定时间窗，不查实时健康快照'
          }}</span>
        </template>
      </div>
      <div class="inner">
        <textarea
          v-model="input"
          rows="1"
          :placeholder="
            activeAlert
              ? '在告警范围内继续排查'
              : '例如：demo-hot 集群 HBase 写入变慢，帮我看下原因'
          "
          @keydown="onKey"
        />
        <button
          :disabled="busy || loadingConversation || !input.trim() || missingCluster"
          @click="submit"
        >
          {{ busy ? '诊断中' : '发送' }}
        </button>
      </div>
      <div class="tip">Enter 发送 · Shift+Enter 换行 · 只读诊断，不执行任何变更</div>
    </footer>
  </div>
</template>
