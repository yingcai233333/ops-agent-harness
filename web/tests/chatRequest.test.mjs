import test from 'node:test'
import assert from 'node:assert/strict'
import { chatRequest } from '../src/api/chatRequest.ts'

test('plain chat keeps its old request shape, even when the text mentions a time', () => {
  assert.deepEqual(chatRequest('最近 60 分钟'), {
    question: '最近 60 分钟',
    conversation_id: '',
    request_id: '',
    alert_id: '',
  })
})

test('a selected cluster window is explicit and scoped to the request', () => {
  const item = chatRequest('核对峰值', 'c', 'r', '', { cluster: ' demo ', minutes: 60 })
  assert.deepEqual(item.scope, { cluster: 'demo', minutes: 60 })
  assert.equal(item.request_id, 'r')
  assert.ok(!('scope' in chatRequest('继续', 'c')))
})

test('an invalid selection cannot silently send unrestricted chat', () => {
  for (const minutes of [-1, 0, 1.5, 121, NaN]) {
    assert.throws(() => chatRequest('q', '', '', '', { cluster: 'c', minutes }))
  }
  assert.throws(() => chatRequest('q', '', '', '', { cluster: '  ', minutes: 30 }))
})

test('an alert always uses its server-side scope', () => {
  const body = chatRequest('q', 'c', 'r', 'alert', { cluster: 'other', minutes: 60 })
  assert.equal(body.alert_id, 'alert')
  assert.ok(!('scope' in body))
})
