"""AI features: one module per feature, each calling services.ai.register()
with its AIFeature spec. Import a new feature module here; the order here is
the order Settings › AI lists them."""
from services.ai.features import weekly_words  # noqa: F401,I001
from services.ai.features import raid_proposals  # noqa: F401
from services.ai.features import health_explained  # noqa: F401
from services.ai.features import portfolio_narrative  # noqa: F401
from services.ai.features import signoff_summary  # noqa: F401
from services.ai.features import customer_words  # noqa: F401
from services.ai.features import sow_plan  # noqa: F401
from services.ai.features import chase_draft  # noqa: F401
from services.ai.features import morning_brief  # noqa: F401
from services.ai.features import catch_up  # noqa: F401
from services.ai.features import sla_calibration  # noqa: F401
from services.ai.features import ask_rollout  # noqa: F401
from services.ai.features import notes_to_tasks  # noqa: F401
from services.ai.features import lessons  # noqa: F401
from services.ai.features import po_extract  # noqa: F401
from services.ai.features import doc_review_check  # noqa: F401
from services.ai.features import rule_draft  # noqa: F401
from services.ai.features import ask_portfolio  # noqa: F401
from services.ai.features import handover_brief  # noqa: F401
from services.ai.features import widget_draft  # noqa: F401
