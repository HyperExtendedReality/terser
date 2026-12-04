import { expect, test } from 'claude-code/testing'

const FEED = {
  version: '1.2.0',
  enabled: true,
  shadow: false,
  lifetime: { saved_tok: 1681379, saved_usd: 7.82, events: 310, by_cat: [{ cat: 'read_dedup', saved_tok: 1295466, events: 61, pct: 99.8 }] },
  session: {
    saved_tok: 48200, saved_usd: 0.22, events: 12, by_cat: [],
    model: 'claude-opus-5-5', turns: 28, input_tok: 56, output_tok: 25088,
    cache_read_tok: 2796367, cache_write_tok: 204265, cost_usd: 1.98,
    ctx_fill: 0.61, ctx_window: 200000, peak_ctx: 122809, cache_hit: 0.93,
    tool_calls: 40, tool_errors: 1, grade: { letter: 'A', score: 100, reasons: [] },
  },
  features: { read_cache: true, loop_guard: false },
  routing: { enabled: false, model: 'haiku', verify: true, routed: 0, checked: 0, failed: 0, backed_off: false },
}

const BAND = { plugin: 'terser-hud', component: 'AbovePrompt', props: {
    hasSurvey: false, isCollapsed: false, isWorking: false, maxRows: 4, bodyColumns: 120,
    scroll: { offset: 0, bodyRows: 4 }, view: {},
  },
} as const
const PANE = {
  plugin: 'terser-hud', component: 'Pane', requestId: 'terser-hud',
  props: { title: 'Terser details', isFocused: false, bodyColumns: 80, placement: 'dock', scroll: { offset: 0, bodyRows: 40 }, view: {} },
} as const

async function setup(
  $: any,
  on: any,
  argvs: string[][] = [],
  result: { exitCode: number; stdout: string; stderr: string } = { exitCode: 0, stdout: JSON.stringify(FEED), stderr: '' },
  saves: unknown[] = [],
  commands: string[] = [],
  discover = false,
) {
  on('clock.every', () => ({ value: null }))
  on('ui.toast', () => ({ value: null }))
  on('command.register', () => ({ value: { command: 'terser-hud' } }))
  on('store.get', () => ({ value: undefined }))
  on('store.set', (_: unknown, e: unknown) => { saves.push(e); return { value: null } })
  on('ui.open', () => ({ value: { isPlaced: true } }))
  on('env.get', (_: unknown, e: { name: string }) => ({ value: e.name === 'TERSER_ROOT' && !discover ? 'C:/terser' : e.name === 'HOME' ? 'C:/home' : undefined }))
  on('fs.read', () => ({ value: JSON.stringify({ plugins: { 'terser@test': [
    { installPath: 'C:/old', lastUpdated: '2025-01-01' },
    { installPath: 'C:/missing', lastUpdated: '2026-01-01' },
  ] } }) }))
  on('fs.stat', (_: unknown, e: { path: string }) => ({ value: e.path?.includes('C:/old/') ? { kind: 'file', size: 10, mtimeMs: 1 } : null }))
  on('session.usage', () => ({ value: { rateLimits: [{ kind: 'five_hour', percentUsed: 92, resetsAt: null }] } }))
  on('session.info', () => ({ value: { transcriptPath: 'C:/t/abc.jsonl' } }))
  on('session.cwd', () => ({ value: 'C:/repo' }))
  on('process.run', (_: unknown, e: { argv: readonly string[] }) => {
    argvs.push([...e.argv])
    return { value: { isStdoutTruncated: false, isStderrTruncated: false, ...result } }
  })
  on('session.start', (_: unknown, e: { cwd: string }) => ({ cwd: e.cwd }))
  on('command.run', (_: unknown, e: { command: string }) => { commands.push(e.command); return { text: '' } })
  await $.session.start({ cwd: 'C:/repo', surface: 'desktop', isInteractive: true })
  await $.command.run({ command: 'terser-hud' })
}

test('band and pane show the Terser feed on every surface', async ($, on) => {
  const argvs: string[][] = []
  await setup($, on, argvs)
  expect(argvs.length > 0).toBe(true)
  expect(argvs[0]).toContain('--transcript')

  for (const surface of ['terminal', 'desktop', 'vscode', 'mobile'] as const) {
    const band = await $.ui.mount({ ...BAND, surface })
    expect(await band.find({ type: 'Text', text: /48\.2k/ })).toBeDefined()
    expect(await band.find({ key: 'details' })).toBeDefined()
    await band.unmount()

    const pane = await $.ui.mount({ ...PANE, surface })
    expect(await pane.find({ type: 'Text', text: /claude-opus-5-5/ })).toBeDefined()
    expect(await pane.find({ type: 'Text', text: /1\.7M/ })).toBeDefined()
    await pane.unmount()
  }
})

test('Hide removes the band', async ($, on) => {
  await setup($, on)
  const band = await $.ui.mount({ ...BAND, surface: 'desktop' })
  await band.press({ key: 'hide' })
  expect(await band.find({ key: 'details' })).toBeUndefined()
  await band.unmount()
})

test('the router dropdown switches Terser routing', async ($, on) => {
  const argvs: string[][] = []
  await setup($, on, argvs)
  for (const surface of ['terminal', 'desktop'] as const) {
    argvs.length = 0
    const band = await $.ui.mount({ ...BAND, surface })
    expect(await band.find({ key: 'router-model' })).toBeDefined()
    await band.select({ key: 'router-model', value: 'sonnet' })
    const cmds = argvs.map(a => a.slice(4).join(' '))
    expect(cmds).toContain('routing model sonnet')
    expect(cmds).toContain('routing on')
    argvs.length = 0
    await band.select({ key: 'router-model', value: 'off' })
    expect(argvs.map(a => a.slice(4).join(' '))).toContain('routing off')
    await band.unmount()

    argvs.length = 0
    const pane = await $.ui.mount({ ...PANE, surface })
    await pane.press({ key: 'settings' })
    await pane.select({ key: 'pane-router-effort', value: 'medium' })
    expect(argvs.map(a => a.slice(4).join(' '))).toContain('routing effort medium')
    await pane.unmount()
  }
})

test('a narrow dock keeps quality and routing accessible', async ($, on) => {
  await setup($, on)
  const band = await $.ui.mount({ ...BAND, props: { ...BAND.props, bodyColumns: 38 }, surface: 'desktop' })
  expect(await band.find({ key: 'details' })).toBeDefined()
  expect(await band.find({ key: 'router-model' })).toBeUndefined()
  await band.unmount()

  const pane = await $.ui.mount({ ...PANE, props: { ...PANE.props, bodyColumns: 38 }, surface: 'desktop' })
  await pane.press({ key: 'quality' })
  expect(await pane.find({ type: 'Text', text: /No avoidable rework/ })).toBeDefined()
  await pane.press({ key: 'settings' })
  expect(await pane.find({ key: 'pane-router-model' })).toBeDefined()
  await pane.press({ key: 'overview' })
  expect(await pane.find({ type: 'Text', text: /Retained savings/ })).toBeDefined()
  await pane.unmount()
})

test('a Python failure names the file and line', async ($, on) => {
  await setup($, on, [], {
    exitCode: 1,
    stdout: '',
    stderr: '  File "C:/x/runtime/cli.py", line 235\n    print("oops)\nSyntaxError: unterminated string literal (detected at line 235)',
  })
  const pane = await $.ui.mount({ ...PANE, surface: 'desktop' })
  expect(await pane.find({ type: 'Text', text: /cli\.py:235/ })).toBeDefined()
  await pane.unmount()
})


test('host limits are visible and slim mode reduces the band', async ($, on) => {
  await setup($, on)
  const band = await $.ui.mount({ ...BAND, surface: 'desktop' })
  expect(await band.find({ type: 'Text', text: /5-hour limit 92% used/ })).toBeDefined()
  await band.press({ key: 'size' })
  expect(await band.find({ key: 'size', label: 'Expand' })).toBeDefined()
  await band.unmount()
  const pane = await $.ui.mount({ ...PANE, surface: 'desktop' })
  expect(await pane.find({ type: 'Text', text: /92% used/ })).toBeDefined()
  expect(await pane.find({ type: 'Text', text: /Unavailable/ })).toBeDefined()
  await pane.unmount()
})

test('rejects malformed feed instead of showing a live snapshot', async ($, on) => {
  await setup($, on, [], { exitCode: 0, stdout: '[]', stderr: '' })
  const pane = await $.ui.mount({ ...PANE, surface: 'desktop' })
  expect(await pane.find({ type: 'Text', text: /bad feed output/ })).toBeDefined()
  await pane.unmount()
})

test('shows the reason reported by an error-only feed', async ($, on) => {
  await setup($, on, [], { exitCode: 0, stdout: JSON.stringify({ error: 'ValueError: snapshot failed' }), stderr: '' })
  const pane = await $.ui.mount({ ...PANE, surface: 'desktop' })
  expect(await pane.find({ type: 'Text', text: /ValueError: snapshot failed/ })).toBeDefined()
  await pane.unmount()
})

test('rejects malformed nested metrics and future schema versions', async ($, on) => {
  await setup($, on, [], { exitCode: 0, stdout: JSON.stringify({ ...FEED, schema_version: 2 }), stderr: '' })
  const pane = await $.ui.mount({ ...PANE, surface: 'desktop' })
  expect(await pane.find({ type: 'Text', text: /unsupported schema version/ })).toBeDefined()
  await pane.unmount()
})

test('rejects invalid category arrays before rendering', async ($, on) => {
  await setup($, on, [], { exitCode: 0, stdout: JSON.stringify({ ...FEED, session: { ...FEED.session, by_cat: [null] } }), stderr: '' })
  const pane = await $.ui.mount({ ...PANE, surface: 'desktop' })
  expect(await pane.find({ type: 'Text', text: /bad feed output/ })).toBeDefined()
  await pane.unmount()
})

test('size selection is persisted and dashboard and compact actions are available', async ($, on) => {
  const argvs: string[][] = []
  const saves: unknown[] = []
  const commands: string[] = []
  await setup($, on, argvs, undefined, saves, commands)
  const band = await $.ui.mount({ ...BAND, surface: 'desktop' })
  await band.press({ key: 'size' })
  expect(saves.length).toBe(1)
  await band.unmount()
  const pane = await $.ui.mount({ ...PANE, surface: 'desktop' })
  await pane.press({ key: 'dashboard' })
  await pane.press({ key: 'compact' })
  expect(argvs.some(argv => argv.includes('dashboard'))).toBe(true)
  expect(commands).toContain('compact')
  await pane.unmount()
})
