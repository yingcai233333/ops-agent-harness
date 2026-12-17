<script setup lang="ts">
import { ref } from 'vue'
import { getMetricRank, type MetricRankResult } from '../api/skills'

const cluster = ref('demo-hot')
const metric = ref('memstore_size_mb')
const minutes = ref(60)
const busy = ref(false)
const error = ref('')
const result = ref<MetricRankResult | null>(null)

async function submit() {
  if (busy.value) return
  error.value = ''
  result.value = null
  busy.value = true
  try {
    result.value = await getMetricRank(cluster.value.trim(), metric.value.trim(), minutes.value)
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '指标查询失败'
  } finally {
    busy.value = false
  }
}

function showTime(value: string): string {
  return value.replace('T', ' ').split('.')[0] ?? value
}
</script>

<template>
  <details class="rank-card">
    <summary>近窗指标排名</summary>
    <form class="rank-form" @submit.prevent="submit">
      <label>集群<input v-model.trim="cluster" required maxlength="64" /></label>
      <label>指标<input v-model.trim="metric" required maxlength="64" /></label>
      <label
        >窗长（分钟）
        <input v-model.number="minutes" type="number" min="5" max="120" step="1" required />
      </label>
      <button :disabled="busy || !cluster.trim() || !metric.trim()" type="submit">
        {{ busy ? '查询中…' : '查询排名' }}
      </button>
    </form>
    <p v-if="error" class="rank-error" role="alert">{{ error }}</p>
    <div v-if="result" class="rank-result" role="status">
      <strong>{{ result.cluster }} · {{ result.metric }} · {{ result.minutes }} 分钟</strong>
      <p class="rank-time">
        窗口（服务端时间） {{ showTime(result.window_start) }} 至 {{ showTime(result.window_end) }}
      </p>
      <template v-if="result.status === 'ok'">
        <p v-if="result.latest_sample_at" class="rank-time">
          窗口内最新样本 {{ showTime(result.latest_sample_at) }}
        </p>
        <table>
          <thead>
            <tr>
              <th scope="col">角色</th>
              <th scope="col">窗口最大值</th>
              <th scope="col">窗口最小值</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in result.ranking" :key="row.entity">
              <td>{{ row.entity }}</td>
              <td>{{ row.max }}</td>
              <td>{{ row.min }}</td>
            </tr>
          </tbody>
        </table>
        <p v-if="result.evidence_id" class="rank-time">
          证据 <code>{{ result.evidence_id }}</code>
        </p>
      </template>
      <p v-else>{{ result.message }}</p>
    </div>
  </details>
</template>

<style scoped>
.rank-card {
  max-width: 880px;
  margin: 0 auto 16px;
  padding: 12px 16px;
  background: var(--panel);
  border: 1px solid var(--line);
  border-radius: 12px;
}
summary {
  cursor: pointer;
  font-weight: 600;
}
.rank-form {
  display: flex;
  flex-wrap: wrap;
  align-items: end;
  gap: 10px;
  margin-top: 12px;
}
label {
  display: grid;
  gap: 3px;
  flex: 1 1 130px;
  min-width: 0;
}
input,
button {
  min-height: 36px;
  padding: 4px 10px;
  border-radius: 6px;
  font: inherit;
}
input {
  min-width: 0;
  color: var(--text);
  border: 1px solid var(--line);
}
button {
  background: var(--brand);
  color: white;
  border: 0;
  cursor: pointer;
}
button:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}
.rank-result,
.rank-error {
  margin-top: 12px;
}
.rank-error {
  color: var(--danger);
}
.rank-time {
  margin: 3px 0;
  color: #4e5969;
  overflow-wrap: anywhere;
}
table {
  width: 100%;
  margin: 8px 0;
  border-collapse: collapse;
  font-variant-numeric: tabular-nums;
}
th,
td {
  padding: 4px 8px;
  border-bottom: 1px solid var(--line);
  text-align: right;
}
th:first-child,
td:first-child {
  text-align: left;
  overflow-wrap: anywhere;
}
</style>
