from datetime import UTC, datetime, timedelta

from aiohttp import web
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from bot.db.base import get_sessionmaker
from bot.db.models import ShopAccount, User
from bot.services import points
from bot.web.admin_common import AdminError, read_payload


class ShopRestock(BaseModel):
    model_config = ConfigDict(extra="forbid")
    codes: str = Field(min_length=1, max_length=65_536)


async def _stock_counts(session: AsyncSession) -> dict[str, int]:
    counts = select(
        func.count().filter(points.available_shop().whereclause).label("available"),
        func.count(ShopAccount.claimed_at).label("redeemed"),
        func.count().label("total"),
    ).select_from(ShopAccount)
    return dict((await session.execute(counts)).mappings().one())


async def shop_stock(request: web.Request) -> web.Response:
    async with get_sessionmaker()() as session:
        counts = await _stock_counts(session)
    return web.json_response(counts)


async def redemptions(request: web.Request) -> web.Response:
    raw = request.query.get("page", "1")
    if not raw.isascii() or not raw.isdigit() or len(raw) > 7 or int(raw) < 1:
        raise AdminError("无效的页码。")
    start = points.day_start(datetime.now(UTC))
    filters = (ShopAccount.claimed_at >= start, ShopAccount.claimed_at < start + timedelta(days=1),
               ShopAccount.user_id.is_not(None))
    size = 30
    async with get_sessionmaker()() as session:
        await session.execute(text("BEGIN"))
        total, users = (await session.execute(select(
            func.count(), func.count(func.distinct(ShopAccount.user_id)),
        ).select_from(ShopAccount).where(*filters))).one()
        pages = max(1, (users + size - 1) // size)
        page = min(int(raw), pages)
        rows = (await session.execute(select(ShopAccount.user_id, User.username, func.count())
            .outerjoin(User, User.user_id == ShopAccount.user_id).where(*filters)
            .group_by(ShopAccount.user_id, User.username).order_by(func.count().desc(), ShopAccount.user_id)
            .limit(size).offset((page - 1) * size))).all()
        items = {uid: {"user_id": str(uid), "username": username, "count": count, "times": []}
                 for uid, username, count in rows}
        if items:
            for uid, when in await session.execute(select(ShopAccount.user_id, ShopAccount.claimed_at)
                .where(*filters, ShopAccount.user_id.in_(items)).order_by(ShopAccount.claimed_at.desc())):
                items[uid]["times"].append(when.astimezone(points.BEIJING).strftime("%H:%M:%S"))
    return web.json_response({"date": start.date().isoformat(), "total": total, "users": users,
                              "page": page, "pages": pages, "items": list(items.values())})


async def restock(request: web.Request) -> web.Response:
    payload = await read_payload(request, ShopRestock)
    lines = [line for line in payload.codes.splitlines() if line.strip()]
    async with points.write() as session:
        try:
            added = await points.load_shop_stock(session, lines)
        except points.RuleError as exc:
            raise AdminError(str(exc)) from exc
        counts = await _stock_counts(session)
    return web.json_response({**counts, "added": added, "skipped": len(lines) - added})
