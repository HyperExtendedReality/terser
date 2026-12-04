// Pure, host-free helpers for the Terser HUD: formatting, feed validation, discovery
// selection, env switches and freshness labels. Only erasable TypeScript syntax is used so
// node can run the tests directly. Nothing here proves host behavior.

export const FEED_SCHEMA_VERSION = 1

export const tok = (n: number | undefined | null): string => {
  if (n == null) return '-'
  const v = n
  if (v >= 1e9) return `${Number((v / 1e9).toFixed(2))}B`
  if (v >= 1e6) return `${Number((v / 1e6).toFixed(1))}M`
  if (v >= 1e3) return `${Number((v / 1e3).toFixed(1))}k`
  return String(v)
}
export const usd = (n: number | undefined | null): string => {
  if (n == null) return '—'
  return n > 0 && n < 0.0001 ? '<$0.0001' : `$${n.toFixed(n > 0 && n < 0.01 ? 4 : 2)}`
}
export const pct = (f: number | undefined | null): string => (f == null ? '–' : `${Math.round(f * 100)}%`)
export const meter = (f: number, width = 10, on = '▰', off = '▱'): string => {
  const n = Math.max(0, Math.min(width, Math.round(f * width)))
  return on.repeat(n) + off.repeat(width - n)
}
export const ctxColor = (f: number | null | undefined) =>
  f == null ? 'subtle' : f >= 0.85 ? 'error' : f >= 0.7 ? 'warning' : 'success'
export const gradeColor = (letter: string | undefined) =>
  !letter ? 'subtle' : letter === 'A' ? 'success' : letter === 'B' ? 'suggestion' : letter === 'C' ? 'warning' : 'error'

/** Fill to display: the effective compact window's ratio when the feed supplies it; unknown stays unknown. */
export function contextFill(s: any): number | null {
  if (!s) return null
  if ('ctx_effective_fill' in s) return s.ctx_effective_fill ?? null
  return s.ctx_fill ?? null
}
/** "200k window (model window)" style label; names the source so a custom compact window is visible. */
export function windowLabel(s: any): string {
  if (!s) return ''
  const w = 'ctx_effective_window' in s ? s.ctx_effective_window : s.ctx_window
  if (!w) return s.ctx_window_source && s.ctx_window_source !== 'model window' ? 'window unknown' : ''
  const src = s.ctx_window_source
  return `${tok(w)} window${src && src !== 'model window' ? ` (${src})` : ''}`
}

/** Savings/cost provenance labels so estimates are never shown as provider-reported numbers. */
export function accountingLabels(s: any, price: any): { savings: string; cost: string; cache: string; pricing: string } {
  const savings = s?.saved_tok == null ? 'retained history, not this session'
    : s.saved_usd_quality === 'unpriced' ? 'session estimate, unpriced' : 'session estimate (modeled, not provider-reported)'
  const cost = s?.cost_usd == null ? 'cost unavailable'
    : s.cost_basis ? `estimate: ${s.cost_basis}` : 'estimate'
  const cache = s?.cache_warmth_remaining_s == null ? 'cache expiry unknown'
    : s.cache_expiry_basis === 'estimated TTL' ? 'cache expiry is a TTL estimate' : s.cache_expiry_basis ? `cache expiry: ${s.cache_expiry_basis}` : 'cache expiry basis unknown'
  const pricing = !price ? 'pricing unavailable'
    : `${price.basis ?? 'pricing basis unknown'}${price.verified_at ? `, verified ${price.verified_at}` : ', version unknown'}`
  return { savings, cost, cache, pricing }
}

export type Switches = { enabled: boolean; size: 'slim' | 'full' | null; timeFormat: 'relative' | 'clock'; animate: boolean }
/** Parse TERSER_HUD / _SIZE / _TIME_FORMAT / _ANIMATE from any env getter (host env block). */
export async function parseSwitches(get: (key: string) => Promise<string | undefined | null>): Promise<Switches> {
  const read = async (k: string) => { try { return String((await get(k)) ?? '').trim().toLowerCase() } catch { return '' } }
  const off = (v: string) => v === '0' || v === 'off' || v === 'false' || v === 'no'
  const size = await read('TERSER_HUD_SIZE')
  const time = await read('TERSER_HUD_TIME_FORMAT')
  return {
    enabled: !off(await read('TERSER_HUD')),
    size: size === 'slim' || size === 'full' ? size : null,
    timeFormat: time === 'clock' ? 'clock' : 'relative',
    animate: !off(await read('TERSER_HUD_ANIMATE')),
  }
}

export const feedAge = (timestamp: number | null | undefined, now: number, format: 'relative' | 'clock' = 'relative'): string => {
  if (timestamp == null || !now) return 'Refresh time unavailable'
  const age = Math.max(0, Math.floor((now - timestamp * 1000) / 1000))
  const stale = age >= 180 ? ' · stale' : ''
  if (format === 'clock') {
    const d = new Date(timestamp * 1000)
    const p = (n: number) => String(n).padStart(2, '0')
    return `Updated ${p(d.getHours())}:${p(d.getMinutes())}${stale}`
  }
  return `Updated ${age < 60 ? `${age}s` : `${Math.floor(age / 60)}m`} ago${stale}`
}

/** Feed freshness for the mode label: unavailable (no data), stale (refresh failing or old), fresh. */
export function feedStatus(data: any, err: string | null, now: number): 'unavailable' | 'stale' | 'fresh' | 'connecting' {
  if (!data) return err ? 'unavailable' : 'connecting'
  if (err) return 'stale'
  if (data.generated_at == null || !now) return 'fresh'
  return now - data.generated_at * 1000 >= 180_000 ? 'stale' : 'fresh'
}

const OBJECT = (v: unknown): v is Record<string, any> => !!v && typeof v === 'object' && !Array.isArray(v)

/** Numeric/optional-string session fields; the drift test compares these with runtime/hud.py. */
export const SESSION_NUMBER_FIELDS = ['started_at', 'saved_tok', 'saved_usd', 'events', 'turns', 'input_tok', 'output_tok', 'cache_read_tok', 'cache_write_tok', 'cost_usd', 'ctx_fill', 'ctx_window', 'ctx_effective_window', 'ctx_effective_fill', 'peak_ctx', 'tool_calls', 'tool_errors', 'repeated_reads', 'quick_reruns', 'archive_expands', 'big_results', 'cache_hit', 'cache_warmth_remaining_s'] as const
export const SESSION_STRING_FIELDS = ['model', 'error', 'urgent_action', 'ctx_window_source', 'saved_usd_basis', 'saved_usd_quality', 'cost_basis', 'cache_expiry_basis'] as const
export const TOP_LEVEL_FIELDS = ['schema_version', 'version', 'generated_at', 'host', 'enabled', 'shadow', 'error', 'price', 'lifetime', 'features', 'session', 'index', 'funnel', 'routing'] as const

// Version 1 also accepts legacy feeds with no schema_version. Reject malformed nested
// values before rendering; unknown fields remain forward-compatible.
export function validateFeed(value: unknown): boolean {
  const number = (v: unknown) => typeof v === 'number' && Number.isFinite(v) && v >= 0
  const optional = (o: Record<string, any>, keys: readonly string[], check: (v: unknown) => boolean) =>
    keys.every(k => o[k] == null || check(o[k]))
  const str = (v: unknown) => typeof v === 'string'
  const bool = (v: unknown) => typeof v === 'boolean'
  const cats = (v: unknown) => Array.isArray(v) && v.every(c => OBJECT(c) && str(c.cat) && number(c.saved_tok) && number(c.events) && number(c.pct) && c.pct <= 100)
  if (!OBJECT(value) || (value.schema_version != null && value.schema_version !== FEED_SCHEMA_VERSION)) return false
  if (!optional(value, ['version', 'error', 'host'], str) || !optional(value, ['enabled', 'shadow'], bool) || !optional(value, ['generated_at'], number)) return false
  const lt = value.lifetime
  if (!OBJECT(lt) || !number(lt.saved_tok) || !number(lt.events) || !cats(lt.by_cat) || !optional(lt, ['saved_usd'], number)) return false
  const s = value.session
  if (s != null) {
    if (!OBJECT(s) || !optional(s, SESSION_STRING_FIELDS, str) || !optional(s, SESSION_NUMBER_FIELDS, number) ||
      (s.cache_hit != null && s.cache_hit > 1) || (s.ctx_effective_fill != null && s.ctx_effective_fill > 1) ||
      (s.by_cat != null && !cats(s.by_cat)) ||
      (s.top_tools != null && (!Array.isArray(s.top_tools) || !s.top_tools.every((t: unknown) => OBJECT(t) && str((t as any).tool) && number((t as any).n))))) return false
    if (s.grade != null && (!OBJECT(s.grade) || !str(s.grade.letter) || !number(s.grade.score) || s.grade.score > 100 || !Array.isArray(s.grade.reasons) || !s.grade.reasons.every(str))) return false
  }
  if (value.price != null && (!OBJECT(value.price) || !['input_per_mtok', 'output_per_mtok', 'cache_write_mult', 'cache_read_mult'].every(k => number(value.price[k])))) return false
  if (value.features != null && (!OBJECT(value.features) || !Object.values(value.features).every(v => v == null || str(v) || bool(v) || number(v)))) return false
  if (value.index != null && (!OBJECT(value.index) || !optional(value.index, ['repo'], str) || !optional(value.index, ['files', 'symbols'], number))) return false
  if (value.funnel != null && (!Array.isArray(value.funnel) || !value.funnel.every((f: unknown) => OBJECT(f) && str((f as any).tier) && optional(f as any, ['served', 'retry', 'mismatch'], number)))) return false
  const r = value.routing
  if (r != null && (!OBJECT(r) || !bool(r.enabled) || !str(r.model) || !bool(r.verify) || !optional(r, ['supported', 'backed_off'], bool) || !optional(r, ['effort'], str) || !optional(r, ['routed', 'checked', 'failed'], number) || !optional(r, ['available_models', 'available_efforts'], v => Array.isArray(v) && v.every(str)))) return false
  return true
}

/** Summarise a Python failure: the last `File ..., line N` frame plus the error line. */
export function pyError(stderr: string, code: number): string {
  const lines = stderr.trim().split(/\r?\n/).filter(l => l.trim())
  if (lines.length === 0) return `exit ${code}`
  const last = (lines[lines.length - 1] ?? '').trim()
  const frame = [...lines].reverse().find(l => /File ".*", line \d+/.test(l))
  const where = frame?.match(/File "(.*?)", line (\d+)/)
  const file = where ? `${(where[1] ?? '').split(/[\\/]/).pop()}:${where[2] ?? '?'}` : ''
  return file ? `${last} (${file})` : last
}

/** Registry entries for terser, newest first; malformed shapes yield []. */
export function terserInstalls(registry: unknown): { installPath: string; lastUpdated?: string }[] {
  if (!OBJECT(registry) || !OBJECT((registry as any).plugins)) return []
  return Object.entries((registry as any).plugins)
    .filter(([id]) => id.startsWith('terser@'))
    .flatMap(([, entries]) => Array.isArray(entries) ? entries : [])
    .filter((entry: any) => typeof entry?.installPath === 'string')
    .sort((a: any, b: any) => (Date.parse(b.lastUpdated ?? '') || 0) - (Date.parse(a.lastUpdated ?? '') || 0)) as any
}
/** Duplicate-HUD migration: a separately installed `terser-hud` plugin duplicates the bundled band. */
export function duplicateHudInstalled(registry: unknown): boolean {
  return OBJECT(registry) && OBJECT((registry as any).plugins) &&
    Object.keys((registry as any).plugins).some(id => id.startsWith('terser-hud@'))
}

/**
 * Remaining estimated cache seconds at `nowMs`, anchored to the feed's generation time.
 * Unknown stays null; a clock that moved backwards before generation never extends the
 * estimate past the reported value; expiry clamps at 0 rather than going negative.
 */
export function cacheRemaining(remainingS: number | null | undefined, generatedAt: number | null | undefined, nowMs: number): number | null {
  if (remainingS == null || generatedAt == null || !Number.isFinite(remainingS) || !Number.isFinite(generatedAt)) return null
  const elapsed = Math.max(0, Math.floor(nowMs / 1000 - generatedAt))
  return Math.max(0, remainingS - elapsed)
}
