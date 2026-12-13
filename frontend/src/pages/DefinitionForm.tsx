import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { ArrowLeft } from 'lucide-react'
import { useState, type FormEvent } from 'react'
import { Link, useNavigate, useParams } from 'react-router'
import { toast } from 'sonner'
import {
  createDefinitionMutation,
  getDefinitionOptions,
  listDefinitionsQueryKey,
  updateDefinitionMutation,
} from '@/client/@tanstack/react-query.gen'
import type { DefinitionIn, DefinitionOut } from '@/client/types.gen'
import { errorMessage } from '@/lib/api'

const EMPTY: DefinitionIn = {
  name: '',
  report_type: '',
  topic: '',
  audience: '',
  tone: '',
  length_words: 1200,
  sections: [],
  guidance: '',
  allow_questions: true,
}

/** New definition (/definitions/new) or edit one (/definitions/:id). */
export function DefinitionForm() {
  const { id } = useParams()
  const existing = useQuery({ ...getDefinitionOptions({ path: { definition_id: Number(id) } }), enabled: !!id })
  if (id && existing.isPending) return <p className="text-fg-muted">Loading…</p>
  if (id && existing.isError) return <p className="text-danger">{errorMessage(existing.error)}</p>
  // keyed, so the form starts from the loaded definition without syncing state in an effect
  return <Form key={id ?? 'new'} initial={existing.data} />
}

function Form({ initial }: { initial?: DefinitionOut }) {
  const qc = useQueryClient()
  const navigate = useNavigate()
  const [d, setD] = useState<DefinitionIn>(initial ?? EMPTY)
  const [sections, setSections] = useState((initial?.sections ?? []).join('\n'))
  const set = <K extends keyof DefinitionIn>(key: K, value: DefinitionIn[K]) => setD({ ...d, [key]: value })
  const done = () => {
    void qc.invalidateQueries({ queryKey: listDefinitionsQueryKey() })
    void navigate('/definitions')
  }
  const onError = (err: unknown) => toast.error(errorMessage(err))
  const create = useMutation({ ...createDefinitionMutation(), onSuccess: done, onError })
  const update = useMutation({ ...updateDefinitionMutation(), onSuccess: done, onError })

  const submit = (e: FormEvent) => {
    e.preventDefault()
    const body = { ...d, sections: sections.split('\n').filter((s) => s.trim()) }
    if (initial) update.mutate({ path: { definition_id: initial.id }, body })
    else create.mutate({ body })
  }

  return (
    <form onSubmit={submit} className="mx-auto max-w-2xl space-y-4">
      <Link to="/definitions" className="inline-flex items-center gap-1 text-fg-muted hover:text-fg">
        <ArrowLeft className="size-4" /> Definitions
      </Link>
      <h1 className="text-xl font-semibold">{initial ? `Edit ${initial.name}` : 'New report definition'}</h1>
      <div className="card space-y-4">
        <Field label="Name">
          <input className="input" value={d.name} onChange={(e) => set('name', e.target.value)} required />
        </Field>
        <div className="grid gap-4 sm:grid-cols-2">
          <Field label="Report type" hint="Briefing, market overview, incident report …">
            <input
              className="input"
              value={d.report_type}
              onChange={(e) => set('report_type', e.target.value)}
              required
            />
          </Field>
          <Field label="Length (words)">
            <input
              className="input"
              type="number"
              min={200}
              max={5000}
              step={100}
              value={d.length_words}
              onChange={(e) => set('length_words', Number(e.target.value))}
            />
          </Field>
        </div>
        <Field label="Topic" hint="What the report is about, in a sentence or two.">
          <textarea
            className="input min-h-20"
            value={d.topic}
            onChange={(e) => set('topic', e.target.value)}
            required
          />
        </Field>
        <div className="grid gap-4 sm:grid-cols-2">
          <Field label="Audience">
            <input className="input" value={d.audience ?? ''} onChange={(e) => set('audience', e.target.value)} />
          </Field>
          <Field label="Tone">
            <input className="input" value={d.tone ?? ''} onChange={(e) => set('tone', e.target.value)} />
          </Field>
        </div>
        <Field label="Sections" hint="One per line, in order. Leave empty to let the agent decide the outline.">
          <textarea className="input min-h-28" value={sections} onChange={(e) => setSections(e.target.value)} />
        </Field>
        <Field label="Guidance" hint="Anything else the writer should know.">
          <textarea
            className="input min-h-20"
            value={d.guidance ?? ''}
            onChange={(e) => set('guidance', e.target.value)}
          />
        </Field>
        <label className="flex items-center gap-2">
          <input
            type="checkbox"
            checked={d.allow_questions ?? true}
            onChange={(e) => set('allow_questions', e.target.checked)}
          />
          The agent may ask me a question while it writes
        </label>
      </div>
      <button className="btn-primary" disabled={create.isPending || update.isPending}>
        {initial ? 'Save' : 'Create'}
      </button>
    </form>
  )
}

function Field({ label, hint, children }: { label: string; hint?: string; children: React.ReactNode }) {
  return (
    <label className="block space-y-1">
      <span className="font-medium">{label}</span>
      {children}
      {hint && <span className="block text-xs text-fg-muted">{hint}</span>}
    </label>
  )
}
