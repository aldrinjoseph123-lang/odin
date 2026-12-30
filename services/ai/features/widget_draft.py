"""Natural-language dashboard widget builder: converts a plain-English request
into a validated Odin dashboard widget config (services/dashboard.py) using
WIDGETS and normalize_layout(). Users preview before pinning; nothing is saved
automatically. On demand, staff only."""
import secrets

from services.ai import AIFeature, register

SCHEMA = {
    "type": "object",
    "required": ["widget_id", "width", "settings", "explanation"],
    "properties": {
        "widget_id": {"type": "string", "maxLength": 40},
        "width": {"type": "integer"},
        "settings": {
            "type": "array",
            "maxItems": 8,
            "items": {
                "type": "object",
                "required": ["key", "value"],
                "properties": {
                    "key": {"type": "string", "maxLength": 40},
                    "value": {"type": "string", "maxLength": 120},
                },
            },
        },
        "explanation": {"type": "string", "maxLength": 240},
    },
}


def gather(given=None):
    from services import dashboard
    from services.ai.client import AIError
    desc = str((given or {}).get("description") or "").strip()[:300]
    if len(desc) < 5:
        raise AIError("Describe the widget you want first", "skip")
    return {"description": desc, "catalogue": dashboard.catalogue()}


def refine(inputs, output):
    from services import dashboard
    wid = str(output.get("widget_id") or "").strip()
    explanation = str(output.get("explanation") or "").strip()
    if wid not in dashboard.WIDGETS:
        return {"valid": False, "widget": None, "title": "", "explanation": explanation or f"Unknown widget {wid}"}
    spec = dashboard.WIDGETS[wid]
    raw_settings = {}
    for pair in output.get("settings") or []:
        if not isinstance(pair, dict):
            continue
        k = str(pair.get("key") or "").strip()
        v = str(pair.get("value") or "").strip()
        if k not in spec["settings"]:
            continue
        if spec["settings"][k]["kind"] == "multi":
            raw_settings[k] = [x.strip() for x in v.split(",") if x.strip()]
        else:
            raw_settings[k] = v
    candidate = {"id": wid, "w": output.get("width", spec["w"]), "settings": raw_settings}
    if spec.get("multiple"):
        candidate["uid"] = f"ai_{secrets.token_hex(4)}"
    normalized = dashboard.normalize_layout([candidate])
    if not normalized:
        return {"valid": False, "widget": None, "title": "", "explanation": explanation or "Could not validate widget settings"}
    item = normalized[0]
    title = str(item["settings"].get("title") or spec["title"])
    return {"valid": True, "widget": item, "title": title, "explanation": explanation}


def builds_custom_owner_widget(inputs, out):
    if not out.get("valid"):
        return f"widget was not valid: {out.get('explanation')}"
    w = out.get("widget") or {}
    if w.get("id") != "custom":
        return f"expected custom widget, got {w.get('id')}"
    if "owner" not in str((w.get("settings") or {}).get("measure") or ""):
        return f"expected owner measure, got {(w.get('settings') or {}).get('measure')}"
    return None


def fixture():
    from services import dashboard
    return {
        "description": "Show me a bar chart of rollouts by owner",
        "catalogue": dashboard.catalogue(),
    }


FEATURE = register(AIFeature(
    key="widget_draft",
    label="Dashboard widget builder",
    description="Turns a plain-English request into a validated Dashboard widget configuration that staff preview before pinning.",
    prompt="widget_draft.v1.txt",
    schema=SCHEMA,
    gather=gather,
    fixture=fixture,
    refine=refine,
    graders=(builds_custom_owner_widget,),
    runs="on_demand",
    scope="portfolio",
    budget_s=60,
    max_tokens=1200,
    temperature=0.1,
    takes_input=True,
    project_role=None,
))
