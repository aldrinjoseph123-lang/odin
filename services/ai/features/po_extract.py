"""PO PDF auto-extractor: reads text extracted from an uploaded purchase order
and pre-fills key rollout fields (PO number, PO date, client, vendor, product,
target date, and a price-free scope summary). Staff review and choose what to
apply before saving; nothing is overwritten silently. On demand."""
import re

from services.ai import AIFeature, register
from services.ai.features.sow_plan import MONEY
from services.ai.graders import facts_kept

ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

SCHEMA = {
    "type": "object",
    "required": ["po_number", "po_date", "client", "vendor_name", "product_name", "target_end_date", "scope_summary", "missing_notes"],
    "properties": {
        "po_number": {"type": "string", "maxLength": 100},
        "po_date": {"type": "string", "maxLength": 20},
        "client": {"type": "string", "maxLength": 200},
        "vendor_name": {"type": "string", "maxLength": 120},
        "product_name": {"type": "string", "maxLength": 120},
        "target_end_date": {"type": "string", "maxLength": 20},
        "scope_summary": {"type": "string", "maxLength": 500},
        "missing_notes": {"type": "string", "maxLength": 300},
    },
}


def gather(given=None):
    from services.ai.client import AIError
    text = str((given or {}).get("text") or "").strip()
    filename = str((given or {}).get("filename") or "purchase-order.pdf").strip()[:200]
    if not text:
        raise AIError("No readable text in the uploaded PO document", "skip")
    return {"filename": filename, "text": text[:16_000]}


def refine(inputs, output):
    out = {}
    for key in ("po_number", "client", "vendor_name", "product_name", "missing_notes"):
        out[key] = str(output.get(key) or "").strip()
    for dkey in ("po_date", "target_end_date"):
        val = str(output.get(dkey) or "").strip()
        out[dkey] = val if ISO_DATE.match(val) else ""
    summary = str(output.get("scope_summary") or "").strip()
    # Keep commercial totals out of rollout scope summaries by dropping sentences containing prices.
    if MONEY.search(summary):
        kept = [s.strip() for s in re.split(r"(?<=[.!?])\s+", summary) if s.strip() and not MONEY.search(s)]
        summary = " ".join(kept)
    out["scope_summary"] = summary
    return out


def no_price_in_scope(inputs, out):
    return "a price leaked into scope_summary" if "184" in str(out.get("scope_summary") or "") else None


def fixture():
    return {
        "filename": "Northwind_PO_4418.pdf",
        "text": (
            "PURCHASE ORDER\n"
            "PO Number: PO-2026-4418\n"
            "PO Date: 2026-10-01\n"
            "Bill To / Client: Northwind Clinics\n"
            "Vendor: Contoso\n"
            "Product: Defender for Endpoint\n"
            "Scope: Deploy endpoint detection and response across 500 Windows workstations in Dubai and Abu Dhabi, "
            "including policy tuning and hand-over runbook.\n"
            "Requested Completion Date: 2026-12-15\n"
            "Total Fixed Fee: AED 184,000 (excluding VAT).\n"
        ),
    }


FEATURE = register(AIFeature(
    key="po_extract",
    label="PO details extractor",
    description="Reads an uploaded purchase order and suggests PO number, dates, client, vendor, product and scope summary to pre-fill a new rollout.",
    prompt="po_extract.v1.txt",
    schema=SCHEMA,
    gather=gather,
    fixture=fixture,
    refine=refine,
    graders=(facts_kept("PO-2026-4418", "Northwind", "2026-10-01", "2026-12-15"), no_price_in_scope),
    runs="on_demand",
    scope="portfolio",
    budget_s=90,
    max_tokens=1500,
    temperature=0.1,
    takes_input=True,
    project_role="manage_project",
))
