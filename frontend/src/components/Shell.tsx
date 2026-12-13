import { FileText, LayoutTemplate, LogOut, Monitor, Moon, ShieldCheck, Sun } from 'lucide-react'
import { NavLink, Outlet } from 'react-router'
import { useQuery } from '@tanstack/react-query'
import { healthOptions } from '@/client/@tanstack/react-query.gen'
import { useMe } from '@/lib/api'
import { useTheme } from '@/lib/theme-context'
import { cn } from '@/lib/utils'

const nav = [
  { to: '/', label: 'Reports', icon: FileText },
  { to: '/definitions', label: 'Definitions', icon: LayoutTemplate },
]

function ApiStatus() {
  const { data, isError } = useQuery({ ...healthOptions(), refetchInterval: 30_000 })
  const ok = data?.status === 'ok'
  return (
    <span className="flex items-center gap-2 text-xs text-fg-muted">
      <span className={cn('size-2 rounded-full', ok ? 'bg-ok' : isError ? 'bg-danger' : 'bg-fg-muted')} />
      {ok ? 'API connected' : isError ? 'API offline' : 'Connecting'}
    </span>
  )
}

function ThemeToggle() {
  const { theme, setTheme } = useTheme()
  const next = { system: 'light', light: 'dark', dark: 'system' } as const
  const Icon = { system: Monitor, light: Sun, dark: Moon }[theme]
  return (
    <button
      className="btn-ghost p-1.5"
      onClick={() => setTheme(next[theme])}
      title={`Theme: ${theme}`}
      aria-label={`Theme: ${theme}`}
    >
      <Icon className="size-4" />
    </button>
  )
}

function UserMenu() {
  const { data } = useMe()
  if (!data?.auth_enabled) return null
  return (
    <span className="flex items-center gap-2 text-xs text-fg-muted">
      {data.user.is_admin && (
        <span className="inline-flex items-center gap-1 rounded-full bg-accent-soft px-2 py-0.5 text-accent">
          <ShieldCheck className="size-3.5" /> Admin
        </span>
      )}
      <span className="hidden sm:inline" title={data.user.username}>
        {data.user.name}
      </span>
      <a href="/auth/logout" className="btn-ghost p-1.5" title="Sign out" aria-label="Sign out">
        <LogOut className="size-4" />
      </a>
    </span>
  )
}

export function Shell() {
  return (
    <div className="flex h-full">
      <aside className="flex w-52 shrink-0 flex-col border-r border-border bg-surface">
        <div className="flex h-14 items-center border-b border-border px-4 font-semibold">Report Writer</div>
        <nav className="flex flex-1 flex-col gap-0.5 p-2">
          {nav.map(({ to, label, icon: Icon }) => (
            <NavLink
              key={to}
              to={to}
              end={to === '/'}
              className={({ isActive }) =>
                cn(
                  'flex items-center gap-3 rounded-md px-3 py-1.5',
                  isActive ? 'bg-accent-soft text-accent' : 'text-fg-muted hover:bg-muted hover:text-fg',
                )
              }
            >
              <Icon className="size-4" />
              {label}
            </NavLink>
          ))}
        </nav>
      </aside>
      <div className="flex min-w-0 flex-1 flex-col">
        <header className="flex h-14 items-center justify-end gap-3 border-b border-border bg-surface px-6">
          <ApiStatus />
          <UserMenu />
          <ThemeToggle />
        </header>
        <main className="flex-1 overflow-auto p-6">
          <Outlet />
        </main>
      </div>
    </div>
  )
}
