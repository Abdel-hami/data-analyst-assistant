import { useEffect, useRef, useState } from 'react'
import { api, fromRun } from './api'
import { updateSteps } from './activity'
import type { Message } from './types'

const errorText = (error: unknown) =>
  error instanceof Error
    ? error.message
    : 'Something went wrong. Please try again.'

export function useChat() {
  const [messages, setMessages] = useState<Message[]>([])
  const [sessionId, setSessionId] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const controller = useRef<AbortController | null>(null)
  const runId = useRef<string | null>(null)
  useEffect(() => () => controller.current?.abort(), [])

  async function openSession(id: string | null) {
    if (controller.current || loading) return
    setError('')
    setSessionId(id)
    setMessages([])
    if (!id) return
    setLoading(true)
    try {
      setMessages(await api.conversation(id))
    } catch (error) {
      setError(errorText(error))
    } finally {
      setLoading(false)
    }
  }

  async function send(question: string) {
    if (!question.trim() || controller.current || loading) return
    const abort = new AbortController()
    controller.current = abort
    runId.current = null
    setBusy(true)
    setError('')
    const key = crypto.randomUUID()
    const update = (change: (message: Message) => Message) =>
      setMessages((items) => {
        const current = items.find((message) => message.key === key)
        if (!current) return items
        const next = change(current)
        return next === current
          ? items
          : items.map((message) => (message === current ? next : message))
      })
    setMessages((items) => [
      ...items,
      {
        key,
        question,
        status: 'running',
        answer: null,
        text: '',
        queries: [],
        charts: [],
        steps: [],
      },
    ])
    try {
      let id = sessionId
      if (!id) {
        const session = await api.createSession(question.slice(0, 80))
        id = session.id
        setSessionId(id)
      }
      await api.ask(id, question, abort.signal, (event) => {
        switch (event.kind) {
          case 'error':
            throw new Error(event.data.detail)
          case 'started':
            runId.current = event.data.run_id
            update((message) => ({ ...message, runId: event.data.run_id }))
            break
          case 'activity':
            update((message) => {
              const steps = updateSteps(message.steps, event.data)
              return steps === message.steps ? message : { ...message, steps }
            })
            break
          case 'answer':
            update((message) =>
              message.text === event.data.explanation
                ? message
                : { ...message, text: event.data.explanation },
            )
            break
          case 'query':
            update((message) => ({
              ...message,
              queries: [...message.queries, event.data],
            }))
            break
          case 'result':
            update((message) => ({
              ...fromRun(event.data, message.steps),
              key,
            }))
            break
        }
      })
    } catch (error) {
      const cancelled = abort.signal.aborted
      update((message) => ({
        ...message,
        status: cancelled ? 'cancelled' : 'failed',
        text: '',
        answer: null,
        error: cancelled ? undefined : errorText(error),
      }))
    } finally {
      abort.abort()
      controller.current = null
      setBusy(false)
    }
  }

  async function stop() {
    if (!runId.current) {
      controller.current?.abort()
      return
    }
    try {
      await api.cancel(runId.current)
    } catch (error) {
      setError(errorText(error))
    }
  }

  return { messages, sessionId, busy, loading, error, openSession, send, stop }
}
