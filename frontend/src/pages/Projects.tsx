import { useEffect, useState, type FormEvent } from "react"
import { chip, filterSelect, th, td } from "@/lib/ui"
import { Link, useSearchParams } from "react-router-dom"
import { ArrowDown, ArrowUp, ExternalLink, LayoutGrid, List, Search } from "lucide-react"
import { buttonVariants } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Stepper } from "@/components/Stepper"
import { StateChip } from "@/components/StateChip"
import { TeamStack } from "@/components/TeamStack"
import { ApiError, projects, type ProjectsData, type User } from "@/lib/api"
import { cn } from "@/lib/utils"
import { EmptyState } from "@/components/EmptyState"
import { Segmented } from "@/components/Segmented"
import { usePref } from "@/lib/usePref"
import { Pager } from "@/components/Pager"
import { activeProjectsView, fieldText, fmtWhen } from "@/lib/format"
import { PageSkeleton, LoadError } from "@/components/PageSkeleton"
import { PendingView } from "@/components/PendingIntake"

// Every filter lives in the URL: shareable, back-button friendly, and the
// same query string the CSV export and Flask's nav memory understand.
const VIEWS: { key: string; label: string; params: Record<string, string> }[] = [
  { key: "active", label: "Active", params: {} },
  { key: "closed", label: "All", params: { closed: "1" } },
  { key: "overdue", label: "Overdue", params: { view: "overdue" } },
  { key: "at_risk", label: "Due soon", params: { view: "at_risk" } },
  { key: "stale", label: "Idle", params: { view: "stale" } },
  { key: "pending", label: "Pending intake", params: { view: "pending" } },   // deals from the CRM awaiting a project manager; shown while any wait
]
const COLUMNS: { key: string; label: string; className?: string }[] = [
  { key: "name", label: "Rollout" }, { key: "client", label: "Client", className: "hidden sm:table-cell" },
  { key: "po_number", label: "PO #", className: "hidden lg:table-cell" }, { key: "stage", label: "Stage" },
  { key: "owner", label: "Owner", className: "hidden md:table-cell" }, { key: "mode", label: "Mode", className: "hidden xl:table-cell" },
  { key: "vendor", label: "Vendor", className: "hidden xl:table-cell" }, { key: "product", label: "Product", className: "hidden xl:table-cell" },
  { key: "updated", label: "Updated", className: "hidden md:table-cell" },
]
type Layout = "table" | "cards"

export default function Projects({ user }: { user: User }) {
  useEffect(() => { document.title = "Rollouts · Odin" }, [])
  const [params, setParams] = useSearchParams()
  const [data, setData] = useState<ProjectsData | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [layout, pickLayout] = usePref<Layout>("projects.layout", "table")   // table or cards: remembered per person in this browser
  const query = params.toString()
  useEffect(() => {
    let live = true   // a slower answer to an older query must not replace the newer one
    projects(query).then((d) => { if (live) { setData(d); setError(null) } }).catch((e) => { if (live) setError(e instanceof ApiError ? e.message : "Could not load rollouts") })
    return () => { live = false }
  }, [query])

  // change some keys, drop the page (a new filter starts at the top)
  function update(changes: Record<string, string | null>) {
    const next = new URLSearchParams(params)
    next.delete("page")
    for (const [k, v] of Object.entries(changes)) { if (v) next.set(k, v); else next.delete(k) }
    setParams(next)
  }
  const activeView = activeProjectsView((k) => params.get(k))
  function pickView(v: typeof VIEWS[number]) { update({ view: null, closed: null, stage: null, delivery_mode: null, ...v.params }) }
  function sortBy(key: string) {
    const flip = data?.sort === key && data.dir === "desc"
    update({ sort: key, dir: flip ? "asc" : "desc" })
  }
  // the search field is uncontrolled: it remounts with the URL's value (key) and is read on submit
  function search(e: FormEvent<HTMLFormElement>) { e.preventDefault(); update({ q: String(new FormData(e.currentTarget).get("q") ?? "").trim() || null }) }
  const filtered = Boolean(params.get("q") || params.get("view") || params.get("stage") || params.get("delivery_mode") || [...params.keys()].some((k) => k.startsWith("field.")))
  const noRows = filtered ? <>No rollouts match this filter. <button type="button" className="text-primary-text hover:underline" onClick={() => setParams({})}>Clear filters</button></>
    : <>No rollouts yet.{data?.can_create && user.role !== "Viewer" && <> <Link to="/projects/new" className="text-primary-text hover:underline">Create the first one</Link></>}</>

  if (error) return <LoadError message={error} />
  if (!data) return <PageSkeleton />

  return (
    <div className="flex h-full flex-col px-5 pb-4 pt-4">
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
        <h1 className="text-[17px] font-semibold tracking-tight">Rollouts</h1>
        <p className="text-[13px] text-muted-foreground">{data.total} {filtered ? "matching" : activeView === "closed" ? "in total" : "active"}</p>
        <div className="ml-auto flex flex-wrap items-center gap-2">
          <Segmented label="Layout" value={layout} onChange={pickLayout}
            options={[{ value: "table", label: <span className="sr-only">Table</span>, icon: <List className="h-3.5 w-3.5" aria-hidden /> }, { value: "cards", label: <span className="sr-only">Cards</span>, icon: <LayoutGrid className="h-3.5 w-3.5" aria-hidden /> }]} />
          <a href={`/projects/export.csv${query ? `?${query}` : ""}`} className={buttonVariants({ variant: "outline", size: "sm" })}>Export CSV</a>
          <a href="/reports/all" target="_blank" rel="noreferrer" className={buttonVariants({ variant: "outline", size: "sm" })}>Portfolio report <ExternalLink className="h-3.5 w-3.5" /></a>
        </div>
      </div>

      <div className="mt-3 flex flex-wrap items-center gap-2">
        {VIEWS.filter((v) => v.key !== "pending" || data.pending > 0 || activeView === "pending").map((v) => (
          <button key={v.key} type="button" onClick={() => pickView(v)} aria-pressed={activeView === v.key}
            className={chip(activeView === v.key)}>
            {v.label}{v.key === "pending" && <span className="ml-1 tabular-nums">{data.pending}</span>}
          </button>
        ))}
        <select value={params.get("stage") ?? ""} onChange={(e) => update({ stage: e.target.value || null, view: null, closed: null })} aria-label="Stage" className={filterSelect}>
          <option value="">Any stage</option>
          {data.stages.map((s) => <option key={s} value={s}>{s}</option>)}
        </select>
        <select value={params.get("delivery_mode") ?? ""} onChange={(e) => update({ delivery_mode: e.target.value || null, view: null, stage: null })} aria-label="Delivery mode" className={filterSelect}>
          <option value="">Any mode</option>
          {data.delivery_modes.map((m) => <option key={m} value={m}>{m}</option>)}
        </select>
        {/* a filter per choice custom field (Settings › Rollouts & workflow) */}
        {data.field_filters.map((f) => (
          <select key={f.id} value={params.get(`field.${f.id}`) ?? ""} onChange={(e) => update({ [`field.${f.id}`]: e.target.value || null })} aria-label={f.name} className={filterSelect}>
            <option value="">Any {f.name}</option>
            {f.choices.map((c) => <option key={c} value={c}>{c}</option>)}
          </select>
        ))}
        {layout === "cards" && (
          // cards have no column heads to click: the sort lives here instead
          <span className="flex items-center gap-1">
            <select value={data.sort} onChange={(e) => update({ sort: e.target.value, dir: data.dir })} aria-label="Sort by" className={filterSelect}>
              {COLUMNS.map((c) => <option key={c.key} value={c.key}>{c.label}</option>)}
            </select>
            <button type="button" onClick={() => update({ sort: data.sort, dir: data.dir === "asc" ? "desc" : "asc" })} aria-label={data.dir === "asc" ? "Ascending; switch to descending" : "Descending; switch to ascending"}
              className={cn(buttonVariants({ variant: "outline", size: "sm" }), "h-7 px-2")}>{data.dir === "asc" ? <ArrowUp className="h-3.5 w-3.5" /> : <ArrowDown className="h-3.5 w-3.5" />}</button>
          </span>
        )}
        <form onSubmit={search} className="ml-auto flex items-center gap-2">
          <Input key={params.get("q") ?? ""} name="q" defaultValue={params.get("q") ?? ""} placeholder="Name, client, PO #" aria-label="Search rollouts" className="h-7 w-52 text-[13px]" />
          <button type="submit" aria-label="Search" className={cn(buttonVariants({ variant: "outline", size: "sm" }), "h-7 px-2")}><Search className="h-3.5 w-3.5" /></button>
          {params.get("q") && <button type="button" onClick={() => update({ q: null })} className="text-[12px] text-muted-foreground hover:text-foreground">Clear</button>}
        </form>
      </div>

      {activeView === "pending" ? <PendingView /> : layout === "cards" ? (
        <div className="mt-3 min-h-0 flex-1 overflow-auto">
          <ul className="grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-3" aria-label="Rollouts">
            {data.rows.map((r) => {
              const done = r.total_tasks - r.open_tasks
              return (
                <li key={r.id} className="grid grid-cols-1 content-start gap-3 panel p-4">
                  <div className="flex items-start justify-between gap-3">
                    <div className="min-w-0">
                      <Link to={`/projects/${r.id}`} title={r.name} className="block truncate text-[14px] font-medium hover:underline">{r.name}</Link>
                      <p className="truncate text-[12px] text-muted-foreground" title={`${r.client} · ${r.owner_name}`}>{r.client} · {r.owner_name}</p>
                    </div>
                    <TeamStack people={r.team} className="flex shrink-0" />
                  </div>
                  <Link to={`/board?rollout=${r.id}`} className="grid grid-cols-1 gap-2" title="Open on the flow">
                    <Stepper stages={r.stages} index={r.stage_index} state={r.state} selected={false} />
                    <span className={cn("truncate text-[13px] font-medium", r.closed && "text-muted-foreground")}>{r.stage} <span className="font-normal text-muted-foreground">· stage {r.stage_index + 1} of {r.stages.length}</span></span>
                  </Link>
                  <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-[12px] text-muted-foreground">
                    <span className="h-1.5 w-16 rounded-full bg-muted" aria-hidden><span className="block h-1.5 rounded-full bg-ok-line" style={{ width: `${r.total_tasks ? (done / r.total_tasks) * 100 : 0}%` }} /></span>
                    <span className="tabular-nums">{r.total_tasks ? `${done} of ${r.total_tasks} tasks done` : "No tasks yet"}</span>
                    <StateChip state={r.state} target={r.target_end_date} quiet={r.target_end_date ? `target ${fmtWhen(r.target_end_date)}` : undefined} className="ml-auto" />
                  </div>
                </li>
              )
            })}
            {data.rows.length === 0 && (
              <EmptyState as="li" className="col-span-full">{noRows}</EmptyState>
            )}
          </ul>
        </div>
      ) : (
        <div className="mt-3 min-h-0 flex-1 overflow-auto panel">
          <table className="w-full border-collapse text-[13px]">
            <thead className="sticky top-0 bg-card">
              <tr className="border-b border-border">
                {COLUMNS.map((c) => (
                  <th key={c.key} className={cn(th, c.className)} aria-sort={data.sort === c.key ? (data.dir === "asc" ? "ascending" : "descending") : undefined}>
                    <button type="button" onClick={() => sortBy(c.key)} className={cn("inline-flex items-center gap-1 hover:text-foreground", data.sort === c.key && "font-medium text-foreground")}>
                      {c.label}{data.sort === c.key && (data.dir === "asc" ? <ArrowUp className="h-3 w-3" /> : <ArrowDown className="h-3 w-3" />)}
                    </button>
                  </th>
                ))}
                {data.fields.map((c) => <th key={`field-${c.id}`} className={cn(th, "hidden lg:table-cell")}>{c.name}</th>)}
              </tr>
            </thead>
            <tbody>
              {data.rows.map((r) => (
                <tr key={r.id} className="border-b border-border last:border-0 hover:bg-muted">
                  <td className={td}>
                    {/* a long unbroken name wraps anywhere rather than widening the table */}
                    <Link to={`/projects/${r.id}`} className="font-medium wrap-anywhere hover:underline">{r.name}</Link>
                    <span className="block text-[12px] text-muted-foreground wrap-anywhere sm:hidden">{r.client}</span>
                  </td>
                  <td className={cn(td, "hidden wrap-anywhere sm:table-cell")}>{r.client}</td>
                  <td className={cn(td, "hidden whitespace-nowrap text-muted-foreground lg:table-cell")}>{r.po_number ?? "—"}</td>
                  <td className={td}>
                    <Link to={`/board?rollout=${r.id}`} className="flex items-center gap-3" title="Open on the flow">
                      <span className="w-24 shrink-0"><Stepper compact stages={r.stages} index={r.stage_index} state={r.state} selected={false} /></span>
                      <span className={cn("truncate text-[13px] font-medium", r.closed && "text-muted-foreground")}>{r.stage}</span>
                      <StateChip state={r.state} target={r.target_end_date} />
                    </Link>
                  </td>
                  <td className={cn(td, "hidden md:table-cell")}>{r.owner_name}</td>
                  <td className={cn(td, "hidden text-muted-foreground xl:table-cell")}>{r.delivery_mode}</td>
                  <td className={cn(td, "hidden text-muted-foreground xl:table-cell")}>{r.vendor_name ?? "—"}</td>
                  <td className={cn(td, "hidden text-muted-foreground xl:table-cell")}>{r.product_name ?? "—"}</td>
                  <td className={cn(td, "hidden whitespace-nowrap text-muted-foreground md:table-cell")}>{fmtWhen(r.updated_at)}</td>
                  {data.fields.map((c, i) => <td key={`field-${c.id}`} className={cn(td, "hidden text-muted-foreground wrap-anywhere lg:table-cell")}>{fieldText(c.kind, r.fields[i] ?? null)}</td>)}
                </tr>
              ))}
              {data.rows.length === 0 && (
                <tr><td colSpan={COLUMNS.length + data.fields.length} className="p-3"><EmptyState>{noRows}</EmptyState></td></tr>
              )}
            </tbody>
          </table>
        </div>
      )}

      <div className="mt-2 flex items-center gap-3 text-[13px] text-muted-foreground">
        {data.total_pages > 1 && <>
          <Pager page={data.page} pages={data.total_pages} href={(n) => { const q = new URLSearchParams(params); q.set("page", String(n)); return `?${q}` }}
            onPage={(n) => { const q = new URLSearchParams(params); q.set("page", String(n)); setParams(q) }} />
          <span>·</span>
        </>}
        <span>{data.total} rollout{data.total === 1 ? "" : "s"}</span>
      </div>
    </div>
  )
}
