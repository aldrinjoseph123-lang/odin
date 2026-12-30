import { describe, expect, it } from "vitest"
import { activeProjectsView, days, fmtDate, groupBlocks, initials, lateBy, forecastTone, localDateTime, nextUp, fitStages, fmtWhen, groupRows, deltaText, monthTicks, tickAlign, timelineDomain, addMonths, laneSpans, monthGrid, setDateFormat, fillPlaceholders, localToday, workspaceToday, minutesText, shouldPing, signoffText, stageColumns, viewersText, stateText, timeAgo, toLines, dayBucket, reminderText, aiStale, actionText, aiProgress, productsFor, timelineSummary, shortDay, monthName, weekday, isDay, isMonth, sinceLine, plural, holdsGate } from "./format"

describe("initials", () => {
  it("takes the first letter of the first two words, upper-cased", () => {
    expect(initials("Ann Reyes")).toBe("AR")
    expect(initials("pm1")).toBe("P")
    expect(initials("Jane Okafor Smith")).toBe("JO")
    expect(initials(null)).toBe("?")
  })
})

describe("days", () => {
  it("rounds and marks unknown", () => {
    expect(days(8.6)).toBe("9 d")
    expect(days(0)).toBe("0 d")
    expect(days(null)).toBe("—")
  })
})

describe("fmtDate", () => {
  it("formats the date part only and dashes an empty value", () => {
    expect(fmtDate(null)).toBe("—")
    expect(fmtDate("2026-11-30T10:00:00")).toMatch(/30/)
  })
  it("keeps a plain date as it is and moves a stored UTC timestamp to the reader's day (FE15)", () => {
    setDateFormat("yyyy-MM-dd")
    expect(fmtDate("2026-10-08")).toBe("2026-10-08")
    const justAfterMidnight = new Date(2026, 9, 9, 0, 30)          // 9 Oct 00:30 local
    const stored = justAfterMidnight.toISOString().slice(0, 19)   // naive UTC, as the server keeps it
    expect(fmtDate(stored)).toBe("2026-10-09")
    expect(fmtDate(`${stored}Z`)).toBe("2026-10-09")
    setDateFormat("d MMM yyyy")
  })
})

describe("stateText", () => {
  it("says the one thing each state needs", () => {
    expect(stateText({ state: "on_track", days_in_stage: 3.2, over_by: null, target_end_date: null })).toBe("3 d")
    expect(stateText({ state: "over_sla", days_in_stage: 9, over_by: 4, target_end_date: null })).toBe("4 d over SLA")
    expect(stateText({ state: "over_sla", days_in_stage: null, over_by: null, target_end_date: null })).toBe("over SLA")   // not "0 d over SLA" (V12)
    expect(stateText({ state: "over_sla", days_in_stage: 5, over_by: 0.3, target_end_date: null })).toBe("over SLA today")   // rounds to 0: not "0 d over SLA" (sim 28 Oct)
    expect(stateText({ state: "due_soon", days_in_stage: 1, over_by: null, target_end_date: "2026-11-30" })).toMatch(/^due /)
    expect(stateText({ state: "overdue", days_in_stage: 1, over_by: null, target_end_date: "2020-01-01" })).toMatch(/^overdue \d+ d$/)
  })
})

describe("localDateTime", () => {
  it("treats a naive stored timestamp as UTC and echoes junk unchanged", () => {
    expect(localDateTime("not a date")).toBe("not a date")
    expect(localDateTime("2026-09-25T03:32:31")).toMatch(/2026/)
  })
})

describe("groupBlocks", () => {
  it("runs consecutive items into one list and keeps the rest in order", () => {
    expect(groupBlocks([["h", "Timeline"], ["li", "a"], ["li", "b"], ["p", "text"], ["li", "c"]])).toEqual([
      { kind: "h", text: "Timeline" }, { kind: "ul", items: ["a", "b"] }, { kind: "p", text: "text" }, { kind: "ul", items: ["c"] },
    ])
    expect(groupBlocks([])).toEqual([])
  })
})

describe("activeProjectsView", () => {
  const from = (o: Record<string, string>) => (k: string) => o[k] ?? null
  it("lights the chip the URL means", () => {
    expect(activeProjectsView(from({}))).toBe("active")
    expect(activeProjectsView(from({ view: "overdue" }))).toBe("overdue")
    expect(activeProjectsView(from({ closed: "1" }))).toBe("closed")
    expect(activeProjectsView(from({ stage: "Scoping" }))).toBe("")
    expect(activeProjectsView(from({ view: "stale", closed: "1" }))).toBe("stale")
  })
})

describe("timeAgo", () => {
  const now = Date.parse("2026-09-27T12:00:00Z")
  it("counts up through minutes, hours and days, then gives a date", () => {
    expect(timeAgo("2026-09-27T11:59:40", now)).toBe("just now")
    expect(timeAgo("2026-09-27T11:40:00", now)).toBe("20 min ago")
    expect(timeAgo("2026-09-27T09:00:00", now)).toBe("3 h ago")
    expect(timeAgo("2026-09-26T09:00:00", now)).toBe("yesterday")
    expect(timeAgo("2026-09-23T12:00:00", now)).toBe("4 d ago")
    expect(timeAgo("2026-08-01T12:00:00", now)).toMatch(/Aug|1/)
    expect(timeAgo("2025-08-01T12:00:00", now)).toMatch(/2025/)
    expect(timeAgo("junk", now)).toBe("junk")
  })
})

describe("lateBy", () => {
  it("counts whole days past the due date, never negative", () => {
    expect(lateBy("2026-09-25", "2026-09-27")).toBe(2)
    expect(lateBy("2026-09-27", "2026-09-27")).toBe(0)
    expect(lateBy("2026-10-01", "2026-09-27")).toBe(0)
  })
})

describe("nextUp", () => {
  const t = (title: string, stage: string, due_date: string | null) => ({ title, stage, due_date })
  it("prefers the current stage, then the earliest due date, undated last", () => {
    const open = [t("later stage", "Deploy", "2026-01-01"), t("undated", "Pilot", null), t("due late", "Pilot", "2026-10-09"), t("due soon", "Pilot", "2026-09-25")]
    expect(nextUp(open, "Pilot")?.title).toBe("due soon")
    expect(nextUp([t("a", "Deploy", null), t("b", "Deploy", null)], "Pilot")?.title).toBe("a")
    expect(nextUp([], "Pilot")).toBeUndefined()
  })
})

describe("stageColumns", () => {
  it("lines the same stage up across lists and slots project-only stages where they fall", () => {
    const generic = ["PO", "Scoping", "Kickoff", "Deploy", "Closed"]
    const edr = ["PO", "Scoping", "Pilot", "Deploy", "Rollout", "Closed"]
    expect(stageColumns([generic, edr])).toEqual(["PO", "Scoping", "Pilot", "Kickoff", "Deploy", "Rollout", "Closed"])
    expect(stageColumns([generic, generic])).toEqual(generic)
    expect(stageColumns([["A", "B"], ["B", "A"]])).toEqual(["A", "B"])   // first order wins, nothing duplicated
    expect(stageColumns([])).toEqual([])
  })
})

describe("fitStages", () => {
  const edr = ["done", "done", "current", "next", "next", "next", "next", "next"] as const
  const kinds = (items: ReturnType<typeof fitStages>) => items.map((i) => i.kind === "stage" ? i.index : `${i.kind}:${i.from}-${i.to}`)
  it("keeps every stage while they fit", () => {
    expect(kinds(fitStages([...edr], 8))).toEqual([0, 1, 2, 3, 4, 5, 6, 7])
  })
  it("folds finished stages first", () => {
    expect(kinds(fitStages([...edr], 7))).toEqual(["done:0-1", 2, 3, 4, 5, 6, 7])
  })
  it("then folds far-off stages, always ending on the last stage", () => {
    expect(kinds(fitStages([...edr], 5))).toEqual(["done:0-1", 2, 3, "later:4-6", 7])
    expect(kinds(fitStages(["current", "next", "next", "next", "next", "next", "next"], 5))).toEqual([0, 1, 2, "later:3-5", 6])
  })
  it("folds only as many finished stages as it must, oldest first", () => {
    const late = ["done", "done", "done", "done", "done", "done", "done", "current", "next"] as const
    expect(kinds(fitStages([...late], 6))).toEqual(["done:0-3", 4, 5, 6, 7, 8])
  })
  it("never folds a single finished stage into a node of one", () => {
    expect(kinds(fitStages(["done", "current", "next", "next", "next"], 4))).toEqual([0, 1, "later:2-3", 4])
  })
})

describe("fmtWhen", () => {
  it("follows the workspace date format, for dates and stored UTC timestamps", () => {
    setDateFormat("yyyy-MM-dd")
    expect(fmtWhen("2026-09-27")).toBe("2026-09-27")
    setDateFormat("dd/MM/yyyy")
    expect(fmtWhen("2026-09-27")).toBe("27/09/2026")
    expect(fmtWhen("2026-09-27T12:00:00").startsWith("27/09/2026")).toBe(true)
    expect(fmtWhen("2026-09-27T12:00:00", true)).toMatch(/^27\/09\/2026, \d/)
    expect(fmtWhen(null)).toBe("—")
    setDateFormat("d MMM yyyy")
  })
})

describe("groupRows", () => {
  const r = (name: string, stage: string, client: string, state: "overdue" | "on_track") => ({ name, stage, client, owner_name: "Ann", state })
  it("keeps the worst-first order: a group sits where its first row sat", () => {
    const rows = [r("a", "Pilot", "X", "overdue"), r("b", "PO", "Y", "overdue"), r("c", "Pilot", "Y", "on_track")]
    expect(groupRows(rows, "stage").map((g) => [g.key, g.rows.map((x) => x.name)])).toEqual([["Pilot", ["a", "c"]], ["PO", ["b"]]])
    expect(groupRows(rows, "client").map((g) => g.key)).toEqual(["X", "Y"])
    expect(groupRows(rows, "owner")).toHaveLength(1)
  })
})

describe("dashboard timeline", () => {
  it("spans the earliest start to the latest target, a week past today at least", () => {
    const rows = [{ start_date: "2026-09-01", target_end_date: "2026-12-01" }, { start_date: "2026-09-20", target_end_date: "2026-01-15" }]
    const { t0, t1 } = timelineDomain(rows, "2026-09-29")
    expect(new Date(t0).toISOString().slice(0, 10)).toBe("2026-01-15")   // an overdue target sits before its start
    expect(new Date(t1).toISOString().slice(0, 10)).toBe("2026-12-01")
    const empty = timelineDomain([], "2026-09-29")
    expect(new Date(empty.t0).toISOString().slice(0, 10)).toBe("2026-09-22")
    expect(new Date(empty.t1).toISOString().slice(0, 10)).toBe("2026-10-06")
  })
  it("ticks the first of each month inside the domain", () => {
    const ticks = monthTicks(Date.UTC(2026, 8, 15), Date.UTC(2026, 11, 1))
    expect(ticks.map((t) => new Date(t.t).toISOString().slice(0, 10))).toEqual(["2026-10-01", "2026-11-01"])
    expect(monthTicks(Date.UTC(2024, 0, 1), Date.UTC(2027, 0, 1)).length).toBeLessThanOrEqual(8)
  })
  it("aligns edge ticks inward so axis labels do not clip", () => {
    expect(tickAlign(0)).toBe("translate-x-0")
    expect(tickAlign(0.07)).toBe("translate-x-0")
    expect(tickAlign(0.5)).toBe("-translate-x-1/2")
    expect(tickAlign(0.93)).toBe("-translate-x-full")
    expect(tickAlign(1)).toBe("-translate-x-full")
  })
})

describe("deltaText", () => {
  it("signs the change and says when there is none, or no history", () => {
    expect(deltaText(5, 3)).toBe("+2")
    expect(deltaText(3, 5)).toBe("−2")
    expect(deltaText(3, 3)).toBe("no change")
    expect(deltaText(3, null)).toBe("")
  })
})

describe("calendar grid", () => {
  it("shifts months across a year end", () => {
    expect(addMonths("2026-12", 1)).toBe("2027-01")
    expect(addMonths("2026-01", -1)).toBe("2025-12")
  })
  it("lays six Monday-first weeks over the month", () => {
    const weeks = monthGrid("2026-09")   // 1 Sep 2026 is a Tuesday
    expect(weeks).toHaveLength(6); expect(weeks[0]).toHaveLength(7)
    expect(weeks[0][0]).toBe("2026-08-31"); expect(weeks[0][1]).toBe("2026-09-01"); expect(weeks[5][6]).toBe("2026-10-11")
  })
  it("gives each span a lane and counts what no longer fits", () => {
    const week = monthGrid("2026-09")[1]   // 7–13 Sep
    const span = (id: number, from: string, to: string | null) => ({ id, name: `s${id}`, client: "c", stage: "x", start_date: from, target_end_date: to, state: "on_track" as const })
    const { segments, overflow } = laneSpans([span(1, "2026-09-01", "2026-09-30"), span(2, "2026-09-09", "2026-09-10"), span(3, "2026-09-09", null), span(4, "2026-09-20", "2026-09-25")], week, 2)
    expect(segments.map((s) => [s.id, s.startCol, s.cols, s.lane, s.startsHere, s.endsHere])).toEqual([[1, 0, 7, 0, false, false], [3, 2, 5, 1, true, false]])
    expect([...overflow]).toEqual([["2026-09-09", 1], ["2026-09-10", 1]])   // span 2 had no lane left
  })
})

describe("sign-off words", () => {
  it("names every state, and an unsent one", () => {
    expect(signoffText(null)).toBe("Not sent yet")
    expect(signoffText("signed")).toMatch(/countersignature/)
    expect(signoffText("rejected")).toMatch(/new version/)
  })
  it("turns a textarea into lines", () => {
    expect(toLines("  a \n\n b\n")).toEqual(["a", "b"])
  })
})

describe("localToday", () => {
  it("is the device's calendar day, not the UTC one", () => {
    expect(localToday(new Date(2026, 8, 30, 1, 30))).toBe("2026-09-30")
  })
})

describe("activity", () => {
  it("pings only while visible and recently used", () => {
    expect(shouldPing(1_000_000, 1_000_000 - 60_000, true)).toBe(true)
    expect(shouldPing(1_000_000, 1_000_000 - 6 * 60_000, true)).toBe(false)   // idle
    expect(shouldPing(1_000_000, 1_000_000, false)).toBe(false)               // hidden tab
    expect(shouldPing(1_000_000, 1_000_000 - 6 * 60_000, true, 10)).toBe(true)   // a longer idle limit
    expect(shouldPing(1_000_000, 1_000_000, true, 0)).toBe(false)             // tracking off
    expect(viewersText([])).toBe("Only you can see these figures.")
    expect(viewersText(["Admin"])).toBe("Admins can also see them on your People page.")
    expect(viewersText(["Admin", "Member", "Contributor"])).toBe("Admins, Members and Contributors can also see them on your People page.")
  })
  it("says minutes the way people read them", () => {
    expect(minutesText(0)).toBe("0 min"); expect(minutesText(45)).toBe("45 min"); expect(minutesText(120)).toBe("2 h"); expect(minutesText(200)).toBe("3 h 20 min")
  })
})

describe("fillPlaceholders", () => {
  it("fills the known ones and leaves the rest", () => {
    expect(fillPlaceholders("For {client}: {project} ({unknown})", { client: "Globex", project: "EDR" })).toBe("For Globex: EDR ({unknown})")
  })
})

describe("dayBucket", () => {
  const now = new Date(2026, 9, 9, 15, 0)          // 9 Oct 2026, 15:00 local
  const iso = (d: Date) => d.toISOString().slice(0, 19)   // naive UTC, as stored
  it("names today and yesterday by the reader's calendar, else the date", () => {
    expect(dayBucket(iso(new Date(2026, 9, 9, 0, 30)), now)).toBe("Today")
    expect(dayBucket(iso(new Date(2026, 9, 8, 23, 59)), now)).toBe("Yesterday")
    expect(dayBucket(iso(new Date(2026, 9, 6, 12, 0)), now)).toBe(fmtWhen(iso(new Date(2026, 9, 6, 12, 0))))
  })
})

describe("reminderText", () => {
  it("lists what waits on the customer, greeting the contact by name when known (P9)", () => {
    setDateFormat("yyyy-MM-dd")
    const t = reminderText([{ what: "Site access", since: "1 Oct 2026", days_waiting: 8 }, { what: "Signed PO", due: "5 Oct 2026", days_overdue: 4 }], "Dana")
    expect(t.split("\n")[0]).toBe("Hello Dana,")
    expect(t).toContain("- Site access (asked 1 Oct 2026, 8 d waiting)")
    expect(t).toContain("- Signed PO (due 5 Oct 2026, 4 d overdue)")
    expect(reminderText([{ what: "Keys" }]).split("\n")[0]).toBe("Hello,")
    setDateFormat("d MMM yyyy")
  })
})

describe("aiStale", () => {
  const now = Date.parse("2026-10-09T12:00:00Z")
  it("never calls an old heartbeat 'Answering' (V21)", () => {
    expect(aiStale({ state: "up", checked_at: "2026-10-09T11:58:00" }, true, now)).toBe(false)
    expect(aiStale({ state: "up", checked_at: "2026-10-09T11:00:00" }, true, now)).toBe(true)     // an hour ago
    expect(aiStale({ state: "up", checked_at: "2026-10-09T11:58:00" }, false, now)).toBe(true)    // no scheduler
    expect(aiStale({ state: "down", checked_at: "2026-10-09T11:58:00", stale: true }, true, now)).toBe(true)
    expect(aiStale({ state: "off" }, false, now)).toBe(false)
  })
})

describe("actionText", () => {
  it("reads an audit code as words, keeping acronyms (V30)", () => {
    expect(actionText("login_success")).toBe("Login success")
    expect(actionText("edit_task")).toBe("Edit task")
    expect(actionText("AI_force_feature")).toBe("AI force feature")
    expect(actionText("Delete")).toBe("Delete")
    expect(actionText(null)).toBe("")
  })
})

describe("aiProgress", () => {
  const start = "2026-10-09T10:00:00"   // naive UTC, as stored
  const at = (s: number) => Date.parse(`${start}Z`) + s * 1000
  it("is indeterminate while queued and counts the jobs ahead", () => {
    expect(aiProgress({ status: "queued", progress: { ahead: 2, started_at: null, expected_s: 60 } })).toEqual({ pct: null, text: "Waiting for the AI server · 2 ahead" })
    expect(aiProgress({ status: "queued", progress: { ahead: 0, started_at: null, expected_s: 60 } }).text).toBe("Starting…")
  })
  it("counts towards the usual time and never reaches 100", () => {
    const p = { ahead: 0, started_at: start, expected_s: 60 }
    expect(aiProgress({ status: "running", progress: p }, at(30))).toEqual({ pct: 47.5, text: "Writing… about 30 s left" })
    const late = aiProgress({ status: "running", progress: p }, at(600))
    expect(late.pct).toBeGreaterThan(95); expect(late.pct).toBeLessThan(99.01)
    expect(late.text).toBe("Taking longer than usual · 600 s so far")
  })
})

describe("productsFor", () => {
  const products = [{ name: "FortiGate", vendor: "Fortinet" }, { name: "PA-440", vendor: "Palo Alto" }, { name: "Cabling", vendor: "" }]
  it("offers the chosen vendor's products and the vendor-free ones", () => {
    expect(productsFor(products, "Fortinet")).toEqual(["FortiGate", "Cabling"])
  })
  it("offers everything before a vendor is chosen", () => {
    expect(productsFor(products, "")).toEqual(["FortiGate", "PA-440", "Cabling"])
  })
  it("keeps a project's current product listed", () => {
    expect(productsFor(products, "Fortinet", "PA-440")).toEqual(["PA-440", "FortiGate", "Cabling"])
  })
})

describe("timelineSummary", () => {
  it("says a project started today has no target", () => {
    expect(timelineSummary("2026-10-09", "2026-10-09")).toBe("Started today · day 1 · no target date")
  })
  it("counts the days left to the target", () => {
    expect(timelineSummary("2026-10-01", "2026-10-09", "2026-10-30")).toMatch(/· day 9 · target .*, 21 days left$/)
  })
  it("says when a start is still ahead, and counts nothing on a closed rollout", () => {
    expect(timelineSummary("2026-11-01", "2026-10-10", "2026-12-01")).toMatch(/^Starts .*, in 22 days · target/)
    expect(timelineSummary("2026-09-01", "2026-10-10", "2027-02-06", true)).toMatch(/^Started .* · closed$/)
  })
  it("counts the days past the target", () => {
    expect(timelineSummary("2026-09-01", "2026-10-09", "2026-10-08")).toMatch(/, 1 day late$/)
    expect(timelineSummary("2026-09-01", "2026-10-09", "2026-10-09")).toMatch(/, due today$/)
  })
})

import { confirmParts } from "./confirm"
describe("confirmParts", () => {
  it("titles the question, describes the rest, and puts the verb on the button", () => {
    expect(confirmParts("Remove Ann Reyes from this project? They lose access.")).toEqual({ title: "Remove Ann Reyes from this project?", detail: "They lose access.", verb: "Remove", danger: true })
    expect(confirmParts("Save this version?")).toEqual({ title: "Save this version?", detail: "", verb: "Save", danger: false })
  })
})

describe("dates never follow the browser's locale", () => {
  it("timeAgo and localDateTime read day first, as fmtDate does", () => {
    setDateFormat("d MMM yyyy")
    expect(timeAgo("2026-09-01T12:00:00", Date.parse("2026-09-27T12:00:00Z"))).toBe("1 Sep")
    expect(localDateTime("2026-09-25T03:32:31")).toMatch(/^2[56] Sep 2026, \d\d:\d\d$/)
  })
})

describe("short date labels", () => {
  it("reads the date itself, in English, whatever the reader's zone", () => {
    expect(shortDay("2026-09-07")).toBe("7 Sep")
    expect(monthName("2026-12")).toBe("Dec")
    expect(weekday("2026-10-12")).toBe("Mon")
    expect(weekday("2026-10-11T23:30:00")).toBe("Sun")
  })
})

describe("forecastTone", () => {
  it("is quiet when the forecast meets the target or there is none", () => {
    expect(forecastTone(null, null, "2026-10-15")).toBe("ok")
    expect(forecastTone(0, "2026-11-01", "2026-10-15")).toBe("ok")
    expect(forecastTone(-3, "2026-11-01", "2026-10-15")).toBe("ok")
  })
  it("is amber while the target is ahead and red once it has passed", () => {
    expect(forecastTone(5, "2026-11-01", "2026-10-15")).toBe("warn")
    expect(forecastTone(5, "2026-11-01", "2026-11-01")).toBe("warn")
    expect(forecastTone(5, "2026-10-01", "2026-10-15")).toBe("bad")
  })
})

describe("isDay / isMonth", () => {
  it("accept real days and months only", () => {
    expect(isDay("2026-10-15")).toBe(true)
    expect(isDay("2028-02-29")).toBe(true)
    for (const bad of [null, "", "2026-2-3", "2026-02-31", "2027-02-29", "2026-13-01", "2026-10-15x"]) expect(isDay(bad)).toBe(false)
    expect(isMonth("2026-10")).toBe(true)
    for (const bad of [null, "", "2026-13", "2026-00", "2026-1", "2026-10-15"]) expect(isMonth(bad)).toBe(false)
  })
})

describe("sinceLine", () => {
  it("says each change in words", () => {
    expect(sinceLine({ kind: "move", who: "Ann", text: "Kickoff to Deploy" })).toBe("Moved Kickoff to Deploy by Ann")
    expect(sinceLine({ kind: "raid_blocker", who: "Ann", text: "No VPN" })).toBe("New blocker: No VPN")
    expect(sinceLine({ kind: "decided", who: null, text: "Use SSO" })).toBe("Decided: Use SSO")
    expect(sinceLine({ kind: "approval", who: "Cus", text: "Deploy declined" })).toBe("Customer declined Deploy (Cus)")
    expect(sinceLine({ kind: "ask", who: null, text: "Upload the PO" })).toBe("The customer finished: Upload the PO")
  })
})

describe("plural", () => {
  it("counts a noun, with an irregular plural when given", () => {
    expect([plural(0, "task"), plural(1, "task"), plural(3, "task")]).toEqual(["0 tasks", "1 task", "3 tasks"])
    expect([plural(1, "person", "people"), plural(2, "person", "people")]).toEqual(["1 person", "2 people"])
  })
})

describe("holdsGate", () => {
  it("counts an open task, and a repeating one only while it is overdue (services/gates.holds_gate)", () => {
    const today = "2026-10-17"
    expect(holdsGate({ done: false, due_date: null }, today)).toBe(true)
    expect(holdsGate({ done: true, due_date: null }, today)).toBe(false)
    expect(holdsGate({ done: false, recurrence: "weekly", due_date: "2026-10-20" }, today)).toBe(false)
    expect(holdsGate({ done: false, recurrence: "weekly", due_date: today }, today)).toBe(false)
    expect(holdsGate({ done: false, recurrence: "weekly", due_date: "2026-10-16" }, today)).toBe(true)
    expect(holdsGate({ done: true, recurrence: "weekly", due_date: "2026-10-16" }, today)).toBe(false)
  })
})

describe("workspaceToday", () => {
  // 21:30 UTC on 18 Oct is already 19 Oct in Dubai and still 18 Oct in New York
  const at = new Date("2026-10-18T21:30:00Z")
  it("counts the day in the workspace's zone, not the browser's", () => {
    expect(workspaceToday(at, "Asia/Dubai")).toBe("2026-10-19")
    expect(workspaceToday(at, "America/New_York")).toBe("2026-10-18")
  })
  it("falls back to the browser's day without a zone or with one it does not know", () => {
    expect(workspaceToday(at, undefined)).toBe(localToday(at))
    expect(workspaceToday(at, "Not/AZone")).toBe(localToday(at))
  })
})
