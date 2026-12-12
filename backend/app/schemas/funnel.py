"""
Funnel schemas for request/response validation.
"""
from pydantic import BaseModel, Field, model_validator
from typing import List, Optional
from datetime import datetime


class FunnelStep(BaseModel):
    """One step: a page, where * stands for anything, or a custom event (#209)."""
    step: int = Field(..., ge=1, description="Step number (1, 2, 3, ...)")
    name: str = Field(..., min_length=1, max_length=255, description="Step name")
    path: Optional[str] = Field(None, max_length=500, description="The page, e.g. /pricing or /order/*/done")
    event: Optional[str] = Field(None, max_length=255, description="A custom event's name, e.g. signup")

    @model_validator(mode="after")
    def _a_page_or_an_event(self):
        from app.services.goals_service import normalise_path_pattern

        path = (self.path or "").strip() or None
        event = (self.event or "").strip() or None
        if (path is None) == (event is None):
            raise ValueError(f"Step {self.step} is a page or an event: give one of them")
        if path is not None:
            path = normalise_path_pattern(path)
        if path != self.path:
            self.path = path
        if event != self.event:
            self.event = event
        return self


class CreateFunnelRequest(BaseModel):
    """Request schema for creating a funnel."""
    name: str = Field(..., min_length=1, max_length=255, description="Funnel name")
    steps: List[FunnelStep] = Field(..., min_length=2, max_length=10, description="Funnel steps, 2 to 10")
    ordered: bool = Field(False, description="Count a step only when reached after the step before it")

    class Config:
        json_schema_extra = {
            "example": {
                "name": "Checkout Flow",
                "steps": [
                    {"step": 1, "name": "Landing", "path": "/"},
                    {"step": 2, "name": "Product", "path": "/product"},
                    {"step": 3, "name": "Checkout", "path": "/checkout"},
                    {"step": 4, "name": "Thank You", "path": "/thank-you"}
                ]
            }
        }


class FunnelResponse(BaseModel):
    """Response schema for funnel data."""
    id: int
    website_id: int
    name: str
    steps: List[dict]
    created_at: datetime
    is_active: bool
    ordered: bool = False

    class Config:
        from_attributes = True


class FunnelStatsResponse(BaseModel):
    """Response schema for funnel conversion statistics."""
    funnel_id: int
    funnel_name: str
    total_visitors: int
    ordered: bool = False
    previous: Optional[dict] = None  # the same counts for the period before
    revenue: Optional[dict] = None  # {"orders", "revenue", "currency"} of those who finished
    steps: List[dict]  # [{"step": 1, "name": "Landing", "visitors": 100, "conversion_rate": 100}, ...]

    class Config:
        json_schema_extra = {
            "example": {
                "funnel_id": 1,
                "funnel_name": "Checkout Flow",
                "total_visitors": 1000,
                "steps": [
                    {"step": 1, "name": "Landing", "visitors": 1000, "conversion_rate": 100.0},
                    {"step": 2, "name": "Product", "visitors": 500, "conversion_rate": 50.0},
                    {"step": 3, "name": "Checkout", "visitors": 200, "conversion_rate": 20.0},
                    {"step": 4, "name": "Thank You", "visitors": 150, "conversion_rate": 15.0}
                ]
            }
        }
