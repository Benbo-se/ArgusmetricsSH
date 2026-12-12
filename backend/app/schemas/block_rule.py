"""Schemas for a website's blocking rules (#221)."""
from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field, model_validator

from app.services.block_rules import normalise


class BlockRuleCreate(BaseModel):
    """What adding a rule takes. The value comes back normalised."""

    kind: str = Field(..., description="ip, country, path, referrer or hostname")
    value: str = Field(..., max_length=500, description="What the rule matches")
    apply_to_history: bool = Field(
        False, description="Also leave out the matching pageviews already stored. "
                           "Not for an address, which is never stored. Undone by deleting the rule.")

    @model_validator(mode="after")
    def _normalised(self):
        self.value = normalise(self.kind, self.value)
        return self


class BlockRuleResponse(BaseModel):
    id: int
    website_id: int
    kind: str
    value: str
    #: The value as the page shows it: a country with its name.
    label: str
    hits: int
    history_labelled: int = 0
    last_hit_at: Optional[datetime] = None
    created_at: Optional[datetime] = None
