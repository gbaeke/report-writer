import { useQuery } from '@tanstack/react-query'
import { ChevronRight, FileText, Files, Search } from 'lucide-react'
import { useState } from 'react'
import { Link } from 'react-router'
import { listRunsOptions } from '@/client/@tanstack/react-query.gen'
import { PageBanner } from '@/components/PageBanner'
import { StatusBadge, TERMINAL } from '@/components/StatusBadge'
import { errorMessage, useMe } from '@/lib/api'
import { cn, timeAgo } from '@/lib/utils'

const filters = [
  { label: 'All reports', matches: () => true },
  { label: 'In progress', matches: (status: string) => !TERMINAL.has(status) && status !== 'waiting' },
  { label: 'Needs input', matches: (status: string) => status === 'waiting' },
  { label: 'Completed', matches: (status: string) => status === 'completed' },
] as const

/** Every report run. Runs keep going when nobody looks: this list just shows where they are. */
export function Runs() {
  const me = useMe().data
  const showOwner = !!me?.auth_enabled && me.user.is_admin // admins see everyone's runs
  const runs = useQuery({
    ...listRunsOptions(),
    // poll while something is still going, stop once everything has finished
    refetchInterval: (q) => (q.state.data?.some((r) => !TERMINAL.has(r.status)) ? 4000 : false),
  })
  const [filter, setFilter] = useState<(typeof filters)[number]>(filters[0])
  const [search, setSearch] = useState('')
  const query = search.trim().toLowerCase()
  const results = (runs.data ?? []).filter(
    (run) =>
      filter.matches(run.status) &&
      [run.title, run.id, showOwner ? run.owner_name : ''].some((value) => value.toLowerCase().includes(query)),
  )

  return (
    <div className="space-y-6">
      <PageBanner title="Reports" action={{ to: '/definitions', label: 'New report' }} />
      {runs.isPending && <p className="text-fg-muted">Loading…</p>}
      {runs.isError && <p className="text-danger">{errorMessage(runs.error)}</p>}
      {runs.data?.length === 0 && (
        <div className="card flex flex-col items-center gap-2 py-14 text-center">
          <Files className="mb-2 size-12 rounded-xl bg-accent-soft p-3 text-accent" />
          <h2 className="text-lg font-semibold">No reports yet</h2>
          <p className="text-fg-muted">
            Choose a{' '}
            <Link to="/definitions" className="text-accent underline underline-offset-2">
              report definition
            </Link>{' '}
            to start your first report.
          </p>
        </div>
      )}
      {!!runs.data?.length && (
        <>
          <div className="flex flex-col-reverse justify-between gap-4 lg:flex-row lg:items-center">
            <div className="grid grid-cols-2 gap-1 sm:flex sm:flex-wrap" role="group" aria-label="Filter by status">
              {filters.map((item) => (
                <button
                  key={item.label}
                  aria-pressed={filter === item}
                  onClick={() => setFilter(item)}
                  className={cn(
                    'btn justify-between text-xs sm:text-sm',
                    filter === item ? 'bg-accent-soft text-accent' : 'text-fg-muted hover:bg-muted',
                  )}
                >
                  {item.label}
                  <span className="rounded-md bg-fg/5 px-1.5 py-0.5 text-xs tabular-nums">
                    {runs.data.filter((run) => item.matches(run.status)).length}
                  </span>
                </button>
              ))}
            </div>
            <label className="relative lg:w-64">
              <Search className="absolute top-1/2 left-3 size-4 -translate-y-1/2 text-fg-muted" />
              <input
                type="search"
                aria-label="Search reports"
                placeholder="Search reports…"
                className="input pl-9"
                value={search}
                onChange={(event) => setSearch(event.target.value)}
              />
            </label>
          </div>
          {results.length === 0 ? (
            <div className="card py-10 text-center">
              <p>No matching reports</p>
              <button
                className="btn mt-2 text-accent hover:bg-accent-soft"
                onClick={() => {
                  setFilter(filters[0])
                  setSearch('')
                }}
              >
                Clear filters
              </button>
            </div>
          ) : (
            <div className="card overflow-hidden p-0">
              <div className="hidden grid-cols-[1fr_12rem_10rem_1rem] gap-4 border-b border-border bg-muted/60 px-6 py-3 text-xs font-semibold tracking-wide text-fg-muted uppercase md:grid">
                <span>Report</span>
                <span>Status</span>
                <span>Started</span>
              </div>
              <ul className="divide-y divide-border">
                {results.map((run) => (
                  <li key={run.id}>
                    <Link
                      to={`/runs/${run.id}`}
                      className="group grid grid-cols-[auto_1fr_auto] items-center gap-x-3 gap-y-2 px-4 py-4 transition-colors hover:bg-accent-soft/40 focus-visible:-outline-offset-2 md:grid-cols-[minmax(0,1fr)_12rem_10rem_1rem] md:gap-4 md:px-6"
                    >
                      <div className="col-span-2 flex min-w-0 items-center gap-3 md:col-span-1 md:gap-4">
                        <FileText className="hidden size-10 shrink-0 rounded-lg bg-accent-soft p-2.5 text-accent sm:block" />
                        <div className="min-w-0">
                          <div
                            className="truncate text-[15px] font-semibold tracking-tight group-hover:text-accent"
                            title={run.title}
                          >
                            {run.title}
                          </div>
                          <div className="mt-1 truncate text-xs text-fg-muted">
                            {showOwner && `${run.owner_name} · `}
                            <span className="font-mono">{run.id}</span>
                          </div>
                          {run.queue_position != null && (
                            <div className="mt-1 text-xs text-fg-muted">
                              Waiting for a free slot{' '}
                              {run.queue_position > 0 ? `(${run.queue_position} ahead)` : '· next'}
                            </div>
                          )}
                          {run.status === 'failed' && run.error && (
                            <div className="mt-1 truncate text-xs text-danger">{run.error}</div>
                          )}
                          {run.status === 'completed' && run.problems.length > 0 && (
                            <div className="mt-1 truncate text-xs text-warn">{run.problems.join(' · ')}</div>
                          )}
                        </div>
                      </div>
                      <div>
                        <StatusBadge status={run.status} problems={run.problems} />
                      </div>
                      <time
                        className="col-span-2 text-xs text-fg-muted sm:text-sm md:col-span-1"
                        dateTime={run.created_at}
                        title={new Date(run.created_at).toLocaleString()}
                      >
                        {timeAgo(run.created_at)}
                      </time>
                      <ChevronRight className="col-start-3 row-start-1 size-4 text-fg-muted group-hover:text-accent md:col-start-4" />
                    </Link>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </>
      )}
    </div>
  )
}
