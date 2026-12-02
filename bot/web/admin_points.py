import asyncio
from datetime import UTC, datetime
from time import monotonic

from aiogram.exceptions import TelegramAPIError
from aiohttp import web

from bot.service_scope import GROUP_ID
from bot.services import points, points_ranking
from bot.web.admin_common import AdminError


class RankingCache:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.next_refresh = 0.0
        self.snapshot = None
        self.stale = False

    async def get(self, bot):
        async with self.lock:
            if monotonic() >= self.next_refresh:
                try:
                    members = await points_ranking.top_members(bot, GROUP_ID)
                except (TelegramAPIError, TimeoutError, points.RuleError):
                    self.stale = True
                else:
                    self.snapshot = {
                        "updated_at": datetime.now(UTC).isoformat(),
                        "items": [{"user_id": str(uid), "name": name, "balance": points.fmt(units)}
                                  for uid, name, units in members],
                    }
                    self.stale = False
                self.next_refresh = monotonic() + 300
            if self.snapshot is None:
                raise AdminError("暂时无法核对群成员，五分钟后自动重试。", 503)
            return {**self.snapshot, "stale": self.stale}


RANKING = web.AppKey("points_ranking", RankingCache)


async def ranking(request: web.Request) -> web.Response:
    return web.json_response(await request.app[RANKING].get(request.app["bot"]))
