// Standalone host-shim regression: bun mods/terser-hud/hooks/discovery.test.js
import { strict as assert } from 'node:assert'
import { readFileSync } from 'node:fs'

let source = readFileSync(new URL('./register.tsx', import.meta.url), 'utf8')
source = source.replace(/^import [^\r\n]*\r?\n/gm, '')
const pureSource = readFileSync(new URL('./pure.ts', import.meta.url), 'utf8')
const transpiler = new Bun.Transpiler({ loader: 'tsx' })
const compiled = transpiler.transformSync(pureSource).replace(/^export /gm, '') + ';' + transpiler.transformSync(source)
  .replace('export const register', 'const register')
const runCli = new Function('atom', 'read', 'update', compiled + '\nreturn runCli')(
  () => null, () => null, () => null,
)

function host(env, registry, files = [], execute = async () => ({ exitCode: 0, stdout: 'ok', stderr: '' })) {
  const reads = [], calls = []
  return {
    reads, calls,
    env: { get: async key => env[key] },
    fs: {
      read: async path => { reads.push(path); if (registry == null) throw Error('missing'); return registry },
      stat: async path => { if (!files.includes(path)) throw Error('missing'); return { kind: 'file' } },
    },
    process: { run: async (argv, opts) => { calls.push({ argv, opts }); return execute(argv, opts) } },
  }
}

const reg = JSON.stringify({ plugins: {
  'terser@marketplace': [
    { installPath: 'C:\\old', lastUpdated: '2025-01-01T00:00:00Z' },
    { installPath: 'C:\\stale', lastUpdated: '2027-01-01T00:00:00Z' },
    { installPath: 'C:\\new', lastUpdated: '2026-01-01T00:00:00Z' },
  ],
  'other@marketplace': [{ installPath: 'C:\\other' }],
} })
const windows = host({ USERPROFILE: 'C:/Users/test', CLAUDE_CONFIG_DIR: 'D:/alternate/' }, reg,
  ['C:\\new/runtime/cli.py', 'C:\\old/runtime/cli.py'])
assert.equal((await runCli(windows, ['hud'])).ok, true)
assert.deepEqual(windows.reads, ['D:/alternate/plugins/installed_plugins.json'])
assert.equal(windows.calls[0].argv[3], 'C:/new/runtime/cli.py')
const unix = host({ HOME: '/home/test' }, JSON.stringify({ plugins: { 'terser@x': [{ installPath: '/opt/terser' }] } }), ['/opt/terser/runtime/cli.py'])
assert.equal((await runCli(unix, ['hud'])).ok, true)
assert.equal(unix.reads[0], '/home/test/.claude/plugins/installed_plugins.json')
const explicit = host({ TERSER_ROOT: 'D:\\custom', TERSER_PYTHON: 'D:\\Python\\python.exe' }, null)
assert.equal((await runCli(explicit, ['hud'])).ok, true)
assert.equal(explicit.reads.length, 0)
assert.equal(explicit.calls[0].argv[0], 'D:\\Python\\python.exe')
assert.equal(explicit.calls[0].argv[3], 'D:/custom/runtime/cli.py')
assert.match((await runCli(host({ HOME: '/h' }, '{bad'), [])).error, /registry/)
assert.match((await runCli(host({ HOME: '/h' }, JSON.stringify({ plugins: [] })), [])).error, /Invalid Claude plugin registry/)
assert.match((await runCli(host({ HOME: '/h' }, reg), [])).error, /stale/)
assert.match((await runCli(host({}, null), [])).error, /CLAUDE_CONFIG_DIR/)
const absent = host({ TERSER_ROOT: '/r' }, null, [], async () => { throw Error('not found') })
assert.match((await runCli(absent, [])).error, /install Python or set TERSER_PYTHON/)
assert.equal(absent.calls.length, 3)
const failed = host({ TERSER_ROOT: '/r' }, null, [], async () => ({ exitCode: 2, stdout: '', stderr: 'bad configuration' }))
assert.match((await runCli(failed, [])).error, /bad configuration/)
assert.equal(failed.calls.length, 1, 'a started interpreter failure should be surfaced')
// Host plugin root wins over the registry: bundled (root is Terser) and checkout (two up).
const bundled = host({ HOME: '/h' }, null, ['/p/terser/runtime/cli.py'])
bundled.plugin = { root: '/p/terser/' }
assert.equal((await runCli(bundled, ['hud'])).ok, true)
assert.equal(bundled.reads.length, 0, 'bundled root needs no registry')
assert.equal(bundled.calls[0].argv[3], '/p/terser/runtime/cli.py')
const checkout = host({ HOME: '/h' }, null, ['/p/terser/runtime/cli.py'])
checkout.plugin = { root: '/p/terser/mods/terser-hud' }
assert.equal((await runCli(checkout, ['hud'])).ok, true)
assert.equal(checkout.calls[0].argv[3], '/p/terser/runtime/cli.py')
const override = host({ TERSER_ROOT: '/o' }, null, ['/p/terser/runtime/cli.py'])
override.plugin = { root: '/p/terser' }
await runCli(override, ['hud'])
assert.equal(override.calls[0].argv[3], '/o/runtime/cli.py', 'TERSER_ROOT stays the explicit override')
console.log('HUD discovery checks passed')
