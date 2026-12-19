"""Admin Plex server account mapping API routes (INT-07, USR-01)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from musicbuddy.api import access
from musicbuddy.api.auth import verify_mutation
from musicbuddy.db.listening import Listen, PlexAccount
from musicbuddy.db.models import User
from musicbuddy.listening import record
from musicbuddy.listening.record import attribute_account

router = APIRouter()


class PlexAccountUserOut(BaseModel):
    id: int
    name: str


class PlexAccountOut(BaseModel):
    id: int
    server_account_id: int
    name: str
    plex_account_id: int | None
    mapping: str
    user: PlexAccountUserOut | None
    unattributed_listens: int


class PlexAccountsOut(BaseModel):
    items: list[PlexAccountOut]


class PlexAccountPatchIn(BaseModel):
    user_id: int | None = None
    reset: bool = False


def _serialize(
    account: PlexAccount,
    user: User | None,
    unattributed_listens: int,
) -> PlexAccountOut:
    return PlexAccountOut(
        id=account.id,
        server_account_id=account.server_account_id,
        name=account.name,
        plex_account_id=account.plex_account_id,
        mapping=account.mapping,
        user=(
            PlexAccountUserOut(id=user.id, name=user.name)
            if user is not None
            else None
        ),
        unattributed_listens=unattributed_listens,
    )


def _unattributed_counts(db: Session) -> dict[int, int]:
    rows = db.execute(
        select(Listen.server_account_id, func.count(Listen.id))
        .where(
            Listen.user_id.is_(None),
            Listen.server_account_id.is_not(None),
        )
        .group_by(Listen.server_account_id)
    ).all()
    return {
        int(server_account_id): int(count)
        for server_account_id, count in rows
        if server_account_id is not None
    }


def _unattributed_count(db: Session, server_account_id: int) -> int:
    count = db.scalar(
        select(func.count(Listen.id)).where(
            Listen.server_account_id == server_account_id,
            Listen.user_id.is_(None),
        )
    )
    return int(count or 0)


@router.get("/api/admin/plex-accounts", response_model=PlexAccountsOut)
def list_plex_accounts(
    db: Session = Depends(access.database),
    _admin: User = Depends(access.admin),
) -> PlexAccountsOut:
    accounts = db.scalars(select(PlexAccount).order_by(PlexAccount.id)).all()
    counts = _unattributed_counts(db)
    user_ids = {account.user_id for account in accounts if account.user_id is not None}
    users: dict[int, User] = {}
    if user_ids:
        for user in db.scalars(select(User).where(User.id.in_(user_ids))).all():
            users[user.id] = user
    return PlexAccountsOut(
        items=[
            _serialize(
                account,
                users.get(account.user_id) if account.user_id is not None else None,
                counts.get(account.server_account_id, 0),
            )
            for account in accounts
        ]
    )


@router.patch(
    "/api/admin/plex-accounts/{account_id}",
    response_model=PlexAccountOut,
    dependencies=[Depends(verify_mutation)],
)
def patch_plex_account(
    account_id: int,
    payload: PlexAccountPatchIn,
    db: Session = Depends(access.database),
    _admin: User = Depends(access.admin),
) -> PlexAccountOut:
    account = db.get(PlexAccount, account_id)
    if account is None:
        raise HTTPException(status_code=404, detail="Plex account not found")
    user: User | None = None
    server_account_id = account.server_account_id
    record.lock_account(db, server_account_id)
    account = db.scalar(
        select(PlexAccount)
        .where(PlexAccount.id == account_id)
        .execution_options(populate_existing=True)
    )
    if account is None:
        raise HTTPException(status_code=404, detail="Plex account not found")
    if payload.reset:
        attribute_account(db, server_account_id, None)
        db.flush()
        account = db.scalar(
            select(PlexAccount)
            .where(PlexAccount.id == account_id)
            .execution_options(populate_existing=True)
        )
        if account is None:
            raise HTTPException(status_code=404, detail="Plex account not found")
        account.mapping = "auto"
        account.plex_account_id = None
    else:
        if payload.user_id is not None:
            user = db.get(User, payload.user_id)
            if user is None:
                raise HTTPException(status_code=404, detail="User not found")
        attribute_account(db, server_account_id, payload.user_id)
        db.flush()
        account = db.scalar(
            select(PlexAccount)
            .where(PlexAccount.id == account_id)
            .execution_options(populate_existing=True)
        )
        if account is None:
            raise HTTPException(status_code=404, detail="Plex account not found")
        account.mapping = "manual"
        if payload.user_id is not None:
            user = db.get(User, payload.user_id)
    db.flush()
    return _serialize(
        account,
        user,
        _unattributed_count(db, server_account_id),
    )
