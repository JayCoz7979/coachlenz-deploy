// Second-device join QR code — Item 3 tests. Run: `npm test`. Fictional codes only.
// Item 1: the QR's encoded URL carries THIS game's join code.
// Item 2: (a) a valid code in the URL is read back (prefill value), (b) an invalid code is
//         returned as-is so the wrong-code path is unchanged, (c) no code => unchanged manual flow.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { buildJoinUrl, codeFromQuery, sanitizeJoinCode, JOIN_CODE_PARAM } from '../components/live/joinLink.ts'

test('(1) buildJoinUrl encodes the join code in the /live/join URL', () => {
  const url = buildJoinUrl('https://app.coachlenz.com', '7KQ3MP')
  assert.ok(url.includes('7KQ3MP'), `URL "${url}" should contain the code`)
  const u = new URL(url)
  assert.equal(u.pathname, '/live/join')
  assert.equal(u.searchParams.get(JOIN_CODE_PARAM), '7KQ3MP')
  // a trailing slash on the origin does not double the path separator
  assert.equal(buildJoinUrl('https://app.coachlenz.com/', '7KQ3MP'), url)
})

test('(2a) codeFromQuery recovers the code the QR encoded (prefill value, same sanitize as typing)', () => {
  const url = buildJoinUrl('https://app.coachlenz.com', '7KQ3MP')
  assert.equal(codeFromQuery(new URL(url).search), '7KQ3MP')
  // lower-case / punctuation that could ride along in a URL is normalized like the manual input
  assert.equal(codeFromQuery('?code=7kq3-mp'), '7KQ3MP')
  // the prefill value can never be something the manual input could not have produced
  assert.equal(codeFromQuery('?code=7kq3mp'), sanitizeJoinCode('7kq3mp'))
})

test('(2b) codeFromQuery does not validate — the wrong-code path stays today\u2019s behavior', () => {
  // A well-formed but non-matching code is returned verbatim; the reader adds no accept/reject
  // logic, so the join action + server produce exactly today's wrong-code message.
  assert.equal(codeFromQuery('?code=ZZZZ99'), 'ZZZZ99')
  assert.match(codeFromQuery('?code=zz zz 99'), /^[A-Z0-9]{0,8}$/)
})

test('(2c) no code in the URL is the unchanged manual flow', () => {
  assert.equal(codeFromQuery(''), '')
  assert.equal(codeFromQuery('?role=confirm'), '')
  assert.equal(codeFromQuery('?code='), '')
  // malformed query never throws — it degrades to the manual flow
  assert.equal(codeFromQuery('%%%'), '')
})
