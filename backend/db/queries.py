"""Small lookups shared by several routes."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from db.models import Position, User, Watchlist


async def followed_tickers(db: AsyncSession, user: User) -> tuple[set[str], set[str]]:
    """(on the active watchlist, held by this user in an open position)."""
    watched = await db.execute(select(Watchlist.ticker).where(Watchlist.is_active.is_(True)))
    held = await db.execute(select(Position.ticker).where(Position.user_id == user.id, Position.status == "OPEN"))
    return {r[0] for r in watched.all()}, {r[0] for r in held.all()}
