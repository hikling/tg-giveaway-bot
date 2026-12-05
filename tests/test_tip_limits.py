import asyncio

import pytest

from bot.services import points


async def test_admin_tips_preserve_last_ordinary_slot_and_cannot_overdraw(sessionmaker):
    async with points.write() as s:
        await points.change(s, 10, 1000, "fund:admin", "测试")
        for uid in (11, 12, 13):
            await points.change(s, uid, 50, f"fund:{uid}", "测试")
        # An old credit already consumed one of today's slots.
        await points.change(s, 20, 5, "tip:-1:1:in", "收到打赏")

    results = await asyncio.gather(
        points.tip(-1, 2, 10, 20, 500, sender_is_admin=True),
        *(points.tip(-1, uid, uid, 20, 5) for uid in (11, 12, 13)),
        return_exceptions=True,
    )
    assert results[0] is True
    assert results[1:].count(True) == 1
    assert sum(isinstance(r, points.RuleError) and "2 次" in str(r) for r in results) == 2
    assert await points.tip(-1, 3, 10, 20, 500, sender_is_admin=True)
    assert not await points.tip(-1, 3, 10, 20, 500)  # replay after a role change
    with pytest.raises(points.RuleError, match="可用积分不足"):
        await points.tip(-1, 4, 10, 20, 1, sender_is_admin=True)

    async with sessionmaker() as s:
        assert await points.balance(s, 20) == 1010
        assert await points.balance(s, 10) == 0


async def test_admin_recipient_removes_only_the_receiving_limit(sessionmaker):
    async with points.write() as s:
        for uid in range(30, 36):
            await points.change(s, uid, 19, f"fund:{uid}", "测试")
    # A 1.9-point wallet can tip at most 0.1, even when the recipient is an admin.
    with pytest.raises(points.RuleError, match="10%"):
        await points.tip(-1, 1, 30, 40, 2, recipient_is_admin=True)
    for uid in range(30, 33):
        assert await points.tip(-1, uid, uid, 40, 1, recipient_is_admin=True)
    # Exempt receipts keep their original status if the recipient later becomes an ordinary member.
    for uid in (33, 34):
        assert await points.tip(-1, uid, uid, 40, 1)
    with pytest.raises(points.RuleError, match="2 次"):
        await points.tip(-1, 35, 35, 40, 1)
    async with sessionmaker() as s:
        assert await points.balance(s, 40) == 5
