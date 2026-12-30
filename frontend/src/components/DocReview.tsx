import { useState } from "react"
import { Sparkles } from "lucide-react"
import { Button } from "@/components/ui/button"
import { Tag } from "@/components/ui/tag"
import { Notice } from "@/components/Notice"
import { ApiError, type DocPreReview } from "@/lib/api"

const VERDICT_LABEL: Record<DocPreReview["verdict"], [string, "ok" | "warn" | "bad"]> = {
  looks_good: ["Looks good", "ok"],
  check_closely: ["Check closely", "warn"],
  mismatch: ["Mismatch", "bad"],
}

// A file an outside party uploaded waits for staff review (services/doc_review.py):
// it cannot be opened until someone who manages the rollout's documents accepts it.
// Reject deletes it and asks them to upload again.
export function PendingDoc({ doc, canReview, onDecide, onPreReview }: {
  doc: { filename: string; uploaded_by: string }
  canReview: boolean
  onDecide: (decision: "accept" | "reject", confirmText?: string) => Promise<unknown>
  onPreReview?: () => Promise<DocPreReview>
}) {
  const [working, setWorking] = useState<"accept" | "reject" | "ai" | null>(null)
  const [review, setReview] = useState<DocPreReview | null>(null)
  const [aiError, setAiError] = useState<string | null>(null)
  const decide = (decision: "accept" | "reject", confirmText?: string) => {
    if (working) return
    setWorking(decision)
    void onDecide(decision, confirmText).finally(() => setWorking(null))
  }
  async function preReview() {
    if (!onPreReview || working) return
    setWorking("ai"); setAiError(null)
    try { setReview(await onPreReview()) }
    catch (e) { setAiError(e instanceof ApiError ? e.message : "Pre-review failed") }
    finally { setWorking(null) }
  }
  return (
    <>
      <span className="min-w-0 flex-1 truncate font-medium" title="Not reviewed yet: accept it to open it">{doc.filename}</span>
      <Tag kind="warn">Uploaded by {doc.uploaded_by} · not reviewed yet</Tag>
      {canReview && (
        <span className="flex shrink-0 gap-2">
          {onPreReview && (
            <Button size="sm" variant="outline" loading={working === "ai"} onClick={() => void preReview()} aria-label={`Pre-review ${doc.filename}`}>
              <Sparkles className="h-3.5 w-3.5" aria-hidden /> Pre-review
            </Button>
          )}
          <Button size="sm" loading={working === "accept"} onClick={() => decide("accept")} aria-label={`Accept ${doc.filename}`}>Accept</Button>
          <Button size="sm" variant="outline" loading={working === "reject"} aria-label={`Reject ${doc.filename}`}
            onClick={() => decide("reject", `Reject ${doc.filename}? The file is deleted and ${doc.uploaded_by} is asked to upload it again.`)}>Reject</Button>
        </span>
      )}
      {aiError && <div className="basis-full"><Notice bad>{aiError}</Notice></div>}
      {review && (
        <div className="basis-full rounded-lg border border-border bg-muted/40 p-2.5 text-[12px] leading-relaxed">
          <div className="flex flex-wrap items-center gap-2">
            <Tag kind={VERDICT_LABEL[review.verdict][1]}>{VERDICT_LABEL[review.verdict][0]}</Tag>
            <span className="text-muted-foreground">{review.category_note}</span>
          </div>
          <p className="mt-1">{review.summary}</p>
          {review.missing_items.length > 0 && (
            <p className="mt-1"><span className="font-medium">Missing:</span> {review.missing_items.join("; ")}</p>
          )}
          {review.flags.length > 0 && (
            <p className="mt-1 text-warn"><span className="font-medium">Flags:</span> {review.flags.join("; ")}</p>
          )}
        </div>
      )}
    </>
  )
}
