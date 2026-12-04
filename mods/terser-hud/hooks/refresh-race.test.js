// Standalone Bun regression: exercises the real hook with a minimal host shim.
// Run: bun mods/terser-hud/hooks/refresh-race.test.js
import { strict as assert } from 'node:assert'
import { readFileSync } from 'node:fs'

let source = readFileSync(new URL('./register.tsx', import.meta.url), 'utf8')
source = source.replace(/^import [^\r\n]*\r?\n/gm, '')
const pureSource = readFileSync(new URL('./pure.ts', import.meta.url), 'utf8')
const transpiler = new Bun.Transpiler({ loader: 'tsx' })
const compiled = transpiler.transformSync(pureSource).replace(/^export /gm, '') + ';' + transpiler.transformSync(source)
  .replace('export const register', 'const register')
const state = new Map()
const hooks = new Map()
const timers = new Map()
const atom = (key, value) => { state.set(key.key, value); return key.key }
const read = async (_host, key) => state.get(key)
const update = async (_host, key, fn) => { state.set(key, fn(state.get(key))) }
const register = new Function('atom', 'read', 'update', compiled + '\nreturn register')(atom, read, update)
register((name, ...args) => hooks.set(name, args.at(-1)))

let finishOld
const pendingOld = new Promise(resolve => { finishOld = resolve })
const calls = []
function host(name, usage) {
  return {
    command: { register: async () => {} },
    store: { get: async () => undefined },
    ui: { open: async () => {} },
    clock: { every: (ms, fn) => timers.set(ms, fn) },
    env: { get: async key => key === 'TERSER_ROOT' ? 'C:/terser' : undefined },
    session: { usage: () => usage, info: async () => ({ sessionId: name }), cwd: async () => 'C:/repo' },
    process: { run: async argv => {
      calls.push(argv)
      return { exitCode: 0, stdout: JSON.stringify({ schema_version: 1, lifetime: { saved_tok: 0, events: 0, by_cat: [] }, session: { model: name } }), stderr: '' }
    } },
  }
}
const oldHost = host('old', pendingOld)
const newHost = host('new', Promise.resolve({ rateLimits: [{ kind: 'five_hour', percentUsed: 35 }] }))
const start = hooks.get('session.start')
await start(oldHost, {}, async e => e)
await start(newHost, {}, async e => e)
for (let i = 0; i < 20 && state.get('hud')?.session?.model !== 'new'; i++) await new Promise(r => setTimeout(r, 1))
assert.equal(state.get('hud')?.session?.model, 'new', 'new session must not wait for an old usage call')
assert.equal(state.get('limits')?.five?.percentUsed, 35)
finishOld({ rateLimits: [{ kind: 'five_hour', percentUsed: 99 }] })
await new Promise(r => setTimeout(r, 10))
assert.equal(state.get('hud')?.session?.model, 'new', 'late old feed must not overwrite current feed')
assert.equal(state.get('limits')?.five?.percentUsed, 35, 'late old limits must not overwrite current limits')
assert.ok(calls.some(argv => argv.includes('new')))
const beforeTick = calls.length
timers.get(90_000)()
for (let i = 0; i < 20 && calls.length === beforeTick; i++) await new Promise(r => setTimeout(r, 1))
assert.ok(calls.slice(beforeTick).some(argv => argv.includes('new')), 'timer must use the current host')

let failOld
const delayedFailure = new Promise(resolve => { failOld = resolve })
const failingHost = host('failing-old', Promise.resolve({ rateLimits: [] }))
failingHost.process.run = () => delayedFailure
await start(failingHost, {}, async e => e)
await new Promise(r => setTimeout(r, 5))
await start(newHost, {}, async e => e)
for (let i = 0; i < 20 && state.get('hud')?.session?.model !== 'new'; i++) await new Promise(r => setTimeout(r, 1))
failOld({ exitCode: 1, stdout: '', stderr: 'old session failure' })
await new Promise(r => setTimeout(r, 10))
assert.equal(state.get('fetchError'), null, 'late old errors must not mark the new feed stale')
assert.equal(state.get('hud')?.session?.model, 'new')
const errorHost = host('broken', Promise.resolve({ rateLimits: [] }))
errorHost.process.run = async () => ({ exitCode: 0, stdout: JSON.stringify({ error: 'ValueError: snapshot failed' }), stderr: '' })
await start(errorHost, {}, async e => e)
for (let i = 0; i < 20 && !state.get('fetchError'); i++) await new Promise(r => setTimeout(r, 1))
assert.equal(state.get('fetchError'), 'ValueError: snapshot failed', 'error-only feed must retain its diagnostic')
console.log('HUD session refresh race passed')
