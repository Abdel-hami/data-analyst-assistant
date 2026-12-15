import type { Activity, Step, StepKey, StepState } from './types'

const tools: Record<string, [StepKey, string]> = {
  search_schema: ['tables', 'Exploring database tables'],
  list_tables: ['tables', 'Exploring database tables'],
  describe_table: ['structure', 'Inspecting table structure'],
  get_relationships: ['relationships', 'Checking table relationships'],
  run_sql: ['sql', 'Executing SQL query'],
  execute_python: ['python', 'Running Python analysis in E2B sandbox'],
  visualization: ['visualization', 'Generating visualization'],
}

export function updateSteps(steps: Step[], activity: Activity): Step[] {
  const definition = tools[activity.tool]
  if (!definition) return steps
  const [key, label] = definition
  const current = steps.find((step) => step.key === key)
  if (current?.state === activity.state) return steps
  const step = { key, label, state: activity.state }
  return current
    ? steps.map((item) => (item.key === key ? step : item))
    : [...steps, step]
}

export function storedActivity(
  kind: string,
  details: Record<string, unknown>,
): Activity | null {
  const states: Record<string, StepState> = {
    tool_started: 'loading',
    tool_completed: 'completed',
    tool_failed: 'failed',
  }
  const state = states[kind]
  if (state) return { tool: String(details.tool), state }
  if (kind === 'python_started')
    return { tool: 'execute_python', state: 'loading' }
  if (kind === 'python_finished')
    return {
      tool: 'execute_python',
      state: details.status === 'succeeded' ? 'completed' : 'failed',
    }
  if (kind === 'chart_created')
    return { tool: 'visualization', state: 'completed' }
  return null
}
