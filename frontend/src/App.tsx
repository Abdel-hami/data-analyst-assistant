import { useEffect, useRef, useState } from 'react'
import { useChat } from './chat/useChat'
import { Composer } from './components/Composer'
import { History } from './components/History'
import { Icon } from './components/Icon'
import { Message } from './components/Message'

const starters = [
  [
    'Explore the database',
    'What tables are available and what business questions can I answer with this data?',
  ],
  [
    'Find revenue trends',
    'How has monthly revenue changed across the available date range?',
  ],
  [
    'Create a chart',
    'Create a chart showing monthly order volume across the available date range.',
  ],
]

export default function App() {
  const chat = useChat()
  const [history, setHistory] = useState(false)
  const [suggestion, setSuggestion] = useState<{ text: string } | null>(null)
  const scroll = useRef<HTMLDivElement>(null)
  const follow = useRef(true)
  const count = useRef(0)
  useEffect(() => {
    if (count.current !== chat.messages.length) follow.current = true
    count.current = chat.messages.length
    if (chat.messages.length && follow.current && scroll.current)
      scroll.current.scrollTop = scroll.current.scrollHeight
  }, [chat.messages])
  return (
    <main className="app-shell">
      <header className="topbar">
        <div className="wordmark">
          <Icon name="chart" />
          <span>Analyst</span>
        </div>
        <nav aria-label="Chat controls">
          <button
            aria-label="History"
            disabled={chat.busy || chat.loading}
            onClick={() => setHistory(true)}
          >
            <Icon name="history" />
            <span>History</span>
          </button>
          <button
            aria-label="New chat"
            disabled={chat.busy || chat.loading}
            onClick={() => {
              setSuggestion(null)
              void chat.openSession(null)
            }}
          >
            <Icon name="plus" />
            <span>New chat</span>
          </button>
        </nav>
      </header>
      {chat.error && (
        <p className="global-error" role="alert">
          {chat.error}
        </p>
      )}
      <div
        className="chat-scroll"
        ref={scroll}
        onScroll={(event) => {
          const el = event.currentTarget
          follow.current = el.scrollHeight - el.scrollTop - el.clientHeight < 80
        }}
      >
        {chat.loading ? (
          <div className="empty-state loading-state" role="status">
            <span className="spinner" />
            Opening your conversation…
          </div>
        ) : chat.messages.length ? (
          <div className="conversation">
            {chat.messages.map((message) => (
              <Message
                key={message.key}
                message={message}
                sessionId={chat.sessionId}
                live={chat.busy && message.status === 'running'}
              />
            ))}
          </div>
        ) : (
          <section className="empty-state">
            <span className="welcome-mark">
              <Icon name="chart" />
            </span>
            <p className="eyebrow">A LITTLE CLARITY</p>
            <h1>
              What would you
              <br />
              like to understand?
            </h1>
            <p className="welcome-copy">
              Your questions. Your data. A clearer picture.
            </p>
            <div className="starters">
              {starters.map(([label, prompt]) => (
                <button
                  key={label}
                  onClick={() => setSuggestion({ text: prompt })}
                >
                  {label}
                  <span>↗</span>
                </button>
              ))}
            </div>
          </section>
        )}
      </div>
      <Composer
        busy={chat.busy}
        disabled={chat.loading}
        suggestion={suggestion}
        onSend={(question) => void chat.send(question)}
        onStop={() => void chat.stop()}
      />
      {history && (
        <History
          selected={chat.sessionId}
          onClose={() => setHistory(false)}
          onSelect={(id) => {
            setHistory(false)
            setSuggestion(null)
            void chat.openSession(id)
          }}
        />
      )}
    </main>
  )
}
