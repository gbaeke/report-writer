import { useQuery } from '@tanstack/react-query'
import { CircleHelp, Plus } from 'lucide-react'
import { Link } from 'react-router'
import { listRunsOptions } from '@/client/@tanstack/react-query.gen'
import { StatusBadge, TERMINAL } from '@/components/StatusBadge'
import { errorMessage, useMe } from '@/lib/api'
import { timeAgo } from '@/lib/utils'

/** Every report run. Runs keep going when nobody looks: this list just shows where they are. */
export function Runs() {
  const me = useMe().data
  const showOwner = !!me?.auth_enabled && me.user.is_admin // admins see everyone's runs
  const runs = useQuery({
    ...listRunsOptions(),
    // poll while something is still going, stop once everything has finished
    refetchInterval: (q) => (q.state.data?.some((r) => !TERMINAL.has(r.status)) ? 4000 : false),
  })

  return (
    <div className="mx-auto max-w-4xl space-y-4">
      <div className="flex items-center justify-between">
        <h1 className="text-xl font-semibold">Reports</h1>
        <Link to="/definitions" className="btn-primary">
          <Plus className="size-4" /> New report
        </Link>
      </div>
      {runs.isPending && <p className="text-fg-muted">Loading…</p>}
      {runs.isError && <p className="text-danger">{errorMessage(runs.error)}</p>}
      {runs.data?.length === 0 && (
        <div className="card text-fg-muted">
          No reports yet. Pick a{' '}
          <Link to="/definitions" className="text-accent underline">
            report definition
          </Link>{' '}
          and start one.
        </div>
      )}
      <ul className="space-y-2">
        {runs.data?.map((run) => (
          <li key={run.id}>
            <Link to={`/runs/${run.id}`} className="card flex items-center gap-4 py-3 hover:border-accent">
              <div className="min-w-0 flex-1">
                <div className="truncate font-medium">{run.title}</div>
                <div className="text-xs text-fg-muted">
                  {showOwner && `${run.owner_name} · `}Started {timeAgo(run.created_at)} · {run.id}
                  {run.queue_position != null &&
                    ` · waiting for a free slot${run.queue_position > 0 ? ` (${run.queue_position} ahead)` : ', next'}`}
                </div>
                {run.status === 'failed' && run.error && (
                  <div className="mt-1 truncate text-xs text-danger">{run.error}</div>
                )}
              </div>
              {run.status === 'waiting' && <CircleHelp className="size-4 text-warn" aria-label="Has a question" />}
              <StatusBadge status={run.status} />
            </Link>
          </li>
        ))}
      </ul>
    </div>
  )
}
