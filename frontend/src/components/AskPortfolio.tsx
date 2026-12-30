import { useState, type FormEvent } from "react"
import { Link } from "react-router-dom"
import { Sparkles } from "lucide-react"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Tag } from "@/components/ui/tag"
import { Notice } from "@/components/Notice"
import { ApiError, askPortfolio, type PortfolioAskResult } from "@/lib/api"
import { useAICaps } from "@/lib/useAICaps"
import { GenerativeBlocks } from "@/components/GenerativeBlocks"

// Cross-portfolio Q&A for staff on the Dashboard: grounded in live DB rows &
// aggregates across the user's visible open rollouts, citing rollout links and
// rendering schema-driven UI blocks & preview-only action cards.
export function AskPortfolio() {
  const caps = useAICaps()
  const [q, setQ] = useState("")
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [result, setResult] = useState<PortfolioAskResult | null>(null)
  if (!caps.ask_portfolio) return null

  async function submit(e: FormEvent) {
    e.preventDefault()
    const trimmed = q.trim()
    if (trimmed.length < 5 || busy) return
    setBusy(true); setError(null)
    try {
      const r = await askPortfolio(trimmed)
      setResult(r.result)
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Could not answer that question")
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className="panel mt-3 p-3" aria-label="Ask the portfolio">
      <form onSubmit={(e) => void submit(e)} className="flex flex-wrap items-center gap-2">
        <span className="flex shrink-0 items-center gap-1.5 text-[12px] font-medium text-muted-foreground">
          <Sparkles className="h-3.5 w-3.5" aria-hidden /> Ask the portfolio
        </span>
        <Input
          value={q}
          onChange={(e) => setQ(e.target.value)}
          maxLength={300}
          placeholder="e.g. Which rollouts are off track and blocked? Who has the most open risks?"
          aria-label="Question across your open rollouts"
          className="h-8 min-w-0 flex-1 text-[13px]"
          disabled={busy}
        />
        <Button type="submit" size="sm" loading={busy} disabled={q.trim().length < 5}>Ask</Button>
      </form>
      <div aria-live="polite" className="text-[13px]">
        {error && <Notice bad className="mt-2">{error}</Notice>}
        {result && (
          <div className="mt-2 rounded-lg bg-muted/50 px-3 py-2">
            <p className="leading-relaxed">{result.answer}</p>
            {result.sources.length > 0 && (
              <ul className="mt-2 flex flex-wrap gap-2 text-[12px]">
                {result.sources.map((src) => (
                  <li key={src.n}>
                    <Tag kind="source" render={<Link to={src.href} />}>
                      [{src.n}] {src.name} · {src.stage}
                    </Tag>
                  </li>
                ))}
              </ul>
            )}
            <GenerativeBlocks blocks={result.blocks} actions={result.suggested_actions} />
            {!result.found && <p className="mt-1 text-[12px] text-muted-foreground">The portfolio records do not fully answer this; nothing was guessed.</p>}
          </div>
        )}
      </div>
    </section>
  )
}
