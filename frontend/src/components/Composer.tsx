import { useEffect, useRef, useState } from 'react'
import { Icon } from './Icon'

export function Composer({
  busy,
  disabled,
  suggestion,
  onSend,
  onStop,
}: {
  busy: boolean
  disabled: boolean
  suggestion: { text: string } | null
  onSend: (question: string) => void
  onStop: () => void
}) {
  const [value, setValue] = useState('')
  const input = useRef<HTMLTextAreaElement>(null)
  useEffect(() => {
    if (suggestion) {
      setValue(suggestion.text)
      input.current?.focus()
    }
  }, [suggestion])
  useEffect(() => {
    if (!input.current) return
    input.current.style.height = 'auto'
    input.current.style.height = `${Math.min(input.current.scrollHeight, 160)}px`
  }, [value])
  function send() {
    if (!value.trim() || busy || disabled) return
    onSend(value.trim())
    setValue('')
  }
  return (
    <div className="composer-wrap">
      <form
        className="composer"
        onSubmit={(event) => {
          event.preventDefault()
          send()
        }}
      >
        <textarea
          ref={input}
          rows={1}
          maxLength={8000}
          value={value}
          disabled={disabled}
          onChange={(event) => setValue(event.target.value)}
          placeholder="Ask anything about your data…"
          aria-label="Ask anything about your data"
          onKeyDown={(event) => {
            if (
              event.key === 'Enter' &&
              !event.shiftKey &&
              !event.nativeEvent.isComposing
            ) {
              event.preventDefault()
              send()
            }
          }}
        />
        {busy ? (
          <button
            type="button"
            className="send-button stop"
            aria-label="Stop analysis"
            onClick={onStop}
          >
            <Icon name="stop" />
          </button>
        ) : (
          <button
            className="send-button"
            type="submit"
            aria-label="Send message"
            disabled={disabled || !value.trim()}
          >
            <Icon name="send" />
          </button>
        )}
      </form>
      <p className="composer-hint">
        Enter to send <span>·</span> Shift + Enter for a new line
      </p>
    </div>
  )
}
