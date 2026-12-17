<script setup lang="ts">
import { ref, watch } from 'vue'
import { alertStatus, closeAlert, saveAction, verifyRecovery } from '../api/alerts'
import type { AlertDetail } from '../api/alerts'

const props = defineProps<{ alert: AlertDetail; busy: boolean }>()
const emit = defineEmits<{ refresh: []; archive: [] }>()
const decision = ref('')
const action = ref('')
const actedAt = ref('')
const start = ref('')
const end = ref('')
const working = ref(false)
const error = ref('')
const names: Record<string, string> = {
  metric: 'Memstore',
  logs: '日志统计',
  log_detail: '关键日志',
}
const states: Record<string, string> = {
  not_run: '尚未查到',
  ok: '已核对',
  missing: '窗口内没有样本',
  lagging: '采样滞后',
  error: '查询失败',
  not_required: '无需回查',
  not_verified: '待回查原文',
  above_threshold: '峰值仍超标',
  insufficient_samples: '采样数不足或采样滞后',
  passed: '已通过',
}

function localInput(date: Date) {
  const local = new Date(date.getTime() - date.getTimezoneOffset() * 60000)
  return local.toISOString().slice(0, 19)
}

function setRecoveryWindow(at: string) {
  const now = new Date()
  const minimum = Math.max(new Date(at).getTime(), now.getTime() - 20 * 60000)
  start.value = localInput(new Date(Math.ceil(minimum / 1000) * 1000))
  end.value = localInput(now)
}

watch(
  () => props.alert.id,
  () => {
    decision.value = ''
    action.value = ''
    error.value = ''
    actedAt.value = localInput(new Date())
    if (props.alert.action) setRecoveryWindow(props.alert.action.acted_at)
  },
  { immediate: true },
)

watch(
  () => props.alert.action?.id,
  () => {
    if (props.alert.action) setRecoveryWindow(props.alert.action.acted_at)
  },
)

async function perform(operation: () => Promise<unknown>) {
  if (working.value) return
  working.value = true
  error.value = ''
  try {
    await operation()
    emit('refresh')
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    working.value = false
  }
}

function record() {
  return perform(async () => {
    await saveAction(
      props.alert.id,
      decision.value.trim(),
      action.value.trim(),
      new Date(actedAt.value).toISOString(),
    )
    decision.value = ''
    action.value = ''
  })
}

function check() {
  return perform(() =>
    verifyRecovery(
      props.alert.id,
      new Date(start.value).toISOString(),
      new Date(end.value).toISOString(),
    ),
  )
}

function close() {
  const key = props.alert.recovery?.id
  if (key) return perform(() => closeAlert(props.alert.id, key))
}
</script>

<template>
  <section class="workflow-card card" aria-label="告警详情">
    <header class="workflow-heading">
      <div>
        <h2>HBase 写入延迟告警</h2>
        <p>{{ alert.cluster }} · {{ alert.service }} · {{ alert.role }}</p>
      </div>
      <span class="badge" :class="alert.closed_at ? 'high' : 'medium'">{{
        alertStatus(alert)
      }}</span>
    </header>
    <p>
      触发于 {{ new Date(alert.triggered_at).toLocaleString() }} · 严重 ·
      {{ alert.monitor_state === 'recovered' ? '监控已恢复' : '监控未恢复' }}
    </p>
    <p v-if="alert.notification">
      企微 {{ alert.notification === 'sent' ? '已发送' : '待核对发送结果' }}
    </p>
    <p v-if="!alert.conversation_id" class="workflow-preview">{{ alert.question }}</p>
    <div v-if="alert.report.checks" class="workflow-checks">
      <div v-for="(item, key) in alert.report.checks" :key="key">
        <strong>{{ names[key] }} · {{ states[item.state] }}</strong>
        <p v-if="item.summary">{{ item.summary }}</p>
        <code v-if="item.evidence_id">{{ item.evidence_id }}</code>
        <details v-if="item.sample">
          <summary>查看 {{ item.sample.evidence_id }}</summary>
          <p class="workflow-preview">{{ item.sample.message }}</p>
        </details>
      </div>
    </div>
    <p v-else-if="alert.status === 'failed'">诊断未能生成报告，请值班人员接手。</p>

    <div class="workflow-section">
      <h3>人工处置与恢复</h3>
      <p v-if="alert.action">
        {{ alert.action.actor }} · {{ alert.action.decision }} · {{ alert.action.action }}
      </p>
      <details v-if="alert.can_operate && !alert.closed_at">
        <summary>{{ alert.action ? '补记一次处置' : '记录实际处置' }}</summary>
        <form class="workflow-form" @submit.prevent="record">
          <label
            >决定
            <input v-model="decision" maxlength="500" required placeholder="例如先限制写入并发"
          /></label>
          <label>实际操作 <textarea v-model="action" maxlength="2000" required rows="2" /></label>
          <label
            >实际操作时间 <input v-model="actedAt" type="datetime-local" step="1" required
          /></label>
          <button class="chip" :disabled="working || busy">保存处置</button>
        </form>
      </details>
      <details v-if="alert.action && alert.can_operate && !alert.closed_at" open>
        <summary>查询处置后的写入延迟</summary>
        <form class="workflow-form workflow-inline" @submit.prevent="check">
          <label>起始 <input v-model="start" type="datetime-local" step="1" required /></label>
          <label>结束 <input v-model="end" type="datetime-local" step="1" required /></label>
          <button class="chip" :disabled="working || busy">核验恢复</button>
        </form>
      </details>
      <div v-if="alert.recovery">
        <p>
          {{ states[alert.recovery.state] }} · {{ alert.recovery.samples }} 个采样<span
            v-if="alert.recovery.peak !== null"
          >
            · 峰值 {{ alert.recovery.peak }} ms · 阈值 {{ alert.recovery.threshold }} ms</span
          >
        </p>
        <code v-if="alert.recovery.evidence_id">{{ alert.recovery.evidence_id }}</code>
        <button
          v-if="
            alert.recovery.passed &&
            !alert.closed_at &&
            alert.can_operate &&
            !['queued', 'running'].includes(alert.status)
          "
          class="chip"
          :disabled="working || busy"
          @click="close"
        >
          确认恢复并关闭
        </button>
      </div>
      <details v-if="alert.history.length > 1">
        <summary>处置与核验历史</summary>
        <ul>
          <li v-for="row in alert.history" :key="row.id">
            {{ row.actor }} · {{ row.kind === 'action' ? row.action : states[row.state] }}
          </li>
        </ul>
      </details>
      <div v-if="alert.closed_at" class="workflow-inline">
        <span>{{ alert.closed_by }} 已确认恢复</span>
        <button class="chip" :disabled="busy" @click="emit('archive')">整理为案例</button>
      </div>
      <p v-if="error" class="workflow-error" role="alert">{{ error }}</p>
    </div>
  </section>
</template>
