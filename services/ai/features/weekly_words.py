"""Weekly words, drafted: the report's summary, next steps and asks, written
by the model from the rollout's week, for the project manager to edit and
save. Fallback: the template draft (report_data.draft_words) the report page
has always offered."""
from datetime import date, timedelta

from services.ai import AIFeature, register
from services.ai.graders import facts_kept, finds, max_words, never_says, no_health_colours, reject_health_colours
from services.fmt import fmt_date

# health as the customer's copy words it; the model never sees Odin's colours (P2-24)
PLAN_WORDS = {"green": "on track", "amber": "at risk", "red": "off track", "done": "complete", "none": "no plan yet"}


def _fmt(iso):
    return fmt_date(iso, None)   # null, not a dash, tells the model a date is not there


def gather(project_id):
    """The rollout's facts as of today, in the shape fixture() shows: the
    customer's cut only, since the words are printed in their copy (P2-24)."""
    from db import get_db
    from policies import local_today
    from services import report_data
    from services.ai.client import AIError
    db = get_db()
    project = db.execute("SELECT p.*, u.name AS owner_name FROM projects p LEFT JOIN users u ON u.id = p.owner_id "
                         "WHERE p.id = ? AND p.deleted_at IS NULL", (project_id,)).fetchone()
    if project is None:
        raise AIError("The rollout no longer exists", "gate")
    d = report_data.build(project, "customer")
    today = local_today()
    week_ago = (today - timedelta(days=7)).isoformat()
    f, cur = d["finish"], next((x for x in d["stages"] if x["status"] == "current"), None)
    # the customer's cut carries progress per stage, never late counts (report_data._customer_cut)
    total, done = (sum(b[k] for b in d["work"]["by_stage"]) for k in ("total", "done"))
    moves = db.execute("SELECT prev_stage, stage, created_at FROM status_notes WHERE project_id = ? AND prev_stage IS NOT NULL AND created_at >= ? ORDER BY created_at",
                       (project_id, week_ago)).fetchall()
    return {
        "today": _fmt(today.isoformat()),
        "rollout": {"name": project["name"], "client": project["client"], "product": project["product_name"], "vendor": project["vendor_name"],
                    "stage": project["stage"], "stage_number": f"{d['project']['stage_number']} of {d['project']['stage_count']}",
                    "percent_complete": d["pct_complete"], "health": PLAN_WORDS.get(d["health"]["rag"], d["health"]["rag"]),
                    "target_date": _fmt(f.get("target")), "forecast_finish": _fmt(f.get("forecast")),
                    "days_late_against_target": f.get("vs_target_days")},
        "current_stage": {"name": project["stage"], "days_in_stage": (today - date.fromisoformat(cur["actual_start"][:10])).days if cur and cur.get("actual_start") else None},
        "this_week": {
            "notes": [{"date": _fmt(n["created_at"]), "stage": n["stage"], "text": n["note"][:500]} for n in d["history"]["notes"] if n["created_at"][:10] >= week_ago][:10],
            "stage_moves": [{"date": _fmt(m["created_at"]), "from": m["prev_stage"], "to": m["stage"]} for m in moves],
        },
        "open_risks_and_issues": [{"kind": r["kind"], "title": r["title"], "impact": r["impact"], "status": r["status"], "due": _fmt(r["due_date"])}
                                  for r in d["raid"] if r["open"]][:8],
        "tasks": {"open": total - done, "done": done, "total": total},
        "waiting_on_customer": {"approval": {"stage": d["needs"]["approval"]["stage"], "asked": _fmt(d["needs"]["approval"]["requested_at"])} if d["needs"]["approval"] else None,
                                "tasks": [t["title"] for t in d["needs"]["tasks"]][:6]},
        "next_stages": [{"name": s["name"], "start": _fmt(s["forecast_start"]), "end": _fmt(s["forecast_end"])} for s in d["stages"] if s["status"] == "next"][:2],
    }


def fixture():
    """A synthetic rollout (never customer data): late, blocked at one site,
    an approval waiting, a scope question nobody logged, a named engineer in
    a note who must not be named in the words."""
    return {
        "today": "8 Oct 2026",
        "rollout": {"name": "SIEM onboarding", "client": "Northwind Clinics", "product": "Sentinel", "vendor": "Contoso Security",
                    "stage": "Design", "stage_number": "2 of 6", "percent_complete": 36, "health": "at risk",
                    "target_date": "20 Oct 2026", "forecast_finish": "24 Oct 2026", "days_late_against_target": 4},
        "current_stage": {"name": "Design", "days_in_stage": 9},
        "this_week": {
            "notes": [{"date": "2 Oct 2026", "stage": "Design", "text": "Vendor delivered the firewall configuration, two days late. Ravi from their team says the next drop is on time."},
                      {"date": "3 Oct 2026", "stage": "Design", "text": "Customer asked whether the phase 2 scope can change. No decision yet."},
                      {"date": "6 Oct 2026", "stage": "Design", "text": "Site B cabling blocked: building access not granted yet."}],
            "stage_moves": [],
        },
        "open_risks_and_issues": [{"kind": "risk", "title": "Log volume above the licence", "impact": "medium", "status": "open", "due": None},
                                  {"kind": "blocker", "title": "No building access at Site B", "impact": "high", "status": "open", "due": "10 Oct 2026"}],
        "tasks": {"open": 7, "done": 4, "total": 11},
        "waiting_on_customer": {"approval": {"stage": "Design", "asked": "29 Sep 2026"}, "tasks": ["Grant building access at Site B"]},
        "next_stages": [{"name": "Build", "start": "10 Oct 2026", "end": "17 Oct 2026"}],
    }


SCHEMA = {"type": "object", "required": ["summary", "next_steps", "asks"], "properties": {
    "summary": {"type": "string", "maxLength": 1200},
    "next_steps": {"type": "array", "minItems": 1, "maxItems": 5, "items": {"type": "string", "maxLength": 300}},
    "asks": {"type": "array", "maxItems": 4, "items": {"type": "string", "maxLength": 300}},
}}


FEATURE = register(AIFeature(
    key="weekly_words", label="Weekly words, drafted",
    description="Drafts the report's summary, next steps and asks from the rollout's week; the project manager edits and saves.",
    prompt="weekly_words.v2.txt", schema=SCHEMA, gather=gather, fixture=fixture, refine=reject_health_colours,
    graders=(facts_kept("Site B", "20 Oct"), never_says("on track", "ahead of schedule", "no risks", "Ravi"), no_health_colours(),
             max_words("summary", 130), finds("asks", ["design", "access"], at_least=0.5)),
    runs="nightly", max_tokens=1200,
))
