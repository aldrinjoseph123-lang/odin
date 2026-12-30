import { useState } from "react"
import { Button } from "@/components/ui/button"
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { answerConfirm, confirmParts, useConfirmAsk } from "@/lib/confirm"
import { fieldArea } from "@/lib/ui"

// The one confirm dialog (see lib/confirm.ts); mounted once, beside the toasts.
export function ConfirmHost() {
  const ask = useConfirmAsk()
  const p = ask ? confirmParts(ask.text) : null
  const [draft, setDraft] = useState<{ ask: typeof ask; text: string }>({ ask: null, text: "" })
  const reason = draft.ask === ask ? draft.text : ""
  const setReason = (text: string) => setDraft({ ask, text })
  const need = ask?.reason?.min ?? 0
  const short = reason.trim().length < need
  return (
    <Dialog open={!!ask} onOpenChange={(o) => { if (!o) { answerConfirm(false); setDraft({ ask: null, text: "" }) } }}>
      <DialogContent className="sm:max-w-md" role="alertdialog">
        {p && <>
          <DialogHeader><DialogTitle>{p.title}</DialogTitle>{p.detail && <DialogDescription>{p.detail}</DialogDescription>}</DialogHeader>
          {ask?.reason && (
            <div className="grid grid-cols-1 gap-1">
              <label htmlFor="confirm-reason" className="text-[13px] font-medium">Reason</label>
              <textarea id="confirm-reason" rows={3} maxLength={ask.reason.max} value={reason} onChange={(e) => setReason(e.target.value)}
                aria-describedby={need > 0 ? "confirm-reason-hint" : undefined} className={fieldArea} placeholder="Why is this being deleted?" />
              {need > 0 && (
                <p id="confirm-reason-hint" className="text-[12px] text-muted-foreground">
                  {short ? `${need - reason.trim().length} more character${need - reason.trim().length === 1 ? "" : "s"} needed` : `${reason.trim().length} of ${ask.reason.max}`}
                </p>
              )}
            </div>
          )}
          <div className="flex justify-end gap-2">
            <Button size="sm" variant="ghost" onClick={() => { answerConfirm(false); setDraft({ ask: null, text: "" }) }} autoFocus>Cancel</Button>
            <Button size="sm" variant={p.danger ? "destructive" : "default"} disabled={short} aria-describedby={short ? "confirm-reason-hint" : undefined} onClick={() => { answerConfirm(true, reason.trim()); setDraft({ ask: null, text: "" }) }} data-confirm-yes>{ask?.action ?? p.verb}</Button>
          </div>
        </>}
      </DialogContent>
    </Dialog>
  )
}
