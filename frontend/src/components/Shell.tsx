import { Files, LayoutTemplate, LogOut, Monitor, Moon, ShieldCheck, Sun } from 'lucide-react'
import { Link, NavLink, Outlet, useMatch } from 'react-router'
import { useQuery } from '@tanstack/react-query'
import { healthOptions } from '@/client/@tanstack/react-query.gen'
import { useMe } from '@/lib/api'
import { useTheme } from '@/lib/theme-context'
import { cn } from '@/lib/utils'

const nav = [
  { to: '/', label: 'Reports', icon: Files },
  { to: '/definitions', label: 'Definitions', icon: LayoutTemplate },
]

function ApiStatus() {
  const { data, isError } = useQuery({ ...healthOptions(), refetchInterval: 30_000 })
  const ok = data?.status === 'ok'
  return (
    <span className="flex items-center gap-2 text-xs text-fg-muted">
      <span
        className={cn(
          'size-2 rounded-full ring-4 ring-current/10',
          ok ? 'bg-ok text-ok' : isError ? 'bg-danger' : 'bg-fg-muted',
        )}
      />
      <span className="max-[900px]:sr-only">{ok ? 'API connected' : isError ? 'API offline' : 'Connecting'}</span>
    </span>
  )
}

function ThemeToggle() {
  const { theme, setTheme } = useTheme()
  const next = { system: 'light', light: 'dark', dark: 'system' } as const
  const Icon = { system: Monitor, light: Sun, dark: Moon }[theme]
  return (
    <button
      className="btn-ghost rounded-full border border-border p-2"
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
    <span className="flex items-center gap-1 text-xs text-fg-muted sm:gap-2">
      {data.user.is_admin && (
        <span className="inline-flex items-center gap-1 rounded-full bg-accent-soft px-1 min-[420px]:px-2 py-0.5 text-accent">
          <ShieldCheck className="size-3.5" /> <span className="max-[420px]:sr-only">Admin</span>
        </span>
      )}
      <span className="hidden max-w-32 truncate lg:inline" title={data.user.username}>
        {data.user.name}
      </span>
      <a href="/auth/logout" className="btn-ghost p-1.5" title="Sign out" aria-label="Sign out">
        <LogOut className="size-4" />
      </a>
    </span>
  )
}

export function Shell() {
  const inReport = useMatch('/runs/:id')
  return (
    <div className="flex h-full flex-col">
      <header className="border-b border-border bg-surface">
        <div className="mx-auto flex max-w-6xl flex-wrap items-center gap-x-1 px-4 sm:gap-x-3 sm:px-8">
          <Link
            to="/"
            className="flex h-16 items-center gap-2 text-base min-[360px]:text-lg font-bold tracking-tight sm:h-18 sm:text-xl"
          >
            <img src="/mark.svg" alt="" className="size-8" />
            Report Writer
          </Link>
          <nav className="order-last flex h-11 w-full gap-6 md:order-none md:ml-5 md:h-18 md:w-auto lg:ml-12">
            {nav.map(({ to, label, icon: Icon }) => (
              <NavLink
                key={to}
                to={to}
                end={to === '/'}
                className={({ isActive }) =>
                  cn(
                    'flex items-center gap-2 border-b-2 px-1 font-medium transition-colors',
                    isActive || (to === '/' && inReport)
                      ? 'border-accent text-accent'
                      : 'border-transparent text-fg-muted hover:text-fg',
                  )
                }
              >
                <Icon className="size-4.5" />
                {label}
              </NavLink>
            ))}
          </nav>
          <div className="ml-auto flex items-center gap-2 min-[420px]:gap-4">
            <ApiStatus />
            <UserMenu />
            <ThemeToggle />
          </div>
        </div>
      </header>
      <main className="flex-1 overflow-auto">
        <div className="mx-auto max-w-6xl px-4 py-5 sm:p-8">
          <Outlet />
        </div>
      </main>
    </div>
  )
}
