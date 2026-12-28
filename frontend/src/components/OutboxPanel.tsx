import { useState } from "react"
import { RefreshCw, RotateCcw } from "lucide-react"
import { Ago } from "@/components/Ago"
import { EmptyState } from "@/components/EmptyState"
import { Notice } from "@/components/Notice"
import { PanelTitle } from "@/components/PanelTitle"
import { Button } from "@/components/ui/button"
import { ApiError, outboxSummary, retryOutbox } from "@/lib/api"
import { toast } from "@/lib/toast"
import { useLoad } from "@/lib/useLoad"

const th = "px-2 py-1.5 text-left text-[12px] font-medium text-muted-foreground"
const td = "px-2 py-2 align-top text-[13px]"

// R4: Outbox visibility inside Settings › Notifications.
// Shows counts and the last 50 given-up rows (no message bodies or tokens) with Retry.
export function OutboxPanel() {
  const { data, error, reload } = useLoad("settings-outbox", outboxSummary, { keep: true })
  const [busy, setBusy] = useState<number | "all" | null>(null)
  const [note, setNote] = useState<string | null>(null)

  async function retry(id?: number) {
    setBusy(id ?? "all"); setNote(null)
    try {
      const r = await retryOutbox(id)
      toast(`Queued ${r.retried} message${r.retried === 1 ? "" : "s"} to try again.`)
      await reload()
    } catch (e) {
      setNote(e instanceof ApiError ? e.message : "Could not requeue the message.")
    } finally {
      setBusy(null)
    }
  }

  return (
    <section className="panel p-4" aria-label="Delivery">
      <div className="mb-3 flex flex-wrap items-center gap-2">
        <PanelTitle n={false} className="mb-0" hint="mail and Teams queue sent by the scheduler">Delivery</PanelTitle>
        <div className="ml-auto flex items-center gap-2">
          {data && data.failed > 0 && (
            <Button size="sm" variant="outline" loading={busy === "all"} disabled={busy !== null} onClick={() => void retry()}>
              <RotateCcw className="h-3.5 w-3.5" /> Retry all
            </Button>
          )}
          <Button size="sm" variant="ghost" disabled={busy !== null} onClick={() => void reload()}>
            <RefreshCw className="h-3.5 w-3.5" /> Refresh
          </Button>
        </div>
      </div>
      {error && <Notice bad>{error.message}</Notice>}
      {note && <Notice bad className="mb-2">{note}</Notice>}
      {data && (
        <>
          <div className="mb-3 grid grid-cols-3 gap-3 text-[13px]">
            <div className="rounded-lg bg-muted/50 px-3 py-2">
              <div className="text-[12px] text-muted-foreground">Pending</div>
              <div className="text-[17px] font-semibold">{data.pending}</div>
            </div>
            <div className="rounded-lg bg-muted/50 px-3 py-2">
              <div className="text-[12px] text-muted-foreground">Held for summary</div>
              <div className="text-[17px] font-semibold">{data.held}</div>
            </div>
            <div className="rounded-lg bg-muted/50 px-3 py-2">
              <div className="text-[12px] text-muted-foreground">Given up</div>
              <div className={`text-[17px] font-semibold${data.failed > 0 ? " text-bad" : ""}`}>{data.failed}</div>
            </div>
          </div>
          {data.failures.length === 0 ? (
            <EmptyState>No failed deliveries. Messages that exhaust their retries appear here.</EmptyState>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full text-[13px]" aria-label="Failed deliveries">
                <thead>
                  <tr>
                    <th className={th}>Kind</th>
                    <th className={th}>To</th>
                    <th className={th}>Subject</th>
                    <th className={th}>Error</th>
                    <th className={th}>Queued</th>
                    <th className={th}><span className="sr-only">Actions</span></th>
                  </tr>
                </thead>
                <tbody>
                  {data.failures.map((f) => (
                    <tr key={f.id} className="border-t border-border">
                      <td className={td}>{f.kind}</td>
                      <td className={`${td} max-w-44 truncate`} title={f.to}>{f.to}</td>
                      <td className={`${td} max-w-52 truncate`} title={f.subject}>{f.subject || "—"}</td>
                      <td className={`${td} max-w-64 text-bad`}>{f.last_error || "—"}</td>
                      <td className={`${td} whitespace-nowrap text-muted-foreground`}><Ago iso={f.created_at} /></td>
                      <td className={`${td} whitespace-nowrap text-right`}>
                        <Button size="sm" variant="ghost" loading={busy === f.id} disabled={busy !== null} onClick={() => void retry(f.id)}>
                          Retry
                        </Button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </>
      )}
    </section>
  )
}
