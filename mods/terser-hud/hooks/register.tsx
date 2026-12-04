import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register, RenderChildren } from 'claude-code'

import type { Cat, Hud } from '../types'
import { accountingLabels, contextFill, ctxColor, duplicateHudInstalled, feedAge, feedStatus, gradeColor, meter, parseSwitches, pct, pyError, terserInstalls, tok, usd, validateFeed, windowLabel } from './pure'
import type { Switches } from './pure'

const PANE = 'terser-hud'

const hud = atom({ plugin: 'terser-hud', key: 'hud' } as const, null, { shape: 'hud-1' })
const fetchError = atom({ plugin: 'terser-hud', key: 'fetchError' } as const, null)
const isHidden = atom({ plugin: 'terser-hud', key: 'isHidden' } as const, false)
const limits = atom({ plugin: 'terser-hud', key: 'limits' } as const, null)
const slim = atom({ plugin: 'terser-hud', key: 'slim' } as const, false)
const nowMs = atom({ plugin: 'terser-hud', key: 'nowMs' } as const, 0)
const panePage = atom({ plugin: 'terser-hud', key: 'panePage' } as const, 'overview')
// Session-scoped: set once the pane auto-opened, so a hot reload doesn't reopen a pane the person closed.
const autoOpened = atom({ plugin: 'terser-hud', key: 'autoOpened' } as const, false)

// ---------------------------------------------------------------- formatting

const CAT_LABEL: Record<string, string> = {
  read_dedup: 'Read dedup',
  read_outline: 'Outline-first reads',
  read_delta: 'Read deltas',
  output_compress: 'Output compression',
  fts_sandbox: 'FTS sandbox',
  cmd_delta: 'Command deltas',
  form_repair: 'Form repair',
  mcp_refetch: 'MCP refetch guard',
}
const catLabel = (c: string) => CAT_LABEL[c] ?? c.replace(/_/g, ' ')
const FEATURE_LABEL: Record<string, string> = {
  read_cache: 'Read cache',
  delta_diff: 'Delta reads',
  outline_first: 'Outline first',
  form_repair: 'Form repair',
  bash_compress: 'Shell compress',
  cmd_delta: 'Cmd deltas',
  fts_sandbox: 'FTS sandbox',
  loop_guard: 'Loop guard',
  mcp_refetch_guard: 'MCP refetch',
  repo_map: 'Repo map',
  index_auto_reindex: 'Auto reindex',
  toolprune: 'Tool prune',
  code_discipline: 'Code discipline',
}
const savingsMeta = (value: number | null | undefined) => value == null ? '' : ` · ${usd(value)} at input rate`
const validFeed = (value: unknown): value is Hud => validateFeed(value)
let switches: Switches = { enabled: true, size: null, timeFormat: 'relative', animate: true }
const mode = (data: Hud | null, err: string | null) =>
  err ? (data ? 'Stale snapshot' : 'Unavailable')
    : !data ? 'Connecting' : feedStatus(data, null, Date.now()) === 'stale' ? 'Stale snapshot' : data.enabled === false ? 'Disabled' : data.shadow ? 'Shadow mode' : 'Live telemetry'

// ---------------------------------------------------------------- data feed

let refreshing: { generation: number; promise: Promise<void> } | null = null
let ticking = false
let generation = 0
let activeEngine: EngineInterface | null = null
let sizeChanged = false
let dashboardRunning = false
let compactRunning = false
let duplicateNotice = ''

type CliResult = { ok: true; stdout: string } | { ok: false; error: string }

/** Runs `cli.py <args>` with the first Python that starts; reports the first real failure. */
async function runCli($: EngineInterface, cliArgs: string[], timeoutMs = 20000): Promise<CliResult> {
  // Order: TERSER_ROOT override, the host plugin root, then Claude's plugin registry.
  let root = await $.env.get('TERSER_ROOT')
  let discoveryError = 'Terser installation not found. Install Terser or set TERSER_ROOT.'
  if (!root) {
    // Shipped inside Terser (hooks/hooks.json `modules`), the host's plugin root is Terser
    // itself; loaded from a checkout (mods/terser-hud) it is two folders up. Checked first
    // because it needs no registry and matches the running version (also works with --plugin-dir).
    let hostRoot = ''
    try { hostRoot = String(($ as any).plugin?.root ?? '').replace(/[\\/]+$/, '') } catch { /* no plugin root */ }
    const parts = hostRoot.split(/[\\/]/)
    for (const dir of [hostRoot, parts.length > 2 ? parts.slice(0, -2).join('/') : '']) {
      if (!dir) continue
      try {
        const stat = await $.fs.stat(`${dir}/runtime/cli.py`)
        if (stat && stat.kind === 'file') { root = dir; break }
      } catch { /* not a Terser root */ }
    }
  }
  if (!root) {
    try {
      const home = (await $.env.get('USERPROFILE')) || (await $.env.get('HOME')) || ''
      const config = (await $.env.get('CLAUDE_CONFIG_DIR')) || (home ? `${home}/.claude` : '')
      if (config) {
        let registry: any
        try {
          registry = JSON.parse(await $.fs.read(`${config.replace(/[\\/]+$/, '')}/plugins/installed_plugins.json`))
        } catch {
          return { ok: false, error: 'Cannot read Claude plugin registry. Check CLAUDE_CONFIG_DIR or set TERSER_ROOT.' }
        }
        if (!registry || typeof registry !== 'object' || Array.isArray(registry) ||
            !registry.plugins || typeof registry.plugins !== 'object' || Array.isArray(registry.plugins)) {
          return { ok: false, error: 'Invalid Claude plugin registry. Repair the plugin installation or set TERSER_ROOT.' }
        }
        const installs = terserInstalls(registry)
        if (duplicateHudInstalled(registry)) duplicateNotice = 'A separate terser-hud plugin is installed; uninstall it to avoid a duplicate band.'
        for (const install of installs) {
          try {
            const stat = await $.fs.stat(`${install.installPath.replace(/[\\/]+$/, '')}/runtime/cli.py`)
            if (!stat || stat.kind !== 'file') continue
            root = install.installPath
            break
          } catch { /* Stale registry entry; try the next installation. */ }
        }
        if (installs.length && !root) discoveryError = 'Terser registry entries are stale or missing runtime/cli.py. Repair the plugin or set TERSER_ROOT.'
      } else {
        discoveryError = 'Claude configuration directory unavailable. Set CLAUDE_CONFIG_DIR or TERSER_ROOT.'
      }
    } catch { discoveryError = 'Claude plugin discovery failed. Check CLAUDE_CONFIG_DIR or set TERSER_ROOT.' }
  }
  if (!root) return { ok: false, error: discoveryError }
  root = root.replace(/\\/g, '/')
  const custom = await $.env.get('TERSER_PYTHON')
  let firstErr: string | null = null
  for (const py of custom ? [custom] : ['python', 'python3', 'py']) {
    try {
      const ran = await $.process.run([py, '-X', 'utf8', `${root}/runtime/cli.py`, ...cliArgs], {
        timeoutMs,
        env: { PYTHONUTF8: '1', PYTHONIOENCODING: 'utf-8' },
      })
      if (ran.exitCode === 0) return { ok: true, stdout: ran.stdout }
      // The interpreter started and Terser itself failed: another Python would fail the same way.
      return { ok: false, error: `${py}: ${pyError(ran.stderr, ran.exitCode)}` }
    } catch (err) {
      firstErr ??= `${py}: ${err instanceof Error ? err.message : String(err)}`
    }
  }
  return { ok: false, error: `Python unavailable; install Python or set TERSER_PYTHON.${firstErr ? ` ${firstErr}` : ''}` }
}

async function refresh($: EngineInterface): Promise<void> {
  const requestGeneration = generation
  if (!switches.enabled) return
  if (refreshing?.generation === requestGeneration) return refreshing.promise
  const request = (async () => {
    try {
      try {
        const usage = await $.session.usage()
        const records = Array.isArray(usage?.rateLimits) ? usage.rateLimits : []
        const findLimit = (kind: string) => {
          const value = records.find((entry: any) => entry?.kind === kind)
          return value && typeof value.percentUsed === 'number' && Number.isFinite(value.percentUsed) && value.percentUsed >= 0 && value.percentUsed <= 100
            ? { percentUsed: value.percentUsed, resetsAt: typeof value.resetsAt === 'string' ? value.resetsAt : null } : null
        }
        await update($, limits, previous => requestGeneration === generation ? ({ five: findLimit('five_hour'), week: findLimit('seven_day') }) : previous)
      } catch { await update($, limits, previous => requestGeneration === generation ? null : previous) }
      if (requestGeneration !== generation) return
      const info = await $.session.info()
      const { transcriptPath } = info
      const cwd = await $.session.cwd()
      if (requestGeneration !== generation) return
      const args = ['--host', 'claude', 'hud', '--json', '--cwd', cwd]
      if (transcriptPath) args.push('--transcript', transcriptPath)
      else if ('sessionId' in info && typeof info.sessionId === 'string') args.push('--session', info.sessionId)
      const ran = await runCli($, args)
      if (!ran.ok) {
        await update($, fetchError, previous => requestGeneration === generation ? ran.error.slice(0, 240) : previous)
        return
      }
      const line = ran.stdout.trim().split(/\r?\n/).pop() ?? ''
      let data: Hud
      try {
        const parsed: unknown = JSON.parse(line)
        // The CLI emits an error-only object if snapshot generation throws.
        // Recognize it before validating the required successful-feed fields.
        if (parsed && typeof parsed === 'object' && !Array.isArray(parsed) &&
            typeof (parsed as { error?: unknown }).error === 'string' &&
            (parsed as { lifetime?: unknown }).lifetime == null) {
          const message = (parsed as { error: string }).error.slice(0, 240)
          await update($, fetchError, previous => requestGeneration === generation ? message : previous)
          return
        }
        if (!validFeed(parsed)) throw new Error('invalid feed')
        data = parsed
      } catch {
        await update($, fetchError, previous => requestGeneration === generation ? 'bad feed output or unsupported schema version' : previous)
        return
      }
      if (requestGeneration !== generation) return
      await update($, hud, previous => requestGeneration === generation ? data : previous)
      await update($, fetchError, previous => requestGeneration === generation ? null : previous)
    } catch (err) {
      await update($, fetchError, previous => requestGeneration === generation ? (err instanceof Error ? err.message : String(err)).slice(0, 240) : previous)
    } finally {
      if (refreshing?.generation === requestGeneration) refreshing = null
    }
  })()
  refreshing = { generation: requestGeneration, promise: request }
  return request
}

// ---------------------------------------------------------------- router

const MODEL_OPTIONS = [
  { value: 'off', label: 'Off' },
  { value: 'haiku', label: 'Haiku' },
  { value: 'sonnet', label: 'Sonnet' },
  { value: 'opus', label: 'Opus' },
  { value: 'fable', label: 'Fable' },
] as const
const EFFORT_OPTIONS = [
  { value: 'low', label: 'Low effort' },
  { value: 'medium', label: 'Medium effort' },
  { value: 'high', label: 'High effort' },
  { value: 'xhigh', label: 'X-High effort' },
  { value: 'max', label: 'Max effort' },
  { value: 'inherit', label: 'Inherit effort' },
] as const

const modelValue = (data: Hud | null): string => (!data?.routing?.enabled ? 'off' : data.routing.model || 'haiku')
const effortValue = (data: Hud | null): string => data?.routing?.effort || 'inherit'
const withCurrent = (opts: readonly { value: string; label: string }[], current: string) =>
  opts.some(o => o.value === current) ? [...opts] : [...opts, { value: current, label: current }]
const supportedOptions = (opts: typeof MODEL_OPTIONS | typeof EFFORT_OPTIONS, available: string[] | undefined, always: string) =>
  available ? opts.filter(option => option.value === always || available.includes(option.value)) : opts

async function runSteps($: EngineInterface, steps: string[][], ok: string): Promise<void> {
  for (const step of steps) {
    const ran = await runCli($, step)
    if (!ran.ok) {
      $.ui.toast(`Terser router: ${ran.error}`)
      await update($, fetchError, () => ran.error.slice(0, 240))
      return
    }
  }
  $.ui.toast(ok)
  await refresh($)
}

const setModel = ($: EngineInterface, value: string) =>
  value === 'off'
    ? runSteps($, [['routing', 'off']], 'Terser low-cost routing off')
    : runSteps($, [['routing', 'model', value], ['routing', 'on']], `Terser routes simple lookups to ${value}`)

const setEffort = ($: EngineInterface, value: string) =>
  runSteps($, [['routing', 'effort', value]], `Routed subagents: ${value} effort`)

const openPane = ($: EngineInterface) => $.ui.open({ id: PANE, title: 'Terser' })

async function toggleSize($: EngineInterface): Promise<void> {
  sizeChanged = true
  const value = !(await read($, slim))
  await update($, slim, () => value)
  try { await $.store.set('band-size', value ? 'slim' : 'full') } catch { $.ui.toast('Band size could not be saved.') }
}

/** Best-effort failure record; Python redacts paths/secrets and bounds the log. Never throws. */
async function logAction($: EngineInterface, action: string, detail: string): Promise<void> {
  try { await runCli($, ['hud', '--log-action', action, '--failed', '--detail', detail.slice(0, 160)], 5000) } catch { /* diagnostics only */ }
}

async function openDashboard($: EngineInterface): Promise<void> {
  if (dashboardRunning) return
  dashboardRunning = true
  try {
    const result = await runCli($, ['--host', 'claude', 'dashboard'], 300000)
    if (!result.ok) void logAction($, 'dashboard', result.error)
    $.ui.toast(result.ok ? 'Dashboard generated; opening was requested.' : `Could not generate dashboard: ${result.error}`)
  } finally { dashboardRunning = false }
}

async function compactSession($: EngineInterface): Promise<void> {
  if (compactRunning) return
  compactRunning = true
  try { await $.command.run({ command: 'compact' }) }
  catch { void logAction($, 'compact', 'host command.run failed'); $.ui.toast('Could not start compaction.') }
  finally { compactRunning = false; void refresh($) }
}

// ---------------------------------------------------------------- hooks

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    const startGeneration = ++generation
    activeEngine = $
    switches = await parseSwitches(key => $.env.get(key))
    if (!switches.enabled) return next(e)
    // Clear old session data before waiting on registration or storage, and
    // re-check inside each update in case another start interleaves.
    await update($, hud, previous => startGeneration === generation ? null : previous)
    await update($, fetchError, previous => startGeneration === generation ? null : previous)
    await update($, limits, previous => startGeneration === generation ? null : previous)
    await $.command.register({
      name: 'terser-hud',
      description: 'Open the Terser details pane (savings, usage, cost, router, engines)',
    })
    if (startGeneration !== generation) return next(e)
    if (!sizeChanged) {
      try {
        const stored = await $.store.get('band-size')
        const wanted = switches.size ?? stored
        if (!sizeChanged && (wanted === 'slim' || wanted === 'full')) await update($, slim, () => wanted === 'slim')
      } catch { /* A missing store leaves the default intact. */ }
    }
    if (startGeneration !== generation) return next(e)
    // A slow or hung request from the previous session must not block this one.
    void refresh($)
    // Show the details pane on every new session. Not awaited: with no surface attached
    // yet, the open waits for one.
    if (!(await read($, autoOpened))) {
      await update($, autoOpened, () => true)
      void openPane($).catch(() => {})
    }
    // Keep the band current between turns (savings land from hooks outside turns too).
    if (!ticking) {
      ticking = true
      $.clock.every(90_000, () => { if (activeEngine) void refresh(activeEngine) })
      if (switches.animate) $.clock.every(1_000, () => void (async () => {
        const engine = activeEngine
        if (!engine) return
        const snapshot = await read(engine, hud)
        if (snapshot?.session?.cache_warmth_remaining_s != null) await update(engine, nowMs, () => Date.now())
      })())
    }
    return next(e)
  })

  on('command.run', { command: 'terser-hud' }, async $ => {
    await update($, isHidden, () => false)
    await refresh($)
    await openPane($)
    return { text: 'Terser details opened.' }
  })

  on('turn.complete', async ($, e, next) => {
    const done = await next(e)
    void refresh($)
    return done
  })

  on('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    if (!switches.enabled) return next(e)
    if (e.props.hasSurvey || (await read($, isHidden))) return next(e)
    const data = await read($, hud)
    const err = await read($, fetchError)
    const usageLimits = await read($, limits)
    const clock = await read($, nowMs)
    const isSlim = await read($, slim)
    const currentMs = await read($, nowMs)
    const { Box, Text, Button, Select } = $.ui.resolve(e)
    const s = data?.session
    const remaining = s?.cache_warmth_remaining_s == null || data?.generated_at == null ? null : Math.max(0, s.cache_warmth_remaining_s - Math.floor(Math.max(0, (currentMs || Date.now()) / 1000 - data.generated_at)))
    const retained = s?.saved_tok == null
    const width = e.props.bodyColumns ?? 80
    const wide = width >= 96
    const showRouter = width >= 80 && data?.routing && data.routing.supported !== false
    const showMode = !data || err || data.enabled === false || data.shadow
    const activeModel = modelValue(data)
    const urgentLimit = [usageLimits?.five && ['5-hour', usageLimits.five] as const, usageLimits?.week && ['Weekly', usageLimits.week] as const]
      .find(item => item && item[1].percentUsed >= 90)
    const cachedWarning = s?.urgent_action?.startsWith('Estimated prompt cache TTL may expire')
    const urgent = urgentLimit ? `${urgentLimit[0]} limit ${Math.round(urgentLimit[1].percentUsed)}% used` : cachedWarning
      ? (remaining != null && remaining > 0 ? `Estimated prompt cache TTL may expire in ${remaining}s.` : '')
      : s?.urgent_action

    return (
      <Box flexDirection="row" alignItems="center" columnGap={1} flexWrap="wrap" paddingX={1}>
        <Text color="claude" bold>◆ Terser</Text>
        {showMode && <Text color={err || data ? 'warning' : 'subtle'}>{mode(data, err)}</Text>}
        {data && (
          <Text>
            <Text color="success" bold tabular>{tok(s?.saved_tok ?? data.lifetime?.saved_tok)}</Text>
            <Text color="subtle">{retained ? ' retained' : ' saved'}</Text>
            {wide && s?.saved_usd != null && <Text color="subtle">{savingsMeta(s.saved_usd)}</Text>}
          </Text>
        )}
        {width >= 48 && contextFill(s) != null && (
          <Text>
            <Text color="subtle">Context </Text>
            <Text color={ctxColor(contextFill(s))} tabular>{wide ? `${meter(contextFill(s) ?? 0, 5)} ${pct(contextFill(s))}` : pct(contextFill(s))}</Text>
          </Text>
        )}
        {!isSlim && wide && (s?.cache_hit != null || remaining != null) && <Text color="subtle">Cache {pct(s?.cache_hit)}{remaining != null ? ` (est. ${Math.floor(remaining / 60)}:${String(remaining % 60).padStart(2, '0')} left)` : ''}</Text>}
        {urgent ? <Text color="warning">{urgent}</Text> : null}
        {!isSlim && wide && usageLimits?.five && <Text color="subtle">5-hour {Math.round(usageLimits.five.percentUsed)}%</Text>}
        {!isSlim && wide && usageLimits?.week && <Text color="subtle">Weekly {Math.round(usageLimits.week.percentUsed)}%</Text>}
        {wide && s?.cost_usd != null && <Text tabular>{usd(s.cost_usd)} <Text color="subtle">est.</Text></Text>}
        {width >= 66 && s?.grade && <Text color={gradeColor(s.grade.letter)} bold>Grade {s.grade.letter}</Text>}
        <Box flexGrow={1} />
        {showRouter && (
          <Select key="router-model" label="Router" options={withCurrent(supportedOptions(MODEL_OPTIONS, data.routing?.available_models, 'off'), activeModel)} value={activeModel} onSelect={value => setModel($, value)} />
        )}
        {showRouter && wide && activeModel !== 'off' && (
          <Select key="router-effort" options={withCurrent(supportedOptions(EFFORT_OPTIONS, data.routing?.available_efforts, 'inherit'), effortValue(data))} value={effortValue(data)} onSelect={value => setEffort($, value)} />
        )}
        <Button key="size" label={isSlim ? 'Expand' : 'Slim'} plain onPress={() => toggleSize($)} />
        <Button key="details" label="Details" variant="secondary" onPress={() => void openPane($)} />
        <Button key="hide" label="Hide" plain dimColor onPress={() => update($, isHidden, () => true)} />
      </Box>
    )
  })

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const { Box, Text, Button, Select } = $.ui.resolve(e)
    const data = await read($, hud)
    const err = await read($, fetchError)
    const bandHidden = await read($, isHidden)
    const currentPage = await read($, panePage)
    const usageLimits = await read($, limits)
    const s = data?.session
    const lt = data?.lifetime
    const cols = e.props.bodyColumns ?? 80
    const cardWidth = cols >= 76 ? Math.floor((cols - 1) / 2) : cols
    const tileCount = cols >= 76 ? 4 : cols >= 34 ? 2 : 1
    const tileWidth = Math.floor((cols - tileCount + 1) / tileCount)

    const card = (key: string, title: string, children: RenderChildren, color = 'claude') => (
      <Box key={key} flexDirection="column" borderStyle="round" borderColor="subtle" paddingX={1} width={cardWidth} marginBottom={1}>
        <Text bold color={color}>{title}</Text>
        {children}
      </Box>
    )
    const row = (label: string, value: string, color?: string) => (
      <Box key={label} flexDirection="row" flexWrap="wrap" justifyContent="space-between" columnGap={1}>
        <Text color="subtle" wrap="wrap">{label}</Text>
        <Text color={color} tabular wrap="wrap">{value}</Text>
      </Box>
    )
    const tile = (label: string, value: string, sub: string, color?: string) => (
      <Box key={label} flexDirection="column" borderStyle="round" borderColor="subtle" paddingX={1} width={tileWidth}>
        <Text color="subtle" size="caption" wrap="wrap">{label}</Text>
        <Text color={color} bold size="heading" tabular>{value}</Text>
        <Text color="subtle" size="caption" wrap="wrap">{sub}</Text>
      </Box>
    )
    const catRows = (cats: Cat[] | undefined) => {
      if (!cats?.length) return <Text color="subtle">No savings recorded yet.</Text>
      return cats.map(c => (
        <Box key={c.cat} flexDirection="column" marginTop={1}>
          {row(catLabel(c.cat), `${tok(c.saved_tok)} tokens`, 'success')}
          <Text color="success">{meter(c.pct / 100, Math.min(28, Math.max(1, cardWidth - 4)), '━', '─')}</Text>
          <Text color="subtle" size="caption">{c.pct}% fewer tokens · {c.events} events</Text>
        </Box>
      ))
    }

    const header = (
      <Box flexDirection="row" flexWrap="wrap" alignItems="center" columnGap={1} marginBottom={1}>
        <Text bold color="claude" size="heading">◆ Terser</Text>
        <Text color={err || data?.enabled === false || data?.shadow ? 'warning' : data ? 'success' : 'subtle'}>
          {mode(data, err)}
        </Text>
        <Box flexGrow={1} />
        <Button key="refresh" label="Refresh" variant="secondary" onPress={() => refresh($)} />
        <Button key="dashboard" label="Dashboard" plain onPress={() => void openDashboard($)} />
        <Button key="compact" label="Compact" plain onPress={() => void compactSession($)} />
        {bandHidden && <Button key="band" label="Show band" plain onPress={() => update($, isHidden, () => false)} />}
      </Box>
    )

    if (!data) {
      return (
        <Box flexDirection="column">
          {header}
          <Text color={err ? 'warning' : 'subtle'} wrap="wrap">{err ? `Could not load Terser stats. ${err}` : 'Loading Terser stats…'}</Text>
        </Box>
      )
    }

    const grade = s?.grade
    const retained = s?.saved_tok == null
    const saved = s?.saved_tok ?? lt?.saved_tok
    const cached = s?.cache_hit == null ? '' : `${pct(s.cache_hit)} cache hit`
    const contextMeta = [windowLabel(s), cached].filter(Boolean).join(' · ')
    const promptTok = s?.input_tok == null || s?.cache_read_tok == null || s?.cache_write_tok == null
      ? null : s.input_tok + s.cache_read_tok + s.cache_write_tok
    const pr = data.price
    const features = Object.entries(data.features ?? {})
    const r = data.routing
    const activeModel = modelValue(data)

    return (
      <Box flexDirection="column">
        {header}
        {err && <Text color="warning" wrap="wrap">Last refresh failed. {err}</Text>}
        {duplicateNotice && <Text color="warning" wrap="wrap">{duplicateNotice}</Text>}
        <Text color="subtle" wrap="wrap">{(() => { const a = accountingLabels(s, data.price); return `${a.savings} · ${a.cost} · ${a.cache} · ${a.pricing}` })()}</Text>
        <Text color="subtle">{feedAge(data.generated_at, clock || Date.now(), switches.timeFormat)}</Text>
        {s?.error && <Text color="warning" wrap="wrap">Session telemetry is limited. {s.error}</Text>}

        <Box flexDirection="row" flexWrap="wrap" columnGap={1} rowGap={1} marginBottom={1}>
          {tile(retained ? 'Retained savings' : 'Session savings', saved == null ? '—' : tok(saved), `Estimated tokens${savingsMeta(retained ? data.lifetime?.saved_usd : (s?.saved_usd))}`, 'success')}
          {tile('Context used', pct(contextFill(s)), contextMeta || (contextFill(s) == null ? 'Awaiting context' : ''), ctxColor(contextFill(s)))}
          {tile('Est. API cost', usd(s?.cost_usd), s?.turns == null ? 'Awaiting usage' : `${tok(promptTok)} in · ${tok(s.output_tok)} out`)}
          {tile('Session quality', grade?.letter ?? '—', grade ? `${grade.score} / 100` : 'Awaiting turns', gradeColor(grade?.letter))}
        </Box>

        <Box flexDirection="row" flexWrap="wrap" columnGap={1} marginBottom={1}>
          {(['overview', 'quality', 'settings'] as const).map(page => {
            const label = page === 'overview' ? 'Overview' : page === 'quality' ? 'Quality' : 'Settings'
            const selection = currentPage === page ? { variant: 'secondary' } as const : { plain: true } as const
            return <Button key={page} label={label} {...selection} onPress={() => update($, panePage, () => page)} />
          })}
        </Box>

        {currentPage === 'overview' && (
          <Box flexDirection="row" flexWrap="wrap" columnGap={1}>
            {!retained && card('session-savings', 'Session savings', catRows(s?.by_cat), 'success')}
            {card('usage', 'API usage', s?.turns != null || s?.model ? (
              <Box flexDirection="column">
                {s.model && <Text color="subtle" wrap="wrap">{s.model}</Text>}
                {row('Turns', String(s.turns ?? '—'))}
                {row('Uncached input', tok(s.input_tok))}
                {row('Cache read', tok(s.cache_read_tok))}
                {row('Cache write', tok(s.cache_write_tok))}
                {row('Output', tok(s.output_tok))}
                {row('Prompt total', tok(promptTok))}
                {row('Cache hit rate', pct(s.cache_hit), (s.cache_hit ?? 0) >= 0.8 ? 'success' : undefined)}
                {row('Peak context', s.peak_ctx == null ? '—' : tok(s.peak_ctx))}
                {contextFill(s) != null && <Text color={ctxColor(contextFill(s))}>{meter(contextFill(s) ?? 0, Math.min(28, Math.max(1, cardWidth - 4)))}</Text>}
              </Box>
            ) : <Text color="subtle" wrap="wrap">Usage appears when a session transcript is available.</Text>, 'suggestion')}
            {card('limits', 'Plan limits', (
              <Box flexDirection="column">
                {(['five', 'week'] as const).map(key => {
                  const limit = usageLimits?.[key]
                  const label = key === 'five' ? '5-hour' : 'Weekly'
                  const date = limit?.resetsAt ? new Date(limit.resetsAt) : null
                  const reset = date && !Number.isNaN(date.getTime()) ? ` · resets ${date.toLocaleString()}` : ''
                  return row(label, limit ? `${Math.round(limit.percentUsed)}% used${reset}` : 'Unavailable')
                })}
              </Box>
            ))}
            {lt && card('lifetime', 'Retained savings', (
              <Box flexDirection="column">
                {row('Tokens kept out', tok(lt.saved_tok), 'success')}
                {row('Recorded events', String(lt.events))}
                {catRows(lt.by_cat)}
              </Box>
            ), 'success')}
            {(data.index || data.funnel?.length) ? card('index', 'Code index & read funnel', (
              <Box flexDirection="column">
                {data.index && row('Workspace', data.index.repo ?? '—')}
                {data.index && row('Indexed', `${data.index.files} files · ${data.index.symbols} symbols`)}
                {(data.funnel ?? []).map(f =>
                  row(`Funnel ${f.tier}`, `${f.served ?? '-'} served · ${f.retry ?? '-'} retried${f.mismatch != null ? ` · ${f.mismatch} caught` : ''}`),
                )}
              </Box>
            )) : null}
          </Box>
        )}

        {currentPage === 'quality' && (
          <Box flexDirection="row" flexWrap="wrap" columnGap={1}>
            {card('quality', 'Quality breakdown', grade ? (
              <Box flexDirection="column">
                {grade.reasons.length === 0 ? <Text color="success" wrap="wrap">No avoidable rework detected.</Text> :
                  grade.reasons.map((reason, index) => <Text key={index} color="warning" wrap="wrap">• {reason}</Text>)}
                {row('Tool calls', `${s?.tool_calls ?? '-'} · ${s?.tool_errors ?? '-'} failed`)}
                {row('Repeated reads', String(s?.repeated_reads ?? '-'))}
                {row('Quick re-runs', String(s?.quick_reruns ?? '-'))}
                {row('Archive expands', String(s?.archive_expands ?? '-'))}
                {row('Oversized results', String(s?.big_results ?? '-'))}
              </Box>
            ) : <Text color="subtle" wrap="wrap">Quality details appear after the first recorded turns.</Text>, 'suggestion')}
            {s?.top_tools?.length ? card('tools', 'Most-used tools', (
              <Box flexDirection="column">
                {s.top_tools.slice(0, 6).map(t => row(t.tool, String(t.n)))}
              </Box>
            ), 'suggestion') : null}
          </Box>
        )}

        {currentPage === 'settings' && (
          <Box flexDirection="row" flexWrap="wrap" columnGap={1}>
            {r && card('router', 'Subagent router', r.supported === false ? <Text color="subtle">Routing unavailable.</Text> : (
              <Box flexDirection="column" rowGap={1}>
                <Text color="subtle" wrap="wrap">Routes eligible read-only lookups to a lower-cost model.</Text>
                <Box flexDirection="row" columnGap={1} flexWrap="wrap">
                  <Select key="pane-router-model" label="Model" options={withCurrent(supportedOptions(MODEL_OPTIONS, r.available_models, 'off'), activeModel)} value={activeModel} onSelect={value => setModel($, value)} />
                  <Select key="pane-router-effort" label="Effort" options={withCurrent(supportedOptions(EFFORT_OPTIONS, r.available_efforts, 'inherit'), effortValue(data))} value={effortValue(data)} onSelect={value => setEffort($, value)} />
                </Box>
                <Box flexDirection="column">
                  {row('Verify results', r.verify ? 'On' : 'Off')}
                  {row('Routed · last 7 days', String(r.routed ?? '-'))}
                  {row('Verified / failed', `${r.checked ?? '-'} / ${r.failed ?? '-'}`)}
                  {r.backed_off && <Text color="warning" wrap="wrap">Routing paused after failed checks.</Text>}
                </Box>
              </Box>
            ))}
            {features.length > 0 && card('engines', 'Optimization engines', (
              <Box flexDirection="column">
                {features.map(([key, value]) => {
                  const active = Boolean(value) && value !== 'off'
                  return row(FEATURE_LABEL[key] ?? key, typeof value === 'string' ? value : active ? 'On' : 'Off', active ? 'success' : 'subtle')
                })}
              </Box>
            ))}
            {pr && card('price', 'Pricing', (
              <Box flexDirection="column">
                {row('Input / output', `$${pr.input_per_mtok} / $${pr.output_per_mtok} per 1M tokens`)}
                {row('Cache write / read', `×${pr.cache_write_mult} / ×${pr.cache_read_mult}`)}
                <Text color="subtle" wrap="wrap">Savings use an estimated API input rate. {pr.basis ?? 'Pricing source unavailable'}.</Text>
                {pr.verified_at && <Text color="subtle" wrap="wrap">Catalog checked {pr.verified_at}.</Text>}
              </Box>
            ))}
          </Box>
        )}

        <Box flexDirection="row" flexWrap="wrap" columnGap={1} justifyContent="space-between">
          {data.generated_at ? <Text color="subtle" size="caption">Updated {new Date(data.generated_at * 1000).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })}</Text> : null}
          {data.version && <Text color="subtle" size="caption">v{data.version}</Text>}
        </Box>
      </Box>
    )
  })
}
