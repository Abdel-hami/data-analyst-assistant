import { memo, useState } from 'react'
import Markdown from 'react-markdown'
import { api } from '../chat/api'
import type { Message as ChatMessage } from '../chat/types'
import { Activity } from './Activity'
import { Icon } from './Icon'
import { SqlBlock } from './SqlBlock'

const failures: Record<string, string> = {
  failed: 'The analysis could not be completed. Please try again.',
  cancelled: 'Analysis stopped. You can ask another question.',
  timed_out: 'The analysis reached its limit. Try a more focused question.',
  budget_exceeded:
    'The analysis reached its usage limit. Try a smaller request.',
  interrupted: 'This analysis was interrupted. Please try again.',
}

function Chart({ url, index }: { url: string; index: number }) {
  const [failed, setFailed] = useState(false)
  return (
    <figure className="chart">
      {failed ? (
        <p>
          Chart preview unavailable.{' '}
          <a href={url} target="_blank" rel="noreferrer">
            Open chart
          </a>
        </p>
      ) : (
        <a href={url} target="_blank" rel="noreferrer">
          <img
            src={url}
            alt={`Analysis chart ${index + 1}`}
            loading="lazy"
            onError={() => setFailed(true)}
          />
        </a>
      )}
    </figure>
  )
}

export const Message = memo(function Message({
  message,
  sessionId,
  live,
}: {
  message: ChatMessage
  sessionId: string | null
  live: boolean
}) {
  const text = message.answer?.explanation || message.text
  return (
    <article className="exchange">
      <div className="user-bubble">{message.question}</div>
      <div className="assistant-row">
        <span className="assistant-icon">
          <Icon name="chart" />
        </span>
        <div className="assistant-content">
          <Activity steps={message.steps} status={message.status} />
          {message.queries.map((query) => (
            <SqlBlock key={query.id} sql={query.sql} />
          ))}
          {text && (
            <div className="answer">
              <div className="prose">
                <Markdown>{text}</Markdown>
              </div>
            </div>
          )}
          {failures[message.status] && (
            <p className="notice" role="status">
              {message.error || failures[message.status]}
            </p>
          )}
          {message.status === 'running' && !live && (
            <p className="notice">
              This analysis is still active. Reopen the conversation to load its
              saved result.
            </p>
          )}
          {sessionId &&
            message.charts.map((chart, index) => (
              <Chart
                key={chart.id}
                index={index}
                url={api.chartUrl(sessionId, chart.id)}
              />
            ))}
        </div>
      </div>
    </article>
  )
})
