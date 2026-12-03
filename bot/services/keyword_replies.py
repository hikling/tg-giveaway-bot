"""Literal keyword replies for ordinary messages in the service group."""

import asyncio
from functools import lru_cache

from sqlalchemy import func, select

from bot.db.base import get_sessionmaker
from bot.db.models import KeywordReply


class RuleCache:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.active: tuple[tuple[str, str], ...] | None = None


@lru_cache(maxsize=1)
def cache_for(sessionmaker) -> RuleCache:
    return RuleCache()


async def match_reply(text: str) -> str | None:
    sm = get_sessionmaker()
    cache = cache_for(sm)
    if cache.active is None:
        async with cache.lock:
            if cache.active is None:
                async with sm() as session:
                    rows = await session.execute(
                        select(KeywordReply.keyword, KeywordReply.reply)
                        .where(KeywordReply.enabled.is_(True))
                        .order_by(func.length(KeywordReply.keyword).desc(), KeywordReply.id)
                    )
                    cache.active = tuple((keyword.casefold(), reply) for keyword, reply in rows)
    folded = text.casefold()
    return next((reply for keyword, reply in cache.active if keyword in folded), None)
