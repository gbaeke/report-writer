import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Pencil, Play, Plus, Trash2 } from 'lucide-react'
import { Link, useNavigate } from 'react-router'
import { toast } from 'sonner'
import {
  deleteDefinitionMutation,
  listDefinitionsOptions,
  listDefinitionsQueryKey,
  listRunsQueryKey,
  startRunMutation,
} from '@/client/@tanstack/react-query.gen'
import { errorMessage, useMe } from '@/lib/api'

/** What kinds of report can be written. Start one, and follow it on its own page. */
export function Definitions() {
  const qc = useQueryClient()
  const navigate = useNavigate()
  const definitions = useQuery(listDefinitionsOptions())
  const isAdmin = useMe().data?.user.is_admin ?? false // only admins change definitions (the API enforces it)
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
    <div className="mx-auto max-w-4xl space-y-4">
      <div className="flex items-center justify-between">
        <h1 className="text-xl font-semibold">Report definitions</h1>
        {isAdmin && (
          <Link to="/definitions/new" className="btn-ghost">
            <Plus className="size-4" /> New definition
          </Link>
        )}
      </div>
      {definitions.isPending && <p className="text-fg-muted">Loading…</p>}
      {definitions.isError && <p className="text-danger">{errorMessage(definitions.error)}</p>}
      {definitions.data?.length === 0 && <p className="card text-fg-muted">No definitions yet: create one.</p>}
      <ul className="grid gap-3 md:grid-cols-2">
        {definitions.data?.map((d) => (
          <li key={d.id} className="card flex flex-col gap-3">
            <div className="min-w-0 flex-1 space-y-1">
              <div className="text-xs font-medium tracking-wide text-accent uppercase">{d.report_type}</div>
              <div className="font-semibold">{d.name}</div>
              <p className="text-fg-muted">{d.topic}</p>
              <p className="text-xs text-fg-muted">
                {d.audience || 'General readers'} · about {d.length_words} words ·{' '}
                {d.sections?.length ? `${d.sections.length} fixed sections` : 'outline by the agent'} ·{' '}
                {d.allow_questions ? 'may ask you a question' : 'no questions'}
                {d.files.length > 0 && ` · ${d.files.length} source document${d.files.length === 1 ? '' : 's'}`}
              </p>
            </div>
            <div className="flex gap-2">
              <button
                className="btn-primary"
                onClick={() => start.mutate({ path: { definition_id: d.id } })}
                disabled={start.isPending}
              >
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
    </div>
  )
}
