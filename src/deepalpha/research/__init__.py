"""Slice specs, thought briefs and decisions, plus source catalog and request validation. Depends on the standard library only.

Other packages import the entries listed in __all__ from here.
"""

from .brief import render_brief, thought_goal
from .cycle import cycle_spec
from .decision import DecisionError, parse_decision
from .digest import digest_fields, digest_spec
from .material import reason_text, render_material
from .handoff import HANDOFF_LIMIT, HandoffTooLarge, render_handoff
from .changes import render_changes
from .report import page_label, render_report
from .record import plan_next, render_decision_record
from .sources import (
    CatalogError, SourceRequestError, is_search_endpoint, match_source, normalize_url, parse_catalog, resolve_request,
)
from .spec import SliceSpecError, child_spec, resume_spec, root_research_spec, root_thought_spec, validate_spec

__all__ = [
    "HANDOFF_LIMIT", "HandoffTooLarge", "render_handoff",
    "DecisionError", "SliceSpecError", "child_spec", "cycle_spec", "digest_fields", "digest_spec", "resume_spec", "parse_decision", "plan_next", "render_brief",
    "reason_text", "render_material", "render_report", "render_changes", "page_label", "render_decision_record", "root_research_spec", "root_thought_spec", "thought_goal",
    "validate_spec", "CatalogError", "SourceRequestError", "is_search_endpoint", "match_source",
    "normalize_url", "parse_catalog", "resolve_request",
]
