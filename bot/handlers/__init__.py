from __future__ import annotations

from aiogram import Bot, Router

from bot.handlers.admin_create import build_admin_create_router
from bot.handlers.admin_manage import build_admin_manage_router
from bot.handlers.common import build_group_command_cleanup_router, schedule_command_deletion
from bot.handlers.errors import build_errors_router
from bot.handlers.giveaway_pins import build_giveaway_pin_router
from bot.handlers.join_gate import build_join_gate_router
from bot.handlers.join_members import build_join_members_router
from bot.handlers.participate import build_participate_router
from bot.handlers.points import build_points_router
from bot.handlers.prize import build_prize_admin_router, build_prize_router
from bot.handlers.red_packets import build_red_packet_router
from bot.handlers.robbery import build_robbery_router
from bot.handlers.start import build_start_router


async def _safe_bot_usernames(self: Bot) -> tuple[str, ...]:
    """Work around aiogram 3.34 reading absent User.active_usernames."""
    me = await self.me()
    unique: dict[str, str] = {}
    for username in (me.username, *(getattr(me, "active_usernames", None) or ())):
        if username:
            unique.setdefault(username.lower(), username)
    return tuple(unique.values())


if hasattr(Bot, "usernames"):
    Bot.usernames = _safe_bot_usernames  # type: ignore[method-assign]


def build_router() -> Router:
    root = Router(name="root")
    root.message.middleware(schedule_command_deletion)
    root.include_router(build_giveaway_pin_router())
    root.include_router(build_join_gate_router())
    root.include_router(build_join_members_router())
    root.include_router(build_start_router())
    root.include_router(build_participate_router())
    root.include_router(build_red_packet_router())
    root.include_router(build_robbery_router())
    root.include_router(build_points_router())
    root.include_router(build_admin_create_router())
    root.include_router(build_prize_router())
    root.include_router(build_prize_admin_router())
    root.include_router(build_admin_manage_router())
    root.include_router(build_group_command_cleanup_router())
    root.include_router(build_errors_router())
    return root
