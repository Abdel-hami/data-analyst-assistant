import { useEffect, useRef, useState } from 'react'
import { api } from '../chat/api'
import type { Session } from '../chat/types'
import { Icon } from './Icon'

export function History({
  selected,
  onSelect,
  onClose,
}: {
  selected: string | null
  onSelect: (id: string) => void
  onClose: () => void
}) {
  const [sessions, setSessions] = useState<Session[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [more, setMore] = useState(false)
  const dialog = useRef<HTMLDialogElement>(null)
  useEffect(() => {
    dialog.current?.showModal()
  }, [])
  useEffect(() => {
    let active = true
    api
      .sessions()
      .then((items) => {
        if (active) {
          setSessions(items)
          setMore(items.length === 50)
        }
      })
      .catch(() => {
        if (active) setError('Conversations could not be loaded.')
      })
      .finally(() => {
        if (active) setLoading(false)
      })
    return () => {
      active = false
    }
  }, [])
  async function loadMore() {
    setLoading(true)
    try {
      const items = await api.sessions(sessions.length)
      setSessions((current) => [...current, ...items])
      setMore(items.length === 50)
    } catch {
      setError('More conversations could not be loaded.')
    } finally {
      setLoading(false)
    }
  }
  return (
    <dialog
      ref={dialog}
      className="history-dialog"
      aria-labelledby="history-title"
      onCancel={onClose}
      onClick={(event) => {
        if (event.target === event.currentTarget) onClose()
      }}
    >
      <div className="history-header">
        <h2 id="history-title">Conversations</h2>
        <button
          className="icon-button"
          aria-label="Close conversations"
          onClick={onClose}
        >
          <Icon name="close" />
        </button>
      </div>
      <div className="history-list">
        {sessions.map((session) => (
          <button
            key={session.id}
            className={selected === session.id ? 'selected' : ''}
            onClick={() => onSelect(session.id)}
          >
            {session.title}
            <Icon name="chevron" />
          </button>
        ))}
        {!loading && !sessions.length && !error && (
          <p>Your conversations will appear here.</p>
        )}
        {error && <p role="alert">{error}</p>}
        {loading && <p role="status">Loading conversations…</p>}
        {more && (
          <button
            disabled={loading}
            className="load-more"
            onClick={() => void loadMore()}
          >
            Load more
          </button>
        )}
      </div>
    </dialog>
  )
}
