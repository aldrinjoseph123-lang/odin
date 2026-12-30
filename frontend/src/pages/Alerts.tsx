import { useEffect } from "react"
import { chip, th, td } from "@/lib/ui"
import { EmptyState } from "@/components/EmptyState"
import { Link, useSearchParams } from "react-router-dom"
import { alerts, type User } from "@/lib/api"
import { useLoad } from "@/lib/useLoad"
import { cn } from "@/lib/utils"
import { Pager } from "@/components/Pager"
import { fmtWhen } from "@/lib/format"
import { PageSkeleton, LoadError } from "@/components/PageSkeleton"


export default function Alerts(_props: { user: User }) {
  const [params, setParams] = useSearchParams()
  const query = params.toString()
  // only the latest filter's answer is shown; the last rows stay until it lands (review P2-29)
  const { data: d, error } = useLoad(`alerts?${query}`, () => alerts(query), { keep: true })
  useEffect(() => { document.title = "Alerts · Odin" }, [])
  function update(changes: Record<string, string | null>) {
    const next = new URLSearchParams(params); next.delete("page")
    for (const [k, v] of Object.entries(changes)) { if (v) next.set(k, v); else next.delete(k) }
    setParams(next)
  }
  const mine = params.get("mine") === "1"
  if (error) return <LoadError message={error.message} />
  if (!d) return <PageSkeleton />
  const filtered = d.show_resolved || mine || !!d.alert_type
  const groups: { key: string; rows: typeof d.rows }[] = []
  for (const a of d.rows) {
    const key = a.resolved ? "resolved" : a.severity
    if (groups.at(-1)?.key === key) groups.at(-1)!.rows.push(a)
    else groups.push({ key, rows: [a] })
  }
  return (
    <div className="flex h-full flex-col px-5 pb-4 pt-4">
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
        <h1 className="text-[17px] font-semibold tracking-tight">Alerts</h1>
        <p className="text-[13px] text-muted-foreground">{d.total} {d.show_resolved ? "in total" : "active"}</p>
      </div>
      <div className="mt-3 flex flex-wrap items-center gap-2">
        <button type="button" onClick={() => update({ resolved: null })} aria-pressed={!d.show_resolved} className={chip(!d.show_resolved)}>Active</button>
        <button type="button" onClick={() => update({ resolved: "1" })} aria-pressed={d.show_resolved} className={chip(d.show_resolved)}>All</button>
        <span className="mx-1 h-4 w-px bg-border" />
        <button type="button" onClick={() => update({ mine: mine ? null : "1" })} aria-pressed={mine} className={chip(mine)}>Mine</button>
        <span className="mx-1 h-4 w-px bg-border" />
        <button type="button" onClick={() => update({ type: null })} aria-pressed={!d.alert_type} className={chip(!d.alert_type)}>All types</button>
        {Object.entries(d.types).map(([k, title]) => <button key={k} type="button" onClick={() => update({ type: k })} aria-pressed={d.alert_type === k} className={chip(d.alert_type === k)}>{title}</button>)}
      </div>
      <div className="mt-3 min-h-0 flex-1 overflow-auto panel">
        <table className="w-full border-collapse text-[13px]">
          <thead className="sticky top-0 bg-card"><tr className="border-b border-border">{["Alert", "Rollout", "Raised", "Status"].map((h, i) => <th key={h} className={cn(th, i > 1 && "text-right", i > 0 && "hidden sm:table-cell")}>{h}</th>)}</tr></thead>
          {groups.map((g) => (
            <tbody key={g.key}>
              {/* chunked the way the list is sorted: open alerts by severity, then the resolved ones */}
              <tr className="bg-muted/50"><th scope="rowgroup" colSpan={4} className="px-3 py-1 text-left text-[12px] font-semibold capitalize text-nav-fg">
                <span className={cn("mr-2 inline-block h-2 w-2 rounded-full", g.key === "critical" ? "bg-bad-line" : g.key === "warning" ? "bg-warn-line" : "bg-input")} aria-hidden />{g.key}</th></tr>
              {g.rows.map((a) => (
                <tr key={a.id} className={cn("border-b border-border last:border-0 hover:bg-muted", a.resolved && "text-muted-foreground")}>
                  {/* the receipt: what happened on the left, its weight, age and state on the right */}
                  <td className={cn(td, "wrap-anywhere")}><div className="font-medium">{a.title}</div>{a.description && <div className="text-[12px] text-muted-foreground">{a.description}</div>}
                    {/* phones: one stacked receipt */}
                    <div className="mt-1 text-[12px] text-muted-foreground sm:hidden">
                      {a.project_id && a.project_name && <><Link to={`/board?rollout=${a.project_id}`} className="text-foreground hover:underline">{a.project_name}</Link> · </>}
                      {fmtWhen(a.created_at, true)} · {a.resolved ? "Resolved" : "Open"}
                    </div></td>
                  <td className={cn(td, "hidden wrap-anywhere sm:table-cell")}>{a.project_id && a.project_name ? <Link to={`/board?rollout=${a.project_id}`} className="hover:underline">{a.project_name}</Link> : "—"}</td>
                  <td className={cn(td, "hidden whitespace-nowrap text-right text-[12px] text-muted-foreground sm:table-cell")}>{fmtWhen(a.created_at, true)}</td>
                  <td className={cn(td, "hidden whitespace-nowrap text-right text-[12px] text-muted-foreground sm:table-cell")}>{a.resolved ? `Resolved ${a.resolved_at ? fmtWhen(a.resolved_at, true) : ""}` : "Open"}</td>
                </tr>
              ))}
            </tbody>
          ))}
          {d.rows.length === 0 && <tbody><tr><td colSpan={4} className="p-3"><EmptyState>{filtered ? "No alerts match this filter." : "No alerts — every rollout is inside its dates and SLAs."}</EmptyState></td></tr></tbody>}
        </table>
      </div>
      <div className="mt-2 flex items-center gap-3 text-[13px] text-muted-foreground">
        {d.total_pages > 1 && <>
          <Pager page={d.page} pages={d.total_pages} href={(n) => { const q = new URLSearchParams(params); q.set("page", String(n)); return `?${q}` }}
            onPage={(n) => { const q = new URLSearchParams(params); q.set("page", String(n)); setParams(q) }} />
          <span>·</span>
        </>}
        <span>{d.total} alert{d.total === 1 ? "" : "s"}</span>
      </div>
    </div>
  )
}
