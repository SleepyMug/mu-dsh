import assert from 'node:assert/strict'
import { describe, it } from 'node:test'
import { clientAddress, trustList } from '../src/clients.ts'

describe('client addresses', () => {
  const trusted = trustList(['127.0.0.1', '10.0.0.0/8', '::1'])

  it('believes X-Forwarded-For only from trusted proxies, back to the first untrusted hop', () => {
    const cases: [string, string | string[] | undefined, string][] = [
      ['203.0.113.9', '1.2.3.4', '203.0.113.9'], // not a proxy: its header proves nothing
      ['127.0.0.1', undefined, '127.0.0.1'],
      ['127.0.0.1', '198.51.100.1, 203.0.113.7', '203.0.113.7'], // what the client wrote itself is skipped
      ['127.0.0.1', '198.51.100.1, 10.1.1.1', '198.51.100.1'], // through two trusted proxies
      ['::ffff:127.0.0.1', '198.51.100.1', '198.51.100.1'],
      ['127.0.0.1', 'garbage, 10.1.1.1', '10.1.1.1'], // stops at the last good entry
      ['127.0.0.1', ['1.1.1.1', '2.2.2.2'], '2.2.2.2'],
      ['::1', '2001:db8::1', '2001:db8::1'],
      ['127.0.0.1', '10.0.0.5', '10.0.0.5'], // all trusted: the farthest
    ]
    for (const [peer, forwarded, want] of cases) assert.equal(clientAddress(peer, forwarded, trusted), want, `${peer} ${String(forwarded)}`)
    assert.equal(clientAddress('127.0.0.1', '198.51.100.1', trustList([])), '127.0.0.1')
  })
})
