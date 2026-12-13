import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { FileText, Paperclip, Pencil, Play, Trash2, X } from 'lucide-react'
import { useState } from 'react'
import { Link, useNavigate } from 'react-router'
import { toast } from 'sonner'
import {
  deleteDefinitionMutation,
  listDefinitionsOptions,
  listDefinitionsQueryKey,
  listRunsQueryKey,
  startRunMutation,
} from '@/client/@tanstack/react-query.gen'
import { PageBanner } from '@/components/PageBanner'
import type { DefinitionOut } from '@/client/types.gen'
import { errorMessage, useMe } from '@/lib/api'

/** What kinds of report can be written. Start one, and follow it on its own page. */
export function Definitions() {
  const qc = useQueryClient()
  const navigate = useNavigate()
  const definitions = useQuery(listDefinitionsOptions())
  const isAdmin = useMe().data?.user.is_admin ?? false // only admins change definitions (the API enforces it)
  const [starting, setStarting] = useState<DefinitionOut | null>(null)
  const onError = (err: unknown) => toast.error(errorMessage(err))
  const start = useMutation({
    ...startRunMutation(),
    onSuccess: (run) => {
      void qc.invalidateQueries({ queryKey: listRunsQueryKey() })
      void navigate(`/runs/${run.id}`)
    },
    onError,
  })
  const remove = useMutation({
    ...deleteDefinitionMutation(),
    onSuccess: () => qc.invalidateQueries({ queryKey: listDefinitionsQueryKey() }),
    onError,
  })

  return (
    <div className="space-y-6">
      <PageBanner
        title="Definitions"
        action={isAdmin ? { to: '/definitions/new', label: 'New definition' } : undefined}
      />
      {definitions.isPending && <p className="text-fg-muted">Loading…</p>}
      {definitions.isError && <p className="text-danger">{errorMessage(definitions.error)}</p>}
      {definitions.data?.length === 0 && (
        <p className="card text-fg-muted">
          No definitions yet. {isAdmin ? 'Create one to start writing reports.' : 'Ask an admin to add a definition.'}
        </p>
      )}
      <ul className="grid gap-5 md:grid-cols-2">
        {definitions.data?.map((d) => (
          <li key={d.id} className="card flex min-w-0 flex-col gap-5 wrap-anywhere sm:p-6">
            <div className="min-w-0 flex-1 space-y-3">
              <div className="w-fit rounded-md bg-accent-soft px-2.5 py-1 text-xs font-semibold text-accent">
                {d.report_type}
              </div>
              <h2 className="text-xl font-semibold tracking-tight">{d.name}</h2>
              <p className="text-fg-muted">{d.topic}</p>
              <p className="text-xs leading-relaxed text-fg-muted">
                {d.audience || 'General readers'} · about {d.length_words} words ·{' '}
                {d.sections?.length ? `${d.sections.length} fixed sections` : 'outline by the agent'} ·{' '}
                {d.allow_questions ? 'may ask you a question' : 'no questions'}
                {d.allow_tables || d.allow_charts
                  ? ` · ${[d.allow_tables && 'tables', d.allow_charts && 'charts'].filter(Boolean).join(' and ')}`
                  : ''}
                {d.files.length > 0 && ` · ${d.files.length} source document${d.files.length === 1 ? '' : 's'}`}
              </p>
            </div>
            <div className="flex gap-2 border-t border-border pt-4">
              <button className="btn-primary" onClick={() => setStarting(d)}>
                <Play className="size-4" /> Start
              </button>
              {isAdmin && (
                <>
                  <Link to={`/definitions/${d.id}`} className="btn-ghost">
                    <Pencil className="size-4" /> Edit
                  </Link>
                  <button
                    className="btn-ghost ml-auto"
                    onClick={() => remove.mutate({ path: { definition_id: d.id } })}
                    aria-label={`Delete ${d.name}`}
                    title="Delete (runs keep their own copy)"
                  >
                    <Trash2 className="size-4" />
                  </button>
                </>
              )}
            </div>
          </li>
        ))}
      </ul>
      {starting && (
        <StartDialog
          definition={starting}
          pending={start.isPending}
          onCancel={() => setStarting(null)}
          onStart={(files, note) =>
            start.mutate(
              { path: { definition_id: starting.id }, body: { files, note } },
              { onSettled: () => setStarting(null) },
            )
          }
        />
      )}
    </div>
  )
}

/** Start a run: optionally with documents and a note for this report only (next to the definition's own files). */
function StartDialog({
  definition,
  pending,
  onCancel,
  onStart,
}: {
  definition: DefinitionOut
  pending: boolean
  onCancel: () => void
  onStart: (files: File[], note: string) => void
}) {
  const [files, setFiles] = useState<File[]>([])
  const [note, setNote] = useState('')
  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 p-4"
      onClick={onCancel}
      onKeyDown={(e) => e.key === 'Escape' && onCancel()}
    >
      <div
        className="card max-h-full w-full max-w-lg space-y-5 overflow-auto shadow-xl sm:p-6"
        role="dialog"
        aria-modal="true"
        aria-label={`Start ${definition.name}`}
        onClick={(e) => e.stopPropagation()}
      >
        <div>
          <div className="text-xs font-medium tracking-wide text-accent uppercase">{definition.report_type}</div>
          <h2 className="text-lg font-semibold">{definition.name}</h2>
        </div>

        <label className="block space-y-1">
          <span className="font-medium">Note for this report</span>
          <textarea
            className="input min-h-20"
            value={note}
            maxLength={2000}
            placeholder="Optional: what to focus on, the period, who it's for…"
            onChange={(e) => setNote(e.target.value)}
          />
        </label>

        <div className="space-y-2">
          <div>
            <span className="font-medium">Documents for this report</span>
            <p className="text-xs text-fg-muted">
              Optional. Only this run reads them
              {definition.files.length > 0 &&
                `, together with the definition's ${definition.files.length} document${definition.files.length === 1 ? '' : 's'}`}
              .
            </p>
          </div>
          {files.length > 0 && (
            <ul className="space-y-1">
              {files.map((f, i) => (
                <li key={`${f.name}-${i}`} className="flex items-center gap-2 text-sm">
                  <FileText className="size-4 shrink-0 text-fg-muted" />
                  <span className="min-w-0 flex-1 truncate">{f.name}</span>
                  <button
                    type="button"
                    className="btn-ghost px-1.5 py-0.5"
                    aria-label={`Remove ${f.name}`}
                    onClick={() => setFiles(files.filter((_, j) => j !== i))}
                  >
                    <X className="size-4" />
                  </button>
                </li>
              ))}
            </ul>
          )}
          <label className="btn-ghost w-fit cursor-pointer border border-border">
            <Paperclip className="size-4" /> Add documents
            <input
              type="file"
              multiple
              className="hidden"
              accept=".pdf,.docx,.xlsx,.csv,.md,.txt,.html"
              onChange={(e) => {
                setFiles([...files, ...(e.target.files ?? [])])
                e.target.value = ''
              }}
            />
          </label>
        </div>

        <div className="flex justify-end gap-2">
          <button type="button" className="btn-ghost" onClick={onCancel} disabled={pending}>
            Cancel
          </button>
          <button type="button" className="btn-primary" onClick={() => onStart(files, note)} disabled={pending}>
            <Play className="size-4" /> {pending ? (files.length ? 'Reading documents…' : 'Starting…') : 'Start'}
          </button>
        </div>
      </div>
    </div>
  )
}
