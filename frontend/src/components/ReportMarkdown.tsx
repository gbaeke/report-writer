import { useQuery } from '@tanstack/react-query'
import { MessageSquarePlus } from 'lucide-react'
import { createContext, useContext, type ReactNode } from 'react'
import Markdown, { defaultUrlTransform } from 'react-markdown'
import remarkGfm from 'remark-gfm'

/** What a table or a chart needs to know to offer "comment on this", and which run/version its charts come from. */
export type CommentTarget = { target: 'section' | 'table' | 'chart'; element: HTMLElement; ref?: string }

type ReportContext = {
  runId: string
  version?: number // saved snapshot, omitted for a draft
  live?: boolean
  onComment?: (target: CommentTarget) => void // set while reviewing
}

const Ctx = createContext<ReportContext>({ runId: '' })

/** The agent's Markdown: GitHub tables, and ![caption](chart:name) as the chart the server renders (the same SVG as
 * in the PDF). While reviewing, tables and charts get a "comment" button. */
export function ReportMarkdown({ children, ...context }: ReportContext & { children: string }) {
  return (
    <Ctx.Provider value={context}>
      <Markdown
        remarkPlugins={[remarkGfm]}
        urlTransform={(url) => (url.startsWith('chart:') ? url : defaultUrlTransform(url))}
        components={COMPONENTS}
      >
        {children}
      </Markdown>
    </Ctx.Provider>
  )
}

function CommentButton({ label, onClick }: { label: string; onClick: (button: HTMLElement) => void }) {
  return (
    <button
      type="button"
      title={label}
      aria-label={label}
      className="absolute top-1 right-1 z-10 rounded-md border border-border bg-surface p-1 text-fg-muted opacity-0 shadow-sm transition-opacity group-hover:opacity-100 hover:text-accent focus:opacity-100"
      onClick={(e) => onClick(e.currentTarget)}
    >
      <MessageSquarePlus className="size-4" />
    </button>
  )
}

function Table({ children }: { children?: ReactNode }) {
  const { onComment } = useContext(Ctx)
  return (
    <div className="group relative" data-review="table">
      <table>{children}</table>
      {onComment && (
        <CommentButton
          label="Comment on this table"
          onClick={(button) => onComment({ target: 'table', element: button.parentElement as HTMLElement })}
        />
      )}
    </div>
  )
}

function Image({ src, alt }: { src?: string | Blob; alt?: string }) {
  if (typeof src !== 'string' || !src.startsWith('chart:')) {
    return <img src={typeof src === 'string' ? src : undefined} alt={alt ?? ''} />
  }
  return <Chart name={src.slice('chart:'.length)} caption={alt ?? ''} />
}

/** A section heading (the numbered sections and the executive summary): comment on the whole section. The button
 * sits inside the heading and has no text, so text anchoring and the section numbering are unaffected. */
function SectionHeading({ children }: { children?: ReactNode }) {
  const { onComment } = useContext(Ctx)
  return (
    <h2 className="group relative pr-9" data-review="section">
      {children}
      {onComment && (
        <CommentButton
          label="Comment on this whole section"
          onClick={(button) => {
            const heading = button.parentElement as HTMLElement
            onComment({ target: 'section', element: heading, ref: heading.textContent ?? '' })
          }}
        />
      )}
    </h2>
  )
}

const COMPONENTS = { img: Image, table: Table, h2: SectionHeading }

/** A chart inlined (not an <img>), so its per-mark tooltips work. The SVG comes from our own renderer, which escapes
 * every text it puts in. */
function Chart({ name, caption }: { name: string; caption: string }) {
  const { runId, version, onComment, live } = useContext(Ctx)
  const svg = useQuery({
    queryKey: ['chart', runId, name, version ?? 'latest'],
    refetchInterval: live ? 3000 : false,
    queryFn: async () => {
      const query = version != null ? `?version=${version}` : ''
      const res = await fetch(`/api/runs/${runId}/charts/${encodeURIComponent(name)}.svg${query}`)
      if (!res.ok) throw new Error(`Chart ${name} is missing`)
      return res.text()
    },
  })
  return (
    <span className="group relative my-4 block" data-review="chart" data-chart={name}>
      {svg.data ? (
        <span
          role="img"
          aria-label={caption || name}
          className="block rounded-md border border-border bg-white p-3 [&_svg]:h-auto [&_svg]:w-full"
          dangerouslySetInnerHTML={{ __html: svg.data }}
        />
      ) : (
        <span className="block text-xs text-fg-muted">
          {svg.isError ? `[chart missing: ${caption || name}]` : 'Loading chart…'}
        </span>
      )}
      {caption && <span className="mt-1 block text-xs text-fg-muted">{caption}</span>}
      {onComment && (
        <CommentButton
          label="Comment on this chart"
          onClick={(button) => onComment({ target: 'chart', element: button.parentElement as HTMLElement, ref: name })}
        />
      )}
    </span>
  )
}
