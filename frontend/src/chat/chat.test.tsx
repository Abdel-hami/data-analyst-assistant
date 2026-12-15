import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import App from '../App'
import { Activity } from '../components/Activity'
import { readEvents } from './api'
import { storedActivity, updateSteps } from './activity'
import type { ChatEvent, Run, Step } from './types'

const run: Run = {
  id: 'run_1',
  session_id: 'ses_1',
  question: 'Count orders',
  status: 'succeeded',
  answer: { value: '3', explanation: 'Counted **all orders**.' },
  queries: [{ id: 'qry_1', sql: 'SELECT COUNT(*) FROM orders' }],
  charts: [],
}
const frame = (kind: string, data: unknown) =>
  `event: ${kind}\ndata: ${JSON.stringify(data)}\n\n`
const encode = (value: string) => new TextEncoder().encode(value)
function body(text: string, size = 7) {
  const bytes = encode(text)
  return new ReadableStream<Uint8Array>({
    start(controller) {
      for (let i = 0; i < bytes.length; i += size)
        controller.enqueue(bytes.slice(i, i + size))
      controller.close()
    },
  })
}
function mockApi(
  stream = body(frame('started', { run_id: 'run_1' }) + frame('result', run)),
) {
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith('/messages/stream')) return new Response(stream)
      if (url.endsWith('/sessions') && init?.method === 'POST')
        return Response.json({ id: 'ses_1', title: 'Count orders' })
      if (url.endsWith('/cancel'))
        return Response.json({ cancel_requested: true })
      if (url.includes('/sessions?'))
        return Response.json([{ id: 'ses_1', title: 'Count orders' }])
      if (url.includes('/runs?')) return Response.json([{ id: 'run_1' }])
      if (url.includes('/events?'))
        return Response.json([
          { id: 1, kind: 'model_request', details: { context_bytes: 1234 } },
          { id: 2, kind: 'tool_started', details: { tool: 'run_sql' } },
          { id: 3, kind: 'tool_completed', details: { tool: 'run_sql' } },
        ])
      if (url.endsWith('/runs/run_1'))
        return Response.json({
          ...run,
          artifacts: [{ id: 'data_1', filename: 'data.csv', kind: 'dataset' }],
          queries: [{ ...run.queries[0], rows: [[1234]], duration_ms: 5678 }],
        })
      throw new Error(`Unexpected request ${url}`)
    }),
  )
}
function send() {
  fireEvent.change(
    screen.getByRole('textbox', { name: 'Ask anything about your data' }),
    { target: { value: 'Count orders' } },
  )
  fireEvent.click(screen.getByRole('button', { name: 'Send message' }))
}

describe('public activity', () => {
  it('groups repeated calls, ignores internal events, and tracks actual retries', () => {
    let steps: Step[] = []
    for (const tool of ['search_schema', 'list_tables', 'search_schema'])
      steps = updateSteps(steps, { tool, state: 'completed' })
    expect(steps).toHaveLength(1)
    const same = updateSteps(steps, { tool: 'list_tables', state: 'completed' })
    expect(same).toBe(steps)
    expect(storedActivity('model_request', { context_bytes: 1000 })).toBeNull()
    expect(
      updateSteps(steps, { tool: 'recall_history', state: 'completed' }),
    ).toBe(steps)
    steps = updateSteps(steps, { tool: 'run_sql', state: 'failed' })
    expect(steps[1].state).toBe('failed')
    steps = updateSteps(steps, { tool: 'run_sql', state: 'loading' })
    steps = updateSteps(steps, { tool: 'run_sql', state: 'completed' })
    expect(steps).toHaveLength(2)
    expect(steps[1].state).toBe('completed')
  })
  it('is collapsible while running and uses human descriptions only', () => {
    render(
      <Activity
        steps={[
          {
            key: 'python',
            label: 'Running Python analysis in E2B sandbox',
            state: 'loading',
          },
        ]}
        status="running"
      />,
    )
    expect(
      screen.getByText('Running Python analysis in E2B sandbox'),
    ).toBeVisible()
    fireEvent.click(
      screen.getByRole('button', { name: 'Working on your question' }),
    )
    expect(
      screen.queryByText('Running Python analysis in E2B sandbox'),
    ).not.toBeInTheDocument()
  })
})

describe('streaming chat', () => {
  it('decodes Unicode, multiline events, heartbeats and arbitrary chunks', async () => {
    const events: ChatEvent[] = []
    await readEvents(
      body(
        ': heartbeat\r\n\r\nevent: answer\r\ndata: {"explanation":\r\ndata: "Café 📊"}\r\n\r\n',
        1,
      ),
      (event) => events.push(event),
    )
    expect(events).toEqual([
      { kind: 'answer', data: { explanation: 'Café 📊' } },
    ])
  })
  it('renders only the final answer, copyable SQL and charts', async () => {
    mockApi(
      body(
        frame('activity', { tool: 'run_sql', state: 'completed' }) +
          frame('result', {
            ...run,
            charts: [{ id: 'chart_1', filename: 'chart.png' }],
          }),
      ),
    )
    vi.stubGlobal('navigator', {
      clipboard: { writeText: vi.fn().mockResolvedValue(undefined) },
    })
    render(<App />)
    send()
    expect(await screen.findByText('all orders')).toBeInTheDocument()
    expect(screen.queryByText('3')).not.toBeInTheDocument()
    expect(screen.queryByText('SELECT COUNT(*) FROM orders')).not.toBeInTheDocument()
    const sqlToggle = screen.getByRole('button', { name: 'SQL' })
    expect(sqlToggle).toHaveAttribute('aria-expanded', 'false')
    const sqlBlock = screen.getByRole('region', { name: 'Executed SQL' })
    expect(
      sqlBlock.compareDocumentPosition(screen.getByText('all orders')) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy()
    fireEvent.click(sqlToggle)
    expect(sqlToggle).toHaveAttribute('aria-expanded', 'true')
    expect(screen.getByText('SELECT COUNT(*) FROM orders')).toBeVisible()
    fireEvent.click(screen.getByRole('button', { name: 'Copy' }))
    expect(
      await screen.findByRole('button', { name: 'Copied' }),
    ).toBeInTheDocument()
    expect(navigator.clipboard.writeText).toHaveBeenCalledWith(
      'SELECT COUNT(*) FROM orders',
    )
    fireEvent.click(sqlToggle)
    expect(screen.queryByText('SELECT COUNT(*) FROM orders')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Copied' })).not.toBeInTheDocument()
    expect(screen.getByRole('img')).toHaveAttribute(
      'src',
      '/api/sessions/ses_1/artifacts/chart_1',
    )
    expect(screen.queryByRole('table')).not.toBeInTheDocument()
    expect(document.body.textContent).not.toMatch(
      /run_sql|duration|tokens|context|dataset|preview/i,
    )
  })
  it('updates real activity and answer text before completion, without polling', async () => {
    let output!: ReadableStreamDefaultController<Uint8Array>
    mockApi(
      new ReadableStream({
        start(controller) {
          output = controller
        },
      }),
    )
    render(<App />)
    send()
    await act(async () =>
      output.enqueue(
        encode(
          frame('started', { run_id: 'run_1' }) +
            frame('activity', { tool: 'search_schema', state: 'loading' }) +
            frame('answer', { explanation: 'The answer is arriving' }),
        ),
      ),
    )
    expect(await screen.findByText('The answer is arriving')).toBeVisible()
    expect(screen.getByText('Exploring database tables')).toBeVisible()
    fireEvent.click(screen.getByRole('button', { name: 'Stop analysis' }))
    await waitFor(() =>
      expect(fetch).toHaveBeenCalledWith(
        '/api/runs/run_1/cancel',
        expect.objectContaining({ method: 'POST' }),
      ),
    )
    await act(async () => {
      output.enqueue(
        encode(frame('result', { ...run, status: 'cancelled', answer: null })),
      )
      output.close()
    })
    expect(
      await screen.findByText(
        'Analysis stopped. You can ask another question.',
      ),
    ).toBeInTheDocument()
    expect(screen.queryByText('The answer is arriving')).not.toBeInTheDocument()
    expect(
      vi
        .mocked(fetch)
        .mock.calls.some(([url]) => String(url).includes('/events')),
    ).toBe(false)
  })
  it('reopens saved conversations without displaying traces or dataset previews', async () => {
    mockApi()
    render(<App />)
    fireEvent.click(screen.getByRole('button', { name: 'History' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Count orders' }))
    expect(await screen.findByText('all orders')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Analysis complete' }))
    expect(screen.getByText('Executing SQL query')).toBeVisible()
    expect(document.body.textContent).not.toMatch(
      /1234|5678|data.csv|run_sql|context_bytes/,
    )
    expect(screen.queryByRole('table')).not.toBeInTheDocument()
  })
  it('shows stream errors and removes provisional answers on failure', async () => {
    mockApi(
      body(
        frame('answer', { explanation: 'This will be retracted' }) +
          frame('error', {
            detail: 'This conversation already has a running analysis.',
          }),
      ),
    )
    render(<App />)
    send()
    expect(
      await screen.findByText(
        'This conversation already has a running analysis.',
      ),
    ).toBeInTheDocument()
    expect(screen.queryByText('This will be retracted')).not.toBeInTheDocument()
    expect(
      screen.queryByRole('button', { name: 'Stop analysis' }),
    ).not.toBeInTheDocument()
  })
})
