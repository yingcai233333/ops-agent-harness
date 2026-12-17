<script setup lang="ts">
import type { Turn } from '../api/types'

const props = defineProps<{ turn: Turn }>()

function confClass(c?: string) {
  return c === 'high' ? 'high' : c === 'low' ? 'low' : 'medium'
}
</script>

<template>
  <div class="turn">
    <div class="ask">
      <div class="bubble">{{ props.turn.question }}</div>
    </div>

    <div class="card">
      <div v-if="props.turn.saved === false" class="fail" role="status">
        本轮没有写入会话记录，刷新后无法回放。
      </div>
      <div v-if="props.turn.steps.length" class="steps">
        <div v-for="(s, i) in props.turn.steps" :key="i" class="step" :class="{ failed: !s.ok }">
          <div class="line1">
            <span class="tool">{{ s.tool }}</span>
            <span class="args">{{ JSON.stringify(s.args) }}</span>
          </div>
          <div class="sum">{{ s.summary }}</div>
        </div>
      </div>

      <div v-if="props.turn.status === 'thinking'" class="thinking">
        诊断中<span class="d">.</span><span class="d">.</span><span class="d">.</span>
      </div>

      <div v-else-if="props.turn.status === 'failed'" class="fail">
        <div>没有得到可用结论：{{ props.turn.failReason || '未知原因' }}</div>
        <div v-if="props.turn.failDetail.length" style="margin-top: 6px; color: #86909c">
          {{ props.turn.failDetail.join('；') }}
        </div>
      </div>

      <!-- 闲聊：只有一段回复，没有根因/证据/置信度那一套 -->
      <div v-else-if="props.turn.conclusion?.reply" class="answer reply-card">
        <div class="reply">{{ props.turn.conclusion.reply }}</div>
      </div>

      <div v-else-if="props.turn.conclusion" class="answer">
        <template v-if="props.turn.conclusion.metric_observations?.length">
          <h3>已核对的指标</h3>
          <ul class="metric-evidence">
            <li v-for="(item, i) in props.turn.conclusion.metric_observations" :key="i">
              <div>
                <strong>{{ item.entity }}</strong> · {{ item.metric }} ·
                {{ item.kind === 'peak' ? '窗口峰值' : '窗口最后样本' }} {{ item.value }}
              </div>
              <div>
                集群 {{ item.cluster }} · 对象类型 {{ item.entity_type }} · 采样
                {{ item.observed_at }}
              </div>
              <div v-for="(value, metric) in item.at_peak" :key="metric">
                同一时刻 · {{ metric }} {{ value ?? '缺样' }}
              </div>
              <div>窗口 {{ item.window_start }} 至 {{ item.window_end }}</div>
              <div v-if="item.quality_warning" class="sampling-late">
                {{ item.quality_warning }}
              </div>
              <div v-if="item.sampling?.status === 'lagging'" class="sampling-late">
                采样滞后 · 窗口内最后采样 {{ item.sampling.latest_sample_at }} · 窗口后段状态待核实
              </div>
              <div>
                证据 <code>{{ item.evidence_id }}</code>
              </div>
            </li>
          </ul>
        </template>

        <template v-if="props.turn.conclusion.metric_no_data?.length">
          <h3>缺少指标样本</h3>
          <ul class="metric-evidence">
            <li v-for="(item, i) in props.turn.conclusion.metric_no_data" :key="i">
              <div>
                {{ item.cluster }} · {{ item.entity_type }} ·
                {{ item.entity === '*' ? '全部对象' : item.entity }} · {{ item.metric }}
              </div>
              <div>窗口 {{ item.window_start }} 至 {{ item.window_end }}</div>
            </li>
          </ul>
        </template>

        <h3>诊断判断</h3>
        <div class="root">{{ props.turn.conclusion.root_cause || '(未给出)' }}</div>

        <template v-if="props.turn.conclusion.reasoning">
          <h3>推理</h3>
          <div>{{ props.turn.conclusion.reasoning }}</div>
        </template>

        <template v-if="props.turn.conclusion.actions?.length">
          <h3>建议</h3>
          <ul>
            <li v-for="(a, i) in props.turn.conclusion.actions" :key="i">{{ a }}</li>
          </ul>
        </template>

        <template v-if="props.turn.conclusion.evidence?.length">
          <h3>引用证据（{{ props.turn.conclusion.evidence.length }} 条）</h3>
          <div class="evs">
            <span v-for="(e, i) in props.turn.conclusion.evidence" :key="i" class="ev">{{
              e
            }}</span>
          </div>
        </template>

        <div class="meta">
          <span
            >置信度
            <span class="badge" :class="confClass(props.turn.conclusion.confidence)">
              {{ props.turn.conclusion.confidence || '-' }}
            </span>
          </span>
          <span>共 {{ props.turn.finalSteps }} 步</span>
          <span>工具调用 {{ props.turn.steps.length }} 次</span>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.metric-evidence li {
  margin-bottom: 8px;
  overflow-wrap: anywhere;
}
.metric-evidence li div + div {
  color: var(--muted);
  font-size: 12px;
}
.metric-evidence li div.sampling-late {
  color: #9a3412;
}
</style>
