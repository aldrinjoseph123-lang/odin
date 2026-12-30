import { useState } from "react"
import { Link } from "react-router-dom"
import { ArrowRight, Check, Mail, Plus, ShieldAlert } from "lucide-react"
import { Bar, BarChart, ResponsiveContainer, Tooltip as ChartTip, XAxis } from "recharts"
import { Button } from "@/components/ui/button"
import { Tag } from "@/components/ui/tag"
import { Notice } from "@/components/Notice"
import { addTask, ApiError, saveRaid, type GenerativeBlock, type PortfolioAction, type PortfolioAskSource } from "@/lib/api"
import { cn } from "@/lib/utils"

const TONE_CLASS = {
  default: "bg-muted/50 text-foreground",
  ok: "bg-ok-soft text-ok",
  warn: "bg-warn-soft text-warn",
  bad: "bg-destructive/10 text-destructive",
} as const

const RAG_TAG = {
  green: "ok",
  amber: "warn",
  red: "bad",
} as const

// Schema-driven Generative UI renderer: renders ONLY typed, server-verified
// JSON blocks using trusted Odin React components (zero raw HTML).
export function GenerativeBlocks({ blocks, actions }: { blocks?: GenerativeBlock[]; actions?: PortfolioAction[] }) {
  if ((!blocks || blocks.length === 0) && (!actions || actions.length === 0)) return null
  return (
    <div className="mt-3 grid grid-cols-1 gap-3">
      {blocks?.map((b, i) => <Block key={i} b={b} />)}
      {actions && actions.length > 0 && (
        <div className="grid grid-cols-1 gap-2">
          <p className="text-[12px] font-medium text-muted-foreground">Suggested actions (review before applying)</p>
          <div className="grid grid-cols-1 gap-2 md:grid-cols-2">
            {actions.map((a, i) => <ActionCard key={i} action={a} />)}
          </div>
        </div>
      )}
    </div>
  )
}

function Block({ b }: { b: GenerativeBlock }) {
  if (b.kind === "kpi_strip") {
    return (
      <div>
        {b.title && <p className="mb-1.5 text-[12px] font-medium text-muted-foreground">{b.title}</p>}
        <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
          {b.kpis.map((k, i) => (
            <div key={i} className={cn("rounded-lg px-3 py-2", TONE_CLASS[k.tone])}>
              <p className="text-[11px] opacity-80">{k.label}</p>
              <p className="text-[16px] font-semibold tabular-nums">{k.value}</p>
            </div>
          ))}
        </div>
      </div>
    )
  }
  if (b.kind === "rollout_table") {
    return (
      <div className="overflow-x-auto rounded-lg border border-border">
        {b.title && <p className="border-b border-border bg-muted/40 px-3 py-1.5 text-[12px] font-medium text-muted-foreground">{b.title}</p>}
        <table className="w-full text-[12px]">
          <thead className="bg-muted/20 text-left text-muted-foreground">
            <tr>
              <th className="px-3 py-1.5 font-medium">Rollout</th>
              <th className="px-3 py-1.5 font-medium">Stage</th>
              <th className="px-3 py-1.5 font-medium">Health</th>
              <th className="px-3 py-1.5 font-medium">Owner</th>
              <th className="px-3 py-1.5 font-medium">Target</th>
              <th className="px-3 py-1.5 text-right font-medium">Open tasks</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-border">
            {b.rows.map((r: PortfolioAskSource) => (
              <tr key={r.id}>
                <td className="px-3 py-1.5 font-medium">
                  <Link to={r.href} className="text-primary-text hover:underline">{r.name}</Link>
                  <span className="ml-1.5 font-normal text-muted-foreground">{r.client}</span>
                </td>
                <td className="px-3 py-1.5">{r.stage}</td>
                <td className="px-3 py-1.5">
                  <Tag kind={RAG_TAG[r.rag as keyof typeof RAG_TAG] ?? "source"}>{r.rag}</Tag>
                </td>
                <td className="px-3 py-1.5 text-muted-foreground">{r.owner || "—"}</td>
                <td className="px-3 py-1.5 tabular-nums text-muted-foreground">
                  {r.target || "—"}{r.days_late && r.days_late > 0 ? <span className="ml-1 text-destructive">({r.days_late}d late)</span> : null}
                </td>
                <td className="px-3 py-1.5 text-right tabular-nums">{r.open_tasks ?? 0}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    )
  }
  if (b.kind === "bar_chart") {
    return (
      <div className="rounded-lg border border-border p-3">
        {b.title && <p className="mb-2 text-[12px] font-medium text-muted-foreground">{b.title}</p>}
        <div className="h-36 w-full">
          <ResponsiveContainer width="100%" height="100%">
            <BarChart data={b.bars} accessibilityLayer={false}>
              <XAxis dataKey="label" tickLine={false} axisLine={false} tick={{ fontSize: 11, fill: "var(--muted-foreground)" }} />
              <ChartTip
                contentStyle={{ background: "var(--popover)", border: "1px solid var(--border)", borderRadius: 10, fontSize: 12, padding: "4px 8px" }}
                labelStyle={{ color: "var(--muted-foreground)" }}
              />
              <Bar dataKey="value" fill="var(--nav-fg)" radius={[4, 4, 0, 0]} isAnimationActive={false} />
            </BarChart>
          </ResponsiveContainer>
        </div>
      </div>
    )
  }
  if (b.kind === "risk_list") {
    return (
      <div className="rounded-lg border border-border p-2.5">
        {b.title && <p className="mb-1.5 text-[12px] font-medium text-muted-foreground">{b.title}</p>}
        <ul className="grid gap-1 text-[12px]">
          {b.items.map((item, i) => (
            <li key={i} className="flex flex-wrap items-baseline gap-1.5">
              <ShieldAlert className="h-3.5 w-3.5 shrink-0 self-center text-warn" aria-hidden />
              <span>{item.text}</span>
              {item.href && item.name && <Link to={item.href} className="text-primary-text hover:underline">{item.name}</Link>}
            </li>
          ))}
        </ul>
      </div>
    )
  }
  if (b.kind === "cta_link") {
    return (
      <div>
        <Link to={b.href} className="inline-flex items-center gap-1.5 rounded-md border border-border bg-card px-3 py-1.5 text-[12px] font-medium text-primary-text hover:bg-muted">
          {b.label} <ArrowRight className="h-3.5 w-3.5" aria-hidden />
        </Link>
      </div>
    )
  }
  return null
}

function ActionCard({ action }: { action: PortfolioAction }) {
  const [busy, setBusy] = useState(false)
  const [done, setDone] = useState(false)
  const [error, setError] = useState<string | null>(null)

  async function run() {
    if (busy || done) return
    setBusy(true); setError(null)
    try {
      if (action.kind === "add_task") {
        await addTask(action.project_id, { title: action.title, stage: action.stage })
      } else if (action.kind === "add_raid") {
        await saveRaid(action.project_id, {
          kind: action.raid_kind,
          title: action.title,
          impact: action.impact,
          detail: action.detail || undefined,
        })
      }
      setDone(true)
    } catch (e) {
      setError(e instanceof ApiError ? e.message : "Could not apply action")
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="flex flex-col gap-1.5 rounded-lg border border-border bg-card p-2.5 text-[12px]">
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          <p className="font-medium text-foreground">{action.title}</p>
          <p className="text-muted-foreground">
            {action.kind === "add_task" ? `Task in ${action.stage}` : action.kind === "add_raid" ? `${action.raid_kind} (${action.impact} impact)` : "Follow up with customer"} ·{" "}
            <Link to={action.href} className="text-primary-text hover:underline">{action.project_name}</Link>
          </p>
        </div>
        <Tag kind="source">{action.kind === "add_task" ? "Task" : action.kind === "add_raid" ? "RAID" : "Email"}</Tag>
      </div>
      {action.detail && <p className="text-muted-foreground">{action.detail}</p>}
      {error && <Notice bad>{error}</Notice>}
      <div className="mt-auto pt-1">
        {action.kind === "chase_email" ? (
          <Link to={action.href} className="inline-flex items-center gap-1 text-[12px] font-medium text-primary-text hover:underline">
            <Mail className="h-3.5 w-3.5" aria-hidden /> Open rollout to draft email
          </Link>
        ) : done ? (
          <span className="inline-flex items-center gap-1 text-[12px] font-medium text-ok">
            <Check className="h-3.5 w-3.5" aria-hidden /> {action.kind === "add_task" ? "Task created" : "RAID item logged"}
          </span>
        ) : (
          <Button type="button" size="sm" variant="outline" loading={busy} onClick={() => void run()} className="h-7 px-2.5 text-[12px]">
            <Plus className="h-3 w-3" aria-hidden /> {action.kind === "add_task" ? "Create task" : "Log RAID item"}
          </Button>
        )}
      </div>
    </div>
  )
}
