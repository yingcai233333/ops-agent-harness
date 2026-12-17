<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import {
  approveDraft,
  createDraft,
  editDraft,
  getVersion,
  listVersions,
  reviseDraft,
  uploadDocument,
} from '../api/knowledge'
import type { DraftDetail, DraftOrigin, KnowledgeVersion } from '../api/knowledge'
import { downloadOriginal } from '../api/workflow'

const props = defineProps<{ origin: DraftOrigin | null }>()
const list = ref<KnowledgeVersion[]>([])
const current = ref<DraftDetail | null>(null)
const text = ref('')
const assist = ref(true)
const working = ref(false)
const error = ref('')
const feedback = ref('')
const category = ref('')
const categories: Record<string, string> = {
  incident: '故障案例',
  runbook: '处置手册',
  configuration: '配置说明',
}
const filtered = computed(() =>
  list.value.filter((item) => !category.value || item.category === category.value),
)

async function perform(operation: () => Promise<void>) {
  if (working.value) return
  working.value = true
  error.value = ''
  feedback.value = ''
  try {
    await operation()
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    working.value = false
  }
}

async function refresh(id?: string) {
  list.value = (await listVersions()).items
  if (id) current.value = await getVersion(id)
}

onMounted(() => perform(() => refresh()))

function created(saved: { ai_generated?: boolean; source_truncated?: boolean }) {
  if (saved.source_truncated) feedback.value = '草稿显示正文前 60,000 字，原件已保存。'
  else if (assist.value && saved.ai_generated === false)
    feedback.value = '已生成原文草稿，可以手工编辑。'
}

function fromConversation() {
  const source = props.origin
  if (!source) return
  return perform(async () => {
    const saved = await createDraft(source, assist.value)
    await refresh(saved.id)
    created(saved)
  })
}

function fromText() {
  return perform(async () => {
    const saved = await createDraft({ text: text.value }, assist.value)
    text.value = ''
    await refresh(saved.id)
    created(saved)
  })
}

function fromFile(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (!file) return
  return perform(async () => {
    if (file.size > 2 * 1024 * 1024) throw new Error('单份文件最多 2 MiB')
    const saved = await uploadDocument(file, assist.value)
    await refresh(saved.id)
    created(saved)
  })
}

function save(approve = false) {
  const record = current.value
  if (!record) return
  return perform(async () => {
    const saved = await editDraft(record.id, {
      title: record.title,
      body: record.body,
      category: record.category,
      component: record.component,
      component_version: record.component_version,
      effective_on: record.effective_on,
      revision: record.revision,
    })
    record.revision = saved.revision
    if (approve) await approveDraft(record.id, saved.revision)
    await refresh(record.id)
    feedback.value = approve ? '审核通过，等待检索发布。' : '草稿已保存。'
  })
}

function revise() {
  const id = current.value?.id
  if (!id) return
  return perform(async () => {
    const draft = await reviseDraft(id)
    await refresh(draft.id)
  })
}
</script>

<template>
  <section class="workflow-card card" aria-label="知识归档">
    <header class="workflow-heading">
      <h2>知识归档</h2>
      <button class="chip" :disabled="working" @click="perform(() => refresh(current?.id))">
        刷新
      </button>
    </header>
    <div class="workflow-inline">
      <label><input v-model="assist" type="checkbox" /> 使用模型整理草稿</label>
      <button v-if="origin" :disabled="working" class="chip" @click="fromConversation">
        {{ 'alert_id' in origin ? '从当前告警生成草稿' : '从当前会话生成草稿' }}
      </button>
    </div>
    <details class="workflow-section">
      <summary>导入文件或粘贴正文</summary>
      <label class="workflow-form"
        >上传 Word、PPT、Markdown 或文本（2 MiB）
        <input type="file" accept=".docx,.pptx,.md,.txt" :disabled="working" @change="fromFile" />
      </label>
      <form class="workflow-form" @submit.prevent="fromText">
        <label>粘贴正文 <textarea v-model="text" rows="3" maxlength="60000" required /></label>
        <button class="chip" :disabled="working">生成草稿</button>
      </form>
    </details>
    <div class="workflow-section">
      <label
        >归档类型
        <select v-model="category">
          <option value="">全部</option>
          <option v-for="(name, key) in categories" :key="key" :value="key">{{ name }}</option>
        </select>
      </label>
      <div class="workflow-versions">
        <button
          v-for="item in filtered"
          :key="item.id"
          class="chip"
          :disabled="working"
          @click="
            perform(async () => {
              current = await getVersion(item.id)
            })
          "
        >
          {{ item.title }} · v{{ item.version }} · {{ item.reviewed_at ? '已审核' : '草稿' }}
        </button>
        <p v-if="!filtered.length">暂无文档</p>
      </div>
    </div>
    <div v-if="current" class="workflow-section">
      <header class="workflow-heading">
        <h3>
          版本 {{ current.version }} ·
          {{
            current.reviewed_at
              ? current.in_active_release
                ? '已入检索快照'
                : '已审核，待发布'
              : '待审核'
          }}
        </h3>
        <button
          v-if="current.file_name"
          class="chip"
          :disabled="working"
          @click="perform(() => downloadOriginal(current!.id, current!.file_name))"
        >
          下载原件
        </button>
      </header>
      <code>{{ current.doc_id }}</code>
      <p v-if="current.source_type === 'file'">原件 {{ current.file_name }}</p>
      <form class="workflow-form" @submit.prevent="save()">
        <fieldset :disabled="working || !!current.reviewed_at || !current.can_edit">
          <label>标题 <input v-model="current.title" maxlength="160" required /></label>
          <div class="workflow-inline">
            <label
              >类型
              <select v-model="current.category">
                <option v-for="(name, key) in categories" :key="key" :value="key">
                  {{ name }}
                </option>
              </select>
            </label>
            <label
              >组件
              <select v-model="current.component">
                <option value="GENERAL">通用</option>
                <option>HBASE</option>
                <option>IMPALA</option>
                <option>HDFS</option>
                <option>YARN</option>
              </select>
            </label>
            <label
              >适用版本
              <input
                v-model="current.component_version"
                maxlength="40"
                placeholder="留空表示通用版本"
            /></label>
            <label>生效日期 <input v-model="current.effective_on" type="date" required /></label>
          </div>
          <label
            >正文 <textarea v-model="current.body" rows="10" maxlength="60000" required />
          </label>
        </fieldset>
        <details v-if="current.confirmed_source">
          <summary>查看原会话证据与确认记录</summary>
          <pre class="workflow-preview">{{ current.confirmed_source }}</pre>
        </details>
        <div class="workflow-inline">
          <button v-if="!current.reviewed_at && current.can_edit" class="chip" :disabled="working">
            保存草稿
          </button>
          <button
            v-if="!current.reviewed_at && current.can_review"
            class="chip"
            type="button"
            :disabled="working"
            @click="save(true)"
          >
            保存并审核通过
          </button>
          <button
            v-if="current.reviewed_at && current.can_edit"
            class="chip"
            type="button"
            :disabled="working"
            @click="revise"
          >
            修订为新版本
          </button>
        </div>
      </form>
    </div>
    <p v-if="working" role="status">处理中…</p>
    <p v-if="feedback" role="status">{{ feedback }}</p>
    <p v-if="error" class="workflow-error" role="alert">{{ error }}</p>
  </section>
</template>
