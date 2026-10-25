"""action_cache: the form shape of a page already read, so the same form is not parsed twice.

Keyed by (ATS, fingerprint of the page's controls). The stored schema is used only if it still
validates (at least one field, readable); a new schema replaces an entry only after it validates. A
form whose shape changed gets a different fingerprint, so a stale entry can never be applied to it:
the page is read afresh and the first fill after the change is flagged for full review.
"""

from __future__ import annotations

from pydantic import ValidationError
from sqlalchemy.orm import Session

from applypilot.core.models import ActionCache, utcnow_iso
from applypilot.discovery.base import FormSchema


def get(session: Session, ats: str, fingerprint: str) -> FormSchema | None:
    row = session.get(ActionCache, (ats, fingerprint))
    if row is None:
        return None
    try:
        schema = FormSchema.model_validate_json(row.selector_map)
    except (ValueError, ValidationError):
        return None
    if not schema.readable or not schema.fields:
        return None
    row.last_validated = utcnow_iso()
    return schema


def put(session: Session, ats: str, fingerprint: str, schema: FormSchema) -> bool:
    """Store a schema that validates; returns False (and stores nothing) otherwise."""
    if not schema.readable or not schema.fields:
        return False
    row = session.get(ActionCache, (ats, fingerprint))
    if row is None:
        session.add(
            ActionCache(
                ats=ats, form_signature=fingerprint, selector_map=schema.model_dump_json(),
                last_validated=utcnow_iso(),
            )
        )  # fmt: skip
    else:
        row.selector_map, row.last_validated = schema.model_dump_json(), utcnow_iso()
    return True
