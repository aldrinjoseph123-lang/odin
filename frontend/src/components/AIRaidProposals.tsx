import { useState } from "react"
import { Sparkles } from "lucide-react"
import { Button } from "@/components/ui/button"
import { AIProgress } from "@/components/AIProgress"
import { ApiError, cancelAIJob, decideAIProposal, requestProjectAI, type RaidProposal, type RaidProposals } from "@/lib/api"
import { fmtWhen } from "@/lib/format"
import { RAID_KIND } from "@/components/RaidPanel"
import { useProjectAI } from "@/lib/usePoll"
import { Notice } from "@/components/Notice"

// Risks proposed: what the notes imply but nobody logged. Each proposal shows
// the note words behind it; Add opens the register's own dialog filled in, so
// the item is saved (and audited) exactly like one typed by hand. Shown only
// when the AI can run here or proposals are waiting.
export function AIRaidProposals({ projectId, refresh, onAdd }: { projectId: number; refresh: number; onAdd: (p: RaidProposal, suggestion: number, index: number) => void }) {
  const { s, load, working: looking, poll } = useProjectAI<RaidProposals>(projectId, "raid_proposals", { refresh })
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  if (!s || (!s.available && !s.suggestion)) return null
  const sug = s.suggestion
  const open = sug ? sug.payload.proposals.map((p, i) => [p, i] as const).filter(([, i]) => !sug.payload.decisions?.[String(i)]) : []
  const lastJob = s.job && !looking && s.job.created_at > (sug?.created_at ?? "") ? s.job : null

  async function look() {
    setBusy(true); setError(null)
    try { await requestProjectAI(projectId, "raid_proposals"); await load() } catch (e) { setError(e instanceof ApiError ? e.message : "Could not ask") } finally { setBusy(false) }
  }
  async function cancel() {
    if (!s?.job || busy) return
    setBusy(true); setError(null)
    try { await cancelAIJob(projectId, s.job.id); await load() } catch (e) { setError(e instanceof ApiError ? e.message : "That did not work") } finally { setBusy(false) }
  }
  async function dismiss(i: number) {
    if (!sug) return
    setBusy(true)
    try { await decideAIProposal(projectId, sug.id, i, "dismissed"); await load() } catch (e) { setError(e instanceof ApiError ? e.message : "Could not dismiss it") } finally { setBusy(false) }
  }
  return (
    <div className="mt-2 rounded-lg bg-muted/60 px-3 py-2 text-[13px]">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        <Sparkles className="h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden />
        <div className="min-w-0 flex-1 basis-56" aria-live="polite">
          {looking ? "Reading the last two weeks of notes for anything not yet logged…"
            : sug && open.length ? <>AI found {open.length} thing{open.length === 1 ? "" : "s"} the notes mention that the register does not ({fmtWhen(sug.created_at)}{sug.model ? ` · ${sug.model}` : ""}).</>
              : sug ? "Nothing new in the notes that the register does not already hold."
                : "Look through the last two weeks of notes with AI for risks, issues and decisions nobody has logged."}
          {lastJob?.status === "failed" && <Notice bad>The last look did not finish: {lastJob.error}</Notice>}
          {lastJob?.result?.skipped && <Notice>{lastJob.result.skipped}</Notice>}
          {error && <Notice bad>{error}</Notice>}
        </div>
        {s.available && !looking && <Button size="sm" variant="outline" loading={busy} onClick={() => void look()}>{sug ? "Look again" : "Look with AI"}</Button>}
        {looking && s.job && <Button size="sm" variant="ghost" loading={busy} disabled={busy} onClick={() => void cancel()}>Cancel</Button>}
      </div>
      {looking && s.job && <AIProgress job={s.job} poll={poll} />}
      {sug && open.length > 0 && !looking && (
        <ul className="mt-2 divide-y divide-border border-t border-border">
          {open.map(([p, i]) => {
            const K = RAID_KIND[p.kind]
            return (
              <li key={i} className="flex items-start gap-3 py-2">
                <K.icon className="mt-1 h-4 w-4 shrink-0 text-muted-foreground" aria-hidden />
                <span className="min-w-0 flex-1">
                  <span className="block font-medium">{p.title}</span>
                  <span className="block text-[12px] text-muted-foreground">{K.label} · {p.impact} impact{p.likelihood ? ` · ${p.likelihood} likelihood` : ""}. {p.detail}</span>
                  <q className="mt-1 block text-[12px] italic text-muted-foreground">{p.evidence}</q>
                </span>
                <span className="flex shrink-0 gap-1">
                  <Button size="sm" disabled={busy} onClick={() => onAdd(p, sug.id, i)}>Add</Button>
                  <Button size="sm" variant="ghost" disabled={busy} onClick={() => void dismiss(i)} aria-label={`Dismiss ${p.title}`}>Dismiss</Button>
                </span>
              </li>
            )
          })}
        </ul>
      )}
    </div>
  )
}
