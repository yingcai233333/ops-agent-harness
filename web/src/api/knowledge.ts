import { requestJson, writeJson } from './workflow'

export type DraftOrigin = { alert_id: string } | { conversation_id: string }

export interface EditableDraft {
  title: string
  category: string
  component: string
  component_version: string
  effective_on: string
  body: string
  revision: number
}

export interface KnowledgeVersion extends Omit<EditableDraft, 'body'> {
  id: string
  doc_id: string
  version: number
  file_name: string
  source_type: string
  reviewed_at: string | null
}

export interface DraftDetail extends KnowledgeVersion, EditableDraft {
  confirmed_source: string
  can_edit: boolean
  can_review: boolean
  in_active_release: boolean
}

interface CreatedDraft {
  id: string
  ai_generated?: boolean
  source_truncated?: boolean
}

const path = '/knowledge/versions'
export const listVersions = () => requestJson<{ items: KnowledgeVersion[] }>(path)
export const getVersion = (id: string) => requestJson<DraftDetail>(path + '/' + id)
export const createDraft = (source: DraftOrigin | { text: string }, assist: boolean) =>
  writeJson<CreatedDraft>('/knowledge/drafts', { ...source, assist })
export const uploadDocument = (file: File, assist: boolean) =>
  requestJson<CreatedDraft>(
    '/knowledge/uploads?' + new URLSearchParams({ filename: file.name, assist: String(assist) }),
    { method: 'POST', body: file, headers: { 'Content-Type': 'application/octet-stream' } },
  )
export const editDraft = (id: string, draft: EditableDraft) =>
  writeJson<{ revision: number }>(path + '/' + id, draft, 'PUT')
export const approveDraft = (id: string, revision: number) =>
  writeJson(path + '/' + id + '/approve', { revision })
export const reviseDraft = (id: string) => writeJson<CreatedDraft>(path + '/' + id + '/revise', {})
