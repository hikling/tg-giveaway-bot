"""Admission and short, per-topic batches for personal balance queries."""

import asyncio
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from math import ceil
from time import monotonic

from aiogram.types import Message, ReplyParameters

from bot.db.base import get_sessionmaker
from bot.services import points
from bot.services.scheduler import GiveawayScheduler
from bot.utils.esc import user_mention

COOLDOWN_SECONDS = 45
GROUP_BATCH_SECONDS = 0.15
GROUP_BATCH_SIZE = 16


class WalletQueries:
    def __init__(self) -> None:
        self._expires: OrderedDict[int, float] = OrderedDict()
        self._reminded: set[int] = set()
        self._checkout_offered: set[int] = set()
        self._checking_members: set[int] = set()
        self._groups: dict[tuple[int, int | None], list[Message]] = {}

    def admit(self, user_id: int, *, private_message: bool = False) -> tuple[int, bool]:
        """Return seconds to wait and whether to send the first private reminder."""
        now = monotonic()
        while self._expires and next(iter(self._expires.values())) <= now:
            expired, _ = self._expires.popitem(last=False)
            self._reminded.discard(expired)
            self._checkout_offered.discard(expired)
        if user_id in self._expires:
            remind = private_message and user_id not in self._reminded
            if remind:
                self._reminded.add(user_id)
            return ceil(self._expires[user_id] - now), remind
        # No await between checking and recording admission on the dispatch loop.
        self._expires[user_id] = now + COOLDOWN_SECONDS
        return 0, False

    async def admit_in_group(self, user_id: int, check_member: Callable[[], Awaitable[bool]] | None) -> bool:
        if user_id in self._checking_members or self._expires.get(user_id, 0) > monotonic():
            return False
        if check_member is not None:
            self._checking_members.add(user_id)
            try:
                if not await check_member():
                    return False
            finally:
                self._checking_members.discard(user_id)
        # A private query may have been admitted while Telegram checked membership.
        return self.admit(user_id)[0] == 0

    def offer_checkout(self, user_id: int) -> bool:
        if user_id in self._checkout_offered:
            return False
        self._checkout_offered.add(user_id)
        return True

    async def reply_in_group(self, message: Message, scheduler: GiveawayScheduler) -> None:
        key = (message.chat.id, message.message_thread_id)
        batch = self._groups.get(key)
        if batch is not None and len(batch) < GROUP_BATCH_SIZE:
            batch.append(message)
            return
        batch = [message]
        self._groups[key] = batch
        try:
            await asyncio.sleep(GROUP_BATCH_SECONDS)
        finally:
            if self._groups.get(key) is batch:
                del self._groups[key]
        async with get_sessionmaker()() as session:
            summaries = await points.wallet_summaries(session, [m.from_user.id for m in batch])
        if len(batch) == 1:
            body = summaries[message.from_user.id]
        else:
            body = "\n".join(
                f"{user_mention(m.from_user.id, ' '.join(m.from_user.full_name.split())[:32])}　{summaries[m.from_user.id]}"
                for m in batch
            )
        reply = (ReplyParameters(message_id=message.message_id, allow_sending_without_reply=True)
                 if len(batch) == 1 else None)
        await scheduler.send_balance_reply(message.answer(
            f"{body}\n每人每 {COOLDOWN_SECONDS} 秒可查一次。", reply_parameters=reply,
        ))
