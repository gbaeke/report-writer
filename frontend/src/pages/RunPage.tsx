import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  ArrowLeft,
  CircleAlert,
  CircleCheck,
  CircleDashed,
  Clock,
  Gauge,
  Download,
  FileText,
  FolderOpen,
  LoaderCircle,
  Send,
  Skull,
  Trash2,
  TriangleAlert,
} from 'lucide-react'
import { createContext, useContext, useState, type FormEvent } from 'react'
import Markdown, { defaultUrlTransform } from 'react-markdown'
import { Link, useNavigate, useParams } from 'react-router'
import remarkGfm from 'remark-gfm'
import { toast } from 'sonner'
import {
  answerRunMutation,
  cancelRunMutation,
  deleteRunMutation,
  getRunOptions,
  getRunQueryKey,
  infoOptions,
  killWorkerMutation,
  listRunFilesOptions,
  listRunsQueryKey,
  readRunFileOptions,
} from '@/client/@tanstack/react-query.gen'
import type { EventOut, RunDetail, SectionOut, TodoOut } from '@/client/types.gen'
import { StatusBadge, TERMINAL } from '@/components/StatusBadge'
import { errorMessage, useMe } from '@/lib/api'
import { cn, timeAgo, timeOfDay } from '@/lib/utils'

/** One run, followed live. Leaving this page changes nothing for the run; coming back shows where it is. */
export function RunPage() {
  const { id = '' } = useParams()
  const path = { path: { run_id: id } }
  const qc = useQueryClient()
  const navigate = useNavigate()
  const run = useQuery({
    ...getRunOptions(path),
    refetchInterval: (q) => (q.state.data && TERMINAL.has(q.state.data.status) ? false : 2000),
  })
  const info = useQuery(infoOptions())
  const me = useMe().data

  const update = (data: RunDetail) => {
    qc.setQueryData(getRunQueryKey(path), data)
    void qc.invalidateQueries({ queryKey: listRunsQueryKey() })
  }
  const onError = (err: unknown) => toast.error(errorMessage(err))
  const cancel = useMutation({ ...cancelRunMutation(), onSuccess: update, onError })
  const kill = useMutation({ ...killWorkerMutation(), onSuccess: update, onError })
  const remove = useMutation({
    ...deleteRunMutation(),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: listRunsQueryKey() })
      void navigate('/')
    },
    onError,
  })

  if (run.isPending) return <p className="text-fg-muted">Loading…</p>
  if (run.isError) return <p className="text-danger">{errorMessage(run.error)}</p>
  const r = run.data
  const finished = TERMINAL.has(r.status)
  const active = !finished && r.status !== 'cancelling'
  // an admin may delete a cancel the scheduler never confirmed (a hung instance can't be terminated)
  const stuckCancel = r.status === 'cancelling' && r.stalled && me?.user.is_admin === true

  return (
    <div className="mx-auto max-w-6xl space-y-4">
      <Link to="/" className="inline-flex items-center gap-1 text-fg-muted hover:text-fg">
        <ArrowLeft className="size-4" /> Reports
      </Link>

      <header className="flex flex-wrap items-start gap-3">
        <div className="min-w-0 flex-1">
          <h1 className="text-xl font-semibold">{r.title}</h1>
          <p className="text-xs text-fg-muted">
            {r.definition.report_type} · {me?.auth_enabled && me.user.is_admin && `${r.owner_name} · `}started{' '}
            {timeAgo(r.created_at)} · {r.id}
          </p>
        </div>
        <div className="flex items-center gap-2 text-sm">
          <StatusBadge status={r.status} large />
          {active && r.queue_position == null && info.data?.demo_mode && me?.user.is_admin && (
            <button
              className="btn-ghost h-8"
              onClick={() => kill.mutate(path)}
              disabled={kill.isPending || r.status === 'waiting'}
              title="Demo: the worker that runs the next step exits hard; the other worker carries on"
            >
              <Skull className="size-4" /> Kill worker
            </button>
          )}
          {active && (
            <button className="btn-ghost h-8" onClick={() => cancel.mutate(path)} disabled={cancel.isPending}>
              Cancel
            </button>
          )}
          {(finished || stuckCancel) && (
            <button className="btn-danger h-8" onClick={() => remove.mutate(path)} disabled={remove.isPending}>
              <Trash2 className="size-4" /> Delete
            </button>
          )}
        </div>
      </header>

      {r.status === 'waiting' && r.question && <QuestionCard runId={r.id} question={r.question} onAnswered={update} />}
      {r.note && (
        <p className="card py-2 text-sm">
          <span className="font-medium">Note for this report:</span> <span className="text-fg-muted">{r.note}</span>
        </p>
      )}
      {r.queue_position != null && (
        <Banner tone="info" icon={Clock} title="Waiting for a free slot">
          {r.queue_position === 0 ? 'This run is next in line.' : `${r.queue_position} runs are ahead of this one.`} To
          keep the model within its limits, only a few runs work at the same time (and at most a few per person). It
          starts by itself; you can leave this page.
        </Banner>
      )}
      {r.status === 'failed' && (
        <Banner tone="danger" icon={CircleAlert} title="The run failed">
          {r.error}
        </Banner>
      )}
      {r.throttled && !r.stalled && (
        <Banner tone="warn" icon={Gauge} title="The model is busy">
          The model is overloaded right now, so this run goes slower. Please be patient: it continues by itself.
        </Banner>
      )}
      {r.stalled && (
        <Banner tone="warn" icon={TriangleAlert} title="No progress for a while">
          {r.status === 'cancelling'
            ? 'The scheduler has not confirmed the cancel. The instance may be stuck: check the Durable Task dashboard. An admin can delete the run.'
            : 'The run is still marked as running, but nothing has happened for some time. A step may be stuck: check the workers and the Durable Task dashboard.'}
        </Banner>
      )}

      {r.status === 'completed' ? (
        // A finished report gets the full width; how it was made stays one click away.
        <>
          <Report run={r} />
          <details className="group">
            <summary className="cursor-pointer text-sm text-fg-muted select-none hover:text-fg">
              <span className="group-open:hidden">Show</span>
              <span className="hidden group-open:inline">Hide</span> plan, files and timeline ({r.events.length} events)
            </summary>
            <div className="mt-3 grid gap-4 lg:grid-cols-2">
              <div className="space-y-4">
                <Plan todos={r.plan} />
                <Files runId={r.id} active={false} />
              </div>
              <Timeline events={r.events} />
            </div>
          </details>
        </>
      ) : (
        <div className="grid gap-4 lg:grid-cols-[22rem_1fr]">
          <div className="space-y-4">
            <Plan todos={r.plan} />
            <Files runId={r.id} active={!TERMINAL.has(r.status)} />
            <Timeline events={r.events} />
          </div>
          <Report run={r} />
        </div>
      )}
    </div>
  )
}

function QuestionCard({
  runId,
  question,
  onAnswered,
}: {
  runId: string
  question: string
  onAnswered: (r: RunDetail) => void
}) {
  const [answer, setAnswer] = useState('')
  const send = useMutation({
    ...answerRunMutation(),
    onSuccess: (data) => {
      setAnswer('')
      onAnswered(data)
    },
    onError: (err) => toast.error(errorMessage(err)),
  })
  const submit = (e: FormEvent) => {
    e.preventDefault()
    send.mutate({ path: { run_id: runId }, body: { answer } })
  }
  return (
    <form onSubmit={submit} className="card space-y-3 border-warn">
      <div>
        <div className="text-xs font-medium tracking-wide text-warn uppercase">The agent has a question</div>
        <p className="mt-1 text-base">{question}</p>
        <p className="mt-1 text-xs text-fg-muted">
          The run waits for your answer. No worker is busy meanwhile: you can leave and answer later.
        </p>
      </div>
      <textarea
        className="input min-h-20"
        value={answer}
        onChange={(e) => setAnswer(e.target.value)}
        placeholder="Your answer"
        autoFocus
      />
      <button className="btn-primary" disabled={!answer.trim() || send.isPending}>
        <Send className="size-4" /> Send answer
      </button>
    </form>
  )
}

const bannerTone = {
  danger: { border: 'border-danger', icon: 'text-danger' },
  warn: { border: 'border-warn', icon: 'text-warn' },
  info: { border: 'border-accent', icon: 'text-accent' },
}

function Banner({
  tone,
  icon: Icon,
  title,
  children,
}: {
  tone: 'danger' | 'warn' | 'info'
  icon: typeof CircleAlert
  title: string
  children: React.ReactNode
}) {
  return (
    <div className={cn('card flex gap-3', bannerTone[tone].border)}>
      <Icon className={cn('mt-0.5 size-5 shrink-0', bannerTone[tone].icon)} />
      <div className="min-w-0">
        <div className="font-medium">{title}</div>
        <div className="text-fg-muted break-words">{children}</div>
      </div>
    </div>
  )
}

const todoIcon = { completed: CircleCheck, in_progress: LoaderCircle, pending: CircleDashed }

function Plan({ todos }: { todos: TodoOut[] }) {
  return (
    <section className="card space-y-2">
      <h2 className="font-semibold">Plan</h2>
      {todos.length === 0 && <p className="text-fg-muted">The agent has not made a plan yet.</p>}
      <ul className="space-y-1.5">
        {todos.map((t, i) => {
          const Icon = todoIcon[t.status as keyof typeof todoIcon] ?? CircleDashed
          return (
            <li key={i} className="flex gap-2">
              <Icon
                className={cn(
                  'mt-0.5 size-4 shrink-0',
                  t.status === 'completed' ? 'text-ok' : t.status === 'in_progress' ? 'text-accent' : 'text-fg-muted',
                )}
              />
              <span className={cn(t.status === 'completed' && 'text-fg-muted line-through')}>{t.content}</span>
            </li>
          )
        })}
      </ul>
    </section>
  )
}

const kindStyle: Record<string, string> = {
  error: 'text-danger',
  warning: 'text-warn',
  throttle: 'text-warn',
  question: 'text-warn',
  answer: 'text-accent',
  section: 'text-ok',
}

/** The timeline, newest first. A change of worker is marked: that's a takeover after a crash (or a normal
 * hand-over between steps, as either worker can take any step). */
function Timeline({ events }: { events: EventOut[] }) {
  const rows = events.map((e, i) => {
    const previous = events.slice(0, i).findLast((p) => p.worker !== 'api')
    const handover = e.worker !== 'api' && previous !== undefined && previous.worker !== e.worker
    return { e, handover }
  })
  return (
    <section className="card space-y-2">
      <h2 className="font-semibold">Timeline</h2>
      <ol className="space-y-1.5">
        {rows.reverse().map(({ e, handover }) => (
          <li key={e.id}>
            {handover && (
              <div className="my-1 rounded bg-accent-soft px-2 py-0.5 text-xs text-accent">Continued on {e.worker}</div>
            )}
            <div className="flex gap-2 text-xs">
              <span className="shrink-0 text-fg-muted tabular-nums">{timeOfDay(e.at)}</span>
              <span className={cn('min-w-0 flex-1 break-words', kindStyle[e.kind])}>
                {e.kind === 'question' && 'Question: '}
                {e.kind === 'answer' && 'Your answer: '}
                {e.message}
              </span>
              <span className="shrink-0 text-fg-muted">{e.worker}</span>
            </div>
          </li>
        ))}
      </ol>
    </section>
  )
}

/** The run's file space: its source documents (read-only) and the notes the agent writes. Click a file to read it. */
function Files({ runId, active }: { runId: string; active: boolean }) {
  const [open, setOpen] = useState<string | null>(null)
  const files = useQuery({
    ...listRunFilesOptions({ path: { run_id: runId } }),
    refetchInterval: active ? 3000 : false,
  })
  const content = useQuery({
    ...readRunFileOptions({ path: { run_id: runId }, query: { path: open ?? '' } }),
    enabled: open != null,
    refetchInterval: active && open?.startsWith('/notes/') ? 3000 : false,
  })
  if (!files.data?.length) return null
  return (
    <section className="card space-y-2">
      <h2 className="flex items-center gap-2 font-semibold">
        <FolderOpen className="size-4" /> Files
      </h2>
      <ul className="space-y-0.5 text-sm">
        {files.data.map((f) => (
          <li key={f.path}>
            <button
              className={cn(
                'flex w-full items-center gap-2 rounded px-1.5 py-0.5 text-left hover:bg-muted',
                open === f.path && 'bg-muted',
              )}
              onClick={() => setOpen(open === f.path ? null : f.path)}
            >
              <FileText
                className={cn('size-3.5 shrink-0', f.path.startsWith('/notes/') ? 'text-accent' : 'text-fg-muted')}
              />
              <span className="min-w-0 flex-1 truncate">{f.path}</span>
              <span className="text-xs text-fg-muted tabular-nums">{f.size.toLocaleString()}</span>
            </button>
          </li>
        ))}
      </ul>
      {open && (
        <pre className="max-h-80 overflow-auto rounded bg-muted p-2 text-xs whitespace-pre-wrap">
          {content.isPending ? 'Loading…' : (content.data?.content ?? errorMessage(content.error))}
        </pre>
      )}
    </section>
  )
}

function Report({ run }: { run: RunDetail }) {
  if (run.report) {
    const download = () => {
      const url = URL.createObjectURL(new Blob([run.report ?? ''], { type: 'text/markdown' }))
      const a = Object.assign(document.createElement('a'), { href: url, download: `${run.id}.md` })
      a.click()
      URL.revokeObjectURL(url)
    }
    return (
      <section className="card space-y-2">
        <div className="flex justify-end gap-1">
          <a className="btn-ghost" href={`/api/runs/${run.id}/report.pdf`}>
            <Download className="size-4" /> PDF
          </a>
          <button className="btn-ghost" onClick={download}>
            <Download className="size-4" /> Markdown
          </button>
        </div>
        <article className="markdown">
          <ReportMarkdown runId={run.id}>{run.report}</ReportMarkdown>
        </article>
      </section>
    )
  }
  return (
    <section className="card space-y-4">
      <h2 className="font-semibold">Sections</h2>
      {run.sections.length === 0 && <p className="text-fg-muted">Sections appear here as the agent saves them.</p>}
      {run.sections.map((s: SectionOut) => (
        <article key={s.index} className="markdown">
          <h2>
            {s.index}. {s.title}
          </h2>
          <ReportMarkdown runId={run.id}>{s.markdown}</ReportMarkdown>
          <p className="text-xs text-fg-muted">Saved by {s.worker}</p>
        </article>
      ))}
    </section>
  )
}

const RunIdContext = createContext('')

/** The agent's Markdown: GitHub tables, and ![caption](chart:name) as the chart the server renders (the same SVG as
 * in the PDF). Charts sit on their own white surface, also in dark mode. */
function ReportMarkdown({ runId, children }: { runId: string; children: string }) {
  return (
    <RunIdContext.Provider value={runId}>
      <Markdown
        remarkPlugins={[remarkGfm]}
        urlTransform={(url) => (url.startsWith('chart:') ? url : defaultUrlTransform(url))}
        components={MARKDOWN_COMPONENTS}
      >
        {children}
      </Markdown>
    </RunIdContext.Provider>
  )
}

function MarkdownImage({ src, alt }: { src?: string | Blob; alt?: string }) {
  const runId = useContext(RunIdContext)
  if (typeof src !== 'string' || !src.startsWith('chart:'))
    return <img src={typeof src === 'string' ? src : undefined} alt={alt ?? ''} />
  return <Chart runId={runId} name={src.slice('chart:'.length)} caption={alt ?? ''} />
}

const MARKDOWN_COMPONENTS = { img: MarkdownImage }

/** A chart inlined (not an <img>), so its per-mark tooltips work. The SVG comes from our own renderer, which escapes
 * every text it puts in. */
function Chart({ runId, name, caption }: { runId: string; name: string; caption: string }) {
  const svg = useQuery({
    queryKey: ['chart', runId, name],
    queryFn: async () => {
      const res = await fetch(`/api/runs/${runId}/charts/${encodeURIComponent(name)}.svg`)
      if (!res.ok) throw new Error(`Chart ${name} is missing`)
      return res.text()
    },
  })
  return (
    <span className="my-4 block">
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
    </span>
  )
}
