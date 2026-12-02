"""Coordinate join approvals with changes to the rules for the same group."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from weakref import WeakValueDictionary

from bot.db.base import get_sessionmaker
from bot.db.models import JoinGate


async def get_rule(group_id: int) -> JoinGate | None:
    async with get_sessionmaker()() as session:
        return await session.get(JoinGate, group_id)


class JoinGateAccess:
    def __init__(self) -> None:
        self._admission = asyncio.Lock()
        self._idle = asyncio.Event()
        self._idle.set()
        self._approvals = 0

    @asynccontextmanager
    async def approval(self) -> AsyncIterator[None]:
        # Approvals can run concurrently. Once a rule update begins waiting,
        # later approvals must wait for it to finish before reading the rule.
        async with self._admission:
            self._approvals += 1
            self._idle.clear()
        try:
            yield
        finally:
            self._approvals -= 1
            if not self._approvals:
                self._idle.set()

    @asynccontextmanager
    async def change_rule(self) -> AsyncIterator[None]:
        async with self._admission:
            await self._idle.wait()
            yield


_group_access: WeakValueDictionary[int, JoinGateAccess] = WeakValueDictionary()


def gate_access(group_id: int) -> JoinGateAccess:
    access = _group_access.get(group_id)
    if access is None:
        access = _group_access[group_id] = JoinGateAccess()
    return access
