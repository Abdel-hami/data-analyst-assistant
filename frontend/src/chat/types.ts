export type RunStatus =
  | 'running'
  | 'succeeded'
  | 'failed'
  | 'cancelled'
  | 'timed_out'
  | 'budget_exceeded'
  | 'interrupted'
export type StepState = 'loading' | 'completed' | 'failed'
export type StepKey =
  'tables' | 'structure' | 'relationships' | 'sql' | 'python' | 'visualization'
export interface Step {
  key: StepKey
  label: string
  state: StepState
}
export interface Activity {
  tool: string
  state: StepState
}
export interface Session {
  id: string
  title: string
}
export interface Query {
  id: string
  sql: string
}
export interface Chart {
  id: string
  filename: string
}
export interface Run {
  id: string
  session_id: string
  question: string
  status: RunStatus
  answer: { value: string | null; explanation: string } | null
  queries: Query[]
  charts: Chart[]
}
export interface Message {
  key: string
  runId?: string
  question: string
  status: RunStatus
  answer: Run['answer']
  text: string
  queries: Query[]
  charts: Chart[]
  steps: Step[]
  error?: string
}
export type ChatEvent =
  | { kind: 'started'; data: { run_id: string } }
  | { kind: 'activity'; data: Activity }
  | { kind: 'query'; data: Query }
  | { kind: 'answer'; data: { explanation: string } }
  | { kind: 'result'; data: Run }
  | { kind: 'error'; data: { detail: string } }
