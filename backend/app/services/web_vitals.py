"""Page speed from the optional vitals script (#228).

Recording keeps the page, a device type and four numbers, and nothing that
identifies anyone. Reading gives the 75th percentile of each, which is the
figure Google's own thresholds are written against, and a rating:

            good      needs work   poor
  LCP     <= 2.5 s    <= 4 s       above
  INP     <= 200 ms   <= 500 ms    above
  CLS     <= 0.1      <= 0.25      above
  TTFB    <= 0.8 s    <= 1.8 s     above
"""
from datetime import datetime
from typing import Dict, List, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.web_vital import WebVital

#: (good up to, needs work up to) for each metric, in its own unit.
THRESHOLDS = {
    "lcp": (2500, 4000),
    "inp": (200, 500),
    "cls": (0.1, 0.25),
    "ttfb": (800, 1800),
}

#: The highest value kept. A larger one is a tab left in the background or
#: a broken clock, and would drag a percentile with it.
CEILING = {"lcp": 60_000, "inp": 60_000, "ttfb": 60_000, "cls": 10}

#: Pages listed on the card, by how many loads reported.
TOP_PAGES = 8


def rating(metric: str, value) -> Optional[str]:
    if value is None:
        return None
    good, fair = THRESHOLDS[metric]
    return "good" if value <= good else ("needs-work" if value <= fair else "poor")


def device_of(screen_width: Optional[int]) -> Optional[str]:
    """The tracker's own rule: under 768 a phone, under 1024 a tablet."""
    if not screen_width:
        return None
    return "mobile" if screen_width < 768 else ("tablet" if screen_width < 1024 else "desktop")


def page_of(path: str) -> str:
    page = (path or "/").partition("?")[0].partition("#")[0][:2048] or "/"
    if len(page) > 1:
        page = page.rstrip("/") or "/"
    return page


def kept(metric: str, value):
    """A reported value, or None when it is missing or out of range."""
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number < 0 or number > CEILING[metric]:
        return None
    return round(number, 4) if metric == "cls" else int(round(number))


def record(db: Session, website_id: int, path: str, screen_width, lcp, inp, cls, ttfb) -> bool:
    """Store one page load's numbers. False when there is nothing to store."""
    values = {m: kept(m, v) for m, v in (("lcp", lcp), ("inp", inp), ("cls", cls), ("ttfb", ttfb))}
    if all(v is None for v in values.values()):
        return False
    db.add(WebVital(
        website_id=website_id, path=page_of(path), device_type=device_of(screen_width),
        lcp_ms=values["lcp"], inp_ms=values["inp"], cls=values["cls"], ttfb_ms=values["ttfb"],
    ))
    db.commit()
    return True


def _p75(column):
    return func.percentile_cont(0.75).within_group(column)


def summary(db: Session, website_id: int, start: datetime, end: datetime,
            device: Optional[str] = None) -> Optional[Dict]:
    """The 75th percentile of each metric, overall and for the pages with the
    most reports. None when nothing reported in the period."""
    conditions = [WebVital.website_id == website_id, WebVital.timestamp >= start,
                  WebVital.timestamp <= end]
    if device:
        conditions.append(WebVital.device_type == device)
    columns = (
        _p75(WebVital.lcp_ms).label("lcp"), _p75(WebVital.inp_ms).label("inp"),
        _p75(WebVital.cls).label("cls"), _p75(WebVital.ttfb_ms).label("ttfb"),
        func.count(WebVital.id).label("loads"),
    )
    overall = db.query(*columns).filter(*conditions).one()
    if not overall.loads:
        return None

    def numbers(row) -> Dict:
        out = {"loads": row.loads}
        for metric in THRESHOLDS:
            value = getattr(row, metric)
            if value is not None:
                value = round(float(value), 3) if metric == "cls" else int(round(float(value)))
            out[metric] = value
            out[f"{metric}_rating"] = rating(metric, value)
        return out

    pages = db.query(WebVital.path, *columns).filter(*conditions).group_by(WebVital.path)\
        .order_by(func.count(WebVital.id).desc(), WebVital.path).limit(TOP_PAGES).all()
    return {
        **numbers(overall),
        "pages": [{"path": row.path, **numbers(row)} for row in pages],
    }
