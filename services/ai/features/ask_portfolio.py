"""Cross-portfolio Q&A: answers a staff member's question across the open
rollouts visible to them, grounded in live database rows and aggregate counts,
with verified rollout links as citations. Staff only; respects visibility."""
import re

from services.ai import AIFeature, register
from services.ai.features.weekly_words import _fmt
from services.ai.graders import facts_kept

SCHEMA = {
    "type": "object",
    "required": ["answer", "sources", "found"],
    "properties": {
        "answer": {"type": "string", "maxLength": 1400},
        "sources": {"type": "array", "maxItems": 20, "items": {"type": "integer"}},
        "found": {"type": "boolean"},
    },
}

MAX_ROLLOUTS = 40


def gather(given=None):
    from db import PROJECT_OPEN_SQL, get_db
    from services import portfolio, raid
    from services.ai.client import AIError
    g = given if isinstance(given, dict) else {}
    question = str(g.get("question") or "").strip()[:300]
    if len(question) < 5:
        raise AIError("Ask a question first", "skip")
    allowed = g.get("project_ids")
    db = get_db()
    if allowed is not None:
        ids = [int(i) for i in allowed if isinstance(i, int) and not isinstance(i, bool)]
        if not ids:
            raise AIError("No open rollouts are visible to you", "skip")
        marks = ",".join("?" * len(ids))
        projects = db.execute(
            f"SELECT p.*, u.name AS owner_name FROM projects p LEFT JOIN users u ON u.id = p.owner_id "
            f"WHERE p.deleted_at IS NULL AND {PROJECT_OPEN_SQL} AND p.id IN ({marks}) ORDER BY p.id",
            ids,
        ).fetchall()
    else:
        projects = db.execute(
            f"SELECT p.*, u.name AS owner_name FROM projects p LEFT JOIN users u ON u.id = p.owner_id "
            f"WHERE p.deleted_at IS NULL AND {PROJECT_OPEN_SQL} ORDER BY p.id"
        ).fetchall()
    if not projects:
        raise AIError("There are no open rollouts yet", "skip")
    built = portfolio.build(projects)
    rows = built["rows"]
    # Prioritize red/amber/over-SLA rollouts first so truncation keeps the most critical ones.
    rank = {"red": 0, "amber": 1, "green": 2}
    rows_sorted = sorted(rows, key=lambda r: (rank.get(r["rag"], 3), -int(bool(r.get("over_sla"))), r["name"]))[:MAX_ROLLOUTS]
    summary = {
        "total_open": len(rows),
        "included_in_list": len(rows_sorted),
        "green": sum(1 for r in rows if r["rag"] == "green"),
        "amber": sum(1 for r in rows if r["rag"] == "amber"),
        "red": sum(1 for r in rows if r["rag"] == "red"),
        "over_sla": sum(1 for r in rows if r.get("over_sla")),
        "overdue": sum(1 for r in rows if r.get("days_late", 0) > 0),
    }
    rollouts, links = [], []
    for idx, r in enumerate(rows_sorted, 1):
        pid = r["id"]
        open_tasks = db.execute("SELECT COUNT(*) FROM tasks WHERE project_id = ? AND done = 0", (pid,)).fetchone()[0]
        blockers = [
            f"{it['kind']}: {it['title']}"
            for it in raid.items(pid)
            if it["status"] == "open" and it["kind"] in ("blocker", "issue", "risk")
        ][:3]
        note_row = db.execute(
            "SELECT note, created_at FROM status_notes WHERE project_id = ? AND prev_stage IS NULL ORDER BY created_at DESC LIMIT 1",
            (pid,),
        ).fetchone()
        entry = {
            "n": idx,
            "name": r["name"],
            "client": r["client"],
            "stage": r["stage"],
            "health": r["rag"],
            "owner": r.get("owner") or "unassigned",
            "target": _fmt(r.get("target_end_date")) if r.get("target_end_date") else "",
            "over_sla": bool(r.get("over_sla")),
            "days_late": r.get("days_late") or 0,
            "open_tasks": open_tasks,
            "open_raid": blockers,
            "latest_note": (note_row["note"][:180] if note_row and note_row["note"] else ""),
        }
        rollouts.append(entry)
        links.append({"n": idx, "id": pid, "name": r["name"], "client": r["client"], "rag": r["rag"], "stage": r["stage"], "href": f"/projects/{pid}"})
    return {"question": question, "summary": summary, "rollouts": rollouts, "_links": links}


def refine(inputs, output):
    links = {c["n"]: c for c in inputs.get("_links", [])}
    groups = re.findall(r"\[([\d,\s]+)\]", output.get("answer") or "")
    cited = [int(n) for g in groups for n in re.findall(r"\d+", g)]
    used = [n for n in dict.fromkeys([*(output.get("sources") or []), *cited]) if n in links]

    def keep(m):
        ok = [n for n in re.findall(r"\d+", m.group(1)) if int(n) in links]
        return f"[{', '.join(ok)}]" if ok else ""

    answer = re.sub(r"\[([\d,\s]+)\]", keep, output.get("answer") or "")
    return {
        "question": inputs["question"],
        "answer": answer.strip(),
        "found": bool(output.get("found")) and bool(used or inputs.get("summary")),
        "sources": [links[n] for n in used],
    }


def cites_red_rollout(inputs, output):
    return None if any(s["n"] == 1 for s in output.get("sources") or []) else "did not cite the red rollout [1]"


def fixture():
    links = [
        {"n": 1, "id": 10, "name": "Firewall refresh", "client": "Acme", "rag": "red", "stage": "Deployment", "href": "/projects/10"},
        {"n": 2, "id": 11, "name": "SIEM onboarding", "client": "Northwind", "rag": "amber", "stage": "Design", "href": "/projects/11"},
        {"n": 3, "id": 12, "name": "EDR rollout", "client": "Globex", "rag": "green", "stage": "Tuning", "href": "/projects/12"},
    ]
    return {
        "question": "Which rollouts are off track and why?",
        "summary": {"total_open": 3, "included_in_list": 3, "green": 1, "amber": 1, "red": 1, "over_sla": 1, "overdue": 1},
        "rollouts": [
            {"n": 1, "name": "Firewall refresh", "client": "Acme", "stage": "Deployment", "health": "red", "owner": "Sam",
             "target": "10 Oct 2026", "over_sla": True, "days_late": 12, "open_tasks": 4,
             "open_raid": ["blocker: Waiting for firewall shipment"], "latest_note": "Carrier delayed delivery."},
            {"n": 2, "name": "SIEM onboarding", "client": "Northwind", "stage": "Design", "health": "amber", "owner": "Omar",
             "target": "20 Oct 2026", "over_sla": True, "days_late": 3, "open_tasks": 2,
             "open_raid": [], "latest_note": "Waiting on customer design approval."},
            {"n": 3, "name": "EDR rollout", "client": "Globex", "stage": "Tuning", "health": "green", "owner": "Sara",
             "target": "15 Dec 2026", "over_sla": False, "days_late": 0, "open_tasks": 1,
             "open_raid": [], "latest_note": "Wave 1 complete."},
        ],
        "_links": links,
    }


FEATURE = register(AIFeature(
    key="ask_portfolio",
    label="Ask the portfolio",
    description="Answers staff questions across all open rollouts they can see, citing each rollout with a direct link.",
    prompt="ask_portfolio.v1.txt",
    schema=SCHEMA,
    gather=gather,
    fixture=fixture,
    refine=refine,
    graders=(facts_kept("Firewall refresh", "blocker"), cites_red_rollout),
    runs="on_demand",
    scope="portfolio",
    budget_s=120,
    max_tokens=1500,
    temperature=0.1,
    takes_input=True,
    project_role=None,
))
