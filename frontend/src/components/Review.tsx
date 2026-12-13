import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { BarChart3, Download, Heading, MessageSquare, Pencil, RefreshCw, Table2, Trash2, X } from 'lucide-react'
import { useEffect, useRef, useState, type RefObject } from 'react'
import { toast } from 'sonner'
import {
  addCommentMutation,
  deleteCommentMutation,
  editCommentMutation,
  getRunQueryKey,
  getVersionOptions,
  listCommentsOptions,
  listCommentsQueryKey,
  listRunsQueryKey,
  listVersionsOptions,
  retryRevisionMutation,
  reviseRunMutation,
} from '@/client/@tanstack/react-query.gen'
import type { CommentIn, CommentOut, RunDetail } from '@/client/types.gen'
import { ReportMarkdown, type CommentTarget } from '@/components/ReportMarkdown'
import { errorMessage } from '@/lib/api'
import { cn } from '@/lib/utils'

type Anchor = Omit<CommentIn, 'body'>
type Draft = { anchor: Anchor; x: number; y: number; element?: HTMLElement }

/** A finished report you can comment on: select text (also in a table), or use the button on a table or chart.
 * "Update report" sends the open comments to the agent, which writes the next version in the same conversation.
 * Earlier versions stay readable, with the agent's reply to each comment. */
export function Review({ run }: { run: RunDetail }) {
  const qc = useQueryClient()
  const path = { path: { run_id: run.id } }
  const comments = useQuery({ ...listCommentsOptions(path), staleTime: 0 })
  const versions = useQuery({ ...listVersionsOptions(path), staleTime: 0 })
  const [viewing, setViewing] = useState<number | null>(null) // null: the latest version
  const completed = run.status === 'completed'
  const version = viewing ?? (completed ? run.version : (versions.data?.at(-1)?.version ?? 0))
  const latest = completed && version === run.version
  const old = useQuery({
    ...getVersionOptions({ path: { run_id: run.id, version } }),
    enabled: !latest && version > 0,
  })
  const report = latest ? (run.report ?? '') : (old.data?.report ?? '')
  const article = useRef<HTMLElement>(null)
  const [draft, setDraft] = useState<Draft | null>(null)
  const [active, setActive] = useState<number | null>(null)

  const refresh = () => qc.invalidateQueries({ queryKey: listCommentsQueryKey(path) })
  const onError = (err: unknown) => {
    toast.error(errorMessage(err))
    void qc.invalidateQueries({ queryKey: getRunQueryKey(path) })
  }
  const add = useMutation({ ...addCommentMutation(), onSuccess: () => void refresh(), onError })
  const revise = useMutation({
    ...reviseRunMutation(),
    onSuccess: () => {
      void refresh()
      void qc.invalidateQueries({ queryKey: listRunsQueryKey() })
      void qc.invalidateQueries({ queryKey: getRunQueryKey(path) })
    },
    onError,
  })

  const retry = useMutation({
    ...retryRevisionMutation(),
    onSuccess: () => {
      void refresh()
      void qc.invalidateQueries({ queryKey: listRunsQueryKey() })
      void qc.invalidateQueries({ queryKey: getRunQueryKey(path) })
    },
    onError,
  })

  const shown = (comments.data ?? []).filter((c) => c.version === version)
  const open = shown.filter((c) => c.status === 'open')
  useHighlights(article, shown, active, report)

  if (!completed && !version) {
    if (versions.isError) return <p className="text-danger">{errorMessage(versions.error)}</p>
    return versions.isPending ? <p>Loading saved versions…</p> : <p>No saved versions.</p>
  }

  // text: a selection inside the report (not inside a chart) opens the comment box under it
  const onMouseUp = () => {
    if (!latest) return
    const sel = window.getSelection()
    const root = article.current
    if (!sel || sel.isCollapsed || !root) return
    const range = sel.getRangeAt(0)
    if (!root.contains(range.commonAncestorContainer)) return
    if ((range.commonAncestorContainer as Element).closest?.('[data-review=chart]')) return
    const quote = range.toString()
    if (!quote.trim()) return
    const rect = range.getBoundingClientRect()
    setDraft({ anchor: { target: 'text', ...textAnchor(root, range), quote }, x: rect.left, y: rect.bottom })
  }

  const onComment = ({ target, element, ref }: CommentTarget) => {
    const root = article.current
    if (!root) return
    const rect = element.getBoundingClientRect()
    const tableNo = [...root.querySelectorAll('[data-review=table]')].indexOf(element) + 1
    const anchor: Anchor = {
      target,
      section: sectionOf(root, element),
      target_ref: target === 'table' ? String(tableNo) : (ref ?? ''),
    }
    setDraft({ anchor, x: rect.left + 16, y: Math.min(rect.top + 40, window.innerHeight - 220), element })
  }

  const jump = (c: CommentOut) => {
    setActive(c.id)
    const root = article.current
    const el = root && (c.target === 'text' ? findQuote(root, c)?.startContainer.parentElement : targetElement(root, c))
    el?.scrollIntoView({ block: 'center', behavior: 'smooth' })
  }

  return (
    <div className="grid items-start gap-4 lg:grid-cols-[1fr_20rem]">
      <section className="card space-y-2">
        <div className="flex flex-wrap items-center justify-end gap-1">
          {(versions.data?.length ?? 0) > 1 && (
            <div className="mr-auto flex items-center gap-1 text-sm" role="group" aria-label="Versions">
              <span className="text-fg-muted">Version</span>
              {versions.data?.map((v) => (
                <button
                  key={v.version}
                  className={cn(
                    'rounded px-2 py-0.5',
                    v.version === version ? 'bg-accent-soft font-medium text-accent' : 'hover:bg-muted',
                  )}
                  onClick={() => setViewing(v.version === run.version ? null : v.version)}
                >
                  {v.version}
                </button>
              ))}
            </div>
          )}
          {latest && (
            <>
              <a className="btn-ghost" href={`/api/runs/${run.id}/report.pdf`}>
                <Download className="size-4" /> PDF
              </a>
              <button className="btn-ghost" onClick={() => downloadMarkdown(run)}>
                <Download className="size-4" /> Markdown
              </button>
            </>
          )}
        </div>
        {!completed && (
          <div className="flex flex-wrap items-center gap-3 rounded bg-muted px-3 py-2 text-sm">
            <span className="flex-1">
              Showing saved version {version}. Version {run.version} was{' '}
              {run.status === 'failed' ? 'unsuccessful' : 'cancelled'}.
            </span>
            {run.version > 1 && (
              <button
                className="btn-primary px-3 py-1"
                disabled={retry.isPending}
                onClick={() => retry.mutate({ ...path, query: { version: run.version } })}
                title="Send the same comments to the agent again, as a new attempt"
              >
                <RefreshCw className="size-4" /> Try the revision again
              </button>
            )}
          </div>
        )}
        {completed && !latest && (
          <p className="rounded bg-muted px-3 py-2 text-sm">
            Version {version}, with the comments that led to version {version + 1}.{' '}
            <button className="text-accent underline" onClick={() => setViewing(null)}>
              Back to the latest
            </button>
          </p>
        )}
        {!latest && old.isPending && <p>Loading version {version}…</p>}
        {!latest && old.isError && <p className="text-danger">{errorMessage(old.error)}</p>}
        <article ref={article} className="markdown" onMouseUp={onMouseUp}>
          <ReportMarkdown runId={run.id} version={version} onComment={latest ? onComment : undefined}>
            {report}
          </ReportMarkdown>
        </article>
      </section>

      <aside className="card space-y-3 lg:sticky lg:top-4">
        <h2 className="flex items-center gap-2 font-semibold">
          <MessageSquare className="size-4" /> Comments
        </h2>
        {latest && shown.length === 0 && (
          <p className="text-sm text-fg-muted">
            Select text to comment on it, also inside a table. Section headings, tables and charts have a comment button
            on hover. Then update the report: the agent revises it and answers every comment.
          </p>
        )}
        {!latest && shown.length === 0 && <p className="text-sm text-fg-muted">No comments on this version.</p>}
        <ul className="space-y-2">
          {shown.map((c) => (
            <CommentCard key={c.id} runId={run.id} comment={c} active={active === c.id} onJump={() => jump(c)} />
          ))}
        </ul>
        {latest && (
          <button
            className="btn-primary w-full justify-center"
            disabled={open.length === 0 || revise.isPending}
            onClick={() => revise.mutate({ ...path, query: { version } })}
          >
            <RefreshCw className="size-4" /> Update report{open.length > 0 && ` (${open.length})`}
          </button>
        )}
      </aside>

      {draft && (
        <CommentBox
          draft={draft}
          pending={add.isPending}
          onCancel={() => setDraft(null)}
          onSave={(body) =>
            add.mutate(
              { ...path, query: { version }, body: { ...draft.anchor, body } },
              {
                onSuccess: () => {
                  setDraft(null)
                  window.getSelection()?.removeAllRanges()
                },
              },
            )
          }
        />
      )}
    </div>
  )
}

/** While a revision runs: the comments the agent is working on, with its replies as they come in. */
export function RevisionComments({ run }: { run: RunDetail }) {
  const comments = useQuery({ ...listCommentsOptions({ path: { run_id: run.id } }), refetchInterval: 3000 })
  const sent = (comments.data ?? []).filter((c) => c.version === run.version - 1)
  if (!sent.length) return null
  return (
    <section className="card space-y-2">
      <h2 className="flex items-center gap-2 font-semibold">
        <MessageSquare className="size-4" /> Writing version {run.version}
      </h2>
      <ul className="space-y-2">
        {sent.map((c) => (
          <CommentCard key={c.id} runId={run.id} comment={c} active={false} />
        ))}
      </ul>
    </section>
  )
}

function CommentCard({
  runId,
  comment: c,
  active,
  onJump,
}: {
  runId: string
  comment: CommentOut
  active: boolean
  onJump?: () => void
}) {
  const qc = useQueryClient()
  const path = { path: { run_id: runId, comment_id: c.id } }
  const [editing, setEditing] = useState(false)
  const [body, setBody] = useState(c.body)
  const refresh = () => qc.invalidateQueries({ queryKey: listCommentsQueryKey({ path: { run_id: runId } }) })
  const onError = (err: unknown) => toast.error(errorMessage(err))
  const edit = useMutation({ ...editCommentMutation(), onSuccess: () => (setEditing(false), void refresh()), onError })
  const remove = useMutation({ ...deleteCommentMutation(), onSuccess: () => void refresh(), onError })
  const Icon =
    c.target === 'chart' ? BarChart3 : c.target === 'table' ? Table2 : c.target === 'section' ? Heading : MessageSquare

  return (
    <li className={cn('rounded-md border border-border p-2 text-sm', active && 'border-warn')}>
      <button className="flex w-full items-start gap-1.5 text-left text-xs text-fg-muted" onClick={onJump}>
        <Icon className="mt-0.5 size-3.5 shrink-0" />
        <span className="line-clamp-2">{targetLabel(c)}</span>
      </button>
      {editing ? (
        <div className="mt-1 space-y-1">
          <textarea className="input min-h-16 text-sm" value={body} onChange={(e) => setBody(e.target.value)} />
          <div className="flex justify-end gap-1">
            <button className="btn-ghost px-2 py-1" onClick={() => setEditing(false)}>
              Cancel
            </button>
            <button
              className="btn-primary px-2 py-1"
              disabled={!body.trim() || edit.isPending}
              onClick={() => edit.mutate({ ...path, body: { body } })}
            >
              Save
            </button>
          </div>
        </div>
      ) : (
        <p className="mt-1 whitespace-pre-wrap">{c.body}</p>
      )}
      {c.status === 'open' && !editing && (
        <div className="mt-1 flex justify-end gap-1">
          <button className="btn-ghost px-1.5 py-0.5" aria-label="Edit comment" onClick={() => setEditing(true)}>
            <Pencil className="size-3.5" />
          </button>
          <button
            className="btn-ghost px-1.5 py-0.5"
            aria-label="Delete comment"
            disabled={remove.isPending}
            onClick={() => remove.mutate(path)}
          >
            <Trash2 className="size-3.5" />
          </button>
        </div>
      )}
      {c.status === 'sent' && (
        <p className="mt-1 text-xs text-fg-muted">{onJump ? 'No reply recorded.' : 'The agent is working on it…'}</p>
      )}
      {c.reply && (
        <p className="mt-1.5 border-l-2 border-accent pl-2 text-xs">
          <span className="font-medium">Agent:</span> {c.reply}
        </p>
      )}
    </li>
  )
}

function CommentBox({
  draft,
  pending,
  onCancel,
  onSave,
}: {
  draft: Draft
  pending: boolean
  onCancel: () => void
  onSave: (body: string) => void
}) {
  const [body, setBody] = useState('')
  const left = Math.min(Math.max(8, draft.x), window.innerWidth - 336)
  const top = Math.min(draft.y + 8, window.innerHeight - 200)
  const what = targetLabel(draft.anchor, 80)
  return (
    <div
      className="card fixed z-50 w-80 space-y-2 p-3 shadow-xl"
      style={{ left, top }}
      role="dialog"
      aria-label="New comment"
      onMouseUp={(e) => e.stopPropagation()}
    >
      <div className="flex items-start gap-2">
        <p className="line-clamp-2 flex-1 text-xs text-fg-muted">{what}</p>
        <button className="text-fg-muted hover:text-fg" aria-label="Cancel" onClick={onCancel}>
          <X className="size-4" />
        </button>
      </div>
      <textarea
        autoFocus
        className="input min-h-20 text-sm"
        placeholder="What should change?"
        value={body}
        onChange={(e) => setBody(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === 'Escape') onCancel()
          if (e.key === 'Enter' && (e.metaKey || e.ctrlKey) && body.trim()) onSave(body.trim())
        }}
      />
      <div className="flex justify-end">
        <button
          className="btn-primary px-3 py-1"
          disabled={!body.trim() || pending}
          onClick={() => onSave(body.trim())}
        >
          Comment
        </button>
      </div>
    </div>
  )
}

function downloadMarkdown(run: RunDetail) {
  const url = URL.createObjectURL(new Blob([run.report ?? ''], { type: 'text/markdown' }))
  const a = Object.assign(document.createElement('a'), { href: url, download: `${run.id}.md` })
  a.click()
  URL.revokeObjectURL(url)
}

// ---- anchoring: where a comment sits in the rendered report -----------------------------------------------------

/** The report section an element is in: the number of the "## n. Title" heading before it; 0 above the first. */
function sectionOf(root: HTMLElement, node: Node): number {
  let el: Element | null = node instanceof Element ? node : node.parentElement
  while (el && el.parentElement !== root) el = el.parentElement
  for (let h = el; h; h = h.previousElementSibling) {
    if (h.tagName === 'H2') return Number(/^(\d+)\./.exec(h.textContent ?? '')?.[1] ?? 0)
  }
  return 0
}

/** The section and a few words around the selection, so a phrase that occurs twice is still found. */
function textAnchor(root: HTMLElement, range: Range) {
  const before = document.createRange()
  before.setStart(root, 0)
  before.setEnd(range.startContainer, range.startOffset)
  const after = document.createRange()
  after.setStart(range.endContainer, range.endOffset)
  after.setEnd(root, root.childNodes.length)
  return {
    section: sectionOf(root, range.startContainer),
    prefix: before.toString().slice(-40),
    suffix: after.toString().slice(0, 40),
  }
}

/** The quote's range in the rendered report: of all places it occurs, the one whose context matches best. */
function findQuote(root: HTMLElement, c: CommentOut): Range | null {
  const quote = c.quote ?? ''
  if (!quote) return null
  const nodes: Text[] = []
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT)
  while (walker.nextNode()) nodes.push(walker.currentNode as Text)
  const text = nodes.map((n) => n.data).join('')
  let best = -1
  let bestScore = -1
  for (let i = text.indexOf(quote); i >= 0; i = text.indexOf(quote, i + 1)) {
    const score =
      common(text.slice(0, i), c.prefix ?? '', true) + common(text.slice(i + quote.length), c.suffix ?? '', false)
    if (score > bestScore) [best, bestScore] = [i, score]
  }
  if (best < 0) return null
  const range = document.createRange()
  let offset = 0
  for (const node of nodes) {
    const end = offset + node.data.length
    if (best >= offset && best <= end) range.setStart(node, best - offset)
    if (best + quote.length >= offset && best + quote.length <= end) {
      range.setEnd(node, best + quote.length - offset)
      break
    }
    offset = end
  }
  return range
}

/** How many characters two strings share at their meeting point (the end of `a` and of `b`, or both starts). */
function common(a: string, b: string, fromEnd: boolean) {
  let n = 0
  while (n < a.length && n < b.length) {
    const [x, y] = fromEnd ? [a[a.length - 1 - n], b[b.length - 1 - n]] : [a[n], b[n]]
    if (x !== y) break
    n++
  }
  return n
}

/** How a comment's spot reads in the panel and the comment box. */
function targetLabel(c: Anchor, max = 0) {
  const quote = c.quote ?? ''
  switch (c.target) {
    case 'text':
      return `“${max && quote.length > max ? `${quote.slice(0, max)}…` : quote}”`
    case 'section':
      return `Section: ${c.target_ref}`
    case 'chart':
      return `Chart ${c.target_ref}`
    default:
      return `Table ${c.target_ref}`
  }
}

function targetElement(root: HTMLElement, c: CommentOut): HTMLElement | null {
  if (c.target === 'section') {
    return (
      [...root.querySelectorAll<HTMLElement>('[data-review=section]')].find(
        (h) => (h.textContent ?? '') === c.target_ref,
      ) ?? null
    )
  }
  if (c.target === 'chart') return root.querySelector(`[data-chart="${CSS.escape(c.target_ref ?? '')}"]`)
  return (root.querySelectorAll('[data-review=table]')[Number(c.target_ref) - 1] as HTMLElement) ?? null
}

/** Marks commented text with the CSS Custom Highlight API (no change to the rendered DOM), and outlines commented
 * tables and charts. Runs again when the comments, the active one or the report change. */
function useHighlights(
  article: RefObject<HTMLElement | null>,
  comments: CommentOut[],
  active: number | null,
  report: string,
) {
  useEffect(() => {
    const root = article.current
    if (!root || !report) return // re-anchor after every change of the rendered report
    const frame = requestAnimationFrame(() => {
      const marked: Range[] = []
      const current: Range[] = []
      root.querySelectorAll('[data-commented]').forEach((el) => el.removeAttribute('data-commented'))
      for (const c of comments) {
        if (c.target === 'text') {
          const range = findQuote(root, c)
          if (range) (c.id === active ? current : marked).push(range)
        } else {
          targetElement(root, c)?.setAttribute('data-commented', c.id === active ? 'active' : '')
        }
      }
      if ('highlights' in CSS) {
        CSS.highlights.set('comment', new Highlight(...marked))
        CSS.highlights.set('comment-active', new Highlight(...current))
      }
    })
    return () => cancelAnimationFrame(frame)
  }, [article, comments, active, report])
}
