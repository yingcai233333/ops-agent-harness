import assert from 'node:assert/strict'
import test from 'node:test'
import { readSse } from '../src/api/sse.ts'

const encoder = new TextEncoder()

test('joins split UTF-8 bytes and CRLF frames', async () => {
  const bytes = encoder.encode(
    ': heartbeat\r\n\r\nevent: final\r\ndata: {"text":"告警"}\r\n\r\n' +
      'event:done\r\ndata:{"saved":true}\r\n\r\n',
  )
  const stream = new ReadableStream({
    start(controller) {
      for (const byte of bytes) controller.enqueue(Uint8Array.of(byte))
      controller.close()
    },
  })
  const seen = []
  await readSse(stream, (event, data) => seen.push([event, data]))
  assert.deepEqual(seen, [
    ['final', { text: '告警' }],
    ['done', { saved: true }],
  ])
})

test('stops after done even when the next read would fail', async () => {
  let reads = 0
  let cancelled = false
  const stream = new ReadableStream(
    {
      pull(controller) {
        if (++reads === 1) {
          controller.enqueue(encoder.encode('event: done\ndata: {"saved":true}\n\n'))
        } else {
          controller.error(new Error('late TCP reset'))
        }
      },
      cancel() {
        cancelled = true
      },
    },
    { highWaterMark: 0 },
  )
  const seen = []
  await readSse(stream, (event, data) => seen.push([event, data]))
  assert.deepEqual(seen, [['done', { saved: true }]])
  assert.equal(reads, 1)
  assert.equal(cancelled, true)
  assert.equal(stream.locked, false)
})

test('does not accept an unfinished done frame', async () => {
  let reads = 0
  const stream = new ReadableStream(
    {
      pull(controller) {
        if (++reads === 1) controller.enqueue(encoder.encode('event: done\ndata: {"saved":tr'))
        else controller.error(new Error('connection interrupted before done'))
      },
    },
    { highWaterMark: 0 },
  )
  const seen = []
  await assert.rejects(
    readSse(stream, (event) => seen.push(event)),
    /connection interrupted/,
  )
  assert.deepEqual(seen, [])
  assert.equal(stream.locked, false)
})
