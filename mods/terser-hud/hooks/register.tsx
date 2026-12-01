import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register, RenderChildren } from 'claude-code'

import type { Cat, Hud } from '../types'

const PANE = 'terser-hud'
const DEFAULT_ROOT = 'C:/Dev/Plugins/terser'

const hud = atom({ plugin: 'terser-hud', key: 'hud' } as const, null, { shape: 'hud-1' })
const fetchError = atom({ plugin: 'terser-hud', key: 'fetchError' } as const, null)
const isHidden = atom({ plugin: 'terser-hud', key: 'isHidden' } as const, false)
const panePage = atom({ plugin: 'terser-hud', key: 'panePage' } as const, 'overview')
// Session-scoped: set once the pane auto-opened, so a hot reload doesn't reopen a pane the person closed.
const autoOpened = atom({ plugin: 'terser-hud', key: 'autoOpened' } as const, false)

// ---------------------------------------------------------------- formatting

const tok = (n: number | undefined | null): string => {
  const v = n ?? 0
  if (v >= 1e9) return `${Number((v / 1e9).toFixed(2))}B`
  if (v >= 1e6) return `${Number((v / 1e6).toFixed(1))}M`
  if (v >= 1e3) return `${Number((v / 1e3).toFixed(1))}k`
  return String(v)
}
const usd = (n: number | undefined | null): string => {
  if (n == null) return '—'
  return n > 0 && n < 0.0001 ? '<$0.0001' : `$${n.toFixed(n > 0 && n < 0.01 ? 4 : 2)}`
}
const pct = (f: number | undefined | null): string => (f == null ? '–' : `${Math.round(f * 100)}%`)
const meter = (f: number, width = 10, on = '▰', off = '▱'): string => {
  const n = Math.max(0, Math.min(width, Math.round(f * width)))
  return on.repeat(n) + off.repeat(width - n)
}
const ctxColor = (f: number | null | undefined) =>
  f == null ? 'subtle' : f >= 0.85 ? 'error' : f >= 0.7 ? 'warning' : 'success'
const gradeColor = (letter: string | undefined) =>
  !letter ? 'subtle' : letter === 'A' ? 'success' : letter === 'B' ? 'suggestion' : letter === 'C' ? 'warning' : 'error'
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
const mode = (data: Hud | null, err: string | null) =>
  err ? (data ? 'Stale snapshot' : 'Unavailable')
    : !data ? 'Connecting' : data.enabled === false ? 'Disabled' : data.shadow ? 'Shadow mode' : 'Live telemetry'

// ---------------------------------------------------------------- data feed

let refreshing: Promise<void> | null = null
let ticking = false

type CliResult = { ok: true; stdout: string } | { ok: false; error: string }

/** Summarise a Python failure: the last `File ..., line N` frame plus the error line. */
function pyError(stderr: string, code: number): string {
  const lines = stderr.trim().split(/\r?\n/).filter(l => l.trim())
  if (lines.length === 0) return `exit ${code}`
  const last = (lines[lines.length - 1] ?? '').trim()
  const frame = [...lines].reverse().find(l => /File ".*", line \d+/.test(l))
  const where = frame?.match(/File "(.*?)", line (\d+)/)
  const file = where ? `${(where[1] ?? '').split(/[\\/]/).pop()}:${where[2] ?? '?'}` : ''
  return file ? `${last} (${file})` : last
}

/** Runs `cli.py <args>` with the first Python that starts; reports the first real failure. */
async function runCli($: EngineInterface, cliArgs: string[], timeoutMs = 20000): Promise<CliResult> {
  const root = ((await $.env.get('TERSER_ROOT')) || DEFAULT_ROOT).replace(/\\/g, '/')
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
  return { ok: false, error: firstErr ?? 'python not found (set TERSER_PYTHON)' }
}

async function refresh($: EngineInterface): Promise<void> {
  if (refreshing) return refreshing
  refreshing = (async () => {
    try {
      const info = await $.session.info()
      const { transcriptPath } = info
      const cwd = await $.session.cwd()
      const args = ['--host', 'claude', 'hud', '--json', '--cwd', cwd]
      if (transcriptPath) args.push('--transcript', transcriptPath)
      else if ('sessionId' in info && typeof info.sessionId === 'string') args.push('--session', info.sessionId)
      const ran = await runCli($, args)
      if (!ran.ok) {
        await update($, fetchError, () => ran.error.slice(0, 240))
        return
      }
      const line = ran.stdout.trim().split(/\r?\n/).pop() ?? ''
      let data: Hud
      try {
        data = JSON.parse(line) as Hud
      } catch {
        await update($, fetchError, () => `bad feed output: ${line.slice(0, 120)}`)
        return
      }
      if (data.error && !data.lifetime) {
        await update($, fetchError, () => (data.error ?? '').slice(0, 240))
        return
      }
      await update($, hud, () => data)
      await update($, fetchError, () => null)
    } catch (err) {
      await update($, fetchError, () => (err instanceof Error ? err.message : String(err)).slice(0, 240))
    } finally {
      refreshing = null
    }
  })()
  return refreshing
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

// ---------------------------------------------------------------- hooks

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    await $.command.register({
      name: 'terser-hud',
      description: 'Open the Terser details pane (savings, usage, cost, router, engines)',
    })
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
      $.clock.every(90_000, () => void refresh($))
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
    if (e.props.hasSurvey || (await read($, isHidden))) return next(e)
    const data = await read($, hud)
    const err = await read($, fetchError)
    const { Box, Text, Button, Select } = $.ui.resolve(e)
    const s = data?.session
    const retained = s?.saved_tok == null
    const width = e.props.bodyColumns ?? 80
    const wide = width >= 96
    const showRouter = width >= 80 && data?.routing && data.routing.supported !== false
    const showMode = !data || err || data.enabled === false || data.shadow
    const activeModel = modelValue(data)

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
        {width >= 48 && s?.ctx_fill != null && (
          <Text>
            <Text color="subtle">Context </Text>
            <Text color={ctxColor(s.ctx_fill)} tabular>{wide ? `${meter(s.ctx_fill, 5)} ${pct(s.ctx_fill)}` : pct(s.ctx_fill)}</Text>
          </Text>
        )}
        {wide && s?.cache_hit != null && <Text color="subtle">Cache {pct(s.cache_hit)}{s?.cache_warmth_remaining_s ? ` (${s.cache_warmth_remaining_s}s)` : ''}</Text>}
        {wide && s?.urgent_action ? <Text color="warning">{s.urgent_action}</Text> : null}
        {wide && s?.cost_usd != null && <Text tabular>{usd(s.cost_usd)} <Text color="subtle">est.</Text></Text>}
        {width >= 66 && s?.grade && <Text color={gradeColor(s.grade.letter)} bold>Grade {s.grade.letter}</Text>}
        <Box flexGrow={1} />
        {showRouter && (
          <Select key="router-model" label="Router" options={withCurrent(supportedOptions(MODEL_OPTIONS, data.routing?.available_models, 'off'), activeModel)} value={activeModel} onSelect={value => setModel($, value)} />
        )}
        {showRouter && wide && activeModel !== 'off' && (
          <Select key="router-effort" options={withCurrent(supportedOptions(EFFORT_OPTIONS, data.routing?.available_efforts, 'inherit'), effortValue(data))} value={effortValue(data)} onSelect={value => setEffort($, value)} />
        )}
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
    const contextMeta = [s?.ctx_window ? `${tok(s.ctx_window)} window` : '', cached].filter(Boolean).join(' · ')
    const promptTok = (s?.input_tok ?? 0) + (s?.cache_read_tok ?? 0) + (s?.cache_write_tok ?? 0)
    const pr = data.price
    const features = Object.entries(data.features ?? {})
    const r = data.routing
    const activeModel = modelValue(data)

    return (
      <Box flexDirection="column">
        {header}
        {err && <Text color="warning" wrap="wrap">Last refresh failed. {err}</Text>}
        {s?.error && <Text color="warning" wrap="wrap">Session telemetry is limited. {s.error}</Text>}

        <Box flexDirection="row" flexWrap="wrap" columnGap={1} rowGap={1} marginBottom={1}>
          {tile(retained ? 'Retained savings' : 'Session savings', saved == null ? '—' : tok(saved), `Estimated tokens${savingsMeta(retained ? data.lifetime?.saved_usd : (s?.saved_usd ?? data.lifetime?.saved_usd))}`, 'success')}
          {tile('Context used', pct(s?.ctx_fill), contextMeta || (s?.ctx_fill == null ? 'Awaiting context' : ''), ctxColor(s?.ctx_fill))}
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
                {s.ctx_fill != null && <Text color={ctxColor(s.ctx_fill)}>{meter(s.ctx_fill, Math.min(28, Math.max(1, cardWidth - 4)))}</Text>}
              </Box>
            ) : <Text color="subtle" wrap="wrap">Usage appears when a session transcript is available.</Text>, 'suggestion')}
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
                  row(`Funnel ${f.tier}`, `${f.served ?? 0} served · ${f.retry ?? 0} retried${f.mismatch ? ` · ${f.mismatch} caught` : ''}`),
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
                {row('Tool calls', `${s?.tool_calls ?? 0} · ${s?.tool_errors ?? 0} failed`)}
                {row('Repeated reads', String(s?.repeated_reads ?? 0))}
                {row('Quick re-runs', String(s?.quick_reruns ?? 0))}
                {row('Archive expands', String(s?.archive_expands ?? 0))}
                {row('Oversized results', String(s?.big_results ?? 0))}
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
                  {row('Routed · last 7 days', String(r.routed ?? 0))}
                  {row('Verified / failed', `${r.checked ?? 0} / ${r.failed ?? 0}`)}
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
                <Text color="subtle" wrap="wrap">Savings use the API input rate for the session model.</Text>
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
