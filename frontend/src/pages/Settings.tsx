import { useEffect, useId, useRef, useState, type FormEvent } from "react"
import { PageHeader } from "@/components/PageHeader"
import { EmptyState } from "@/components/EmptyState"
import { toast } from "@/lib/toast"
import { Panel } from "@/components/PanelTitle"
import { fieldAuto, danger, fieldArea, th, td } from "@/lib/ui"
import { askConfirm } from "@/lib/confirm"
import { Link, Navigate, useLocation, useParams } from "react-router-dom"
import { Trash2 } from "lucide-react"
import { Button, buttonVariants } from "@/components/ui/button"
import { Switch } from "@/components/ui/switch"
import { Input } from "@/components/ui/input"
import { Field } from "@/components/ui/field"
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover"
import { StageListEditor, stageRowsKey } from "@/components/StageListEditor"
import { ApiError, postForm, settingsData, type FormReply, type BackupRun, type BackupsView, type Policy, type SettingsData, type User } from "@/lib/api"
import { Ago } from "@/components/Ago"
import { fmtDateY } from "@/lib/format"
import { copyWithToast } from "@/lib/copy"
import { Notice } from "@/components/Notice"
import { cn } from "@/lib/utils"
import { useAppearance } from "@/lib/theme"
import { DocTemplates } from "@/components/DocTemplates"
import { AISettings } from "@/components/AISettings"
import { SlaCheck } from "@/components/SlaCheck"
import { OutboxPanel } from "@/components/OutboxPanel"
import { FieldsEditor } from "@/components/FieldsEditor"
import { IntakeSettings } from "@/components/IntakeSettings"
import { useUnsavedGuard } from "@/lib/useUnsavedGuard"
import { useLoad } from "@/lib/useLoad"
import { PageSkeleton, LoadError } from "@/components/PageSkeleton"

type Send = (path: string, fields?: Record<string, string>, confirmText?: string) => Promise<FormReply | null>


// Settings → one area per address (/settings/<section>); the side menu is
// SettingsLayout. Each area draws only its own panels and loads without
// asking Microsoft for anything unless it is Integrations.
const TITLES: Record<string, { title: string; lede: string }> = {
  general: { title: "General", lede: "How the workspace reads for everyone." },
  security: { title: "Sign-in & security", lede: "Sessions, passwords, uploads and outside access." },
  people: { title: "Sign-up & activity", lede: "Sign-up links, and whether Odin records each person's active time." },
  workflow: { title: "Rollouts & workflow", lede: "What new rollouts start with, their stages and the alerts they raise." },
  notifications: { title: "Notifications", lede: "Which channels carry rollout events; each person tunes their own email." },
  integrations: { title: "Integrations", lede: "Microsoft 365 mail, Teams, OneDrive and the CRM intake." },
  ai: { title: "AI", lede: "The AI server, its health, and which features pass on today's model." },
  reports: { title: "Reports", lede: "The weekly portfolio report: who gets it, when, and what rides along." },
  documents: { title: "Documents", lede: "Brand, sections and wording for reports and the sign-off." },
  api: { title: "API tokens", lede: "Read-only access for scripts: rollouts, stages, tasks and saved reports." },
  audit: { title: "Retention", lede: "How long the audit trail, notifications and activity are kept." },
  map: { title: "System map & changes", lede: "How this version of Odin works, what changed, and the known gaps." },
  backups: { title: "Backups", lede: "Scheduled, restore-tested copies of the database, documents and pictures." },
}

export default function Settings(_props: { user: User }) {
  const section = useParams().section ?? ""
  return <SettingsSection key={section} section={section} />
}

function SettingsSection({ section }: { section: string }) {
  const [busy, setBusy] = useState(false)
  const [teamId, setTeamId] = useState("")
  const valid = !!TITLES[section]
  // latest-wins loading via useLoad prevents stale responses on fast team switches (Q4);
  // key={section} above ensures a section switch never holds the previous section's data
  const { data, error, reload: load } = useLoad<SettingsData | null>(
    `settings:${section}:${teamId}`,
    () => (valid ? settingsData(section, section === "integrations" ? teamId : "") : Promise.resolve(null)),
    { keep: true },
  )
  useEffect(() => {
    if (TITLES[section]) document.title = `${TITLES[section].title} · Settings · Odin`
  }, [section])
  // a link from the palette or the menu filter (#pol-<key>) scrolls to that setting and marks it for a moment (advice B7)
  const { hash } = useLocation()
  const marked = useRef("")
  useEffect(() => {
    const row = data && hash.startsWith("#pol-") && marked.current !== hash ? document.getElementById(`row-${hash.slice(5)}`) : null
    if (!row) return
    marked.current = hash   // once per link: a save that reloads the page does not mark it again
    row.scrollIntoView({ block: "center" })
    row.classList.add("rounded-lg", "bg-accent", "ring-8", "ring-accent")
    const clear = () => row.classList.remove("rounded-lg", "bg-accent", "ring-8", "ring-accent")
    const t = setTimeout(clear, 2500)
    return () => { clearTimeout(t); clear() }
  }, [data, hash])

  const send: Send = async (path, fields = {}, confirmText) => {
    if (busy) return null   // buttons stay focusable while a save runs (review P2-41), so a click lands here
    if (confirmText && !(await askConfirm(confirmText))) return null
    setBusy(true)
    try {
      const r = await postForm(path, fields)
      { const said = r.messages.join(" "); if (said) toast(said) }
      await load()
      return r
    } catch (e) { toast(e instanceof ApiError ? e.message : "That did not save", { tone: "bad" }); return null } finally { setBusy(false) }
  }

  if (!TITLES[section]) return <Navigate to="/settings/general" replace />
  if (error) return <LoadError message={error.message} />
  if (!data) return <PageSkeleton />
  // the tests that send through Microsoft 365 wait for it, and say why
  const notConnected = data.m365.connected ? undefined : "Connect Microsoft 365 under Integrations first."
  // one small titled card per topic, each with its own Save (9 Oct 2026, the user's call)
  const policyForm = (area: Policy["area"]) => {
    const mine = data.policies.filter((p) => p.area === area)
    const groups = [...new Set(mine.map((p) => p.group))]
    return (
      <div className="gap-4 lg:columns-2 [&>*]:mb-4 [&>*]:min-w-0 [&>*]:break-inside-avoid [&>*:last-child]:mb-0">
        {groups.map((g) => {
          const ps = mine.filter((p) => p.group === g)
          return <PolicyForm key={`${g}:${JSON.stringify(ps.map((p) => [p.value, p.saved]))}`} title={g} hint={GROUP_HINTS[g]}
            area={area} policies={ps} templates={data.templates} busy={busy} send={send} />
        })}
      </div>
    )
  }

  return (
    <div className="px-5 pb-6 pt-4">
      <PageHeader title={TITLES[section].title} lede={TITLES[section].lede} />

      {/* min-w-0 on every grid item: a wide table scrolls inside its panel
          instead of stretching the page on a phone */}
      <div className={cn("mt-4 grid gap-4 [&>*]:min-w-0", section !== "map" && "max-w-7xl")}>
        {section === "general" && policyForm("general")}
        {section === "people" && policyForm("people")}
        {section === "security" && (
          <>
            <Sso key={JSON.stringify(data.sso)} sso={data.sso} busy={busy} send={send} />
            {policyForm("security")}
          </>
        )}
        {section === "workflow" && (
          <>
            {policyForm("workflow")}
            <FieldsEditor />
            <Panel title="Stage templates" hint="a new rollout copies one, then owns its list" id="templates">
              <div className="grid grid-cols-1 gap-5">
                {data.templates.map((t) => <Template key={`${t.id}:${t.name}`} t={t} onlyOne={data.templates.length <= 1} busy={busy} send={send} categories={data.doc_categories.map((c) => c.name)} />)}
              </div>
              <AddForm placeholder="New template name (e.g. EDR rollout)" label="New template name" button="Add template" busy={busy} onSubmit={(name) => send("/settings/templates/add", { name })} />
              <p className="mt-2 text-[12px] text-muted-foreground">A new template starts as a copy of the first one. The last stage in any list is the closed stage for rollouts using it.</p>
              <SlaCheck templates={data.templates} busy={busy} send={send} />
            </Panel>
            <Panel title="Document categories" hint="untick to keep a kind from partners and customers">
              <ul className="grid grid-cols-1 gap-2 text-[13px]">
                {data.doc_categories.map((c) => (
                  <li key={c.id} className="flex items-center gap-2">
                    <span className="flex-1">{c.name}</span>
                    <label className="flex items-center gap-2 text-[12px] text-muted-foreground" title="Partners and customers on the rollout can see and download these">
                      <Switch size="sm" checked={c.partners} aria-disabled={busy || undefined} onCheckedChange={(on) => send(`/settings/doc-categories/${c.id}/partners`, on ? { partners: "on" } : {})}
                        aria-label={`Partners see ${c.name}`} />partners</label>
                    <button type="button" aria-disabled={busy || undefined} onClick={() => send(`/settings/doc-categories/${c.id}/delete`, {}, `Delete category ${c.name}?`)} aria-label={`Delete ${c.name}`} className="inline-flex h-7 w-7 items-center justify-center rounded-md text-muted-foreground hover:bg-muted hover:text-destructive aria-disabled:opacity-40"><Trash2 className="h-3.5 w-3.5" /></button>
                  </li>
                ))}
              </ul>
              <AddForm placeholder="New category name" label="New document category name" button="Add category" busy={busy} onSubmit={(name) => send("/settings/doc-categories/add", { name })} />
            </Panel>
            <AlertTypes key={JSON.stringify(data.alerts)} data={data} busy={busy} send={send} />
          </>
        )}
        {section === "notifications" && policyForm("notifications")}
        {section === "notifications" && (
          <div className="flex flex-wrap gap-2">
            <TestButton path="/settings/notifications/test-resend" label="Send me a test sign-in email (Resend)" busy={busy} blocked={data.policies.find((p) => p.key === "resend_api_key")?.saved ? undefined : "Save a Resend API key above first."} />
            <TestButton path="/settings/notifications/test-webhook" label="Send a test to the Teams webhook" busy={busy} blocked={data.policies.find((p) => p.key === "teams_webhook_url")?.saved ? undefined : "Save a webhook address above first."} />
          </div>
        )}
        {section === "notifications" && (
          <div className="flex flex-wrap gap-2">
            {!data.m365.connected && <p className="basis-full text-[13px] text-warn" role="note">Microsoft 365 is not connected (Settings › Integrations), so email and Teams messages cannot be delivered. The bell and the Teams webhook still work.</p>}
            <TestButton path="/settings/integrations/test-email" label="Send test email" busy={busy} blocked={notConnected} />
            <TestButton path="/settings/integrations/test-teams" label="Send test Teams message" busy={busy} blocked={notConnected} />
          </div>
        )}
        {section === "notifications" && <OutboxPanel />}
        {section === "integrations" && (
          <>
            <Microsoft key={`${data.m365.azure_app.client_id ?? ""}|${data.m365.azure_app.tenant_id ?? ""}|${data.m365.oauth_client_configured}`} data={data} busy={busy} send={send} teamId={teamId} onTeam={setTeamId} />
            <Panel title="Odin PMS in Teams" hint="each notification as a card in the person's own chat with Odin">
              <ol className="grid max-w-prose list-decimal gap-1 pl-5 text-[13px]">
                <li>In the Azure portal, create an <b>Azure Bot</b> (single tenant) that uses this app registration, set its messaging endpoint to <code className="font-mono text-[12px]">{"{public address}"}/api/teams/messages</code> and turn on its Microsoft Teams channel.</li>
                <li>Download the app package below and upload it in the Teams admin centre (Manage apps › Upload new app).</li>
                <li>Install it for everyone with a setup policy (Teams apps › Setup policies › Installed apps), then switch on <b>Teams messages to each person</b> under Settings › Notifications.</li>
                <li>Connected Microsoft 365 before 13 Oct 2026? Disconnect and Connect again above, so Odin may look people up (User.ReadBasic.All).</li>
              </ol>
              <div className="mt-3 flex flex-wrap gap-2">
                <a href="/settings/teams-app.zip" className={buttonVariants({ size: "sm", variant: "outline" })}>Download the Odin PMS app package</a>
                <TestButton path="/settings/integrations/test-teams" label="Send me a test in Teams" busy={busy} blocked={notConnected} />
              </div>
            </Panel>
            {policyForm("integrations")}
            <IntakeSettings />
          </>
        )}
        {section === "ai" && (
          <AISettings key={JSON.stringify(data.policies.filter((p) => p.area === "ai").map((p) => p.value))}
            policies={data.policies.filter((p) => p.area === "ai")} busy={busy} send={send}
            schedule={policyForm("ai_schedule")} />
        )}
        {section === "documents" && <DocTemplates />}
        {section === "reports" && (
          <>
            {!data.public_url_set && <p className="rounded-md bg-warn-soft px-3 py-2 text-[13px] text-warn">Set the public web address under General, so the links in scheduled mail point at Odin and not at the server's own name.</p>}
            {policyForm("reports")}
            <div><TestButton path="/settings/reports/send-test" label="Send this week's report to me now" busy={busy} blocked={notConnected} /></div>
          </>
        )}
        {section === "api" && <ApiTokens tokens={data.api_tokens} busy={busy} send={send} />}
        {section === "map" && <SystemMap />}
        {section === "audit" && (
          <>
            {policyForm("audit")}
            <Panel title="Archives" hint="audit rows written nightly before they are removed, and the signed record of deleted rollouts; included in every backup">
              {data.audit_archives.length === 0 ? <EmptyState>Nothing archived yet: no audit row is older than the retention period and no signed-off rollout was deleted.</EmptyState> : (
                <ul className="grid grid-cols-1 gap-1 text-[13px]">{data.audit_archives.map((a) => <li key={a.name} className="flex justify-between gap-3"><span className="min-w-0 truncate font-mono text-[12px]" title={a.kind}>{a.name}</span><span className="shrink-0 text-muted-foreground">{a.kind} · {bytes(a.size)}</span></li>)}</ul>
              )}
              <p className="mt-3 text-[12px] text-muted-foreground">The full trail is on the <Link to="/audit-logs" className="text-primary-text hover:underline">Audit log</Link> page, with a CSV export.</p>
            </Panel>
          </>
        )}
        {section === "backups" && data.backups && (
          <>
            <Scheduler view={data.backups} busy={busy} send={send} shareSet={!!data.policies.find((p) => p.key === "share_path")?.value} />
            {policyForm("backups")}
            <BackupHistory runs={data.backups.runs} />
          </>
        )}
      </div>
    </div>
  )
}

// One admin policy area, drawn from the server's own list (policies.py), so a
// limit or a choice is defined once. Numbers carry their range; ticks post "on".
// a card's subtitle, where the title alone leaves a question
const GROUP_HINTS: Record<string, string> = {
  "Sessions": "applies at everyone's next request", "Sign-up links": "links are made and revoked on the Users page",
  "Where copies go": "a local copy is always kept on the server", "Watching the server": "applies from the next heartbeat",
  "Plan health": "on track, at risk or off track on every rollout",
}
// the longer explanation of a setting, one tap away
function WhatIsThis({ label, text }: { label: string; text: string }) {
  return (
    <Popover>
      <PopoverTrigger render={<button type="button" />} aria-label={`What is this? ${label}`} className="ml-1 rounded-sm font-medium text-primary-text hover:underline">What is this?</PopoverTrigger>
      <PopoverContent align="start" className="w-80 text-[13px] leading-relaxed wrap-anywhere">{text}</PopoverContent>
    </Popover>
  )
}
const DATE_EXAMPLES: Record<string, string> = { "d MMM yyyy": "27 Sep", "yyyy-MM-dd": "2026-09-27", "dd/MM/yyyy": "27/09/2026", "MM/dd/yyyy": "09/27/2026" }
const cap = (s: string) => s.charAt(0).toUpperCase() + s.slice(1)
// The system map is a self-contained page shipped with each release; the
// change log opens first. It follows the app's light or dark theme.
function SystemMap() {
  const { theme } = useAppearance()
  const dark = theme === "dark" || (theme === "system" && typeof window !== "undefined" && window.matchMedia("(prefers-color-scheme: dark)").matches)
  return (
    <iframe title="Odin System Map" src={`/settings/map/page?embed=1&tab=changes&theme=${dark ? "dark" : "light"}`}
      className="h-[calc(100dvh-200px)] min-h-[640px] w-full rounded-xl border border-border bg-background" />
  )
}

const normPolicy = (p: Policy, val: Policy["value"]) => {
  if (p.kind === "domains" || p.kind === "emails") {
    const raw = Array.isArray(val) ? val.join(",") : String(val ?? "")
    return raw.split(",").map((s) => s.trim()).filter(Boolean).join(",")
  }
  if (p.kind === "multi") {
    return [...(Array.isArray(val) ? val : [])].sort().join(",")
  }
  return JSON.stringify(val)
}

function PolicyForm({ area, title, hint, policies, templates, busy, send }: {
  area: Policy["area"]; title: string; hint?: string; policies: Policy[]; templates: SettingsData["templates"]; busy: boolean; send: Send
}) {
  const [v, setV] = useState<Record<string, Policy["value"]>>(() => Object.fromEntries(policies.map((p) => [p.key, p.value])))
  const dirty = policies.some((p) => normPolicy(p, p.value) !== normPolicy(p, v[p.key]))
  useUnsavedGuard(dirty)   // the settings menu is a link: leaving the section asks (review P2-30)
  function submit(e: FormEvent) {
    e.preventDefault()
    const fields: Record<string, string> = {}
    for (const p of policies) {
      const x = v[p.key]
      if (p.kind === "bool") fields[p.key] = x ? "on" : "0"   // explicit: an absent tick would read as off
      else fields[p.key] = Array.isArray(x) ? x.join(",") : String(x)
    }
    void send(`/settings/policies/${area}`, fields)
  }
  const optionLabel = (p: Policy, c: string) =>
    p.key === "default_template" ? templates.find((t) => String(t.id) === c)?.name ?? c
      : p.key === "date_format" ? DATE_EXAMPLES[c] ?? c
        : p.key === "default_theme" ? (c === "system" ? "Follow the device" : cap(c)) : p.key === "default_accent" ? cap(c)
          : p.key === "mfa_required" ? ({ off: "Optional (each person decides)", admins: "Required for admins", everyone: "Required for everyone" }[c] ?? c)
            : p.key === "gate_override" ? ({ admin: "Admins only", admin_and_pm: "Admins and the project manager" }[c] ?? c) : c
  return (
    <Panel title={title} hint={hint}>
      <form onSubmit={submit} className="grid grid-cols-1 gap-4">
        <div className="grid grid-cols-1 gap-4">
          {policies.map((p) => {
            const hasHint = Boolean(p.hint || p.help)
            const hintId = hasHint ? `hint-${p.key}` : undefined
            return (
            <div key={p.key} id={`row-${p.key}`} className="grid min-w-0 content-start gap-1">
              {p.kind === "bool" ? (
                <div className="flex items-start gap-2 text-[13px] font-medium">
                  <Switch id={`pol-${p.key}`} checked={!!v[p.key]} aria-describedby={hintId} onCheckedChange={(c) => setV({ ...v, [p.key]: c })} className="mt-0.5" />
                  <label htmlFor={`pol-${p.key}`}>{p.label}</label>
                </div>
              ) : p.kind === "multi" ? null : (
                <label htmlFor={`pol-${p.key}`} className="text-[13px] font-medium">{p.label}</label>
              )}
              {p.kind === "int" && (
                <Input id={`pol-${p.key}`} aria-describedby={hintId} type="number" min={p.min} max={p.max} required value={String(v[p.key])} onChange={(e) => setV({ ...v, [p.key]: e.target.value === "" ? "" : Number(e.target.value) })} className="h-8 w-28 text-[13px]" />
              )}
              {p.kind === "time" && (
                <Input id={`pol-${p.key}`} aria-describedby={hintId} type="time" required value={String(v[p.key])} onChange={(e) => setV({ ...v, [p.key]: e.target.value })} className="h-8 w-32 text-[13px]" />
              )}
              {(p.kind === "url" || p.kind === "domains" || p.kind === "emails") && (
                <Input id={`pol-${p.key}`} aria-describedby={hintId} type={p.kind === "url" ? "url" : "text"} maxLength={p.max} placeholder={p.saved ? "Saved and hidden: paste a new one to replace it" : p.key === "sharepoint_site" ? "https://contoso.sharepoint.com/sites/IT" : p.key === "teams_webhook_url" ? "https://…logic.azure.com/workflows/…" : p.kind === "url" ? "https://odin.example.com" : p.kind === "emails" ? "ceo@company.com, delivery@company.com" : "partner.com, vendor.ae"}
                  value={Array.isArray(v[p.key]) ? (v[p.key] as string[]).join(", ") : String(v[p.key] ?? "")} onChange={(e) => setV({ ...v, [p.key]: e.target.value })} className="h-8 max-w-md text-[13px]" />
              )}
              {p.secret && p.saved && (
                <Button type="button" size="sm" variant="ghost" className={cn("self-start", danger)} loading={busy} aria-label={`Remove the saved ${p.label}`}
                  onClick={() => void send(`/settings/policies/${area}`, { [p.key]: "", clear: p.key }, `Remove the saved ${p.label}? Odin stops using it.`)}>Remove</Button>
              )}
              {p.kind === "text" && !p.multiline && (
                <Input id={`pol-${p.key}`} aria-describedby={hintId} required={!p.secret} maxLength={p.max} value={String(v[p.key])} onChange={(e) => setV({ ...v, [p.key]: e.target.value })} className="h-8 max-w-sm text-[13px]"
                  {...(p.secret ? { type: "password", autoComplete: "off", placeholder: p.saved ? "Saved and hidden: paste a new one to replace it" : "Paste the key" } : {})} />
              )}
              {p.kind === "text" && p.multiline && (
                <textarea id={`pol-${p.key}`} aria-describedby={hintId} rows={4} maxLength={p.max} value={String(v[p.key] ?? "")} onChange={(e) => setV({ ...v, [p.key]: e.target.value })}
                  className={cn(fieldArea, "max-w-2xl")} />
              )}
              {p.kind === "dates" && (
                <textarea id={`pol-${p.key}`} aria-describedby={hintId} rows={5} maxLength={p.max} value={String(v[p.key] ?? "")} onChange={(e) => setV({ ...v, [p.key]: e.target.value })} spellCheck={false}
                  placeholder={"2026-12-02 National Day\n2027-03-20 to 2027-03-22 Eid al-Fitr"} className={cn(fieldArea, "max-w-2xl")} />
              )}
              {p.kind === "choice" && (
                <select id={`pol-${p.key}`} aria-describedby={hintId} value={String(v[p.key])} onChange={(e) => setV({ ...v, [p.key]: e.target.value })} className={cn(fieldAuto, "max-w-sm")}>
                  {p.key === "default_template" && <option value="">First template ({templates[0]?.name ?? "none"})</option>}
                  {(p.choices ?? []).map((c) => <option key={c} value={c}>{optionLabel(p, c)}</option>)}
                </select>
              )}
              {p.kind === "multi" && (
                <fieldset className="flex flex-wrap gap-2" aria-describedby={hintId}>
                  <legend className="mb-1 text-[13px] font-medium">{p.label}</legend>
                  {(p.choices ?? []).map((c) => {
                    const list = (v[p.key] as string[]) ?? []
                    const on = list.includes(c)
                    return (
                      <label key={c} className={cn("flex cursor-pointer items-center gap-2 rounded-md border px-2 py-1 text-[13px] has-focus-visible:ring-[3px] has-focus-visible:ring-ring/50",
                        on ? "border-primary bg-accent text-accent-foreground" : "border-border text-nav-fg hover:bg-muted")}>
                        <input type="checkbox" className="sr-only" checked={on} onChange={() => setV({ ...v, [p.key]: on ? list.filter((x) => x !== c) : [...list, c] })} />{c}
                      </label>
                    )
                  })}
                </fieldset>
              )}
              {hasHint && (
                <p id={hintId} className="text-[12px] text-muted-foreground wrap-anywhere">
                  {p.hint ?? p.help}{p.kind === "int" && p.min != null ? ` ${p.min}–${p.max}.` : ""}
                  {p.hint && p.help && <WhatIsThis label={p.label} text={p.help} />}
                </p>
              )}
            </div>
            )
          })}
        </div>
        <div><Button type="submit" size="sm" loading={busy} disabled={!dirty}>Save</Button></div>
      </form>
    </Panel>
  )
}

// Read-only API tokens: shown once when made (in a box that stays until dismissed), then
// only their name, age, last use and expiry; revoking is immediate.
function ApiTokens({ tokens, busy, send }: { tokens: SettingsData["api_tokens"]; busy: boolean; send: Send }) {
  const [name, setName] = useState("")
  const [days, setDays] = useState("90")
  // the new token stays on screen until dismissed: the server keeps only its hash (review P1-2)
  const [made, setMade] = useState<string | null>(null)
  const [copied, setCopied] = useState(false)
  const now = new Date().toISOString()
  return (
    <>
      <Panel title="New token">
        <form onSubmit={(e) => { e.preventDefault(); void send("/settings/api-tokens", { name, days }).then((r) => { if (r) { setName(""); setMade(r.token ?? null); setCopied(false) } }) }} className="flex flex-wrap items-end gap-2">
          <Field label="What uses it"><Input value={name} onChange={(e) => setName(e.target.value)} placeholder="e.g. Power BI refresh" maxLength={80} required className="h-8 w-64 text-[13px]" /></Field>
          <Field label="Valid for">
            <select value={days} onChange={(e) => setDays(e.target.value)} className={fieldAuto}><option value="30">30 days</option><option value="90">90 days</option><option value="365">1 year</option></select>
          </Field>
          <Button type="submit" size="sm" loading={busy} disabled={!name.trim()}>Create token</Button>
        </form>
        {made && (
          <div role="status" className="mt-3 grid grid-cols-1 gap-2 rounded-lg bg-muted/60 p-3">
            <input id="new-api-token" readOnly value={made} aria-label="New API token" onFocus={(e) => e.currentTarget.select()} className={cn(fieldAuto, "w-full font-mono text-[12px]")} />
            <div className="flex flex-wrap items-center gap-2">
              <Button size="sm" variant="outline" onClick={() => void copyWithToast(made, "token").then((ok) => { setCopied(ok); if (!ok) document.getElementById("new-api-token")?.focus() })}>{copied ? "Copied" : "Copy the token"}</Button>
              <Button size="sm" variant="ghost" onClick={() => setMade(null)}>I have saved it</Button>
              <span className="text-[12px] text-muted-foreground">Shown once: Odin keeps only a fingerprint of it.</span>
            </div>
          </div>
        )}
        <p className="mt-3 text-[12px] text-muted-foreground">
          Send it as <code className="font-mono">Authorization: Bearer &lt;token&gt;</code> to <code className="font-mono">/api/v1/projects</code>, <code className="font-mono">/api/v1/projects/&lt;id&gt;</code> and <code className="font-mono">/api/v1/projects/&lt;id&gt;/report</code>. It can read every rollout and change nothing; the fields and errors are listed in <code className="font-mono">docs/API_V1.md</code> in Odin's source. Behind Cloudflare Access, /api/v1 needs its own Access policy (a service token).
        </p>
      </Panel>
      <Panel title="Tokens">
        {tokens.length === 0 ? <EmptyState>No tokens yet.</EmptyState> : (
          <div className="overflow-x-auto"><table className="w-full text-[13px]">
            <thead><tr>{["Name", "Made", "Last used", "Expires", ""].map((h) => <th key={h} className={th}>{h}</th>)}</tr></thead>
            <tbody>
              {tokens.map((t) => {
                const dead = !!t.revoked_at || t.expires_at < now
                return (
                  <tr key={t.id} className={cn("border-t border-border", dead && "text-muted-foreground")}>
                    <td className={cn(td, "font-medium")}>{t.name}</td>
                    <td className={cn(td, "whitespace-nowrap")}><Ago iso={t.created_at} /> · {t.created_by}</td>
                    <td className={cn(td, "whitespace-nowrap")}>{t.last_used_at ? <Ago iso={t.last_used_at} /> : "never"}</td>
                    <td className={cn(td, "whitespace-nowrap")}>{t.revoked_at ? "revoked" : t.expires_at < now ? "expired" : fmtDateY(t.expires_at)}</td>
                    <td className={cn(td, "text-right")}>{!dead && <Button size="sm" variant="ghost" className={danger} disabled={busy} onClick={() => send(`/settings/api-tokens/${t.id}/revoke`, {}, `Revoke ${t.name}? Anything using it stops working now.`)}>Revoke</Button>}</td>
                  </tr>
                )
              })}
            </tbody>
          </table></div>
        )}
      </Panel>
    </>
  )
}

// Whether the schedule is really being kept: the scheduler process leaves a
// heartbeat every minute; without it, nothing runs on its own.
function Scheduler({ view, busy, send, shareSet }: { view: BackupsView; busy: boolean; send: Send; shareSet: boolean }) {
  return (
    <Panel title="Status">
      {view.scheduler_alive
        ? <p className="text-[13px]">The scheduler is running. Next backup: <span className="font-medium">{view.next_run ?? "no day selected"}</span>.</p>
        : <p className="rounded-md bg-warn-soft px-3 py-2 text-[13px] text-warn">
            {view.scheduler_seen ? <>The scheduler was last seen <Ago iso={view.scheduler_seen} />.</> : "The scheduler has never run."} Backups and the daily digest only happen on their own while it runs:
            start the <code className="font-mono text-[12px]">scheduler</code> service (docker compose up -d), or have cron run <code className="font-mono text-[12px]">python scheduler.py --once</code> every few minutes.
          </p>}
      <div className="mt-3 flex flex-wrap gap-2">
        <Button size="sm" variant="outline" disabled={busy} onClick={() => send("/settings/integrations/backup-now")}>Back up now</Button>
        <TestButton path="/settings/backups/test-share" label="Test the network share" busy={busy} blocked={shareSet ? undefined : "Set the share folder path and save first."} />
      </div>
    </Panel>
  )
}

const bytes = (n: number | null) => (n == null ? "—" : n > 1048576 ? `${(n / 1048576).toFixed(1)} MB` : `${Math.max(1, Math.round(n / 1024))} KB`)
function BackupHistory({ runs }: { runs: BackupRun[] }) {
  return (
    <Panel title="History" hint="the last 20 runs">
      {runs.length === 0 ? <EmptyState>No backups yet. Back up now to make the first one.</EmptyState> : (
        <div className="overflow-x-auto"><table className="w-full text-[13px]">
          <thead><tr>{["When", "Result", "Restore test", "Copies", "Size"].map((h) => <th key={h} className={th}>{h}</th>)}</tr></thead>
          <tbody>
            {runs.map((r) => (
              <tr key={r.id} className="border-t border-border [&>td]:align-top">
                <td className={cn(td, "whitespace-nowrap")}><Ago iso={r.started_at} /><span className="block text-[12px] text-muted-foreground">{r.trigger}{r.actor ? ` · ${r.actor}` : ""}</span></td>
                <td className={td}>{r.ok ? <span className="text-ok">Done</span> : <span className="font-medium text-destructive">Problem</span>}</td>
                <td className={td}>{r.restore_ok == null ? <span className="text-muted-foreground">off</span> : r.restore_ok ? <span className="text-ok">Passed</span> : <span className="font-medium text-destructive">Failed</span>}
                  {r.restore_detail && <span className="block text-[12px] text-muted-foreground">{r.restore_detail}</span>}</td>
                <td className={td}>{r.destinations}</td>
                <td className={cn(td, "whitespace-nowrap text-muted-foreground")}>{bytes(r.size_bytes)}</td>
              </tr>
            ))}
          </tbody>
        </table></div>
      )}
    </Panel>
  )
}

// Microsoft sign-in for staff: its own app registration (not the mail one),
// and the switch that hides the password form. The server refuses to require
// Microsoft until at least one admin keeps a password.
function Sso({ sso, busy, send }: { sso: SettingsData["sso"]; busy: boolean; send: Send }) {
  const [f, setF] = useState({ client_id: sso.client_id ?? "", tenant_id: sso.tenant_id ?? "", client_secret: "" })
  const [enforced, setEnforced] = useState(sso.enforced)
  const ssoDirty = f.client_id !== (sso.client_id ?? "") || f.tenant_id !== (sso.tenant_id ?? "") || f.client_secret !== "" || enforced !== sso.enforced
  useUnsavedGuard(ssoDirty)
  const status = !sso.configured ? "Not set up: staff sign in with a password." : sso.enforced ? "Required: staff sign in with Microsoft only." : "Set up: staff can use Microsoft or a password."
  return (
    <Panel title="Microsoft sign-in" hint="staff; partners keep their email link">
      <form onSubmit={(e) => { e.preventDefault(); void send("/settings/sso", { ...f, ...(enforced ? { enforced: "on" } : {}) }).then((r) => { if (r) setF({ ...f, client_secret: "" }) }) }} className="grid grid-cols-1 gap-3">
        <p className="text-[13px]">{status}</p>
        <div className="grid grid-cols-1 gap-1 text-[13px]">
          <span className="text-muted-foreground">Redirect URI to add to the app registration (Authentication › Web)</span>
          <code className="w-fit max-w-full break-all rounded-md border border-border bg-secondary px-2 py-1 font-mono text-[12px]">{sso.redirect_uri}</code>
          <span className="text-muted-foreground">In Entra ID: a separate app registration, single tenant, ID tokens only; a client secret under Certificates &amp; secrets.</span>
        </div>
        <div className="grid grid-cols-1 max-w-md gap-2">
          <Field label="Application (client) ID"><Input value={f.client_id} onChange={(e) => setF({ ...f, client_id: e.target.value })} className="h-8 font-mono text-[13px]" /></Field>
          <Field label="Directory (tenant) ID"><Input value={f.tenant_id} onChange={(e) => setF({ ...f, tenant_id: e.target.value })} className="h-8 font-mono text-[13px]" /></Field>
          <Field label="Client secret"><Input type="password" autoComplete="new-password" value={f.client_secret} onChange={(e) => setF({ ...f, client_secret: e.target.value })} placeholder={sso.has_secret ? "leave blank to keep the saved secret" : "paste the secret value"} className="h-8 text-[13px]" /></Field>
        </div>
        <div className="flex items-start gap-2 text-[13px]">
          <Switch id="sso-enforced" checked={enforced} onCheckedChange={setEnforced} disabled={!sso.configured} aria-describedby="sso-enforced-hint" className="mt-0.5" />
          <span><label htmlFor="sso-enforced">Staff must sign in with Microsoft</label> <span id="sso-enforced-hint" className="block text-[12px] text-muted-foreground">The password form disappears. Accounts ticked "Password" on the Users page ({sso.password_admins} admin{sso.password_admins === 1 ? "" : "s"} now) keep an emergency form at /login/password; each use is recorded and the admins are told.</span></span>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Button type="submit" size="sm" loading={busy} disabled={!ssoDirty}>Save</Button>
          {sso.configured && <a href="/auth/microsoft" className={buttonVariants({ size: "sm", variant: "outline" })}>Try Microsoft sign-in</a>}
          {sso.configured && <Button type="button" size="sm" variant="ghost" className={cn("ml-auto", danger)} disabled={busy}
            onClick={() => send("/settings/sso", { clear: "1" }, "Remove Microsoft sign-in? Staff go back to passwords; anyone who only ever used Microsoft will need a password reset.")}>Remove</Button>}
        </div>
      </form>
    </Panel>
  )
}

function AddForm({ placeholder, label, button, busy, onSubmit }: { placeholder: string; label: string; button: string; busy: boolean; onSubmit: (name: string) => Promise<unknown> }) {
  const [name, setName] = useState("")
  return (
    <form onSubmit={(e) => { e.preventDefault(); if (name.trim()) void onSubmit(name.trim()).then((r) => { if (r) setName("") }) }} className="mt-3 flex flex-wrap items-center gap-2 border-t border-border pt-3">
      <Input value={name} onChange={(e) => setName(e.target.value)} placeholder={placeholder} aria-label={label} maxLength={80} className="h-8 w-full text-[13px] sm:w-72" />
      <Button type="submit" size="sm" variant="outline" loading={busy} disabled={!name.trim()}>{button}</Button>
    </form>
  )
}

function Template({ t, onlyOne, busy, send, categories }: { t: SettingsData["templates"][number]; onlyOne: boolean; busy: boolean; send: Send; categories: string[] }) {
  const [name, setName] = useState(t.name)   // remounted by key when the saved name changes
  const base = `/settings/templates/${t.id}`
  const trimmed = name.trim()
  return (
    <div className="border-b border-border pb-4 last:border-0 last:pb-0">
      <div className="mb-2 flex flex-wrap items-center gap-2">
        <form onSubmit={(e) => { e.preventDefault(); if (trimmed && trimmed !== t.name) void send(`${base}/rename`, { name: trimmed }) }} className="flex min-w-0 flex-1 items-center gap-2">
          <Input value={name} onChange={(e) => setName(e.target.value)} aria-label={`Rename template ${t.name}`} maxLength={80} className="h-8 min-w-40 flex-1 text-[14px] font-semibold" />
          {trimmed && trimmed !== t.name && <Button type="submit" size="sm" variant="outline" loading={busy}>Rename</Button>}
        </form>
        <span className="whitespace-nowrap text-[12px] text-muted-foreground">{t.projects} rollout{t.projects === 1 ? "" : "s"}</span>
        <button type="button" aria-disabled={busy || onlyOne || undefined} onClick={() => { if (!onlyOne) void send(`${base}/delete`, {}, `Delete template ${t.name}? Rollouts keep their own copies.`) }} aria-label={`Delete template ${t.name}`} className="inline-flex h-7 w-7 items-center justify-center rounded-md text-muted-foreground hover:bg-muted hover:text-destructive aria-disabled:opacity-40"><Trash2 className="h-3.5 w-3.5" /></button>
      </div>
      <StageListEditor key={stageRowsKey(t.stages)} rows={t.stages} busy={busy} send={send} label={t.name} categories={categories} templateId={t.id}
        paths={{ add: `${base}/stages/add`, rename: (s) => `${base}/stages/${s}/rename`, move: (s) => `${base}/stages/${s}/move`, remove: (s) => `${base}/stages/${s}/delete`, sla: `${base}/sla`, gates: `${base}/gates` }} />
      <div className="mt-2 flex flex-wrap items-center gap-2">
        <Button size="sm" variant="outline" disabled={busy} onClick={() => send(`${base}/sla/from-measured`, {}, "Overwrite this template's SLAs with measured averages?")}>Set SLAs from measured averages</Button>
        <span className="text-[12px] text-muted-foreground">From rollouts created with this template. Applies to new rollouts; existing ones keep their own.</span>
      </div>
    </div>
  )
}

function AlertTypes({ data, busy, send }: { data: SettingsData; busy: boolean; send: Send }) {
  const [rows, setRows] = useState(data.alerts)   // remounted by key when saved values change
  const [drafts, setDrafts] = useState<Record<string, string>>({})
  function submit(e: FormEvent) {
    e.preventDefault()
    // the route reads checkboxes as "on" and thresholds by name; absent means off
    const fields: Record<string, string> = {}
    for (const a of rows) {
      if (a.threshold_days != null) fields[`threshold::${a.key}`] = String(drafts[a.key] !== undefined && drafts[a.key] !== "" ? Number(drafts[a.key]) : a.threshold_days)
      fields[`severity::${a.key}`] = a.severity
      if (a.notify_email) fields[`notify_email::${a.key}`] = "on"
      if (a.notify_teams) fields[`notify_teams::${a.key}`] = "on"
      if (a.notify_inapp) fields[`notify_inapp::${a.key}`] = "on"
    }
    void send("/settings/alerts", fields)
  }
  const set = (key: string, patch: Partial<SettingsData["alerts"][number]>) => setRows(rows.map((r) => (r.key === key ? { ...r, ...patch } : r)))
  const dirty = JSON.stringify(rows) !== JSON.stringify(data.alerts)
  return (
    <Panel title="Alert types" hint="In-app is the master switch; email and Teams (the channel post) also need their toggle under Settings › Notifications. Teams messages to each person follow the in-app column">
      <form onSubmit={submit}>
        <div className="overflow-x-auto"><table className="w-full text-[13px]">
          <thead><tr>{["Alert", "Threshold (days)", "Severity", "Email", "Teams", "In-app"].map((h) => <th key={h} className={th}>{h}</th>)}</tr></thead>
          <tbody>
            {rows.map((a) => (
              <tr key={a.key} className="border-t border-border">
                <td className={td}>{a.title}</td>
                <td className={td}>{a.threshold_days != null ? <Input type="number" min={0} required value={drafts[a.key] ?? String(a.threshold_days)} onChange={(e) => {
                  const raw = e.target.value
                  setDrafts((d) => ({ ...d, [a.key]: raw }))
                  if (raw !== "" && Number.isFinite(Number(raw))) set(a.key, { threshold_days: Number(raw) })
                }} onBlur={() => { if (drafts[a.key] === "") setDrafts((d) => { const n = { ...d }; delete n[a.key]; return n }) }} aria-label={`Threshold days for ${a.title}`} className="h-7 w-16 text-[13px]" /> : <span className="text-muted-foreground">—</span>}</td>
                <td className={td}>
                  <select value={a.severity} onChange={(e) => set(a.key, { severity: e.target.value as typeof a.severity })} aria-label={`Severity for ${a.title}`} className={cn(fieldAuto, "h-7 text-[13px]")}>
                    <option value="critical">Critical</option><option value="warning">Warning</option><option value="info">Info</option>
                  </select>
                </td>
                {(["notify_email", "notify_teams", "notify_inapp"] as const).map((k) => (
                  <td key={k} className={td}><Switch size="sm" checked={a[k]} onCheckedChange={(on) => set(a.key, { [k]: on })} aria-label={`${k.replace("notify_", "")} notification for ${a.title}`} /></td>
                ))}
              </tr>
            ))}
          </tbody>
        </table></div>
        <Button type="submit" size="sm" className="mt-3" loading={busy} disabled={!dirty || Object.values(drafts).some((v) => v === "")}>Save alert settings</Button>
      </form>
    </Panel>
  )
}

function Microsoft({ data, busy, send, teamId, onTeam }: { data: SettingsData; busy: boolean; send: Send; teamId: string; onTeam: (id: string) => void }) {
  const m = data.m365
  const initialApp = () => ({ client_id: m.azure_app.client_id ?? "", tenant_id: m.azure_app.tenant_id ?? "", client_secret: "" })
  const [editing, setEditing] = useState(!m.oauth_client_configured)
  const [app, setApp] = useState(initialApp)
  const [channelId, setChannelId] = useState(m.channel_id ?? "")   // remounted by key when the app registration changes
  return (
    <Panel title="Microsoft 365" hint="mail, Teams and OneDrive through one Azure app">
      {m.oauth_client_configured && !editing && (
        <p className="mb-2 text-[13px]">Azure app <span className="font-mono text-[13px]">{m.azure_app.client_id}</span> <span className="text-muted-foreground">({m.azure_app.source})</span>
          <button type="button" onClick={() => setEditing(true)} className="ml-2 text-[12px] text-primary-text hover:underline">Edit</button></p>
      )}
      {editing && (
        <form onSubmit={(e) => { e.preventDefault(); void send("/settings/azure-app", app).then((r) => { if (r) setApp({ ...app, client_secret: "" }) }) }} className="mb-3 grid grid-cols-1 max-w-md gap-2">
          {!m.oauth_client_configured && <p className="text-[13px] text-muted-foreground">Enter the details of the app registration made once in the Azure portal (Microsoft Entra ID › App registrations): its tenant ID, client ID and a client secret.</p>}
          <Field label="Application (client) ID"><Input value={app.client_id} onChange={(e) => setApp({ ...app, client_id: e.target.value })} required className="h-8 font-mono text-[13px]" /></Field>
          <Field label="Directory (tenant) ID"><Input value={app.tenant_id} onChange={(e) => setApp({ ...app, tenant_id: e.target.value })} required className="h-8 font-mono text-[13px]" /></Field>
          <Field label="Client secret"><Input type="password" autoComplete="new-password" value={app.client_secret} onChange={(e) => setApp({ ...app, client_secret: e.target.value })} required={!m.azure_app.has_secret} placeholder={m.azure_app.has_secret ? "leave blank to keep the saved secret" : "paste the secret value, not its ID"} className="h-8 text-[13px]" /></Field>
          <div className="flex gap-2">
            <Button type="submit" size="sm" loading={busy} disabled={!app.client_id || !app.tenant_id || (app.client_id === (m.azure_app.client_id ?? "") && app.tenant_id === (m.azure_app.tenant_id ?? "") && !app.client_secret)}>Save</Button>
            {m.oauth_client_configured && <Button type="button" size="sm" variant="ghost" onClick={() => { setApp(initialApp()); setEditing(false) }}>Cancel</Button>}
            {m.oauth_client_configured && <Button type="button" size="sm" variant="ghost" className={cn("ml-auto", danger)} disabled={busy} onClick={() => send("/settings/azure-app/clear", {}, "Clear Azure credentials and disconnect Microsoft 365?")}>Clear & disconnect</Button>}
          </div>
        </form>
      )}
      {m.oauth_client_configured && !m.connected && (
        <div className="mt-2 flex flex-wrap items-center gap-3">
          <a href="/integrations/connect" className={buttonVariants({ size: "sm" })}>Connect Microsoft 365</a>
          <span className="text-[13px] text-muted-foreground">Sign in with an admin account and grant Outlook, Teams and OneDrive access.</span>
        </div>
      )}
      {m.connected && (
        <div className="mt-2 grid grid-cols-1 gap-2 text-[13px]">
          <p>Connected as <span className="font-medium">{m.connected_email ?? "—"}</span> · Teams channel <span className="font-medium">{m.channel_id ? `${m.team_name} / ${m.channel_name}` : "not selected yet"}</span>
            <button type="button" aria-disabled={busy || undefined} onClick={() => send("/integrations/disconnect", {}, "Disconnect Microsoft 365? Notifications, mirroring and backup stop until you reconnect.")} className="ml-2 text-[12px] text-destructive hover:underline aria-disabled:opacity-40">Disconnect</button></p>
          {m.teams_error && <p className="text-[13px] text-destructive">Could not load teams: {m.teams_error}</p>}
          <div className="flex flex-wrap items-center gap-2">
            <select value={teamId} onChange={(e) => { setChannelId(""); onTeam(e.target.value) }} aria-label="Microsoft Teams team" className={fieldAuto}>
              <option value="">Choose a team…</option>{m.teams.map((t) => <option key={t.id} value={t.id}>{t.name}</option>)}
            </select>
            {teamId && (
              <>
                <select value={channelId} onChange={(e) => setChannelId(e.target.value)} aria-label="Teams channel" className={fieldAuto}>
                  <option value="">Choose a channel…</option>{m.channels.map((c) => <option key={c.id} value={c.id}>{c.name}</option>)}
                </select>
                <Button size="sm" variant="outline" disabled={busy || !channelId} onClick={() => send("/integrations/channel", { team_id: teamId, channel_id: channelId })}>Save channel</Button>
              </>
            )}
          </div>
          {/* the connection can be tried where it is made (review P3-40) */}
          <div><TestButton path="/settings/integrations/test-email" label="Send me a test email" busy={busy} /></div>
        </div>
      )}
    </Panel>
  )
}

// A test sends something and says what happened right beside its button: the
// result has to be read (a refusal names the cause), so it stays here and not
// in a toast that leaves (review P2-36).
function TestButton({ path, label, busy, blocked }: { path: string; label: string; busy: boolean; blocked?: string }) {
  const why = useId()
  const [result, setResult] = useState<{ text: string; bad?: boolean } | null>(null)
  const [running, setRunning] = useState(false)
  async function run() {
    setRunning(true); setResult(null)
    try { const r = await postForm(path); setResult({ text: r.messages.join(" ") || "Done" }) }
    catch (e) { setResult({ text: e instanceof ApiError ? e.message : "The test did not run", bad: true }) } finally { setRunning(false) }
  }
  return (
    <span className="inline-flex flex-wrap items-center gap-2">
      <Button size="sm" variant="outline" disabled={busy || !!blocked} loading={running} aria-describedby={blocked ? why : undefined} onClick={() => void run()}>{label}</Button>
      {blocked && <span id={why} className="text-[12px] text-muted-foreground">{blocked}</span>}
      {result && <Notice bad={result.bad}>{result.text}</Notice>}
    </span>
  )
}
