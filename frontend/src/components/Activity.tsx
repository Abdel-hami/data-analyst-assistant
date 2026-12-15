import { memo, useState } from 'react'
import type { RunStatus, Step } from '../chat/types'
import { Icon } from './Icon'

export const Activity = memo(function Activity({
  steps,
  status,
}: {
  steps: Step[]
  status: RunStatus
}) {
  const [expanded, setExpanded] = useState<boolean | null>(null)
  const running = status === 'running'
  const open = expanded ?? running
  const title = running
    ? 'Working on your question'
    : status === 'succeeded'
      ? 'Analysis complete'
      : status === 'cancelled'
        ? 'Analysis stopped'
        : 'Analysis interrupted'
  if (!steps.length && !running) return null
  return (
    <section className="activity" aria-label="Analysis steps">
      <button
        className="activity-toggle"
        onClick={() => setExpanded(!open)}
        aria-expanded={open}
      >
        <span>
          {running ? (
            <span className="spinner" />
          ) : (
            <Icon name={status === 'succeeded' ? 'check' : 'alert'} />
          )}
          {title}
        </span>
        <Icon name="chevron" className={open ? 'turned' : ''} />
      </button>
      {open && steps.length > 0 && (
        <ul className="steps" aria-live="polite">
          {steps.map((step) => {
            const state =
              !running && step.state === 'loading' ? 'failed' : step.state
            return (
              <li className={`step ${state}`} key={step.key}>
                {state === 'loading' ? (
                  <span className="spinner" />
                ) : (
                  <Icon name={state === 'completed' ? 'check' : 'alert'} />
                )}
                <span>{step.label}</span>
                <span className="sr-only">{state}</span>
              </li>
            )
          })}
        </ul>
      )}
    </section>
  )
})
