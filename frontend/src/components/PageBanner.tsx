import { Plus } from 'lucide-react'
import { Link } from 'react-router'
import landscape from '@/landscape.svg'

export function PageBanner({ title, action }: { title: string; action?: { to: string; label: string } }) {
  return (
    <header className="relative isolate flex min-h-40 flex-col items-start justify-center gap-5 overflow-hidden rounded-2xl bg-accent-soft px-6 py-7 sm:min-h-48 sm:px-10">
      <img
        src={landscape}
        alt=""
        className="absolute inset-0 -z-10 size-full object-cover object-[62%] [mask-image:linear-gradient(to_right,transparent_12%,black_85%)] sm:object-center sm:mask-none dark:brightness-70 dark:saturate-120 dark:[mask-image:linear-gradient(to_right,transparent_36%,black_85%)]"
      />
      <h1 className="font-serif text-4xl tracking-tight sm:text-5xl">{title}</h1>
      {action && (
        <Link to={action.to} className="btn-primary">
          <Plus className="size-4.5" /> {action.label}
        </Link>
      )}
    </header>
  )
}
