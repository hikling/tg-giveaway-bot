from aiohttp import web
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from bot.db.base import get_sessionmaker
from bot.db.models import ShopAccount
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
