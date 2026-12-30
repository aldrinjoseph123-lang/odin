import { useState } from "react"
import { Sparkles } from "lucide-react"
import { Button } from "@/components/ui/button"
import { AIProgress } from "@/components/AIProgress"
import { Ago } from "@/components/Ago"
import { ApiError, cancelAIJob, requestProjectAI } from "@/lib/api"
import { useProjectAI } from "@/lib/usePoll"
import { Notice } from "@/components/Notice"

type Why = { why: string; first_move: string }

// Why is this amber? Under the health line, for an amber or red rollout: the
// reasons Odin computed, phrased by the AI with a first move. Hidden when the
// rollout is green or done, or when the AI cannot run here and has nothing
// to show; the reasons list above it is always the source of truth.
export function AIHealthWhy({ projectId, rag }: { projectId: number; rag: string }) {
  const show = rag === "amber" || rag === "red"
  const { s, load, working, poll } = useProjectAI<Why>(projectId, "health_explained", { enabled: show })
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  if (!show || !s || (!s.available && !s.suggestion)) return null
  const sug = s.suggestion
  const lastJob = s.job && !working && s.job.created_at > (sug?.created_at ?? "") ? s.job : null
  async function explain() {
    setBusy(true); setError(null)
    try { await requestProjectAI(projectId, "health_explained"); await load() } catch (e) { setError(e instanceof ApiError ? e.message : "Could not ask") } finally { setBusy(false) }
  }
  async function cancel() {
    if (!s?.job || busy) return
    setBusy(true); setError(null)
    try { await cancelAIJob(projectId, s.job.id); await load() } catch (e) { setError(e instanceof ApiError ? e.message : "That did not work") } finally { setBusy(false) }
  }
  return (
    <div className="mt-2 flex flex-wrap items-start gap-x-3 gap-y-1 rounded-lg bg-muted/50 px-3 py-2 text-[13px]">
      <Sparkles className="mt-1 h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden />
      <div className="min-w-0 flex-1 basis-56">
        {working && s.job ? <AIProgress job={s.job} poll={poll} doing="Explaining" /> : null}
        <div aria-live="polite">
          {!working && (sug ? <>
            <p>{sug.payload.why}</p>
            <p className="mt-1"><span className="font-medium">First move:</span> {sug.payload.first_move}</p>
            <p className="mt-1 text-[12px] text-muted-foreground">AI, <Ago iso={sug.created_at} />{sug.model ? ` · ${sug.model}` : ""}. The reasons above are Odin's own count.</p>
          </> : <span className="text-muted-foreground">Have the AI explain this in plain words, with a first move.</span>)}
          {lastJob?.status === "failed" && <Notice bad className="mt-1">That explanation did not finish: {lastJob.error}</Notice>}
          {lastJob?.result?.skipped && <Notice className="mt-1">{lastJob.result.skipped}</Notice>}
          {error && <Notice bad className="mt-1">{error}</Notice>}
        </div>
      </div>
      {working && s.job && <Button size="sm" variant="ghost" loading={busy} disabled={busy} onClick={() => void cancel()}>Cancel</Button>}
      {s.available && !working && <Button size="sm" variant="outline" loading={busy} onClick={() => void explain()}>{sug ? "Explain again" : "Explain"}</Button>}
    </div>
  )
}
