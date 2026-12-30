import { useEffect, useLayoutEffect, useMemo, useRef, useState, type PointerEvent as ReactPointerEvent, type ReactNode } from "react"
import { flushSync } from "react-dom"
import { ChevronDown, ChevronRight, ChevronsDownUp, ChevronsUpDown, Crosshair, Download, Printer } from "lucide-react"
import { Notice } from "@/components/Notice"
import { Button, buttonVariants } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { DatePicker } from "@/components/DatePicker"
import { Segmented } from "@/components/Segmented"
import { UserAvatar } from "@/components/UserAvatar"
import { PageSkeleton, LoadError } from "@/components/PageSkeleton"
import { ApiError, flowPlan, savePlan, type GanttData, type GanttRow, type GanttStage } from "@/lib/api"
import { addDays, changedStages, daysBetween, dragPlan, setDate, workDays } from "@/lib/plan"
import { fmtDate, monthName, shortDay, weekday, workspaceToday } from "@/lib/format"
import { toast } from "@/lib/toast"
import { usePref } from "@/lib/usePref"
import { useLoad } from "@/lib/useLoad"
import { useMedia } from "@/lib/useMeasure"
import { checkbox } from "@/lib/ui"
import { cn } from "@/lib/utils"

// The Flow as a Gantt (13 Oct 2026, the user's call, after ReUI's "gantt-1"):
// a row per rollout (start to forecast, filled to its share done, in its health
// colour) that opens into its stages — the plan as an outlined bar, what ran
// as a solid one, the forecast pale, the baseline a thin line, as PlanGantt
// draws them — with finish-to-start arrows, today, the target, and the days
// off shaded. Whoever may edit a rollout's plan drags or resizes a stage's
// planned bar (or opens it with Enter); the change saves through the plan's
// own route, which asks why once a baseline exists.

type Zoom = "week" | "month" | "quarter"
const PX: Record<Zoom, number> = { week: 44, month: 18, quarter: 6 }
const ROW = 36, LEFT_DESKTOP = 440
const PRINT_W = 1040   // the printable width of an A4 landscape page (281 mm, a little under), in CSS pixels
const RAG_BAR = { red: "bg-bad-line", amber: "bg-warn-line", green: "bg-nav-fg/60", done: "bg-ok-line", none: "bg-border" } as const
const RAG_WORD = { red: "Off track", amber: "At risk", green: "On track", done: "Complete", none: "No plan yet" } as const

type Edit = { row: GanttRow; index: number; mode: "move" | "start" | "end" | "pick"; days: number; start?: string; end?: string; cascade: boolean }

// A label after its bar, on a card chip that sits over the target tick. A full-width
// strip holds it, so it stays sticky in view when its bar runs past either edge
// instead of being cut off or lost (review P2-50).
function BarLabel({ at, left, children }: { at: number; left: number; children: ReactNode }) {
  return (
    <span className="pointer-events-none absolute inset-0 flex items-center" aria-hidden>
      <span className="sticky z-10 whitespace-nowrap rounded-md bg-card px-1 text-[12px] text-muted-foreground" style={{ marginLeft: at, left: left + 4, right: 4 }}>{children}</span>
    </span>
  )
}

// A stage's dates in words, for the screen reader whether or not the person may edit the plan (P3-47).
function stageWords(s: GanttStage) {
  return [s.plan_start && s.plan_end ? `plan ${fmtDate(s.plan_start)} to ${fmtDate(s.plan_end)}` : "no plan yet",
    s.actual_start ? `started ${fmtDate(s.actual_start)}${s.actual_end ? `, ended ${fmtDate(s.actual_end)}` : ""}` : "",
    s.forecast_end && s.status !== "done" ? `forecast to end ${fmtDate(s.forecast_end)}` : ""].filter(Boolean).join("; ")
}

export default function FlowGantt({ ids, stamp, selectedId, onSelect, portfolioPdf }: { ids: number[]; stamp?: number; selectedId: number | null; onSelect: (id: number) => void; portfolioPdf?: boolean }) {
  const isLg = useMedia("(min-width: 1024px)")
  const isSm = useMedia("(min-width: 640px)")
  // a failed refresh keeps the chart (useLoad, P2-29)
  const { data, error: failed, reload: load } = useLoad("flow-plan", flowPlan)
  // the Flow's every reload after this mounted, so a new rollout or a move shows here too (P2-35)
  const stamped = useRef(stamp)
  useEffect(() => { if (stamp !== stamped.current) { stamped.current = stamp; void load() } }, [load, stamp])
  const [zoom, setZoom] = usePref<Zoom>("gantt.zoom", "month")
  const [open, setOpen] = usePref<number[]>("gantt.open", [])
  const [drag, setDrag] = useState<{ row: number; index: number; mode: Edit["mode"]; x: number; days: number } | null>(null)
  const [edit, setEdit] = useState<Edit | null>(null)
  const scroller = useRef<HTMLDivElement>(null)
  // Print (B20): the timeline is squeezed to the page for as long as the browser prints, so Ctrl+P and the
  // button both give one landscape page wide, in the same type size as the screen
  const [printing, setPrinting] = useState(false)
  useEffect(() => {
    const before = () => flushSync(() => setPrinting(true)), after = () => setPrinting(false)
    window.addEventListener("beforeprint", before); window.addEventListener("afterprint", after)
    return () => { window.removeEventListener("beforeprint", before); window.removeEventListener("afterprint", after) }
  }, [])
  const left = printing || isLg ? LEFT_DESKTOP : isSm ? 280 : 176
  const leftCols = printing || isLg ? "grid-cols-[1fr_104px_24px_56px]" : isSm ? "grid-cols-[1fr_56px]" : "grid-cols-[1fr]"

  const rows = useMemo(() => {
    const order = new Set(ids)
    return (data?.rows ?? []).filter((r) => order.has(r.id))
  }, [data, ids])
  // the range: a week before the earliest date (or today) to three after the latest
  const [t0, t1] = useMemo(() => {
    const today = data?.today ?? workspaceToday()
    const all = rows.flatMap((r) => [r.start_date, r.target_end_date, r.forecast, ...r.stages.flatMap((s) => [s.plan_start, s.plan_end, s.actual_start, s.forecast_end, s.base_end])])
      .concat(today).filter((x): x is string => !!x).sort()
    return [addDays(all[0], -7), addDays(all[all.length - 1], 21)]
  }, [rows, data])
  const span = daysBetween(t0, t1) + 1
  // A range over ~700 days runs past the page edge at 1 px a day; zoom out or filter the rollouts first
  const px = printing ? Math.max(1, (PRINT_W - left) / span) : PX[zoom]
  const dense = zoom === "quarter" || printing   // Mondays over the axis, no shading of days off
  const x = (iso: string) => daysBetween(t0, iso) * px
  const w = (a: string, b: string) => Math.max(px, (daysBetween(a, b) + 1) * px)
  const scrollToToday = () => {
    if (scroller.current && data) scroller.current.scrollLeft = Math.max(0, x(data.today) - 6 * px * (zoom === "quarter" ? 5 : 1))
  }
  // open on today, a little in from the left, and again on a new zoom
  useLayoutEffect(() => {
    scrollToToday()
  }, [zoom, data?.today, t0])   // eslint-disable-line react-hooks/exhaustive-deps

  if (failed) return <LoadError message={failed.message} />
  if (!data) return <PageSkeleton />
  const cal = data.calendar
  const days = Array.from({ length: span }, (_, i) => addDays(t0, i))
  const off = (iso: string) => cal?.working && cal.week.length ? !cal.week.includes((new Date(`${iso}T00:00:00Z`).getUTCDay() + 6) % 7) || cal.off.includes(iso)
    : ["Sat", "Sun"].includes(weekday(iso))

  // the rows the body draws: each rollout, then its stages when open
  const lines: ({ kind: "rollout"; r: GanttRow } | { kind: "stage"; r: GanttRow; s: GanttStage; i: number })[] = []
  for (const r of rows) {
    lines.push({ kind: "rollout", r })
    if (open.includes(r.id)) r.stages.forEach((s, i) => lines.push({ kind: "stage", r, s, i }))
  }
  // a drag shows where the plan would go before anything is saved
  const preview = (r: GanttRow): GanttStage[] => {
    if (!drag || drag.row !== r.id || drag.days === 0) return r.stages
    return dragPlan(r.stages, drag.index, drag.mode as "move" | "start" | "end", drag.days, true)
  }

  function startDrag(e: ReactPointerEvent<HTMLButtonElement>, r: GanttRow, i: number) {
    if (e.button !== 0) return
    const box = e.currentTarget.getBoundingClientRect()
    const at = e.clientX - box.left
    const mode = at <= 8 ? "start" : at >= box.width - 8 ? "end" : "move"
    e.currentTarget.setPointerCapture(e.pointerId)
    setDrag({ row: r.id, index: i, mode, x: e.clientX, days: 0 })
  }
  function moveDrag(e: ReactPointerEvent<HTMLButtonElement>) {
    if (!drag) return
    const d = Math.round((e.clientX - drag.x) / px)
    if (d !== drag.days) setDrag({ ...drag, days: d })
  }
  function endDrag(r: GanttRow) {
    if (!drag) return
    const { index, mode, days } = drag
    setDrag(null)
    if (days !== 0) setEdit({ row: r, index, mode, days, cascade: mode !== "start" })
  }

  const months = days.filter((d, i) => i === 0 || d.endsWith("-01"))
  const mondays = days.filter((d) => weekday(d) === "Mon")
  return (
    <div data-gantt-print className="flex min-h-0 min-w-0 flex-1 flex-col">
      <h2 className="hidden px-5 pb-2 text-[14px] font-semibold print:block">Rollouts on a timeline <span className="font-normal text-muted-foreground">as of {fmtDate(data.today)}</span></h2>
      <div className="flex flex-wrap items-center gap-2 px-5 pb-3">
        <div className="flex flex-wrap items-center gap-2 print:hidden">
          <Button size="sm" variant="outline" onClick={scrollToToday}><Crosshair className="h-3.5 w-3.5" /> Today</Button>
          <Segmented label="Zoom" value={zoom} onChange={setZoom} options={[{ value: "week", label: "Week" }, { value: "month", label: "Month" }, { value: "quarter", label: "Quarter" }]} />
          <Button size="sm" variant="ghost" aria-expanded={open.length > 0} onClick={() => setOpen(open.length ? [] : rows.map((r) => r.id))}>
            {open.length ? <><ChevronsDownUp className="h-3.5 w-3.5" /> Close all</> : <><ChevronsUpDown className="h-3.5 w-3.5" /> Open every rollout</>}</Button>
          <Button size="sm" variant="ghost" onClick={() => window.print()} title="Prints the timeline as shown, with the stages you have opened, on one landscape page"><Printer className="h-3.5 w-3.5" /> Print</Button>
          {portfolioPdf && <a href="/reports/all.pdf" target="_blank" rel="noreferrer" className={buttonVariants({ variant: "ghost", size: "sm" })} title="The portfolio report as a PDF, with its roadmap"><Download className="h-3.5 w-3.5" aria-hidden /> Roadmap PDF<span className="sr-only"> (opens in a new tab)</span></a>}
        </div>
        <ul className="ml-auto flex flex-wrap items-center gap-x-4 gap-y-1 text-[12px] text-muted-foreground" aria-label="Legend">
          <li className="flex items-center gap-2"><span className="h-3 w-5 rounded-md border-[1.5px] border-foreground/45" />Plan</li>
          <li className="flex items-center gap-2"><span className="h-2 w-5 rounded-full bg-ok-line" />Done</li>
          <li className="flex items-center gap-2"><span className="h-2 w-5 rounded-full bg-foreground/75" />In progress</li>
          <li className="flex items-center gap-2"><span className="h-2 w-5 rounded-full bg-foreground/15" />Forecast</li>
          <li className="flex items-center gap-2"><span className="h-[3px] w-5 rounded-full bg-input" />Baseline</li>
          <li className="flex items-center gap-2"><span className="h-3 w-0 border-l border-dashed border-foreground/60" />Target</li>
          <li className="flex items-center gap-2"><span className="flex h-2 w-6 overflow-hidden rounded-full"><span className="flex-1 bg-nav-fg/60" /><span className="flex-1 bg-warn-line" /><span className="flex-1 bg-bad-line" /></span>A rollout's fill: share done, in its health (on track, at risk, off track)</li>
        </ul>
      </div>
      {/* a table, not a grid: Tab walks its buttons, and it has no grid's arrow-key model (P3-47) */}
      <div ref={scroller} className="relative min-h-0 flex-1 overflow-auto border-t border-border" role="table" aria-label="Rollouts on a timeline" aria-rowcount={lines.length + 1}>
        <div style={{ width: left + span * px }} className="relative">
          {/* the time axis: months (or quarters' months) over days or Mondays */}
          <div role="rowgroup" className="sticky top-0 z-20">
            <div className="flex h-12 border-b border-border bg-card" role="row" aria-rowindex={1}>
              <div className={cn("sticky left-0 z-10 grid shrink-0 items-end gap-2 border-r border-border bg-card px-3 pb-2 text-[12px] text-muted-foreground", leftCols)} style={{ width: left }} role="columnheader">
                <span>Rollout</span>
                {(printing || isLg) && <><span>Stage</span><span className="relative"><span className="sr-only">Owner</span></span></>}
                {(printing || isSm) && <span className="whitespace-nowrap text-right">Target</span>}
              </div>
              <div className="relative h-full" style={{ width: span * px }} role="columnheader">
                <span className="sr-only">Timeline</span>
                {/* each month's name sticks at the left edge while any of it is in view, so the first visible month is always named (P2-50) */}
                {months.map((m, i) => (
                  <span key={m} className="absolute top-1 overflow-hidden" style={{ left: x(m), width: x(months[i + 1] ?? addDays(t1, 1)) - x(m) }} aria-hidden>
                    <span className="sticky inline-block whitespace-nowrap pl-1 text-[12px] font-medium" style={{ left }}>{monthName(m)} {m.slice(0, 4)}</span>
                  </span>
                ))}
                {(dense ? mondays : days).map((d) => (
                  <span key={d} aria-hidden className={cn("absolute bottom-1 whitespace-nowrap text-center text-[11px] tabular-nums text-muted-foreground", d === data.today && "font-semibold text-foreground")}
                    style={{ left: x(d), width: dense ? 7 * px : px }}>
                    {zoom === "week" ? `${weekday(d)[0]} ${Number(d.slice(8))}` : Number(d.slice(8))}
                  </span>
                ))}
              </div>
            </div>
          </div>
          {/* days off shaded, Mondays ruled, today drawn through every row */}
          <div className="pointer-events-none absolute bottom-0 top-12" style={{ left, width: span * px }} aria-hidden>
            {!dense && days.filter(off).map((d) => <span key={d} className="absolute inset-y-0 bg-muted/60" style={{ left: x(d), width: px }} />)}
            {mondays.map((d) => <span key={d} className="absolute inset-y-0 w-px bg-border" style={{ left: x(d) }} />)}
            <span className="absolute inset-y-0 w-[1.5px] bg-foreground" style={{ left: x(data.today) + px / 2 }} />
          </div>
          <div role="rowgroup">
          {lines.map((line, n) => {
            const r = line.r
            if (line.kind === "rollout") {
              const stages = preview(r)
              const from = r.start_date ?? stages.find((s) => s.actual_start)?.actual_start ?? stages[0]?.plan_start ?? stages[0]?.suggested_start
              const to = r.forecast ?? r.target_end_date ?? stages[stages.length - 1]?.forecast_end
              const isOpen = open.includes(r.id)
              return (
                <div key={`r${r.id}`} role="row" aria-rowindex={n + 2} className={cn("relative flex border-b border-border", r.id === selectedId && "bg-accent/40")} style={{ height: ROW }}>
                  <div role="cell" className={cn("sticky left-0 z-10 grid shrink-0 items-center gap-2 border-r border-border bg-card px-3 text-[13px]", leftCols, r.id === selectedId && "bg-accent")} style={{ width: left }}>
                    <span className="flex min-w-0 items-center gap-1">
                      <button type="button" onClick={() => setOpen(isOpen ? open.filter((i) => i !== r.id) : [...open, r.id])} aria-expanded={isOpen} aria-label={`Stages of ${r.name}`}
                        className="rounded-md p-1 text-muted-foreground hover:bg-muted hover:text-foreground">{isOpen ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}</button>
                      <button type="button" data-gantt-row={r.id} onClick={() => onSelect(r.id)} className="min-w-0 truncate text-left font-medium hover:underline" title={`${r.name} · ${r.client}`}>{r.name}</button>
                    </span>
                    {(printing || isLg) && <><span className="truncate text-[12px] text-muted-foreground" title={r.stage}>{r.stage}</span>
                    <UserAvatar name={r.owner_name} className="h-5 w-5" textClass="text-[11px]" /></>}
                    {(printing || isSm) && <span className="text-right text-[12px] tabular-nums text-muted-foreground">{r.target_end_date ? shortDay(r.target_end_date) : "—"}</span>}
                  </div>
                  <div role="cell" className="relative" style={{ width: span * px }}>
                    {from && to && (
                      <button type="button" onClick={() => onSelect(r.id)} aria-label={`${r.name}: ${fmtDate(from)} to ${fmtDate(to)}, ${r.pct_complete}% done, ${RAG_WORD[r.rag]}`}
                        className="absolute top-1/2 h-2.5 -translate-y-1/2 overflow-hidden rounded-full bg-muted outline-none ring-1 ring-inset ring-input focus-visible:ring-[3px] focus-visible:ring-ring/50" style={{ left: x(from), width: w(from, to) }}>
                        <span className={cn("block h-full rounded-full", RAG_BAR[r.rag])} style={{ width: `${r.pct_complete}%` }} />
                      </button>
                    )}
                    {r.target_end_date && <span className={cn("absolute inset-y-1 w-0 border-l border-dashed", r.forecast && r.forecast > r.target_end_date ? "border-bad-line" : "border-foreground/60")} style={{ left: x(r.target_end_date) + px }} title={`Target ${fmtDate(r.target_end_date)}`} />}
                    {from && to && <BarLabel left={left} at={x(from) + w(from, to) + 4}>{r.pct_complete > 0 ? `${r.pct_complete}%` : "Not started"} · {RAG_WORD[r.rag]}{r.forecast && ` · ends ${shortDay(r.forecast)}`}</BarLabel>}
                  </div>
                </div>
              )
            }
            const s = preview(r)[line.i]
            const editable = r.can_edit && s.status !== "done" && s.status !== "skipped"
            const pStart = s.plan_start ?? (editable ? s.suggested_start : null), pEnd = s.plan_end ?? (editable ? s.suggested_end : null)
            const late = s.status === "current" && s.plan_end && s.forecast_end && s.forecast_end > s.plan_end
            const moving = drag?.row === r.id && drag.index === line.i
            const next = preview(r)[line.i + 1]
            return (
              <div key={`s${s.id}`} role="row" aria-rowindex={n + 2} className="relative flex border-b border-border/60" style={{ height: ROW }}>
                <div role="cell" className={cn("sticky left-0 z-10 grid shrink-0 items-center gap-2 border-r border-border bg-card px-3 text-[12px]", leftCols)} style={{ width: left }}>
                  <span className={cn("truncate pl-8", s.status === "current" && "font-semibold")} title={s.name}>{s.name}<span className="sr-only">: {stageWords(s)}</span></span>
                  {(printing || isLg) && <><span className={cn("truncate", late ? "text-warn" : "text-muted-foreground")}>{s.status === "current" ? (late ? `${s.slip_days} d late` : "current") : s.status}</span>
                  <span /></>}
                  {(printing || isSm) && <span className="text-right tabular-nums text-muted-foreground">{s.plan_end ? shortDay(s.plan_end) : s.forecast_end ? shortDay(s.forecast_end) : "—"}</span>}
                </div>
                <div role="cell" className="relative" style={{ width: span * px }}>
                  {s.base_start && s.base_end && <span className="absolute bottom-1 h-[3px] rounded-full bg-input" style={{ left: x(s.base_start), width: w(s.base_start, s.base_end) }} aria-hidden />}
                  {s.actual_start && (s.actual_end || s.status === "current") && (
                    <span className={cn("absolute top-1/2 h-2 -translate-y-1/2 rounded-full", late ? "bg-warn-line" : s.status === "current" ? "bg-foreground/75" : "bg-ok-line")}
                      style={{ left: x(s.actual_start), width: w(s.actual_start, s.actual_end ?? data.today) }} aria-hidden />
                  )}
                  {s.forecast_start && s.forecast_end && (s.status === "next" || (s.status === "current" && s.forecast_end > data.today)) && (
                    <span className="absolute top-1/2 h-2 -translate-y-1/2 rounded-full bg-foreground/15" style={{ left: x(s.status === "current" ? data.today : s.forecast_start), width: w(s.status === "current" ? data.today : s.forecast_start, s.forecast_end) }} aria-hidden />
                  )}
                  {pStart && pEnd && (editable ? (
                    <button type="button" onPointerDown={(e) => startDrag(e, r, line.i)} onPointerMove={moveDrag} onPointerUp={() => endDrag(r)} onPointerCancel={() => setDrag(null)}
                      onKeyDown={(e) => { if (e.key === "Enter") { e.preventDefault(); setEdit({ row: r, index: line.i, mode: "pick", days: 0, start: pStart, end: pEnd, cascade: true }) } }}
                      aria-label={`${s.name} plan ${fmtDate(pStart)} to ${fmtDate(pEnd)}. Drag to move, drag an edge to resize, or press Enter to pick dates`}
                      title={`${s.name}: ${fmtDate(pStart)} – ${fmtDate(pEnd)} · ${workDays(pStart, pEnd, cal ?? undefined) + 1} days`}
                      className={cn("absolute top-1/2 h-5 -translate-y-1/2 cursor-grab touch-none rounded-md border-[1.5px] bg-card/40 outline-none hover:border-foreground focus-visible:ring-[3px] focus-visible:ring-ring/50",
                        s.plan_start ? "border-foreground/45" : "border-dashed border-foreground/30", moving && "cursor-grabbing border-primary-text ring-2 ring-primary/30")}
                      style={{ left: x(pStart), width: w(pStart, pEnd) }}>
                      <span className="absolute inset-y-0 left-0 w-2 cursor-ew-resize" aria-hidden /><span className="absolute inset-y-0 right-0 w-2 cursor-ew-resize" aria-hidden />
                    </button>
                  ) : <span className="absolute top-1/2 h-5 -translate-y-1/2 rounded-md border-[1.5px] border-foreground/30" style={{ left: x(pStart), width: w(pStart, pEnd) }} aria-hidden />)}
                  {moving && drag && drag.days !== 0 && pStart && pEnd && (
                    <span className="absolute -top-1 z-20 whitespace-nowrap rounded-md bg-foreground px-2 text-[11px] text-background" style={{ left: x(pStart) }}>{shortDay(pStart)} – {shortDay(pEnd)}</span>
                  )}
                  {/* finish to start: this stage's end to the next one's start */}
                  {next && pEnd && (next.plan_start ?? next.forecast_start) && (
                    <svg className="pointer-events-none absolute overflow-visible text-foreground/35" style={{ left: x(pEnd) + px, top: ROW / 2 }} width="1" height="1" aria-hidden>
                      <path d={`M0 0 H6 V${ROW} H${Math.max(6, x((next.plan_start ?? next.forecast_start)!) - x(pEnd) - px)}`} fill="none" stroke="currentColor" strokeWidth="1.2" />
                    </svg>
                  )}
                  {/* after whichever ends last (plan, forecast or what ran), so it never sits on a bar */}
                  {pEnd && <BarLabel left={left} at={x([pEnd, s.forecast_end, s.actual_end ?? (s.status === "current" ? data.today : null)].filter((v): v is string => !!v).sort().at(-1)!) + px + 8}>{s.name}</BarLabel>}
                </div>
              </div>
            )
          })}
          {lines.length === 0 && <p className="sticky left-0 px-5 py-10 text-[13px] text-muted-foreground">No rollout matches this filter.</p>}
          </div>
        </div>
      </div>
      {edit && <SavePlan edit={edit} cal={cal} onClose={() => setEdit(null)} onSaved={() => { setEdit(null); void load() }} />}
    </div>
  )
}

// Where a drag (or Enter) lands: the new dates, whether later stages follow,
// and why — once a baseline exists the plan's log needs a reason.
function SavePlan({ edit, cal, onClose, onSaved }: { edit: Edit; cal: GanttData["calendar"]; onClose: () => void; onSaved: () => void }) {
  const [e, setE] = useState(edit)
  const [reason, setReason] = useState("")
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const base = e.row.stages
  const s = base[e.index]
  const after = e.mode === "pick"
    ? setDate(setDate(base, e.index, "plan_start", e.start!, false), e.index, "plan_end", e.end!, e.cascade)
    : dragPlan(base, e.index, e.mode, e.days, e.cascade)
  const changes = changedStages(base, after)
  const now = after[e.index]
  async function save() {
    if (e.mode === "pick" && e.start && e.end && e.start > e.end) { setErr("The end date cannot be before the start date."); return }
    if (e.row.baselined && !reason.trim()) { setErr("Say why the dates move: it goes in the plan's log."); return }
    setBusy(true); setErr(null)
    try {
      const r = await savePlan(e.row.id, changes, reason.trim())
      toast(`Plan saved for ${e.row.name}${r.baselined ? "; this is now its baseline" : ""}${r.warning ? `. ${r.warning}` : ""}`)
      onSaved()
    } catch (x) { setErr(x instanceof ApiError ? x.message : "Could not save the plan") } finally { setBusy(false) }
  }
  return (
    <Dialog open onOpenChange={(o) => { if (!o && !busy) onClose() }}>
      <DialogContent className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>{s.name} · {e.row.name}</DialogTitle>
          <DialogDescription>{e.mode === "pick" ? "Pick the planned dates." : `Planned ${fmtDate(now.plan_start)} – ${fmtDate(now.plan_end)}${now.plan_start && now.plan_end ? `, ${workDays(now.plan_start, now.plan_end, cal ?? undefined) + 1} days` : ""}.`}</DialogDescription>
        </DialogHeader>
        <div className="grid gap-3 text-[13px]">
          {e.mode === "pick" && (
            <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
              <div className="grid gap-1 text-[12px] text-muted-foreground"><span>Start</span><DatePicker clearable={false} value={e.start!} onChange={(v) => { const next = v || e.start; setE({ ...e, start: next, end: next && e.end && next > e.end ? next : e.end }) }} label="Planned start" className="w-full" /></div>
              <div className="grid gap-1 text-[12px] text-muted-foreground"><span>End</span><DatePicker clearable={false} value={e.end!} onChange={(v) => setE({ ...e, end: v || e.end })} label="Planned end" min={e.start} className="w-full" /></div>
            </div>
          )}
          {e.mode !== "start" && (
            <label className="flex items-center gap-2"><input type="checkbox" checked={e.cascade} onChange={(x) => setE({ ...e, cascade: x.target.checked })} className={checkbox} />Move later stages with it</label>
          )}
          {changes.length > 1 && <p className="text-[12px] text-muted-foreground">{changes.length} stages change.</p>}
          <label className="grid gap-1 text-[12px] text-muted-foreground">{e.row.baselined ? "Why the dates move (required; goes in the plan's log)" : "Note for the plan's log (optional; the first plan saved becomes the baseline)"}
            <Input value={reason} onChange={(x) => setReason(x.target.value)} maxLength={300} className="h-8 text-[13px]" autoFocus />
          </label>
          {err && <Notice bad>{err}</Notice>}
        </div>
        <DialogFooter>
          <Button variant="ghost" size="sm" onClick={onClose} disabled={busy}>Cancel</Button>
          <Button size="sm" onClick={() => void save()} loading={busy} disabled={changes.length === 0}>Save plan</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
