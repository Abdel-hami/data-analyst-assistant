import { memo, useState } from 'react'
import { Icon } from './Icon'

export const SqlBlock = memo(function SqlBlock({ sql }: { sql: string }) {
  const [expanded, setExpanded] = useState(false)
  const [copied, setCopied] = useState(false)
  const [error, setError] = useState(false)
  async function copy() {
    try {
      await navigator.clipboard.writeText(sql)
      setCopied(true)
      setError(false)
    } catch {
      setError(true)
    }
  }
  return (
    <section className="sql-block" aria-label="Executed SQL">
      <div className="sql-heading">
        <button
          className="sql-toggle"
          aria-expanded={expanded}
          onClick={() => setExpanded(!expanded)}
        >
          <span>SQL</span>
          <Icon name="chevron" className={expanded ? 'turned' : ''} />
        </button>
        {expanded && (
          <button className="sql-copy" onClick={() => void copy()}>
            <Icon name={copied ? 'check' : 'copy'} />
            {error ? 'Select to copy' : copied ? 'Copied' : 'Copy'}
          </button>
        )}
      </div>
      {expanded && (
        <pre tabIndex={0}>
          <code>{sql}</code>
        </pre>
      )}
    </section>
  )
})
