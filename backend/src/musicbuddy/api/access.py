"""FastAPI dependencies for database sessions and authenticated users."""

from __future__ import annotations

from collections.abc import Iterator

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from musicbuddy.api.auth import _require_admin, _require_user
from musicbuddy.core.config import Settings
from musicbuddy.db.models import User


def database(request: Request) -> Iterator[Session]:
    """Yield a request-scoped session, committing on success and rolling back on error."""
    settings: Settings = request.app.state.settings
    if settings.demo_mode:
        raise HTTPException(status_code=409, detail="Database is not available in demo mode")
    factory = request.app.state.session_factory
    if factory is None:
        raise HTTPException(status_code=503, detail="Database is not configured")
    session: Session = factory()
    try:
        yield session
        session.commit()
    except BaseException:
        session.rollback()
        raise
    finally:
        session.close()


def user(request: Request, db: Session = Depends(database)) -> User:
    return _require_user(request, db)


def admin(request: Request, db: Session = Depends(database)) -> User:
    return _require_admin(request, db)
