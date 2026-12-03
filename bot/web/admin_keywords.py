from typing import Literal

from aiohttp import web
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from bot.db.base import get_sessionmaker
from bot.db.models import KeywordReply
from bot.services.keyword_replies import cache_for
from bot.web.admin_common import AdminError, read_payload


class RuleInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    action: Literal["save", "remove"]
    id: int | None = Field(default=None, gt=0, le=2**63 - 1)
    keyword: str = Field(default="", max_length=80)
    reply: str = Field(default="", max_length=2000)
    enabled: bool = True


async def rules(request):
    async with get_sessionmaker()() as session:
        rows = await session.scalars(select(KeywordReply).order_by(KeywordReply.id))
        return web.json_response({"items": [
            {"id": row.id, "keyword": row.keyword, "reply": row.reply, "enabled": row.enabled}
            for row in rows
        ]})


async def save(request):
    data = await read_payload(request, RuleInput)
    sm = get_sessionmaker()
    cache = cache_for(sm)
    async with cache.lock:
        try:
            async with sm.begin() as session:
                row = await session.get(KeywordReply, data.id) if data.id is not None else None
                if row is None and (data.id is not None or data.action == "remove"):
                    raise AdminError("规则已被删除，请刷新。", 404)
                if data.action == "remove":
                    await session.delete(row)
                else:
                    if not data.keyword or not data.reply:
                        raise AdminError("请填写关键词（最多 80 字）和回复内容（最多 2000 字）。")
                    if row is None:
                        row = KeywordReply()
                        session.add(row)
                    row.keyword, row.reply, row.enabled = data.keyword, data.reply, data.enabled
        except IntegrityError as exc:
            raise AdminError("相同关键词已经存在，请编辑已有规则。", 409) from exc
        finally:
            cache.active = None
    return web.json_response({"message": "规则已删除。" if data.action == "remove" else "规则已保存。"})
