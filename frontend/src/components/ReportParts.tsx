import type { ReactNode } from "react"
import { td, th } from "@/lib/ui"
import { PanelTitle } from "@/components/PanelTitle"
import { cn } from "@/lib/utils"

// The building blocks the rollout and portfolio reports share: a titled card
// that does not split across printed pages, and a plain hairline table.
export function Section({ n, title, sub, children, className }: { n?: boolean; title: string; sub?: ReactNode; children: ReactNode; className?: string }) {
  return (
    <section className={cn("panel min-w-0 p-5 break-inside-avoid print:shadow-none", className)} aria-label={title}>
      <PanelTitle n={!!n} hint={sub}>{title}</PanelTitle>
      {children}
    </section>
  )
}
export function Table({ head, rows, tone, label }: { head: string[]; rows: ReactNode[][]; tone?: (r: number, c: number) => string | undefined; label?: string }) {
  return (
    // Focusable so a keyboard can scroll it when it is wider than a phone.
    <div className="overflow-x-auto" tabIndex={0} role="region" aria-label={label ?? head.filter(Boolean).join(", ")}>
      <table className="w-full border-collapse text-[13px]">
        <thead><tr className="border-b border-border">{head.map((h) => <th key={h} className={th}>{h}</th>)}</tr></thead>
        <tbody>{rows.map((r, i) => <tr key={i} className="border-b border-border last:border-0">{r.map((c, j) => <td key={j} className={cn(td, "align-top", tone?.(i, j))}>{c}</td>)}</tr>)}</tbody>
      </table>
    </div>
  )
}
