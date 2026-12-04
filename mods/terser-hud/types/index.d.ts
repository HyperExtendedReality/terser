export type Cat = { cat: string; saved_tok: number; events: number; pct: number }

export type Grade = { letter: string; score: number; reasons: string[] }

export type HudSession = {
  started_at?: number
  saved_tok?: number
  saved_usd?: number | null
  events?: number
  by_cat?: Cat[]
  model?: string
  turns?: number
  input_tok?: number
  output_tok?: number
  cache_read_tok?: number
  cache_write_tok?: number
  cost_usd?: number | null
  ctx_fill?: number | null
  ctx_window?: number | null
  ctx_effective_window?: number | null
  ctx_effective_fill?: number | null
  ctx_window_source?: string
  saved_usd_basis?: string
  saved_usd_quality?: string
  cost_basis?: string | null
  cache_expiry_basis?: string | null
  peak_ctx?: number
  tool_calls?: number
  tool_errors?: number
  top_tools?: { tool: string; n: number }[]
  repeated_reads?: number
  quick_reruns?: number
  archive_expands?: number
  big_results?: number
  cache_hit?: number | null
  cache_warmth_remaining_s?: number | null
  urgent_action?: string
  grade?: Grade
  error?: string
}

export type Hud = {
  schema_version?: number
  version?: string
  generated_at?: number
  host?: string
  enabled?: boolean
  shadow?: boolean
  error?: string
  price?: {
    input_per_mtok: number
    output_per_mtok: number
    cache_write_mult: number
    cache_read_mult: number
    basis?: string
    verified_at?: string
  }
  lifetime?: { saved_tok: number; saved_usd: number | null; events: number; by_cat: Cat[] }
  features?: Record<string, string | boolean | number | null>
  session?: HudSession | null
  index?: { repo?: string; files?: number; symbols?: number } | null
  funnel?: { tier: string; served?: number; retry?: number; mismatch?: number }[]
  routing?: {
    enabled: boolean
    supported?: boolean
    model: string
    available_models?: string[]
    available_efforts?: string[]
    effort?: string
    verify: boolean
    routed?: number
    checked?: number
    failed?: number
    backed_off?: boolean
  }
}

declare module 'claude-code' {
  interface PluginState {
    'terser-hud': {
      hud: Shaped<Hud | null>
      fetchError: string | null
      isHidden: boolean
      panePage: 'overview' | 'quality' | 'settings'
      autoOpened: boolean
      slim: boolean
      nowMs: number
      limits: { five: { percentUsed: number; resetsAt: string | null } | null; week: { percentUsed: number; resetsAt: string | null } | null } | null
    }
  }
}
