from __future__ import annotations

from aiogram import Bot, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import Message

from bot.db.base import get_sessionmaker
from bot.db.repo import ensure_user, me_participations
from bot.filters.admin import is_admin
from bot.handlers.common import answer_notice, lang_of
from bot.handlers.points import points_menu
from bot.i18n import t
from bot.services.admin_menu import set_admin_menu
from bot.services.scheduler import GiveawayScheduler
from bot.settings import get_settings


async def _send_guide(
    message: Message, scheduler: GiveawayScheduler, *, admin: bool, show_points_menu: bool = False
) -> None:
    text = t("start.admin_guide" if admin else "start.player_guide")
    if show_points_menu and message.chat.type == "private":
        await message.answer(text, reply_markup=points_menu())
    else:
        await answer_notice(message, text, scheduler)


def build_start_router() -> Router:
    router = Router(name="start")

    @router.message(CommandStart())
    async def on_start(message: Message, bot: Bot, scheduler: GiveawayScheduler) -> None:
        if not message.from_user:
            return
        sm = get_sessionmaker()
        async with sm() as session:
            await ensure_user(session, message.from_user.id, message.from_user.username)
            await session.commit()
        settings = get_settings()
        admin = await is_admin(message.from_user.id, settings.admin_ids)
        await _send_guide(message, scheduler, admin=admin, show_points_menu=True)
        if (
            admin and settings.mini_app_base_url
            and message.chat.type == "private"
        ):
            await set_admin_menu(bot, settings, message.from_user.id)

    @router.message(Command("help"))
    async def on_help(message: Message, scheduler: GiveawayScheduler) -> None:
        if message.from_user:
            admin = await is_admin(message.from_user.id, get_settings().admin_ids)
            await _send_guide(message, scheduler, admin=admin)

    @router.message(Command("lang"))
    async def on_lang(message: Message, scheduler: GiveawayScheduler) -> None:
        await answer_notice(message, "本机器人仅支持中文，无需切换语言。", scheduler)

    @router.message(Command("me"))
    async def on_me(message: Message, scheduler: GiveawayScheduler) -> None:
        lang = await lang_of(message.from_user.id)
        sm = get_sessionmaker()
        async with sm() as session:
            rows = await me_participations(session, message.from_user.id, limit=20)
        if not rows:
            await answer_notice(message, t("start.me_empty", lang), scheduler)
            return
        lines = [t("start.me_header", lang, count=len(rows))]
        for _participant, gw in rows:
            lines.append(
                t(
                    "start.me_row",
                    lang,
                    id=gw.id,
                    title=gw.title,
                    status={"running": "进行中", "finished": "已结束", "canceled": "已取消"}.get(
                        gw.status.value if hasattr(gw.status, "value") else gw.status, "未知"
                    ),
                )
            )
        await answer_notice(message, "\n".join(lines), scheduler)

    return router
