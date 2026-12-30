import { useState } from "react"
import { Sparkles } from "lucide-react"
import { Button } from "@/components/ui/button"
import { Notice } from "@/components/Notice"
import { ApiError, fetchHandoverBrief, type HandoverBrief } from "@/lib/api"

// Compact on-demand handover or stage-gate brief card, used inside MoveConfirm
// (when moving past a stage gate) and HandOverDialog (transferring ownership).
export function HandoverBriefButton({ projectId, purpose, targetStage, gateReasons }: {
  projectId: number
  purpose: "handover" | "gate_override"
  targetStage?: string
  gateReasons?: string[]
}) {
  const [busy, setBusy] = useState(false)
  const [brief, setBrief] = useState<HandoverBrief | null>(null)
  const [error, setError] = useState<string | null>(null)

  async function load() {
    if (busy) return
    setBusy(true); setError(null)
    try {
      const r = await fetchHandoverBrief(projectId, { purpose, target_stage: targetStage, gate_reasons: gateReasons })
      setBrief(r.brief)
    } catch (e) {
      setError(e instanceof ApiError ? e.message : "Could not prepare brief")
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="mt-2">
      <Button type="button" size="sm" variant="outline" loading={busy} onClick={() => void load()}>
        <Sparkles className="h-3.5 w-3.5" aria-hidden /> {brief ? "Refresh brief" : purpose === "gate_override" ? "AI gate brief" : "AI handover brief"}
      </Button>
      {error && <Notice bad className="mt-2">{error}</Notice>}
      {brief && (
        <div className="mt-2 rounded-lg border border-border bg-muted/40 p-2.5 text-[12px] leading-relaxed">
          <p className="font-medium text-foreground">{brief.headline}</p>
          <p className="mt-1 text-muted-foreground">{brief.current_state}</p>
          {brief.gate_note && <p className="mt-1 font-medium text-warn">{brief.gate_note}</p>}
          {brief.open_risks.length > 0 && (
            <div className="mt-1.5">
              <span className="font-medium text-foreground">Open risks:</span>
              <ul className="ml-4 list-disc text-muted-foreground">{brief.open_risks.map((x, i) => <li key={i}>{x}</li>)}</ul>
            </div>
          )}
          {brief.waiting_on.length > 0 && (
            <div className="mt-1.5">
              <span className="font-medium text-foreground">Waiting on:</span>
              <ul className="ml-4 list-disc text-muted-foreground">{brief.waiting_on.map((x, i) => <li key={i}>{x}</li>)}</ul>
            </div>
          )}
          {brief.immediate_actions.length > 0 && (
            <div className="mt-1.5">
              <span className="font-medium text-foreground">Next actions:</span>
              <ul className="ml-4 list-disc text-muted-foreground">{brief.immediate_actions.map((x, i) => <li key={i}>{x}</li>)}</ul>
            </div>
          )}
        </div>
      )}
    </div>
  )
}
