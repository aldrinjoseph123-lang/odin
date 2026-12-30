import { useEffect, useState } from "react"
import { aiCapabilities, type AICapabilities } from "@/lib/api"

const OFF: AICapabilities = {
  po_extract: false,
  doc_review_check: false,
  rule_draft: false,
  ask_portfolio: false,
  handover_brief: false,
  widget_draft: false,
}

let cached: { at: number; value: AICapabilities } | null = null
const TTL_MS = 30_000

// Lightweight check for which optional AI helpers are enabled & validated right
// now. Silently defaults to all-off if unreachable or in isolated unit tests.
export function useAICaps(): AICapabilities {
  const [caps, setCaps] = useState<AICapabilities>(() => (cached && Date.now() - cached.at < TTL_MS ? cached.value : OFF))
  useEffect(() => {
    let alive = true
    if (cached && Date.now() - cached.at < TTL_MS) return
    aiCapabilities()
      .then((value) => {
        cached = { at: Date.now(), value }
        if (alive) setCaps(value)
      })
      .catch(() => {
        if (alive) setCaps(OFF)
      })
    return () => { alive = false }
  }, [])
  return caps
}
