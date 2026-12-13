import { CircleAlert, CircleCheck, CircleHelp, CircleSlash, Clock, LoaderCircle } from 'lucide-react'
import { cn } from '@/lib/utils'

const styles: Record<string, { label: string; className: string; icon: typeof Clock }> = {
  queued: { label: 'Queued', className: 'text-fg-muted bg-muted', icon: Clock },
  running: { label: 'Writing', className: 'text-writing bg-writing/10', icon: LoaderCircle },
  waiting: { label: 'Needs your answer', className: 'text-warn bg-warn/10', icon: CircleHelp },
  completed: { label: 'Completed', className: 'text-ok bg-ok/10', icon: CircleCheck },
  failed: { label: 'Failed', className: 'text-danger bg-danger/10', icon: CircleAlert },
  cancelling: { label: 'Cancelling…', className: 'text-fg-muted bg-muted', icon: Clock },
  cancelled: { label: 'Cancelled', className: 'text-fg-muted bg-muted', icon: CircleSlash },
}

export const TERMINAL = new Set(['completed', 'failed', 'cancelled'])

/** `large` matches the header buttons (text-sm, same height), so badge and buttons share one text line. */
export function StatusBadge({ status, large = false }: { status: string; large?: boolean }) {
  const s = styles[status] ?? { label: status, className: 'text-fg-muted bg-muted', icon: Clock }
  const Icon = s.icon
  return (
    <span
      className={cn(
        'inline-flex items-center gap-1.5 rounded-full font-medium whitespace-nowrap',
        large ? 'h-8 px-3 text-sm' : 'px-2.5 py-1 text-xs',
        s.className,
      )}
    >
      <Icon className={cn('size-3.5', status === 'running' && 'motion-safe:animate-spin')} />
      {s.label}
    </span>
  )
}
