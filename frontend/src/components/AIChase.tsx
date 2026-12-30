import { Copy, Mail, Sparkles } from "lucide-react"
import { Button, buttonVariants } from "@/components/ui/button"
import { copyText } from "@/lib/copy"
import { PanelTitle } from "@/components/PanelTitle"
import { Notice } from "@/components/Notice"
import { AIProgress } from "@/components/AIProgress"
import { cancelAIJob, closeAISuggestion, dismissAISuggestion, requestProjectAI, type ChaseDraft } from "@/lib/api"
import { fmtWhen, reminderText } from "@/lib/format"
import { useProjectAI } from "@/lib/usePoll"
import { useAction } from "@/lib/useAction"

// Waiting on the customer: what is waiting (Odin's own count), shown whenever
// something is, AI or not. A plain reminder can always be copied; when the AI
// can run, it drafts a chase email instead. Odin sends nothing.
export function AIChase({ projectId }: { projectId: number }) {
  const { s, load, working: drafting, poll } = useProjectAI<ChaseDraft>(projectId, "chase_draft")
  const { busy, note, setNote, act } = useAction(load)
  const waiting = s?.options?.waiting ?? []
  if (!s || waiting.length === 0) return null
  const ai = s.available || !!s.suggestion
  const sug = s.suggestion
  const lastJob = s.job && !drafting && s.job.created_at > (sug?.created_at ?? "") ? s.job : null
  const contact = s.options?.contact
  async function copy() {
    if (!sug) return
    // only a copy that worked counts the draft as taken (review P3-38)
    if (!(await copyText(`${sug.payload.subject}\n\n${sug.payload.body}`))) { setNote({ text: "Select the text and copy it.", bad: true }); return }
    setNote({ text: "Copied: subject and body." })
    void closeAISuggestion(projectId, sug.id, 1).catch(() => undefined)
  }
  async function copyReminder() {
    setNote(await copyText(reminderText(waiting, contact?.name)) ? { text: "Copied a reminder. Paste it into your mail." } : { text: "Could not copy: select the text and copy it.", bad: true })
  }
  const safeEmail = contact?.email && /^[^\s?&#<>",;]+@[^\s?&#<>",;]+$/.test(contact.email.trim()) ? encodeURIComponent(contact.email.trim()).replace(/%40/g, "@") : null
  const mailto = sug && safeEmail ? `mailto:${safeEmail}?subject=${encodeURIComponent(sug.payload.subject)}&body=${encodeURIComponent(sug.payload.body)}` : null
  return (
    <section className="panel p-4" aria-labelledby="waiting-h">
      <PanelTitle n={false} id="waiting-h" hint={contact ? contact.name : "no customer contact on the team yet"}>Waiting on the customer</PanelTitle>
      <ul className="grid grid-cols-1 gap-1 text-[13px]">
        {waiting.map((w, i) => (
          <li key={`${i}:${w.what}`} className="flex flex-wrap justify-between gap-x-3">
            <span className="font-medium">{w.what}</span>
            <span className="text-warn">{w.days_waiting != null ? `asked ${w.since}, ${w.days_waiting} d waiting` : `due ${w.due}, ${w.days_overdue} d overdue`}</span>
          </li>
        ))}
      </ul>
      {!ai && (
        <div className="mt-3 flex flex-wrap items-center gap-x-3 gap-y-1 text-[13px]">
          <Button size="sm" variant="outline" onClick={() => void copyReminder()}><Copy className="h-3.5 w-3.5" /> Copy a reminder</Button>
          {note && <Notice bad={note.bad}>{note.text}</Notice>}
        </div>
      )}
      {ai && <div className="mt-3 rounded-lg bg-muted/60 px-3 py-2 text-[13px]">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
          <Sparkles className="h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden />
          <div className="min-w-0 flex-1 basis-56" aria-live="polite">
            {drafting ? "Drafting a chase…"
              : sug ? <>AI draft, {fmtWhen(sug.created_at)}{sug.model ? ` · ${sug.model}` : ""}. Read it, then copy it or open it in your mail. Odin does not send it.</>
                : "Draft a short, polite chase email about these with AI."}
            {lastJob?.status === "failed" && <Notice bad className="mt-1">The last draft did not finish: {lastJob.error}</Notice>}
            {lastJob?.result?.skipped && <Notice className="mt-1">{lastJob.result.skipped}</Notice>}
            {note && <Notice bad={note.bad}>{note.text}</Notice>}
          </div>
          {s.available && !drafting && <Button size="sm" variant="outline" loading={busy} onClick={() => void act(() => requestProjectAI(projectId, "chase_draft"))}>{sug ? "Draft again" : "Draft a chase"}</Button>}
          {drafting && s.job && <Button size="sm" variant="ghost" loading={busy} disabled={busy} onClick={() => void act(() => cancelAIJob(projectId, s.job!.id))}>Cancel</Button>}
        </div>
        {drafting && s.job && <AIProgress job={s.job} poll={poll} />}
        {sug && !drafting && (
          <div className="mt-2 border-t border-border pt-2">
            <p className="font-medium">{sug.payload.subject}</p>
            <p className="mt-1 whitespace-pre-line leading-relaxed">{sug.payload.body}</p>
            <div className="mt-2 flex flex-wrap gap-2">
              <Button size="sm" onClick={() => void copy()}><Copy className="h-3.5 w-3.5" /> Copy</Button>
              {mailto && <a href={mailto} onClick={() => void closeAISuggestion(projectId, sug.id, 1).catch(() => undefined)} className={buttonVariants({ size: "sm", variant: "outline" })}><Mail className="h-3.5 w-3.5" /> Open in mail</a>}
              <Button size="sm" variant="ghost" disabled={busy} onClick={() => void act(() => dismissAISuggestion(projectId, sug.id))}>Dismiss</Button>
            </div>
          </div>
        )}
      </div>}
    </section>
  )
}
