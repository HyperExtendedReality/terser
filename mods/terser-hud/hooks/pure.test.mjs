// Pure HUD logic checks; run with: node mods/terser-hud/hooks/pure.test.mjs
// These prove formatting/validation/switch logic only, not behavior inside the Claude host.
import { strict as assert } from 'node:assert'
import * as p from './pure.ts'

const base = { lifetime: { saved_tok: 1, events: 1, by_cat: [] } }
assert.equal(p.validateFeed(base), true)
assert.equal(p.validateFeed({ ...base, schema_version: 1 }), true)
assert.equal(p.validateFeed({ ...base, schema_version: 2 }), false, 'future schema rejected')
assert.equal(p.validateFeed({ ...base, session: { ctx_fill: -1 } }), false)
assert.equal(p.validateFeed({ ...base, session: { ctx_effective_fill: 1.5 } }), false)
assert.equal(p.validateFeed({ ...base, session: { ctx_window_source: 5 } }), false)
assert.equal(p.validateFeed({ ...base, session: { cost_usd: null, ctx_fill: null } }), true, 'unknown stays null')
assert.equal(p.validateFeed({ ...base, session: { saved_tok: NaN } }), false)
assert.equal(p.validateFeed({ ...base, unknown_future_field: [1] }), true, 'forward compatible')
assert.equal(p.validateFeed('x'), false)
assert.equal(p.validateFeed({ lifetime: { saved_tok: 1 } }), false, 'partial record')

// context window labelling: unknown is unknown, never 0 or a guess
assert.equal(p.contextFill({ ctx_fill: 0.5 }), 0.5)
assert.equal(p.contextFill({ ctx_fill: 0.5, ctx_effective_fill: null }), null)
assert.equal(p.contextFill({ ctx_fill: 0.5, ctx_effective_fill: 0.9 }), 0.9)
assert.equal(p.windowLabel({ ctx_window: 200000 }), '200k window')
assert.equal(p.windowLabel({ ctx_window: 1000000, ctx_effective_window: 400000, ctx_window_source: 'env CLAUDE_CODE_AUTO_COMPACT_WINDOW' }), '400k window (env CLAUDE_CODE_AUTO_COMPACT_WINDOW)')
assert.equal(p.windowLabel({ ctx_effective_window: null, ctx_window_source: 'unknown' }), 'window unknown')
assert.equal(p.pct(null), '–')

// accounting labels
const a = p.accountingLabels({ saved_tok: 5, saved_usd_quality: 'estimated', cost_usd: 1, cost_basis: 'standard API estimate', cache_warmth_remaining_s: 30, cache_expiry_basis: 'estimated TTL' }, { basis: 'configured reference rate', verified_at: '2026-01-01' })
assert.match(a.savings, /not provider-reported/)
assert.match(a.cache, /TTL estimate/)
assert.match(a.pricing, /verified 2026-01-01/)
assert.match(p.accountingLabels({}, null).savings, /retained history/)
assert.match(p.accountingLabels({ saved_tok: 1 }, { basis: 'x' }).pricing, /version unknown/)
assert.equal(p.accountingLabels({ saved_tok: 1 }, null).cache, 'cache expiry unknown')

// switches
const env = vars => async k => vars[k]
assert.deepEqual(await p.parseSwitches(env({})), { enabled: true, size: null, timeFormat: 'relative', animate: true })
assert.equal((await p.parseSwitches(env({ TERSER_HUD: '0' }))).enabled, false)
assert.equal((await p.parseSwitches(env({ TERSER_HUD: 'OFF' }))).enabled, false)
assert.equal((await p.parseSwitches(env({ TERSER_HUD_SIZE: 'slim' }))).size, 'slim')
assert.equal((await p.parseSwitches(env({ TERSER_HUD_SIZE: 'huge' }))).size, null)
assert.equal((await p.parseSwitches(env({ TERSER_HUD_TIME_FORMAT: 'clock' }))).timeFormat, 'clock')
assert.equal((await p.parseSwitches(env({ TERSER_HUD_ANIMATE: '0' }))).animate, false)
assert.equal((await p.parseSwitches(async () => { throw new Error('x') })).enabled, true, 'env failure leaves defaults')

// freshness
const now = 1_000_000_000_000
assert.equal(p.feedStatus(null, null, now), 'connecting')
assert.equal(p.feedStatus(null, 'e', now), 'unavailable')
assert.equal(p.feedStatus({ generated_at: now / 1000 - 10 }, null, now), 'fresh')
assert.equal(p.feedStatus({ generated_at: now / 1000 - 400 }, null, now), 'stale')
assert.equal(p.feedStatus({ generated_at: now / 1000 }, 'err', now), 'stale')
assert.match(p.feedAge(now / 1000 - 400, now), /stale/)
assert.equal(p.feedAge(null, now), 'Refresh time unavailable')
assert.match(p.feedAge(now / 1000, now, 'clock'), /^Updated \d\d:\d\d$/)

// discovery selection and duplicate migration
const reg = { plugins: { 'terser@m': [{ installPath: 'a', lastUpdated: '2025-01-01' }, { installPath: 'b', lastUpdated: '2026-01-01' }, { nope: 1 }], 'terser-hud@m': [{ installPath: 'h' }], 'x@m': [{ installPath: 'x' }] } }
assert.deepEqual(p.terserInstalls(reg).map(i => i.installPath), ['b', 'a'])
assert.deepEqual(p.terserInstalls(null), [])
assert.deepEqual(p.terserInstalls({ plugins: [] }), [])
assert.equal(p.duplicateHudInstalled(reg), true)
assert.equal(p.duplicateHudInstalled({ plugins: { 'terser@m': [] } }), false)

// failure text carries the error frame only, never the command line
const msg = p.pyError('Traceback\n  File "C:\\secret\\dir\\cli.py", line 9, in main\nValueError: boom', 1)
assert.equal(msg, 'ValueError: boom (cli.py:9)')
assert.ok(!msg.includes('secret'))
console.log('HUD pure checks passed')

// cache countdown: unknown stays unknown, monotone decrease, clamps at expiry, backwards clock never extends
const g = 1_000_000
assert.equal(p.cacheRemaining(null, g, g * 1000), null)
assert.equal(p.cacheRemaining(120, null, g * 1000), null)
assert.equal(p.cacheRemaining(120, g, (g + 30) * 1000), 90)
assert.equal(p.cacheRemaining(120, g, (g + 500) * 1000), 0, 'expired clamps at zero')
assert.equal(p.cacheRemaining(120, g, (g - 3600) * 1000), 120, 'clock moved backwards does not extend')
assert.equal(p.cacheRemaining(NaN, g, g * 1000), null)
// a new turn's feed re-anchors the countdown
assert.equal(p.cacheRemaining(300, g + 500, (g + 510) * 1000), 290)
console.log('HUD cache countdown checks passed')
