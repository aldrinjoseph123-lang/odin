"""Natural-language automation rule builder: turns a plain-English request into
a structured rule draft grounded in Odin's live events, conditions, actions,
stages, fields, roles, users and template tasks. Every draft is validated
through services.rules.clean() before being returned to the editor; nothing is
auto-saved."""
from services.ai import AIFeature, register

COND_SCHEMA = {
    "type": "object",
    "required": ["kind", "value", "field_id"],
    "properties": {
        "kind": {"type": "string", "enum": ["stage", "delivery_mode", "field", "client"]},
        "value": {"type": "string", "maxLength": 200},
        "field_id": {"type": "integer"},
    },
}

ACTION_SCHEMA = {
    "type": "object",
    "required": ["kind", "roles", "user_ids", "email", "message", "template_task_id", "raid_kind", "title", "impact", "field_id", "value"],
    "properties": {
        "kind": {"type": "string", "enum": ["notify", "add_task", "add_raid", "set_field", "teams"]},
        "roles": {"type": "array", "maxItems": 5, "items": {"type": "string", "maxLength": 60}},
        "user_ids": {"type": "array", "maxItems": 10, "items": {"type": "integer"}},
        "email": {"type": "boolean"},
        "message": {"type": "string", "maxLength": 500},
        "template_task_id": {"type": "integer"},
        "raid_kind": {"type": "string", "maxLength": 30},
        "title": {"type": "string", "maxLength": 200},
        "impact": {"type": "string", "maxLength": 20},
        "field_id": {"type": "integer"},
        "value": {"type": "string", "maxLength": 200},
    },
}

SCHEMA = {
    "type": "object",
    "required": ["name", "event", "event_config_category", "event_config_field_id", "event_config_value", "conditions", "actions", "notes"],
    "properties": {
        "name": {"type": "string", "maxLength": 100},
        "event": {"type": "string", "maxLength": 60},
        "event_config_category": {"type": "string", "maxLength": 120},
        "event_config_field_id": {"type": "integer"},
        "event_config_value": {"type": "string", "maxLength": 200},
        "conditions": {"type": "array", "maxItems": 10, "items": COND_SCHEMA},
        "actions": {"type": "array", "minItems": 1, "maxItems": 10, "items": ACTION_SCHEMA},
        "notes": {"type": "string", "maxLength": 400},
    },
}


def gather(given=None):
    from services import rules
    from services.ai.client import AIError
    desc = str((given or {}).get("description") or "").strip()[:800]
    if len(desc) < 8:
        raise AIError("Describe the automation in a few words first", "skip")
    cat = rules.catalogue()
    return {"description": desc, "catalogue": cat}


def _to_draft(output):
    event = str(output.get("event") or "").strip()
    event_config = {}
    if event == "document_uploaded" and str(output.get("event_config_category") or "").strip():
        event_config["category"] = str(output["event_config_category"]).strip()
    elif event == "field_set" and output.get("event_config_field_id"):
        event_config = {
            "field_id": int(output["event_config_field_id"]),
            "value": str(output.get("event_config_value") or "").strip() or None,
        }
    conds = []
    for c in output.get("conditions") or []:
        kind = c.get("kind")
        if kind == "field":
            conds.append({"kind": "field", "field_id": int(c.get("field_id") or 0), "value": str(c.get("value") or "").strip() or None})
        else:
            conds.append({"kind": kind, "value": str(c.get("value") or "").strip()})
    acts = []
    for a in output.get("actions") or []:
        kind = a.get("kind")
        if kind == "notify":
            acts.append({
                "kind": "notify",
                "roles": list(dict.fromkeys(r for r in (a.get("roles") or []) if r)),
                "user_ids": list(dict.fromkeys(int(u) for u in (a.get("user_ids") or []) if isinstance(u, int) and not isinstance(u, bool))),
                "email": bool(a.get("email", True)),
                "message": str(a.get("message") or "").strip(),
            })
        elif kind == "add_task":
            acts.append({"kind": "add_task", "template_task_id": int(a.get("template_task_id") or 0)})
        elif kind == "add_raid":
            acts.append({
                "kind": "add_raid",
                "raid_kind": str(a.get("raid_kind") or "risk").strip(),
                "title": str(a.get("title") or "").strip(),
                "impact": str(a.get("impact") or "medium").strip(),
            })
        elif kind == "set_field":
            acts.append({"kind": "set_field", "field_id": int(a.get("field_id") or 0), "value": str(a.get("value") or "").strip() or None})
        else:
            acts.append({"kind": "teams", "message": str(a.get("message") or "").strip()})
    return {"name": str(output.get("name") or "").strip()[:100], "event": event, "event_config": event_config, "conditions": conds, "actions": acts}


def refine(inputs, output):
    from services import rules
    raw = _to_draft(output)
    notes = str(output.get("notes") or "").strip()
    try:
        cleaned = rules.clean(raw)
        return {"rule": cleaned, "notes": notes, "valid": True, "error": None}
    except Exception as exc:  # noqa: BLE001 — return draft + validation hint so admin can adjust
        return {"rule": raw, "notes": notes, "valid": False, "error": str(exc)}


def checks_rule_shape(inputs, out):
    r = out.get("rule") or {}
    if r.get("event") != "stage_entered":
        return f"expected event stage_entered, got {r.get('event')}"
    conds = r.get("conditions") or []
    if not any(c.get("kind") == "stage" and "deployment" in str(c.get("value") or "").lower() for c in conds):
        return "missing Deployment stage condition"
    acts = r.get("actions") or []
    if not any(a.get("kind") == "notify" and "Project manager" in (a.get("roles") or []) for a in acts):
        return "missing notify action for Project manager"
    return None


def fixture():
    return {
        "description": "When a rollout enters Deployment and delivery mode is Outsourced, tell the Project manager by email.",
        "catalogue": {
            "events": {
                "rollout_created": "A rollout is created",
                "stage_entered": "A rollout enters a stage",
                "stage_sla_breached": "A stage goes over its SLA",
                "task_overdue": "A task becomes overdue",
                "document_uploaded": "A document is uploaded",
            },
            "conditions": {"stage": "Stage is", "delivery_mode": "Delivery mode is", "field": "Field equals", "client": "Client is"},
            "actions": {"notify": "Tell people (bell and email)", "add_raid": "Add a RAID item", "teams": "Post to Teams"},
            "options": {
                "stages": ["Kickoff", "Design", "Deployment", "Closed"],
                "delivery_modes": ["Distribution/MSSP", "Outsourced"],
                "categories": ["Client PO", "Design", "Other"],
                "fields": [],
                "roles": ["Project manager", "Sales", "Coordinator"],
                "raid_kinds": ["risk", "issue", "decision", "blocker"],
                "raid_levels": ["low", "medium", "high"],
                "users": [],
                "template_tasks": [],
            },
        },
    }


FEATURE = register(AIFeature(
    key="rule_draft",
    label="Automation rule builder",
    description="Converts a plain-English description into a validated automation rule draft for admins to dry-run and review before saving.",
    prompt="rule_draft.v1.txt",
    schema=SCHEMA,
    gather=gather,
    fixture=fixture,
    refine=refine,
    graders=(checks_rule_shape,),
    runs="on_demand",
    scope="portfolio",
    budget_s=90,
    max_tokens=1500,
    temperature=0.1,
    takes_input=True,
    project_role=None,
))
