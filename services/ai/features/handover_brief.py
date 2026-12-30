"""Handover & stage-gate brief: prepares a crisp internal summary before
transferring rollout ownership or moving past/overriding a stage gate.
Covers open tasks, active RAID items/blockers, waiting customer asks, recent
notes, and gate risks. On demand, staff only."""
from services.ai import AIFeature, register
from services.ai.features.weekly_words import _fmt
from services.ai.graders import facts_kept, max_words

SCHEMA = {
    "type": "object",
    "required": ["headline", "current_state", "open_risks", "waiting_on", "immediate_actions", "gate_note"],
    "properties": {
        "headline": {"type": "string", "maxLength": 240},
        "current_state": {"type": "string", "maxLength": 600},
        "open_risks": {"type": "array", "maxItems": 5, "items": {"type": "string", "maxLength": 240}},
        "waiting_on": {"type": "array", "maxItems": 5, "items": {"type": "string", "maxLength": 240}},
        "immediate_actions": {"type": "array", "minItems": 1, "maxItems": 4, "items": {"type": "string", "maxLength": 240}},
        "gate_note": {"type": "string", "maxLength": 300},
    },
}


def gather(project_id, given=None):
    from db import get_db
    from services import portfolio, raid
    from services.ai.client import AIError
    db = get_db()
    project = db.execute(
        "SELECT p.*, u.name AS owner_name FROM projects p LEFT JOIN users u ON u.id = p.owner_id WHERE p.id = ? AND p.deleted_at IS NULL",
        (project_id,),
    ).fetchone()
    if project is None:
        raise AIError("The rollout no longer exists", "gate")
    g = given if isinstance(given, dict) else {}
    row = portfolio.build([project])["rows"][0]
    tasks = [
        {"title": t["title"], "stage": t["stage"], "due": _fmt(t["due_date"]) if t["due_date"] else ""}
        for t in db.execute(
            "SELECT title, stage, due_date FROM tasks WHERE project_id = ? AND done = 0 ORDER BY due_date IS NULL, due_date, id LIMIT 15",
            (project_id,),
        )
    ]
    open_raid = [
        {"kind": r["kind"], "impact": r["impact"], "title": r["title"], "detail": (r["detail"] or "")[:180]}
        for r in raid.items(project_id)
        if r["status"] == "open"
    ][:10]
    notes = [
        {"when": _fmt(n["created_at"]), "author": n["author"], "note": (n["note"] or "")[:240]}
        for n in db.execute(
            "SELECT note, author, created_at FROM status_notes WHERE project_id = ? AND prev_stage IS NULL ORDER BY created_at DESC LIMIT 8",
            (project_id,),
        )
    ]
    asks = [
        {"title": a["title"], "kind": a["kind"], "due": _fmt(a["due_date"]) if a["due_date"] else ""}
        for a in db.execute(
            "SELECT title, kind, due_date FROM tasks WHERE project_id = ? AND done = 0 AND kind IN ('upload', 'form', 'confirm') ORDER BY id LIMIT 10",
            (project_id,),
        )
    ]
    return {
        "purpose": str(g.get("purpose") or "handover").strip()[:40],
        "target_stage": str(g.get("target_stage") or "").strip()[:100],
        "gate_reasons": [str(x).strip()[:200] for x in (g.get("gate_reasons") or []) if str(x).strip()][:6],
        "rollout": {
            "name": project["name"],
            "client": project["client"],
            "stage": project["stage"],
            "owner": project["owner_name"] or "unassigned",
            "health": row["rag"],
            "target_end": _fmt(project["target_end_date"]) if project["target_end_date"] else "",
            "days_late": row.get("days_late") or 0,
            "over_sla": bool(row.get("over_sla")),
        },
        "open_tasks": tasks,
        "open_raid": open_raid,
        "waiting_asks": asks,
        "recent_notes": notes,
    }


def refine(inputs, output):
    return {
        "headline": str(output.get("headline") or "").strip(),
        "current_state": str(output.get("current_state") or "").strip(),
        "open_risks": [str(x).strip() for x in (output.get("open_risks") or []) if str(x).strip()][:5],
        "waiting_on": [str(x).strip() for x in (output.get("waiting_on") or []) if str(x).strip()][:5],
        "immediate_actions": [str(x).strip() for x in (output.get("immediate_actions") or []) if str(x).strip()][:4],
        "gate_note": str(output.get("gate_note") or "").strip(),
    }


def has_actions(inputs, out):
    return None if out.get("immediate_actions") else "missing immediate_actions"


def fixture():
    return {
        "purpose": "gate_override",
        "target_stage": "Deployment",
        "gate_reasons": ["Design approval from customer is still pending"],
        "rollout": {
            "name": "SIEM onboarding",
            "client": "Northwind Clinics",
            "stage": "Design",
            "owner": "Sam Rivera",
            "health": "amber",
            "target_end": "20 Oct 2026",
            "days_late": 3,
            "over_sla": True,
        },
        "open_tasks": [
            {"title": "Finalize log ingestion plan", "stage": "Design", "due": "12 Oct 2026"},
            {"title": "Confirm firewall rules", "stage": "Design", "due": "14 Oct 2026"},
        ],
        "open_raid": [{"kind": "blocker", "impact": "high", "title": "Waiting for customer design approval", "detail": "Sent 29 Sep 2026"}],
        "waiting_asks": [{"title": "Approve design document", "kind": "confirm", "due": "10 Oct 2026"}],
        "recent_notes": [{"when": "6 Oct 2026", "author": "Sam Rivera", "note": "Chased Ann for design sign-off; no response yet."}],
    }


FEATURE = register(AIFeature(
    key="handover_brief",
    label="Handover & gate brief",
    description="Summarizes open tasks, active risks, waiting customer asks and gate reasons before transferring ownership or moving past a stage gate.",
    prompt="handover_brief.v1.txt",
    schema=SCHEMA,
    gather=gather,
    fixture=fixture,
    refine=refine,
    graders=(facts_kept("Design", "approv"), max_words("headline", 25), has_actions),
    runs="on_demand",
    scope="project",
    budget_s=90,
    max_tokens=1200,
    temperature=0.2,
    takes_input=True,
    project_role=None,
))
