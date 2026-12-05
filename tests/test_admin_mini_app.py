from __future__ import annotations

import asyncio
import hmac
import json
import re
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlencode
from uuid import uuid4

import pytest_asyncio
from aiogram.exceptions import TelegramBadRequest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select

from bot.db.models import Giveaway, GiveawayStatus, JoinGate, PrizeCode, WinnerLog
from bot.db.repo import (
    add_admin,
    add_participant,
    ban_user,
    ensure_user,
    log_winners,
    mark_winner_notified,
    remove_admin,
)
from bot.prize_policy import CLAIM_WINDOW
from bot.services import points
from bot.services import prize as prize_service
from bot.settings import Settings
from bot.service_scope import GROUP_ID
from bot.web.routes import register_web_routes
from tests.conftest import ADMIN_ID, BOT_ID
from tests.test_named_multi_publish import PostingBot

BOT_TOKEN = "123456789:AAHunit-test-admin-token"
DB_ADMIN_ID = 2002
NON_ADMIN_ID = 2003


def admin_headers(
    user_id: int = ADMIN_ID,
    *,
    token: str = BOT_TOKEN,
    age: timedelta = timedelta(),
) -> dict[str, str]:
    values = {
        "auth_date": str(int((datetime.now(UTC) - age).timestamp())),
        "user": json.dumps({"id": user_id, "first_name": "Test"}),
    }
    check = "\n".join(f"{key}={value}" for key, value in sorted(values.items()))
    key = hmac.digest(b"WebAppData", token.encode(), "sha256")
    values["hash"] = hmac.digest(key, check.encode(), "sha256").hex()
    return {"Authorization": "tma " + urlencode(values)}


@pytest_asyncio.fixture
async def mini_app(sessionmaker):
    bot = PostingBot()
    for uid in (ADMIN_ID, DB_ADMIN_ID):
        bot.set_member(str(GROUP_ID), uid, "member")
    bot.set_member("@news", BOT_ID, "administrator")
    bot.set_member("-100222", BOT_ID, "administrator")
    bot.set_chat_menu_button = AsyncMock()
    scheduler = SimpleNamespace(schedule=Mock(), cancel=Mock())
    app = web.Application()
    app["settings"] = Settings(
        _env_file=None,
        bot_token=BOT_TOKEN,
        admin_ids=[ADMIN_ID],
        mini_app_base_url="https://giveaway.example",
    )
    app["bot"] = bot
    app["scheduler"] = scheduler
    register_web_routes(app)
    async with TestClient(TestServer(app)) as client:
        yield client, bot, scheduler


async def test_enabled_mini_app_serves_page_and_assets(mini_app):
    client, _, _ = mini_app
    response = await client.get("/admin/")
    assert response.status == 200 and response.content_type == "text/html"
    assert response.headers["Cache-Control"] == "no-store"
    page = await response.text()
    assert 'name="prize_mode" value="shared"' not in page
    assert 'type="checkbox" name="publish_to_channels" checked' in page
    expected_assets = {
        "/admin/assets/app.css": {"text/css"},
        "/admin/assets/app.js": {"application/javascript", "text/javascript"},
    }
    for path, content_types in expected_assets.items():
        version = re.search(rf'"{re.escape(path)}\?v=([0-9a-f]{{16}})"', page)
        assert version is not None
        response = await client.get(f"{path}?v={version[1]}")
        assert response.status == 200 and response.content_type in content_types
        content = await response.read()
        assert sha256(content).hexdigest()[:16] == version[1]


async def test_keyword_rules_apply_immediately_and_require_current_membership(mini_app):
    from bot.services.keyword_replies import match_reply

    client, bot, _ = mini_app
    url = "/admin/api/keywords"
    headers = admin_headers()

    async def save(keyword, reply, **fields):
        return await client.post(url, headers=headers, json={
            "action": "save", "keyword": keyword, "reply": reply, **fields,
        })

    assert await match_reply("VIP 兑换") is None
    assert (await save("VIP", "普通")).status == 200
    assert (await save("VIP 兑换", "<b>详情</b>")).status == 200
    assert (await save("vIp", "重复")).status == 409
    assert await match_reply("怎么进行 vIp 兑换？") == "<b>详情</b>"
    rows = (await (await client.get(url, headers=headers)).json())["items"]
    assert [row["keyword"] for row in rows] == ["VIP", "VIP 兑换"]
    short_id, long_id = [r["id"] for r in rows]
    assert (await save("VIP 兑换", "新内容", id=long_id, enabled=False)).status == 200
    assert await match_reply("VIP 兑换") == "普通"
    assert (await save("VIP 兑换", "新内容", id=long_id)).status == 200
    assert await match_reply("VIP 兑换") == "新内容"
    bot.set_member(str(GROUP_ID), ADMIN_ID, "left")
    assert (await client.get(url, headers=headers)).status == 403
    assert (await save("VIP", "越权更新", id=short_id)).status == 403
    assert (await client.post(url, headers=headers, json={"action": "remove", "id": long_id})).status == 403
    assert await match_reply("VIP 兑换") == "新内容"
    bot.set_member(str(GROUP_ID), ADMIN_ID, "member")
    assert (await client.post(url, headers=headers, json={"action": "remove", "id": long_id})).status == 200
    assert await match_reply("VIP 兑换") == "普通"
    assert (await save("到账", "新规则")).status == 200
    assert (await save("VIP 兑换", "过期编辑", id=long_id)).status == 404
    assert await match_reply("到账") == "新规则"


async def test_gate_distribution_counts_only_verified_and_uses_upper_middle(sessionmaker, new_giveaway):
    from bot.db.repo import ParticipantDistribution, participant_distribution

    gid = await new_giveaway()
    async with sessionmaker.begin() as session:
        assert await participant_distribution(session, gid, 30) is None
        for uid in (50, 10, 40, 20):
            await add_participant(session, giveaway_id=gid, user_id=uid, username=None)
        await add_participant(session, giveaway_id=gid, user_id=1, username=None, verified=False)
        assert await participant_distribution(session, gid, 40) == ParticipantDistribution(4, 10, 40, 50, 2)


async def test_admin_panel_waits_for_the_draw_before_showing_results(mini_app, sessionmaker, new_giveaway):
    client, _, _ = mini_app
    gid = await new_giveaway(draw_seed="hidden-until-draw")
    async with sessionmaker.begin() as session:
        (await session.get(Giveaway, gid)).status = GiveawayStatus.finished
        await log_winners(session, gid, [(10, "Steam card")])
    path = f"/admin/api/giveaways/{gid}"
    detail = await (await client.get(path, headers=admin_headers())).json()
    page = await (await client.get(path + "/winners", headers=admin_headers())).json()
    assert detail["draw_seed"] is None and detail["winners"] == page["winners"] == []
    assert not detail["tiers"][0]["rerollable"]


async def test_paged_winners_and_legacy_detail_show_all_current_rows(mini_app, sessionmaker, new_giveaway):
    from bot.db.models import PrizeClaim

    client, _, _ = mini_app
    gid = await new_giveaway(prize_mode="unique", end_at=datetime.now(UTC) - CLAIM_WINDOW - timedelta(days=1))
    other = await new_giveaway()
    async with sessionmaker.begin() as session:
        gw = await session.get(Giveaway, gid)
        gw.status = GiveawayStatus.finished
        rows = await log_winners(session, gid, [(uid, "Steam card") for uid in range(1, 54)])
        rows[0].replaced_at = datetime.now(UTC)
        rows[-1].drawn_at -= CLAIM_WINDOW
        await mark_winner_notified(session, rows[-1].id, ok=False, error="DM closed")
        await ensure_user(session, 53, "last")
        code = PrizeCode(giveaway_id=gid, tier_name="Steam card", code="private-test-account")
        session.add(code)
        await session.flush()
        session.add(PrizeClaim(giveaway_id=gid, user_id=2, tier_name="Steam card", code_id=code.id))
        await log_winners(session, other, [(99, "Steam card")])
    path = f"/admin/api/giveaways/{gid}"
    headers = admin_headers()
    first = await (await client.get(path + "?winners=page", headers=headers)).json()
    assert [row["user_id"] for row in first["winners"]] == [str(uid) for uid in range(2, 52)]
    assert first["winners"][0]["claimed"] and not first["tiers"][0]["rerollable"]
    assert first["pending_notifications"] == 50
    next_url = path + "/winners?after=" + str(first["next_winner_after"])
    assert (await client.get(next_url)).status == 401
    last = await (await client.get(next_url, headers=headers)).json()
    assert last["next_winner_after"] is None
    assert [row["user_id"] for row in last["winners"]] == ["52", "53"]
    assert last["winners"][-1]["claim_expired"]
    assert last["winners"][-1]["username"] == "last" and last["winners"][-1]["notify_error"] == "DM closed"
    legacy = await (await client.get(path, headers=headers)).json()
    assert legacy["winners"] == first["winners"] + last["winners"]
    hidden = await (await client.get(f"/admin/api/giveaways/{other}/winners", headers=headers)).json()
    assert hidden == {"winners": [], "next_winner_after": None}
    assert (await client.get(path + "/winners?after=-1", headers=headers)).status == 400


async def test_admin_rank_is_shared_for_five_minutes_and_survives_lookup_failure(mini_app, monkeypatch):
    from bot.web import admin_points

    client, _, _ = mini_app
    path = "/admin/api/points-ranking"
    timer = [100.0]
    monkeypatch.setattr(admin_points, "monotonic", lambda: timer[0])
    lookup = AsyncMock(side_effect=[[(12, "小明", 125)], [(12, "小明", 120)], points.RuleError("稍后重试")])
    monkeypatch.setattr(admin_points.points_ranking, "top_members", lookup)
    assert (await client.get(path)).status == 401
    assert (await client.get(path, headers=admin_headers(NON_ADMIN_ID))).status == 403
    results = await asyncio.gather(*(client.get(path, headers=admin_headers()) for _ in range(3)))
    for response in results:
        assert (await response.json())["items"] == [{"user_id": "12", "name": "小明", "balance": "12.5"}]
    timer[0] += 299
    await client.get(path, headers=admin_headers())
    assert lookup.await_count == 1
    timer[0] += 1
    refreshed = await (await client.get(path, headers=admin_headers())).json()
    assert refreshed["items"][0]["balance"] == "12" and not refreshed["stale"]
    timer[0] += 300
    cached = await (await client.get(path, headers=admin_headers())).json()
    assert cached == {**refreshed, "stale": True} and lookup.await_count == 3


async def test_redemption_log_groups_only_todays_completed_shop_claims(mini_app, sessionmaker):
    from bot.db.models import ShopAccount

    client, _, _ = mini_app
    path = "/admin/api/redemptions"
    assert (await client.get(path)).status == 401
    assert (await client.get(path, headers=admin_headers(NON_ADMIN_ID))).status == 403
    assert (await client.get(path + "?page=0", headers=admin_headers())).status == 400
    start = points.day_start(datetime.now(UTC))
    async with sessionmaker.begin() as session:
        await ensure_user(session, 41, "tester")
        times = [(41, start), (41, start + timedelta(minutes=1)), (41, start - timedelta(seconds=1)),
                 (41, start + timedelta(days=1)), (None, None)]
        times.extend((i, start) for i in range(101, 131))
        session.add_all(ShopAccount(code=f"secret-item-{i}", user_id=uid, claimed_at=t)
                        for i, (uid, t) in enumerate(times))
    first = await (await client.get(path, headers=admin_headers())).json()
    assert first["date"] == start.date().isoformat() and first["total"] == 32 and first["users"] == 31
    assert first["items"][0] == {"user_id": "41", "username": "tester", "count": 2, "times": ["00:01:00", "00:00:00"]}
    assert len(first["items"]) == 30 and "secret-item" not in str(first)
    second = await (await client.get(path + "?page=2", headers=admin_headers())).json()
    assert second["page"] == second["pages"] == 2
    assert [row["user_id"] for row in second["items"]] == ["130"]


async def test_disabled_mini_app_preserves_health_route():
    app = web.Application()
    app["settings"] = Settings(_env_file=None, bot_token=BOT_TOKEN, mini_app_base_url="")
    register_web_routes(app)
    async with TestClient(TestServer(app)) as client:
        response = await client.get("/healthz")
        assert response.status == 200 and await response.text() == "ok"
        assert (await client.get("/admin/")).status == 404
        assert (await client.get("/admin/api/access")).status == 404


def _mock_join_gate_chats(bot, *, group_type="supergroup"):
    group = SimpleNamespace(id=-100200, type=group_type, title="交流区", username="club")
    public = SimpleNamespace(id=-100201, type="channel", title="公告频道", username="news")
    private = SimpleNamespace(id=-100202, type="channel", title="内部频道", username=None)
    chats = {group.id: group, "@club": group, public.id: public, "@news": public, private.id: private}
    bot.get_chat = AsyncMock(side_effect=chats.__getitem__)
    bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(
        status="administrator", can_invite_users=True, can_restrict_members=True,
    ))
    link = SimpleNamespace(invite_link="https://t.me/+requestlink", is_revoked=False)
    bot.create_chat_invite_link = AsyncMock(return_value=link)
    bot.edit_chat_invite_link = AsyncMock(return_value=link)
    bot.revoke_chat_invite_link = AsyncMock()


async def test_join_gate_admin_creates_one_link_resolves_channels_and_removes_rule(mini_app, sessionmaker):
    client, bot, _ = mini_app
    _mock_join_gate_chats(bot)
    path = "/admin/api/join-gates"
    payload = {"action": "save", "group": "@club", "channels": "@news\n内部频道 | https://t.me/+internal | -100202"}
    assert (await client.get(path)).status == 401
    assert (await client.get(path, headers=admin_headers(NON_ADMIN_ID))).status == 403
    unauthorized = await client.post(path, headers=admin_headers(NON_ADMIN_ID), json=payload)
    assert unauthorized.status == 403
    bot.create_chat_invite_link.assert_not_awaited()

    headers = admin_headers()
    results = await asyncio.gather(*(client.post(path, headers=headers, json=payload) for _ in range(2)))
    assert all(response.status == 200 for response in results)
    assert (await results[0].json())["warning"] is None
    bot.create_chat_invite_link.assert_awaited_once_with(
        -100200, name="入群验证", creates_join_request=True, request_timeout=5,
    )
    bot.edit_chat_invite_link.assert_awaited_once_with(
        -100200, "https://t.me/+requestlink", name="入群验证", creates_join_request=True, request_timeout=5,
    )
    async with sessionmaker() as session:
        rule = await session.get(JoinGate, -100200)
        assert rule.channels == ["-100201|https://t.me/news|公告频道", "-100202|https://t.me/+internal|内部频道"]

    response = await client.get(path, headers=headers)
    assert response.headers["Cache-Control"] == "no-store"
    assert (await response.json())["items"] == [{
        "chat_id": "-100200", "title": "交流区", "invite_link": "https://t.me/+requestlink",
        "channels": "公告频道 | https://t.me/news | -100201\n内部频道 | https://t.me/+internal | -100202",
    }]
    for _ in range(2):
        response = await client.post(path, headers=headers, json={"action": "remove", "group": "-100200"})
        assert response.status == 200
    bot.revoke_chat_invite_link.assert_awaited_once_with(-100200, "https://t.me/+requestlink", request_timeout=5)
    assert await (await client.get(path, headers=headers)).json() == {"items": []}


async def test_join_gate_supergroup_needs_no_approval_link(mini_app):
    client, bot, _ = mini_app
    _mock_join_gate_chats(bot)
    bot.get_chat_member.return_value.can_invite_users = False
    path = "/admin/api/join-gates"
    headers = admin_headers()
    payload = {"action": "save", "group": "@club", "channels": "@news"}

    response = await client.post(path, headers=headers, json=payload)
    assert response.status == 200
    body = await response.json()
    assert body["warning"] is None and body["item"]["invite_link"] == ""
    bot.create_chat_invite_link.assert_not_awaited()

    remove = {"action": "remove", "group": "-100200"}
    assert (await client.post(path, headers=headers, json=remove)).status == 200
    bot.revoke_chat_invite_link.assert_not_awaited()

    assert (await client.post(path, headers=headers, json=payload)).status == 200
    bot.get_chat_member.return_value.can_invite_users = True
    response = await client.post(path, headers=headers, json=payload)
    assert response.status == 200 and (await response.json())["item"]["invite_link"] == "https://t.me/+requestlink"
    bot.create_chat_invite_link.assert_awaited_once()
    bot.edit_chat_invite_link.assert_not_awaited()

    bot.get_chat_member.return_value.can_invite_users = False
    response = await client.post(path, headers=headers, json=payload)
    assert response.status == 200
    body = await response.json()
    assert body["item"]["invite_link"] == "https://t.me/+requestlink"
    assert "原审批链接仍保留" in body["warning"]


async def test_join_gate_basic_group_still_requires_an_approval_link(mini_app):
    client, bot, _ = mini_app
    _mock_join_gate_chats(bot, group_type="group")
    bot.get_chat_member.return_value.can_restrict_members = False
    bot.get_chat_member.return_value.can_invite_users = False
    path = "/admin/api/join-gates"
    headers = admin_headers()
    save = {"action": "save", "group": "-100200", "channels": "@news"}

    response = await client.post(path, headers=headers, json=save)
    assert response.status == 400 and "邀请用户" in (await response.json())["error"]

    bot.get_chat_member.return_value.can_invite_users = True
    response = await client.post(path, headers=headers, json=save)
    assert response.status == 200 and "基础群请使用下方审批链接" in (await response.json())["warning"]


async def test_join_gate_checks_permissions_and_public_channel_link_binding(mini_app):
    client, bot, _ = mini_app
    _mock_join_gate_chats(bot)
    path = "/admin/api/join-gates"
    headers = admin_headers()
    payload = {"action": "save", "group": "-100200", "channels": "@news"}
    bot.get_chat_member.return_value.can_restrict_members = False
    response = await client.post(path, headers=headers, json=payload)
    assert response.status == 400 and "封禁用户" in (await response.json())["error"]
    bot.get_chat_member.return_value.can_restrict_members = True

    for channels, expected in [
        ("@club", "不是频道"),
        ("-100202", "邀请链接"),
        ("内部频道 | https://t.me/news | -100202", "不匹配"),
        ("内部频道 | https://t.me/news/42 | -100202", "邀请链接"),
    ]:
        response = await client.post(path, headers=headers, json={**payload, "channels": channels})
        assert response.status == 400 and expected in (await response.json())["error"]

    async def permissions(chat_id, _user_id):
        if chat_id == -100201:
            return SimpleNamespace(status="member")
        return SimpleNamespace(status="administrator", can_invite_users=True, can_restrict_members=True)

    bot.get_chat_member.side_effect = permissions
    response = await client.post(path, headers=headers, json=payload)
    assert response.status == 400 and "频道 @news 的管理员" in (await response.json())["error"]
    bot.create_chat_invite_link.assert_not_awaited()


async def test_join_gate_replaces_expired_link_and_retains_rule_if_revocation_fails(mini_app):
    client, bot, _ = mini_app
    _mock_join_gate_chats(bot)
    path = "/admin/api/join-gates"
    headers = admin_headers()
    save = {"action": "save", "group": "-100200", "channels": "@news"}
    assert (await client.post(path, headers=headers, json=save)).status == 200

    bot.edit_chat_invite_link.side_effect = TelegramBadRequest(Mock(), "INVITE_HASH_EXPIRED")
    bot.create_chat_invite_link.return_value = SimpleNamespace(invite_link="https://t.me/+replacement")
    response = await client.post(path, headers=headers, json=save)
    assert response.status == 200
    assert (await response.json())["item"]["invite_link"] == "https://t.me/+replacement"

    remove = {"action": "remove", "group": "-100200"}
    bot.revoke_chat_invite_link.side_effect = TelegramBadRequest(Mock(), "CHAT_ADMIN_REQUIRED")
    response = await client.post(path, headers=headers, json=remove)
    assert response.status == 502 and "邀请用户权限" in (await response.json())["error"]
    response = await client.get(path, headers=headers)
    assert (await response.json())["items"][0]["invite_link"] == "https://t.me/+replacement"

    bot.revoke_chat_invite_link.side_effect = TelegramBadRequest(Mock(), "INVITE_HASH_EXPIRED")
    assert (await client.post(path, headers=headers, json=remove)).status == 200
    bot.revoke_chat_invite_link.assert_awaited_with(-100200, "https://t.me/+replacement", request_timeout=5)
    assert await (await client.get(path, headers=headers)).json() == {"items": []}


async def test_join_gate_keeps_rule_if_verification_limits_cannot_be_released(mini_app, monkeypatch):
    from bot.web import admin_join_gate

    client, bot, _ = mini_app
    _mock_join_gate_chats(bot)
    path = "/admin/api/join-gates"
    headers = admin_headers()
    save = {"action": "save", "group": "-100200", "channels": "@news"}
    assert (await client.post(path, headers=headers, json=save)).status == 200

    cleanup = AsyncMock(return_value=False)
    monkeypatch.setattr(admin_join_gate, "release_group_restrictions", cleanup)
    response = await client.post(path, headers=headers, json={"action": "remove", "group": "-100200"})
    assert response.status == 502 and "验证发言限制未解除" in (await response.json())["error"]
    cleanup.assert_awaited_once_with(bot, -100200)
    bot.revoke_chat_invite_link.assert_not_awaited()
    assert (await (await client.get(path, headers=headers)).json())["items"][0]["chat_id"] == "-100200"


async def test_join_gate_rule_changes_wait_for_concurrent_approvals(mini_app):
    from bot.handlers.join_gate import _verify

    client, bot, _ = mini_app
    _mock_join_gate_chats(bot)
    path = "/admin/api/join-gates"
    headers = admin_headers()
    save = {"action": "save", "group": "-100200", "channels": "@news"}
    assert (await client.post(path, headers=headers, json=save)).status == 200

    admitted = asyncio.Queue()
    approvals_finished = asyncio.Event()

    async def approve(chat_id, uid, *, request_timeout):
        admitted.put_nowait(uid)
        await approvals_finished.wait()
        return True

    bot.approve_chat_join_request = AsyncMock(side_effect=approve)
    async with asyncio.timeout(3), asyncio.TaskGroup() as jobs:
        first = jobs.create_task(_verify(bot, -100200, 10001))
        second = jobs.create_task(_verify(bot, -100200, 10002))
        assert {await admitted.get(), await admitted.get()} == {10001, 10002}

        remove = jobs.create_task(client.post(path, headers=headers, json={**save, "action": "remove"}))
        await asyncio.wait((remove,), timeout=0.1)
        bot.revoke_chat_invite_link.assert_not_awaited()
        approvals_finished.set()

    assert first.result()[0] == second.result()[0] == "approved"
    assert remove.result().status == 200
    assert await _verify(bot, -100200, 10003) == ("disabled", None)


async def test_reroll_retries_from_web_and_bot_only_replace_once(mini_app, sessionmaker, new_giveaway):
    from aiogram.filters import CommandObject

    from bot.db.repo import list_winners
    from bot.handlers.admin_manage import build_admin_manage_router

    gid = await new_giveaway(end_at=datetime.now(UTC) - timedelta(minutes=1))
    async with sessionmaker() as session:
        gw = await session.get(Giveaway, gid)
        gw.status = GiveawayStatus.finished
        for uid in range(10, 14):
            await add_participant(session, giveaway_id=gid, user_id=uid, username=None)
        await log_winners(session, gid, [(10, "Steam card")])
        await session.commit()

    client, bot, scheduler = mini_app
    path = f"/admin/api/giveaways/{gid}/actions"
    payload = {"action": "reroll", "tier": "Steam card"}
    assert (await client.post(path, headers=admin_headers(), json=payload)).status == 400
    payload["request_id"] = str(uuid4())
    results = await asyncio.gather(*(
        client.post(path, headers=admin_headers(), json=payload) for _ in range(2)
    ))
    assert all(response.status == 200 for response in results)
    messages = [(await response.json())["message"] for response in results]
    assert sum("已处理" in message for message in messages) == 1
    assert len(bot.sent) == 1

    reroll = next(
        handler.callback for handler in build_admin_manage_router().message.handlers
        if handler.callback.__name__ == "on_reroll"
    )
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=ADMIN_ID), chat=SimpleNamespace(id=-123, type="group"),
        answer=AsyncMock(), message_id=12,
    )
    scheduler.schedule_group_message_deletion = Mock()
    cmd = CommandObject(command="reroll", args=f"{gid} Steam card")
    await asyncio.gather(reroll(message, cmd, bot, scheduler), reroll(message, cmd, bot, scheduler))
    assert len(bot.sent) == 2
    assert any("已经处理" in call.args[0] for call in message.answer.await_args_list)
    message.message_id += 1
    await reroll(message, cmd, bot, scheduler)
    assert len(bot.sent) == 3
    async with sessionmaker() as session:
        assert len(await list_winners(session, gid, include_replaced=True)) == 4
        assert len(await list_winners(session, gid)) == 1


async def test_signed_identity_is_required_and_current_admin_membership_is_checked(
    mini_app, sessionmaker
):
    client, _, _ = mini_app
    path = "/admin/api/access"
    denied = [
        ({}, 401),
        (admin_headers(token="123456789:AAHunit-test-forged"), 401),
        (admin_headers(age=timedelta(days=1)), 401),
        (admin_headers(NON_ADMIN_ID), 403),
    ]
    for headers, status in denied:
        response = await client.get(path, headers=headers)
        assert response.status == status
        assert response.headers["Cache-Control"] == "no-store"
        assert "error" in await response.json()

    response = await client.post(
        path,
        headers=admin_headers(NON_ADMIN_ID),
        json={"action": "add-admin", "user_id": str(NON_ADMIN_ID)},
    )
    assert response.status == 403
    async with sessionmaker() as session:
        await add_admin(session, DB_ADMIN_ID, added_by=ADMIN_ID)
        await session.commit()
    for user_id in (ADMIN_ID, DB_ADMIN_ID):
        response = await client.get(path, headers=admin_headers(user_id))
        assert response.status == 200
        data = await response.json()
        assert data["admins"] == [
            {"id": str(DB_ADMIN_ID), "configured": False},
            {"id": str(ADMIN_ID), "configured": True},
        ]
    async with sessionmaker() as session:
        await remove_admin(session, DB_ADMIN_ID)
        await session.commit()
    response = await client.get(path, headers=admin_headers(DB_ADMIN_ID))
    assert response.status == 403


async def test_create_preview_retry_and_republish_use_same_giveaway(mini_app, sessionmaker):
    client, bot, scheduler = mini_app
    bot.fail_for.add(-100222)
    headers = admin_headers()
    draft = {
        "title": "同场抽奖",
        "guarantee_codes": "private-bonus-01",
        "channels": "官方频道 | https://t.me/news",
        "groups": "交流群 | https://t.me/+invite | -100222",
        "condition": "2h或满100人",
        "prize_mode": "unique",
        "tiers": [{"name": "一档", "count": 2, "codes": "A\n A \n\nB"}],
    }
    response = await client.post("/admin/api/create/preview", headers=headers, json=draft)
    assert response.status == 200, await response.text()
    preview = await response.json()
    assert preview["tiers"] == [{"name": "一档", "count": 2, "inventory": 2}]
    post_preview = preview["post_preview"]
    assert "<b>🏆 奖项</b>\n<blockquote>✦ 一档 × 2 个名额</blockquote>" in post_preview
    assert "<b>📦 领取方式</b>　一人一码" in post_preview
    assert "48 小时" in post_preview and "自动回收" in post_preview
    assert "\n\n<b>🏁 开奖</b>\n" in post_preview
    assert "\n\n<b>📝 报名步骤</b>\n" in post_preview
    assert '<a href="https://t.me/news">官方频道</a>' in post_preview
    assert set(preview["destinations"]) == {"官方频道", "交流群"}
    assert not bot.sent
    async with sessionmaker() as session:
        assert not (await session.scalars(select(Giveaway))).all()

    payload = {**draft, "condition": preview["fixed_condition"], "request_id": str(uuid4())}
    responses = await asyncio.gather(
        client.post("/admin/api/create", headers=headers, json=payload),
        client.post("/admin/api/create", headers=headers, json=payload),
    )
    assert all(response.status == 200 for response in responses)
    created, replay = [await response.json() for response in responses]
    gid = created["id"]
    assert created == replay == {
        "id": gid, "sent": 1, "failed": ["交流群"], "pin_pending": [],
        "discussion_pending": [], "canceled": False,
    }
    assert [chat_id for chat_id, _, _ in bot.sent] == [-100111]
    async with sessionmaker() as session:
        assert [gw.id for gw in await session.scalars(select(Giveaway))] == [gid]
        from bot.db.models import PointsAccount
        assert list(await session.scalars(select(PointsAccount.code))) == ["private-bonus-01"]
        assert "private-bonus-01" not in post_preview
        assert sorted(await session.scalars(select(PrizeCode.code))) == ["A", "B"]
        gw = await session.get(Giveaway, gid)
        assert gw.target_participants == 100
        assert preview["fixed_condition"] == gw.end_at.strftime("%Y-%m-%d %H:%M:%SZ") + "或满100人"
        expected_post = post_preview.replace("抽奖 #预览</i>", f"抽奖 #{gid}</i>", 1)
        expected_post = expected_post.replace(f"<code>{'0' * 64}</code>", f"<code>{gw.draw_commit}</code>", 1)
        assert bot.sent[0][1] == expected_post
    scheduler.schedule.assert_called_once_with(gid, gw.end_at, "either")

    bot.fail_for.clear()
    response = await client.post(
        f"/admin/api/giveaways/{gid}/actions", headers=headers, json={"action": "republish"}
    )
    assert response.status == 200 and (await response.json())["count"] == 2
    assert [chat_id for chat_id, _, _ in bot.sent] == [-100111, -100222]


async def test_channel_membership_without_channel_publish_and_separate_pin_retry(mini_app):
    client, bot, _ = mini_app
    headers = admin_headers()
    draft = {
        "title": "群内抽奖", "channels": "官方频道 | https://t.me/news",
        "groups": "交流群 | https://t.me/+invite | -100222", "publish_to_channels": False,
        "condition": "2h", "prize_mode": "unique", "tiers": [{"name": "奖品", "count": 1}],
    }
    member = bot.get_chat_member

    async def get_chat_member(ref, uid):
        if uid == BOT_ID and ref == "@news":
            return SimpleNamespace(status="administrator", can_post_messages=False)
        return await member(ref, uid)

    bot.get_chat_member = get_chat_member
    send = bot.send_message

    async def send_message(chat_id, text, **kwargs):
        message = await send(chat_id, text, **kwargs)
        message.chat.type = (await bot.get_chat(chat_id)).type
        return message

    bot.send_message = send_message
    bot.pin_chat_message = AsyncMock(side_effect=TelegramBadRequest("pinChatMessage", "no permission"))
    create_url = "/admin/api/create"

    request = {**draft, "request_id": str(uuid4())}
    for path, body in [(create_url + "/preview", draft), (create_url, request)]:
        rejected = await client.post(path, headers=headers, json={**body, "groups": ""})
        assert rejected.status == 400 and "群组" in (await rejected.json())["error"]
    assert not bot.sent

    response = await client.post(create_url + "/preview", headers=headers, json=draft)
    assert response.status == 200, await response.text()
    preview = await response.json()
    assert preview["destinations"] == ["交流群"]
    assert preview["channels"] == ["官方频道"]
    assert "https://t.me/news" in preview["post_preview"]

    response = await client.post(create_url, headers=headers, json=request)
    assert response.status == 200, await response.text()
    result = await response.json()
    assert result["pin_pending"] == ["交流群"]
    assert result["sent"] == 1 and not result["failed"]
    detail_url = f"/admin/api/giveaways/{result['id']}"
    detail = await (await client.get(detail_url, headers=headers)).json()
    assert detail["channels"] == ["官方频道"] and detail["groups"] == ["交流群"]
    assert [(post["name"], post["sent"], post["pin_pending"]) for post in detail["posts"]] == [
        ("交流群", True, True)
    ]
    bot.pin_chat_message.side_effect = None
    retry = await client.post(detail_url + "/actions", headers=headers, json={"action": "republish"})
    assert retry.status == 200, await retry.text()
    posts = (await (await client.get(detail_url, headers=headers)).json())["posts"]
    assert len(posts) == 1 and not posts[0]["pin_pending"]
    assert [chat for chat, _, _ in bot.sent] == [-100222]
    assert bot.pin_chat_message.await_count == 2


async def test_existing_giveaway_can_be_restocked_and_canceled(mini_app, new_giveaway):
    client, _, scheduler = mini_app
    gid = await new_giveaway(prize_mode="unique")
    headers = admin_headers()
    path = f"/admin/api/giveaways/{gid}"
    action = {"tier": "Steam card", "codes": "same\n\n same \nanother"}
    response = await client.post(
        path + "/actions", headers=headers, json={**action, "action": "stock-preview"}
    )
    assert response.status == 200 and (await response.json())["count"] == 2
    response = await client.get(path, headers=headers)
    assert (await response.json())["tiers"][0]["total"] == 0
    response = await client.post(
        path + "/actions", headers=headers, json={**action, "action": "add-stock"}
    )
    assert response.status == 200 and (await response.json())["count"] == 2
    response = await client.get(path, headers=headers)
    assert (await response.json())["tiers"][0]["remaining"] == 2

    response = await client.post(path + "/actions", headers=headers, json={"action": "cancel"})
    assert response.status == 200
    scheduler.cancel.assert_called_once_with(gid)
    response = await client.get(path, headers=headers)
    assert (await response.json())["status"] == "canceled"


async def test_shop_stock_admin_auth_and_atomic_validation(mini_app):
    client, _, _ = mini_app
    path = "/admin/api/shop-stock"
    for headers, expected in [({}, 401), (admin_headers(NON_ADMIN_ID), 403)]:
        assert (await client.get(path, headers=headers)).status == expected
        response = await client.post(path, headers=headers, json={"codes": "private-code"})
        assert response.status == expected
        assert "private-code" not in await response.text()

    for codes in ["\n  \n", "private-code\n" + "x" * 2001]:
        response = await client.post(path, headers=admin_headers(), json={"codes": codes})
        assert response.status == 400
        assert "private-code" not in await response.text()
    response = await client.get(path, headers=admin_headers())
    assert response.status == 200 and response.headers["Cache-Control"] == "no-store"
    assert await response.json() == {"available": 0, "redeemed": 0, "total": 0}


async def test_shop_stock_retries_and_redemption_use_only_the_independent_pool(mini_app, new_giveaway):
    client, _, _ = mini_app
    path = "/admin/api/shop-stock"
    headers = admin_headers()
    gid = await new_giveaway(prize_mode="unique")
    await prize_service.add_codes(gid, "Steam card", ["regular-code"])
    async with points.write() as session:
        await points.load_stock(session, gid, ["bonus-code"])
        await points.change(session, 30, points.PRICE, "test-fund", "测试")
    assert (await (await client.get(path, headers=headers)).json())["total"] == 0

    payload = {"codes": "regular-code\n\n bonus-code \nregular-code"}
    replies = await asyncio.gather(*(client.post(path, headers=headers, json=payload) for _ in range(2)))
    assert all(reply.status == 200 for reply in replies)
    rows = [await reply.json() for reply in replies]
    assert sorted((row["added"], row["skipped"]) for row in rows) == [(0, 3), (2, 1)]
    assert all((row["available"], row["redeemed"], row["total"]) == (2, 0, 2) for row in rows)
    assert all("regular-code" not in str(row) and "bonus-code" not in str(row) for row in rows)

    assert await points.redeem(30, 6) == "regular-code"
    retry = await client.post(path, headers=headers, json=payload)
    assert retry.status == 200 and (await retry.json())["added"] == 0
    response = await client.get(path, headers=headers)
    assert await response.json() == {"available": 1, "redeemed": 1, "total": 2}
    assert (await prize_service.stock(gid))["Steam card"].remaining == 1
    async with points.write() as session:
        assert (await session.scalar(points.available(gid))).code == "bonus-code"


async def test_add_admin_grants_app_entry_in_their_private_chat(mini_app):
    client, bot, _ = mini_app
    response = await client.post(
        "/admin/api/access",
        headers=admin_headers(),
        json={"action": "add-admin", "user_id": str(DB_ADMIN_ID)},
    )
    assert response.status == 200
    menu_call = bot.set_chat_menu_button.await_args.kwargs
    assert menu_call["chat_id"] == DB_ADMIN_ID
    assert menu_call["menu_button"].web_app.url == "https://giveaway.example/admin/"
    response = await client.get("/admin/api/access", headers=admin_headers(DB_ADMIN_ID))
    assert response.status == 200


async def test_index_search_counts_detail_winners_and_access_management(
    mini_app, sessionmaker, new_giveaway
):
    client, bot, _ = mini_app
    headers = admin_headers()
    gid_running = await new_giveaway(
        title="Spring Steam Gift",
        draw_seed="secret-seed-do-not-leak",
        draw_commit="a" * 64,
        required_channels=["@news|https://t.me/news|官方频道"],
    )
    gid_finished = await new_giveaway(
        title="Autumn Key Drop",
        end_at=datetime.now(UTC) - CLAIM_WINDOW - timedelta(days=1),
        draw_seed="revealed-seed",
        draw_commit="b" * 64,
        prize_mode="unique",
    )
    async with sessionmaker() as session:
        gw_fin = await session.get(Giveaway, gid_finished)
        gw_fin.status = GiveawayStatus.finished
        await ensure_user(session, 1001, "lucky_winner")
        await add_participant(session, giveaway_id=gid_finished, user_id=1001, username="lucky_winner")
        rows = await log_winners(session, gid_finished, [(1001, "Steam card")])
        await mark_winner_notified(session, rows[0].id, ok=False, error="Forbidden")
        await ban_user(session, 9001, reason="spam bot", banned_by=ADMIN_ID)
        await add_admin(session, DB_ADMIN_ID, added_by=ADMIN_ID)
        await session.commit()

    # Counts and search filtering
    res = await client.get("/admin/api/giveaways?status=all", headers=headers)
    assert res.status == 200
    listing = await res.json()
    assert listing["counts"] == {"running": 1, "finished": 1, "canceled": 0, "all": 2}
    assert {item["id"]: item["participants"] for item in listing["items"]} == {gid_running: 0, gid_finished: 1}

    res = await client.get("/admin/api/giveaways?status=all&q=Autumn", headers=headers)
    assert [item["id"] for item in (await res.json())["items"]] == [gid_finished]

    # Running giveaway must not expose draw_seed
    res = await client.get(f"/admin/api/giveaways/{gid_running}", headers=headers)
    running_detail = await res.json()
    assert running_detail["draw_commit"] == "a" * 64
    assert running_detail["draw_seed"] is None
    assert running_detail["requirements"]["channels"] == [
        {"name": "官方频道", "url": "https://t.me/news"}
    ]

    # Finished giveaway exposes draw_seed, winners, and rerollable flag
    res = await client.get(f"/admin/api/giveaways/{gid_finished}", headers=headers)
    fin_detail = await res.json()
    assert fin_detail["draw_seed"] == "revealed-seed"
    assert fin_detail["tiers"][0]["rerollable"] is True
    assert fin_detail["winners"][0]["user_id"] == "1001"
    assert fin_detail["winners"][0]["username"] == "lucky_winner"
    assert fin_detail["winners"][0]["notified_ok"] is False
    assert fin_detail["winners"][0]["claim_expired"] is False

    await prize_service.add_codes(gid_finished, "Steam card", ["PRIVATE-UNISSUED-CODE"])
    async with sessionmaker() as session:
        winner = await session.get(WinnerLog, rows[0].id)
        winner.drawn_at -= CLAIM_WINDOW
        await session.commit()
    detail_path = f"/admin/api/giveaways/{gid_finished}"
    res = await client.get(detail_path, headers=headers)
    expired_detail = await res.json()
    assert expired_detail["winners"][0]["claim_expired"] is True
    assert expired_detail["pending_notifications"] == 0
    assert expired_detail["tiers"][0]["recoverable"] == 1
    assert expired_detail["can_withdraw_codes"] is True
    assert "PRIVATE-UNISSUED-CODE" not in await res.text()
    res = await client.get(detail_path, headers=admin_headers(DB_ADMIN_ID))
    assert (await res.json())["can_withdraw_codes"] is False

    # Access lists blacklist and lets admin remove dynamic DB admins (but not configured or self)
    res = await client.get("/admin/api/access", headers=headers)
    access = await res.json()
    assert access["current_admin_id"] == str(ADMIN_ID)
    assert access["blacklist"][0]["user_id"] == "9001"
    assert access["blacklist"][0]["reason"] == "spam bot"

    res = await client.post(
        "/admin/api/access",
        headers=headers,
        json={"action": "remove-admin", "user_id": str(ADMIN_ID)},
    )
    assert res.status == 400

    res = await client.post(
        "/admin/api/access",
        headers=headers,
        json={"action": "remove-admin", "user_id": str(DB_ADMIN_ID)},
    )
    assert res.status == 200
    assert (await client.get("/admin/api/access", headers=admin_headers(DB_ADMIN_ID))).status == 403
    assert bot.set_chat_menu_button.await_count >= 1


async def test_removing_a_recent_location_persists_for_the_current_admin(
    mini_app, sessionmaker, new_giveaway
):
    client, _, _ = mini_app
    async with sessionmaker() as session:
        await add_admin(session, DB_ADMIN_ID, added_by=ADMIN_ID)
        await session.commit()
    history_id = await new_giveaway(
        required_channels=["@NEWS|https://t.me/news|旧频道名"],
        required_groups=["-100222|https://t.me/+invite|交流群"],
    )
    headers = admin_headers()
    path = "/admin/api/locations"
    payload = {"kind": "channels", "reference": "@news"}
    assert (
        await client.post(path + "/remove", headers=admin_headers(NON_ADMIN_ID), json=payload)
    ).status == 403
    for _ in range(2):
        assert (await client.post(path + "/remove", headers=headers, json=payload)).status == 200

    await new_giveaway(required_channels=["@news|https://t.me/news|新频道名"])
    mine = await (await client.get(path, headers=headers)).json()
    assert mine["channels"] == []
    assert mine["groups"][0]["reference"] == "-100222"
    other = await (await client.get(path, headers=admin_headers(DB_ADMIN_ID))).json()
    assert [item["name"] for item in other["channels"]] == ["新频道名"]
    async with sessionmaker() as session:
        giveaway = await session.get(Giveaway, history_id)
        assert giveaway.required_channels == ["@NEWS|https://t.me/news|旧频道名"]


async def test_new_giveaway_rejects_shared_text_and_escapes_preview(mini_app):
    client, _, _ = mini_app
    headers = admin_headers()
    draft = {
        "title": "<img src=x onerror=alert(1)>",
        "channels": "官方频道 | https://t.me/news",
        "condition": "1h",
        "prize_mode": "shared",
        "tiers": [{"name": "一档", "count": 2}],
    }
    for path, payload in [
        ("/create/preview", draft),
        ("/create/preview", {**draft, "prize_mode": "none"}),
        ("/create", {**draft, "prize_mode": "none", "request_id": str(uuid4())}),
        ("/create", {**draft, "request_id": str(uuid4())}),
    ]:
        response = await client.post("/admin/api" + path, headers=headers, json=payload)
        assert response.status == 400

    response = await client.post(
        "/admin/api/create/preview", headers=headers, json={**draft, "prize_mode": "unique"}
    )
    assert response.status == 200
    preview = (await response.json())["post_preview"]
    assert "&lt;img src=x onerror=alert(1)&gt;" in preview
    assert "<img" not in preview
    assert "一人一码" in preview and "主办方联系发奖" not in preview


async def test_locations_endpoint_single_or_multi_and_canceled_stock_guard(
    mini_app, new_giveaway, monkeypatch
):
    client, bot, _ = mini_app
    headers = admin_headers()
    await new_giveaway(
        required_channels=["@news|https://t.me/news|官方频道"],
        required_groups=["-100222|https://t.me/+invite|交流群"],
    )

    res = await client.get("/admin/api/locations", headers=headers)
    assert res.status == 200
    locs = await res.json()
    assert locs["channels"] == [
        {
            "name": "官方频道", "line": "官方频道 | https://t.me/news",
            "private": False, "reference": "@news",
        }
    ]
    assert locs["groups"] == [
        {
            "name": "交流群", "line": "交流群 | https://t.me/+invite | -100222",
            "private": True, "reference": "-100222",
        }
    ]

    # Single channel only
    res = await client.post(
        "/admin/api/create/preview",
        headers=headers,
        json={
            "title": "单频道抽奖",
            "channels": "单频道 | https://t.me/news",
            "groups": "",
            "condition": "1h",
            "prize_mode": "unique",
            "tiers": [{"name": "一等奖", "count": 1}],
        },
    )
    assert res.status == 200, await res.text()
    assert (await res.json())["destinations"] == ["单频道"]

    # Single group only
    res = await client.post(
        "/admin/api/create/preview",
        headers=headers,
        json={
            "title": "单群组抽奖",
            "channels": "",
            "groups": "单群 | https://t.me/+invite | -100222",
            "condition": "1h",
            "prize_mode": "unique",
            "tiers": [{"name": "一等奖", "count": 1}],
        },
    )
    assert res.status == 200, await res.text()
    single_group = await res.json()
    assert single_group["destinations"] == ["单群"]
    assert "必加频道" not in single_group["post_preview"]

    # Multiple channels and multiple groups
    orig_get_chat = bot.get_chat

    async def multi_get_chat(ref):
        if str(ref) == "@ch2":
            return SimpleNamespace(id=-100444, type="channel", title="频道B")
        return await orig_get_chat(ref)

    monkeypatch.setattr(bot, "get_chat", multi_get_chat)
    bot.set_member("@ch2", BOT_ID, "administrator")
    bot.set_member("-100333", BOT_ID, "administrator")
    res = await client.post(
        "/admin/api/create/preview",
        headers=headers,
        json={
            "title": "多频道多群组抽奖",
            "channels": "频道A | https://t.me/news\n频道B | https://t.me/ch2",
            "groups": "群A | https://t.me/+inv1 | -100222\n群B | https://t.me/+inv2 | -100333",
            "condition": "1h",
            "prize_mode": "unique",
            "tiers": [{"name": "一等奖", "count": 1}],
        },
    )
    assert res.status == 200, await res.text()
    multi_location = await res.json()
    assert set(multi_location["destinations"]) == {"频道A", "频道B", "群A", "群B"}
    assert (
        '<b>📣 必加频道</b>\n'
        '• <a href="https://t.me/news">频道A</a>\n'
        '• <a href="https://t.me/ch2">频道B</a>\n\n'
        '<b>👥 必加群组</b>\n'
        '• <a href="https://t.me/+inv1">群A</a>\n'
        '• <a href="https://t.me/+inv2">群B</a>\n\n'
        '<b>📝 报名步骤</b>'
    ) in multi_location["post_preview"]

    # Canceled giveaway cannot be restocked
    gid = await new_giveaway(prize_mode="unique")
    assert (
        await client.post(
            f"/admin/api/giveaways/{gid}/actions", headers=headers, json={"action": "cancel"}
        )
    ).status == 200
    res = await client.post(
        f"/admin/api/giveaways/{gid}/actions",
        headers=headers,
        json={"action": "add-stock", "tier": "Steam card", "codes": "X"},
    )
    assert res.status == 409


async def test_access_action_ban_and_unban_sync_with_known_groups(mini_app, sessionmaker):
    from bot.db.models import BotGroup
    from bot.db.repo import is_blacklisted

    client, bot, _ = mini_app
    headers = admin_headers()
    bot.ban_chat_member = AsyncMock(return_value=True)
    bot.unban_chat_member = AsyncMock(return_value=True)
    async with sessionmaker.begin() as session:
        session.add(BotGroup(chat_id=-100881, title="Test Group"))

    ban_res = await client.post(
        "/admin/api/access",
        headers=headers,
        json={"action": "ban", "user_id": "8801", "reason": "spam"},
    )
    assert ban_res.status == 200
    assert "1 个群组踢出并永久拉黑" in (await ban_res.json())["message"]
    bot.ban_chat_member.assert_awaited_once_with(-100881, 8801, request_timeout=5)
    async with sessionmaker() as session:
        assert await is_blacklisted(session, 8801) is True

    unban_res = await client.post(
        "/admin/api/access",
        headers=headers,
        json={"action": "unban", "user_id": "8801"},
    )
    assert unban_res.status == 200
    assert "1 个群组解除黑名单" in (await unban_res.json())["message"]
    bot.unban_chat_member.assert_awaited_once_with(
        -100881, 8801, only_if_banned=True, request_timeout=5
    )
    async with sessionmaker() as session:
        assert await is_blacklisted(session, 8801) is False
