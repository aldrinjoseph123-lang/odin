import { useState, type FormEvent } from "react"
import { Plus, Sparkles } from "lucide-react"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Notice } from "@/components/Notice"
import { ApiError, draftWidgetWithAI, type AIWidgetDraft } from "@/lib/api"
import type { LayoutItem } from "@/lib/dashboard"

// Natural-language dashboard widget builder: previews the validated LayoutItem
// returned by the server before pinning it through the Dashboard's saveLayout.
export function DashboardWidgetAI({ onPin }: { onPin: (item: LayoutItem) => void }) {
  const [desc, setDesc] = useState("")
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [draft, setDraft] = useState<AIWidgetDraft | null>(null)

  async function submit(e: FormEvent) {
    e.preventDefault()
    if (desc.trim().length < 5 || busy) return
    setBusy(true); setErr(null); setDraft(null)
    try {
      const r = await draftWidgetWithAI(desc.trim())
      setDraft(r.draft)
    } catch (e2) {
      setErr(e2 instanceof ApiError ? e2.message : "Could not build widget")
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="mb-2 border-b border-border pb-2">
      <form onSubmit={(e) => void submit(e)} className="flex items-center gap-1.5">
        <Input
          value={desc}
          onChange={(e) => setDesc(e.target.value)}
          maxLength={300}
          placeholder="Describe a widget, e.g. bar chart by owner"
          aria-label="Describe a dashboard widget with AI"
          className="h-8 min-w-0 flex-1 text-[12px]"
          disabled={busy}
        />
        <Button type="submit" size="sm" variant="outline" loading={busy} disabled={desc.trim().length < 5} className="h-8 px-2">
          <Sparkles className="h-3.5 w-3.5" aria-hidden />
        </Button>
      </form>
      {err && <Notice bad className="mt-1.5">{err}</Notice>}
      {draft && (
        <div className="mt-2 rounded-md border border-border bg-muted/40 p-2 text-[12px]">
          {draft.valid && draft.widget ? (
            <>
              <p className="font-medium text-foreground">{draft.title} <span className="font-normal text-muted-foreground">({draft.widget.w} col)</span></p>
              <p className="mt-0.5 text-muted-foreground">{draft.explanation}</p>
              <Button
                type="button"
                size="sm"
                className="mt-1.5 h-7 px-2.5 text-[12px]"
                onClick={() => { onPin(draft.widget as LayoutItem); setDraft(null); setDesc("") }}
              >
                <Plus className="h-3 w-3" aria-hidden /> Add to dashboard
              </Button>
            </>
          ) : (
            <p className="text-warn">{draft.explanation || "Could not match that to a dashboard widget."}</p>
          )}
        </div>
      )}
    </div>
  )
}
