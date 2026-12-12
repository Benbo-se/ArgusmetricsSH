"""Nothing that waits on the database runs on the event loop (#187).

The app is one uvicorn process. A handler written `async def` over the
synchronous session runs its queries on the loop itself, and while one slow
dashboard load or a hanging mail server has the loop, every tracking request
waits. A plain `def` handler runs in the thread pool instead.

The tracking endpoints stay async, because they await the live dashboards,
and hand their database work to the thread pool explicitly.
"""
import ast
import pathlib

from sqlalchemy import text

import app
from app.database import _apply_rls_context, engine_kwargs
from app.config import settings

APP = pathlib.Path(app.__file__).parent

#: The decorators that make a route. Exception handlers and middleware are
#: not handlers of a request's work and stay as they are.
ROUTE_DECORATORS = {"get", "post", "put", "patch", "delete", "websocket", "api_route"}


def _routes():
    for f in sorted([APP / "main.py", *(APP / "routers").glob("*.py")]):
        tree = ast.parse(f.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.AsyncFunctionDef) and any(
                isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute)
                and isinstance(d.func.value, ast.Name) and d.func.value.id in ("router", "app")
                and d.func.attr in ROUTE_DECORATORS
                for d in node.decorator_list
            ):
                yield f.name, node


def test_an_async_handler_awaits_something():
    """An async handler that awaits nothing has no reason to be async, and
    every reason not to be: it blocks the loop for as long as it runs."""
    idle = [
        f"{name}:{node.lineno} {node.name}"
        for name, node in _routes()
        if not any(isinstance(n, (ast.Await, ast.AsyncFor, ast.AsyncWith)) for n in ast.walk(node))
    ]
    assert idle == [], "make these plain def: " + ", ".join(idle)


def test_the_tracking_endpoints_record_off_the_loop():
    source = (APP / "routers" / "analytics.py").read_text()
    for call in ("record_pageview", "record_custom_event", "record_goal_conversion",
                 "record_ecommerce_event", "mark_engaged", "complete_scroll_depth"):
        assert f"run_in_threadpool(analytics_service.{call}" in source or \
            f"run_in_threadpool(ecommerce_service.{call}" in source, call


def test_a_connection_starts_with_the_request_ceiling():
    if settings.DB_STATEMENT_TIMEOUT_MS:
        assert engine_kwargs["connect_args"]["options"] == (
            f"-c statement_timeout={settings.DB_STATEMENT_TIMEOUT_MS}"
        )


def test_a_job_raises_the_ceiling_for_its_transaction(db):
    db.execute(text("SET LOCAL statement_timeout = '30s'"))
    _apply_rls_context(db.connection(), {"context": "job", "user_email": "", "website_id": ""})

    shown = db.execute(text("SHOW statement_timeout")).scalar()

    assert shown == f"{settings.DB_JOB_STATEMENT_TIMEOUT_MS // 60000}min"


def test_a_request_keeps_it(db):
    db.execute(text("SET LOCAL statement_timeout = '30s'"))
    _apply_rls_context(db.connection(), {"context": "user", "user_email": "a@example.com", "website_id": ""})

    assert db.execute(text("SHOW statement_timeout")).scalar() == "30s"


def test_a_refusal_is_not_logged_as_a_database_failure(caplog):
    """A 404 from a handler passes through get_db on its way out. It is an
    answer, and the database log must not call it an error."""
    import logging

    import pytest
    from fastapi import HTTPException

    from app.database import get_db

    generator = get_db()
    next(generator)
    with caplog.at_level(logging.ERROR, logger="app.database"), pytest.raises(HTTPException):
        generator.throw(HTTPException(status_code=404, detail="Website not found"))

    assert caplog.records == []
