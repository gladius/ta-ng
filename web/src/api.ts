
// The /api calls the pages use. Shapes follow /openapi.json (app/web/public.py, app/web/model_audits.py), which a test keeps true to
// what the API returns.

// What the deployment puts in front of every path (empty by default), taken from the build's base path.
export const PREFIX = import.meta.env.BASE_URL.replace(/\/app\/$/, '')

export type Verdict = 'within' | 'outside' | 'unverified' | 'not_judged' | 'same_model'
export type Answers = { match: number; acceptable: number; drift: number; unclear: number }

/** A candidate against the original on the requests both have the figure for; pct null (with a note) when withheld. */
export type Comparison = { requests: number; compared: number; candidate: number | null; original: number | null; pct: number | null; note: string | null }
export type Measure = 'cost' | 'latency' | 'input_tokens' | 'output_tokens' | 'output_chars'
export type Comparisons = Partial<Record<Measure, Comparison>>
/** How an audit's cost is worked out: the prices used and where they came from. */
export type CostBasis = {
  compared_at: string
  spend_is: string
  models: { model: string; roles: string[]; calls: number; priced_calls: number; input: number | null; output: number | null; cache_read: number | null; cache_write: number | null; source: string | null; reason: string | null }[]
  unpriced_calls: number
  comparisons: Record<string, Comparisons>
}

export type LabelSummary = {
  label: string
  models: string[]
  requests: number
  answers: Answers | null
  within: number
  outside: number
  unverified: number
  same_model?: number
  avg_fit_rate?: number | null
  avg_consistency?: number | null
  avg_latency_ms: number | null
  avg_cost_usd: number | null
  within_rate?: number | null
  cost_vs_original_pct?: number | null
  latency_vs_original_pct?: number | null
  output_tokens_vs_original_pct?: number | null
  comparison?: Comparisons | null
  saving_pct?: number | null
  saving_pct_max?: number | null
  avg_input_tokens?: number | null
  avg_output_tokens?: number | null
  avg_reasoning_tokens?: number | null
  avg_output_chars?: number | null
  cut_off?: number
  runs?: number
  judged?: boolean
  flags?: string[]
}

export type Job = {
  id: string
  status: 'queued' | 'running' | 'done' | 'stopped' | 'failed'
  created_at: string
  updated_at: string
  items_total: number
  items_done: number
  spend_usd: number
  max_budget_usd: number | null
  judge_model: string
  stop_reason: string | null
  error: string | null
  workers: number
  unpriced_calls: number
  summary?: LabelSummary[] | null
}

/** A batch's candidate labels, without the original's baseline row. */
export const candidates = (summary?: LabelSummary[] | null) => (summary ?? []).filter((s) => s.label !== 'original')

export class ApiError extends Error {
  status: number
  constructor(status: number, message: string) {
    super(message)
    this.status = status
  }
}

export async function get<T>(path: string, init?: RequestInit): Promise<T> {
  const r = await fetch(PREFIX + '/api' + path, { headers: { Accept: 'application/json' }, ...init })
  if (!r.ok) {
    let why = r.status >= 500
      ? `The server could not process this request (HTTP ${r.status}, no details). Report the time of the attempt.`
      : r.statusText
    try {
      const body = await r.json()                     // one line per problem, and the id to report an unexpected error by
      const d = body.detail
      why = (Array.isArray(d) ? d.join('\n') : typeof d === 'string' ? d : JSON.stringify(d)) +
        (body.error_id ? ` (error id ${body.error_id})` : '')
    } catch { /* not JSON: keep the message above */ }
    throw new ApiError(r.status, why)
  }
  return r.json() as Promise<T>
}

type Routing = { label: string; served_model: string | null; requests: number; within: number; outside: number; unverified: number }

export type JobStatus = Job & {
  spec: { reference_runs: number; candidate_runs: number; first_runs?: number; votes: number; judge_model: string; judge?: boolean; max_output_tokens?: number }
  summary: LabelSummary[]
  routing: Routing[]
  callback: { sent_at: string | null; error: string | null } | null
}

type Usage = { input: number; output: number; cache_read: number; cache_write: number; reasoning?: number | null }
type Call = { output: string; model: string | null; usage: Usage | null; latency_ms: number | null; cost_usd: number | null; error: string | null }
type OriginalAnswer = Call & { recorded: boolean | null; agrees: boolean; acceptable?: boolean | null; reason: string }
export type Category = 'match' | 'acceptable' | 'drift' | 'unclear'
export type CandidateAnswer = Call & {
  degraded: boolean | null; dropped?: string[] | null; kept: boolean; category: Category | null; votes: string; reason: string
  judges: { kept: boolean | null; reason: string }[]
}
type CandidateResult = {
  label: string; model: string; verdict: Verdict; reason: string; judge_reason: string; kept: number; of: number
  basis?: 'agreement' | 'quality' | null
  fit_rate: number | null; answers: Answers | null; latency_ms: number | null; cost_usd: number | null; runs: CandidateAnswer[]
}
export type Result = {
  id: string; model: string; spend_usd: number
  reference: { agree: number | null; of: number; consistency: number | null; basis?: 'agreement' | 'quality' | null; acceptable?: number | null; runs: OriginalAnswer[] }
  candidates: CandidateResult[]
  request?: { messages: { role: string; content: string }[]; tools: string[]; settings?: Record<string, unknown> | null } | null
  notes?: string[] | null
  comparison?: Record<string, Comparisons> | null
}
export type ResultsPage = { page: number; per_page: number; total: number; results: Result[] }

export const post = <T,>(path: string) => get<T>(path, { method: 'POST' })
