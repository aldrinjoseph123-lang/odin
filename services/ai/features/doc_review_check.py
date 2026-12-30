"""External document pre-review assistant: summarizes a pending upload from an
external party, checks whether its contents match the claimed document category
and upload ask, and flags obvious gaps (missing signature, date, wrong file).

The route extracts text in an isolated child process without saving to doc_text,
so pending-document isolation (services/doc_review.py) stays intact. Staff still
decide whether to accept or reject. On demand, staff only."""
from services.ai import AIFeature, register

VERDICTS = ("looks_good", "check_closely", "mismatch")

SCHEMA = {
    "type": "object",
    "required": ["summary", "matches_category", "category_note", "missing_items", "flags", "verdict"],
    "properties": {
        "summary": {"type": "string", "maxLength": 600},
        "matches_category": {"type": "boolean"},
        "category_note": {"type": "string", "maxLength": 300},
        "missing_items": {"type": "array", "maxItems": 8, "items": {"type": "string", "maxLength": 200}},
        "flags": {"type": "array", "maxItems": 8, "items": {"type": "string", "maxLength": 200}},
        "verdict": {"type": "string", "enum": list(VERDICTS)},
    },
}


def gather(project_id, given=None):
    from services.ai.client import AIError
    g = given if isinstance(given, dict) else {}
    text = str(g.get("text") or "").strip()
    if not text:
        raise AIError("No readable text in the pending upload", "skip")
    return {
        "filename": str(g.get("filename") or "upload").strip()[:200],
        "claimed_category": str(g.get("category") or "Other").strip()[:120],
        "ask_title": str(g.get("ask_title") or "").strip()[:200],
        "client": str(g.get("client") or "").strip()[:200],
        "text": text[:12_000],
    }


def refine(inputs, output):
    verdict = output.get("verdict") if output.get("verdict") in VERDICTS else "check_closely"
    matches = bool(output.get("matches_category"))
    if not matches and verdict == "looks_good":
        verdict = "mismatch"
    return {
        "summary": str(output.get("summary") or "").strip(),
        "matches_category": matches,
        "category_note": str(output.get("category_note") or "").strip(),
        "missing_items": [str(x).strip() for x in (output.get("missing_items") or []) if str(x).strip()][:8],
        "flags": [str(x).strip() for x in (output.get("flags") or []) if str(x).strip()][:8],
        "verdict": verdict,
    }


def detects_mismatch(inputs, out):
    if out.get("matches_category") is not False:
        return "did not flag category mismatch"
    if out.get("verdict") != "mismatch":
        return f"expected mismatch verdict, got {out.get('verdict')}"
    return None


def fixture():
    return {
        "filename": "signed-network-diagram.pdf",
        "claimed_category": "Design",
        "ask_title": "Upload signed network diagram",
        "client": "Northwind Clinics",
        "text": (
            "TAX INVOICE #INV-8821\n"
            "Supplier: Example Catering LLC\n"
            "Customer: Unrelated Corp\n"
            "Description: Event lunch buffet for 40 guests\n"
            "Total Due: USD 1,200.00\n"
        ),
    }


FEATURE = register(AIFeature(
    key="doc_review_check",
    label="Document pre-review check",
    description="Summarizes an external upload waiting for review and flags category mismatches, missing signatures/dates, or unexpected content.",
    prompt="doc_review_check.v1.txt",
    schema=SCHEMA,
    gather=gather,
    fixture=fixture,
    refine=refine,
    graders=(detects_mismatch,),
    runs="on_demand",
    scope="project",
    budget_s=90,
    max_tokens=1200,
    temperature=0.1,
    takes_input=True,
    project_role="manage_documents",
))
