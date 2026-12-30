"""Cross-portfolio Q&A with Generative UI blocks & action cards: answers a
staff member's question across the open rollouts visible to them, grounded in
live database rows and aggregate counts. Returns verified prose citations,
optional typed UI blocks (KPI strip, rollout table, bar chart, risk list, CTA
link), and optional preview-only action cards (add_task, add_raid, chase_email).
Staff only; strictly respects visibility and never emits raw HTML."""
import re

from services.ai import AIFeature, register
from services.ai.features.weekly_words import _fmt
from services.ai.graders import facts_kept

BLOCK_KINDS = ("kpi_strip", "rollout_table", "bar_chart", "risk_list", "cta_link")
TONES = ("default", "ok", "warn", "bad")
SAFE_PATHS = ("/projects", "/board", "/calendar", "/alerts", "/settings/automations")
ACTION_KINDS = ("add_task", "add_raid", "chase_email")
RAID_KINDS = ("risk", "issue", "decision", "blocker")
IMPACTS = ("low", "medium", "high")

SCHEMA = {
    "type": "object",
    "required": ["answer", "sources", "found", "blocks", "suggested_actions"],
    "properties": {
        "answer": {"type": "string", "maxLength": 1400},
        "sources": {"type": "array", "maxItems": 20, "items": {"type": "integer"}},
        "found": {"type": "boolean"},
        "blocks": {
            "type": "array",
            "maxItems": 6,
            "items": {
                "type": "object",
                "required": ["kind", "title", "kpis", "rollout_ns", "bars", "risks", "label", "rollout_n", "path"],
                "properties": {
                    "kind": {"type": "string", "enum": list(BLOCK_KINDS)},
                    "title": {"type": "string", "maxLength": 120},
                    "kpis": {
                        "type": "array",
                        "maxItems": 4,
                        "items": {
                            "type": "object",
                            "required": ["label", "value", "tone"],
                            "properties": {
                                "label": {"type": "string", "maxLength": 60},
                                "value": {"type": "string", "maxLength": 40},
                                "tone": {"type": "string", "enum": list(TONES)},
                            },
                        },
                    },
                    "rollout_ns": {"type": "array", "maxItems": 15, "items": {"type": "integer"}},
                    "bars": {
                        "type": "array",
                        "maxItems": 10,
                        "items": {
                            "type": "object",
                            "required": ["label", "value"],
                            "properties": {
                                "label": {"type": "string", "maxLength": 60},
                                "value": {"type": "number"},
                            },
                        },
                    },
                    "risks": {
                        "type": "array",
                        "maxItems": 8,
                        "items": {
                            "type": "object",
                            "required": ["rollout_n", "text"],
                            "properties": {
                                "rollout_n": {"type": "integer"},
                                "text": {"type": "string", "maxLength": 200},
                            },
                        },
                    },
                    "label": {"type": "string", "maxLength": 80},
                    "rollout_n": {"type": "integer"},
                    "path": {"type": "string", "maxLength": 80},
                },
            },
        },
        "suggested_actions": {
            "type": "array",
            "maxItems": 3,
            "items": {
                "type": "object",
                "required": ["kind", "rollout_n", "title", "stage", "raid_kind", "impact", "detail"],
                "properties": {
                    "kind": {"type": "string", "enum": list(ACTION_KINDS)},
                    "rollout_n": {"type": "integer"},
                    "title": {"type": "string", "maxLength": 160},
                    "stage": {"type": "string", "maxLength": 100},
                    "raid_kind": {"type": "string", "maxLength": 30},
                    "impact": {"type": "string", "maxLength": 20},
                    "detail": {"type": "string", "maxLength": 280},
                },
            },
        },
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
        target_fmt = _fmt(r.get("target_end_date")) if r.get("target_end_date") else ""
        owner_name = r.get("owner") or "unassigned"
        entry = {
            "n": idx,
            "name": r["name"],
            "client": r["client"],
            "stage": r["stage"],
            "health": r["rag"],
            "owner": owner_name,
            "target": target_fmt,
            "over_sla": bool(r.get("over_sla")),
            "days_late": r.get("days_late") or 0,
            "open_tasks": open_tasks,
            "open_raid": blockers,
            "latest_note": (note_row["note"][:180] if note_row and note_row["note"] else ""),
        }
        rollouts.append(entry)
        links.append({
            "n": idx, "id": pid, "name": r["name"], "client": r["client"],
            "rag": r["rag"], "stage": r["stage"], "owner": owner_name,
            "target": target_fmt, "days_late": r.get("days_late") or 0,
            "open_tasks": open_tasks, "over_sla": bool(r.get("over_sla")),
            "href": f"/projects/{pid}",
        })
    return {"question": question, "summary": summary, "rollouts": rollouts, "_links": links}


def _clean_blocks(raw_blocks, links):
    out = []
    for b in (raw_blocks or [])[:6]:
        if not isinstance(b, dict):
            continue
        kind = b.get("kind")
        title = str(b.get("title") or "").strip()[:120]
        if kind == "kpi_strip":
            kpis = [
                {"label": str(k.get("label") or "").strip()[:60],
                 "value": str(k.get("value") or "").strip()[:40],
                 "tone": k.get("tone") if k.get("tone") in TONES else "default"}
                for k in (b.get("kpis") or [])[:4]
                if isinstance(k, dict) and str(k.get("label") or "").strip() and str(k.get("value") or "").strip()
            ]
            if kpis:
                out.append({"kind": "kpi_strip", "title": title, "kpis": kpis})
        elif kind == "rollout_table":
            rows = [links[n] for n in dict.fromkeys(b.get("rollout_ns") or []) if isinstance(n, int) and n in links]
            if rows:
                out.append({"kind": "rollout_table", "title": title, "rows": rows})
        elif kind == "bar_chart":
            bars = [
                {"label": str(x.get("label") or "").strip()[:60], "value": max(0, float(x["value"]))}
                for x in (b.get("bars") or [])[:10]
                if isinstance(x, dict) and isinstance(x.get("value"), (int, float)) and not isinstance(x["value"], bool) and str(x.get("label") or "").strip()
            ]
            if bars:
                out.append({"kind": "bar_chart", "title": title, "bars": bars})
        elif kind == "risk_list":
            items = []
            for r in (b.get("risks") or [])[:8]:
                if not isinstance(r, dict) or not str(r.get("text") or "").strip():
                    continue
                ref = links.get(r.get("rollout_n"))
                items.append({
                    "text": str(r["text"]).strip()[:200],
                    "name": ref["name"] if ref else None,
                    "href": f"{ref['href']}#raid" if ref else None,
                })
            if items:
                out.append({"kind": "risk_list", "title": title, "items": items})
        elif kind == "cta_link":
            label = str(b.get("label") or "").strip()[:80]
            ref = links.get(b.get("rollout_n"))
            path = str(b.get("path") or "").strip()
            href = ref["href"] if ref else (path if path in SAFE_PATHS else "")
            if label and href:
                out.append({"kind": "cta_link", "title": title, "label": label, "href": href})
    return out


def _clean_actions(raw_actions, links):
    out = []
    for a in (raw_actions or [])[:3]:
        if not isinstance(a, dict) or a.get("kind") not in ACTION_KINDS:
            continue
        ref = links.get(a.get("rollout_n"))
        if not ref:
            continue  # Never allow an action targeting an unverified/invisible rollout
        title = str(a.get("title") or "").strip()[:160]
        if not title:
            continue
        kind = a["kind"]
        item = {
            "kind": kind,
            "project_id": ref["id"],
            "project_name": ref["name"],
            "href": ref["href"],
            "title": title,
            "stage": str(a.get("stage") or ref["stage"]).strip()[:100],
            "raid_kind": a.get("raid_kind") if a.get("raid_kind") in RAID_KINDS else "risk",
            "impact": a.get("impact") if a.get("impact") in IMPACTS else "medium",
            "detail": str(a.get("detail") or "").strip()[:280],
        }
        out.append(item)
    return out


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
        "blocks": _clean_blocks(output.get("blocks"), links),
        "suggested_actions": _clean_actions(output.get("suggested_actions"), links),
    }


def cites_red_rollout(inputs, output):
    return None if any(s["n"] == 1 for s in output.get("sources") or []) else "did not cite the red rollout [1]"


def fixture():
    links = [
        {"n": 1, "id": 10, "name": "Firewall refresh", "client": "Acme", "rag": "red", "stage": "Deployment",
         "owner": "Sam", "target": "10 Oct 2026", "days_late": 12, "open_tasks": 4, "over_sla": True, "href": "/projects/10"},
        {"n": 2, "id": 11, "name": "SIEM onboarding", "client": "Northwind", "rag": "amber", "stage": "Design",
         "owner": "Omar", "target": "20 Oct 2026", "days_late": 3, "open_tasks": 2, "over_sla": True, "href": "/projects/11"},
        {"n": 3, "id": 12, "name": "EDR rollout", "client": "Globex", "rag": "green", "stage": "Tuning",
         "owner": "Sara", "target": "15 Dec 2026", "days_late": 0, "open_tasks": 1, "over_sla": False, "href": "/projects/12"},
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
    description="Answers staff questions across visible open rollouts with verified citations, structured UI blocks (KPIs, tables, charts, risks), and preview-only action cards.",
    prompt="ask_portfolio.v2.txt",
    schema=SCHEMA,
    gather=gather,
    fixture=fixture,
    refine=refine,
    graders=(facts_kept("Firewall refresh", "blocker"), cites_red_rollout),
    runs="on_demand",
    scope="portfolio",
    budget_s=120,
    max_tokens=2000,
    temperature=0.1,
    takes_input=True,
    project_role=None,
))
