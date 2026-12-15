import { storedActivity, updateSteps } from './activity'
import type { ChatEvent, Message, Run, Session, Step } from './types'

const base = (
  import.meta.env.VITE_API_BASE_URL || (import.meta.env.DEV ? '/api' : '')
).replace(/\/$/, '')
const post = (body?: unknown): RequestInit => ({
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: body === undefined ? undefined : JSON.stringify(body),
})

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`${base}${path}`, init)
  const data = await response.json()
  if (!response.ok)
    throw new Error(
      typeof data.detail === 'string'
        ? data.detail
        : 'This request could not be completed. Please try again.',
    )
  return data as T
}

export async function readEvents(
  body: ReadableStream<Uint8Array>,
  receive: (event: ChatEvent) => void,
) {
  const reader = body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  try {
    while (true) {
      const { value, done } = await reader.read()
      buffer += decoder.decode(value, { stream: !done })
      let boundary: RegExpExecArray | null
      while ((boundary = /\r?\n\r?\n/.exec(buffer))) {
        const lines = buffer.slice(0, boundary.index).split(/\r?\n/)
        buffer = buffer.slice(boundary.index + boundary[0].length)
        const kind = lines
          .find((line) => line.startsWith('event:'))
          ?.slice(6)
          .trim()
        const data = lines
          .filter((line) => line.startsWith('data:'))
          .map((line) => line.slice(5).replace(/^ /, ''))
          .join('\n')
        if (kind && data) receive({ kind, data: JSON.parse(data) } as ChatEvent)
      }
      if (done) break
    }
  } finally {
    reader.releaseLock()
  }
}

export function fromRun(run: Run, steps: Step[] = []): Message {
  return {
    key: run.id,
    runId: run.id,
    question: run.question,
    status: run.status,
    answer: run.answer,
    text: '',
    queries: run.queries,
    charts: run.charts,
    steps,
  }
}

export const api = {
  sessions: (offset = 0) =>
    request<Session[]>(`/sessions?limit=50&offset=${offset}`),
  createSession: (title: string) =>
    request<Session>('/sessions', post({ title })),
  cancel: (id: string) =>
    request(`/runs/${encodeURIComponent(id)}/cancel`, post()),
  chartUrl: (sessionId: string, chartId: string) =>
    `${base}/sessions/${encodeURIComponent(sessionId)}/artifacts/${encodeURIComponent(chartId)}`,
  async conversation(sessionId: string): Promise<Message[]> {
    const summaries: { id: string }[] = []
    let page: { id: string }[]
    do {
      page = await request(
        `/sessions/${encodeURIComponent(sessionId)}/runs?limit=100&offset=${summaries.length}`,
      )
      summaries.push(...page)
    } while (page.length === 100)
    return Promise.all(
      summaries.reverse().map(async ({ id }) => {
        const run = await request<
          Omit<Run, 'charts'> & {
            artifacts: ({ kind: string } & Run['charts'][number])[]
          }
        >(`/runs/${encodeURIComponent(id)}`)
        let steps: Step[] = []
        let after = 0
        let events: {
          id: number
          kind: string
          details: Record<string, unknown>
        }[]
        do {
          events = await request(
            `/runs/${encodeURIComponent(id)}/events?limit=100&after=${after}`,
          )
          for (const event of events) {
            const activity = storedActivity(event.kind, event.details)
            if (activity) steps = updateSteps(steps, activity)
            after = event.id
          }
        } while (events.length === 100)
        const charts = run.artifacts.filter(
          (artifact) => artifact.kind === 'chart',
        )
        if (charts.length)
          steps = updateSteps(steps, {
            tool: 'visualization',
            state: 'completed',
          })
        return fromRun({ ...run, charts }, steps)
      }),
    )
  },
  async ask(
    sessionId: string,
    question: string,
    signal: AbortSignal,
    receive: (event: ChatEvent) => void,
  ) {
    const response = await fetch(
      `${base}/sessions/${encodeURIComponent(sessionId)}/messages/stream`,
      { ...post({ question }), signal },
    )
    if (!response.ok || !response.body)
      throw new Error('The analysis could not start. Please try again.')
    let finished = false
    await readEvents(response.body, (event) => {
      if (event.kind === 'result' || event.kind === 'error') finished = true
      receive(event)
    })
    if (!finished)
      throw new Error(
        'The connection was interrupted. Open this conversation from History to check its saved result.',
      )
  },
}
