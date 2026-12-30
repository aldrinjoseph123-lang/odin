import { useEffect, useRef, useState, type PointerEvent } from "react"
import { Segmented } from "@/components/Segmented"
import { fieldAuto } from "@/lib/ui"
import { Button } from "@/components/ui/button"
import { Eraser, Undo2 } from "lucide-react"
import type { Signature } from "@/lib/api"
import { cn } from "@/lib/utils"

// A signature: drawn with a finger, pen or mouse (stored as strokes on a
// 1000 x 300 pad, so the PDF can draw them as vectors) or typed. Typing is
// the keyboard route and is just as binding.
const W = 1000, H = 300

export function SignatureView({ sig, className }: { sig: Signature | null; className?: string }) {
  if (!sig) return null
  if (sig.kind === "typed") return <span className={cn("block truncate pr-2 text-[24px] italic leading-tight tracking-tight", className)}>{sig.text}</span>
  return (
    <svg viewBox={`0 0 ${W} ${H}`} className={cn("h-full w-full", className)} role="img" aria-label="Drawn signature">
      {sig.strokes.map((st, i) => <polyline key={i} points={st.map((p) => p.join(",")).join(" ")} fill="none" stroke="currentColor" strokeWidth={5} strokeLinecap="round" strokeLinejoin="round" />)}
    </svg>
  )
}

export function SignaturePad({ value, onChange, typedDefault }: { value: Signature | null; onChange: (s: Signature | null) => void; typedDefault: string }) {
  const [mode, setMode] = useState<"draw" | "type">(value?.kind === "typed" ? "type" : "draw")
  const [drawn, setDrawn] = useState<number[][][]>(value?.kind === "drawn" ? value.strokes : [])
  const [typed, setTyped] = useState<string>(value?.kind === "typed" ? value.text : typedDefault)
  const strokes = value?.kind === "drawn" ? value.strokes : drawn
  const strokesRef = useRef(strokes)
  useEffect(() => {
    if (value?.kind === "drawn") { strokesRef.current = value.strokes; setDrawn(value.strokes) }
    else if (value?.kind === "typed") setTyped(value.text)
    else if (mode === "draw") { strokesRef.current = []; setDrawn([]) }
  }, [value, mode])
  const drawing = useRef(false)
  const svg = useRef<SVGSVGElement>(null)
  const point = (e: PointerEvent) => {
    const r = svg.current!.getBoundingClientRect()
    return [Math.round(((e.clientX - r.left) / r.width) * W), Math.round(((e.clientY - r.top) / r.height) * H)]
  }
  const down = (e: PointerEvent<SVGSVGElement>) => {
    if (e.button !== 0) return
    e.currentTarget.setPointerCapture(e.pointerId)
    drawing.current = true
    const next = [...strokesRef.current, [point(e)]]
    strokesRef.current = next
    setDrawn(next)
    onChange({ kind: "drawn", strokes: next })
  }
  const move = (e: PointerEvent<SVGSVGElement>) => {
    if (!drawing.current || !strokesRef.current.length) return
    const cur = strokesRef.current
    const last = cur[cur.length - 1]
    const next = [...cur.slice(0, -1), [...last, point(e)]]
    strokesRef.current = next
    setDrawn(next)
    onChange({ kind: "drawn", strokes: next })
  }
  const undo = () => {
    const next = strokesRef.current.slice(0, -1)
    strokesRef.current = next
    setDrawn(next)
    onChange(next.length ? { kind: "drawn", strokes: next } : null)
  }
  const setKind = (m: "draw" | "type") => {
    setMode(m)
    if (m === "type") onChange(typed.trim() ? { kind: "typed", text: typed } : null)
    else onChange(drawn.length ? { kind: "drawn", strokes: drawn } : null)
  }
  return (
    <div>
      <div className="mb-2 flex items-center gap-2">
        <Segmented label="How to sign" value={mode} onChange={setKind} options={[{ value: "draw", label: "Draw" }, { value: "type", label: "Type" }]} />
        {mode === "draw" && strokes.length > 0 && (
          <div className="ml-auto flex items-center gap-1">
            <Button type="button" size="sm" variant="ghost" onClick={undo} className="text-muted-foreground"><Undo2 className="h-3.5 w-3.5" /> Undo</Button>
            <Button type="button" size="sm" variant="ghost" onClick={() => { strokesRef.current = []; setDrawn([]); onChange(null) }} className="text-muted-foreground"><Eraser className="h-3.5 w-3.5" /> Clear</Button>
          </div>
        )}
      </div>
      {mode === "draw" ? (
        <svg ref={svg} viewBox={`0 0 ${W} ${H}`} onPointerDown={down} onPointerMove={move} onPointerUp={() => { drawing.current = false }} onPointerCancel={() => { drawing.current = false }}
          role="img" aria-label="Signature pad: draw your signature, or choose Type"
          className="h-32 w-full cursor-crosshair touch-none rounded-lg border border-dashed border-input bg-card text-foreground">
          <line x1={40} x2={W - 40} y1={H - 60} y2={H - 60} stroke="var(--border)" strokeWidth={2} />
          {strokes.map((st, i) => <polyline key={i} points={st.map((p) => p.join(",")).join(" ")} fill="none" stroke="currentColor" strokeWidth={5} strokeLinecap="round" strokeLinejoin="round" />)}
          {strokes.length === 0 && <text x={W / 2} y={H / 2} textAnchor="middle" fontSize={34} fill="var(--muted-foreground)">Sign here</text>}
        </svg>
      ) : (
        <div className="grid grid-cols-1 gap-2">
          <input aria-label="Typed signature" maxLength={80} value={value?.kind === "typed" ? value.text : ""} onChange={(e) => onChange(e.target.value ? { kind: "typed", text: e.target.value } : null)}
            className={cn(fieldAuto, "h-9 text-[14px]")} />
          <div className="flex h-20 items-center rounded-lg border border-dashed border-input bg-card px-4"><SignatureView sig={value} /></div>
        </div>
      )}
    </div>
  )
}
