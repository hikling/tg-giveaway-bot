from __future__ import annotations

import re
from typing import Literal

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiohttp import web
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from bot.db.base import get_sessionmaker
from bot.db.models import JoinGate
from bot.service_scope import SCOPE_NOTICE, OutsideServiceChat
from bot.services.channels import format_requirement_line, parse_requirements
from bot.services.join_gate import gate_access
from bot.services.join_members import release_group_restrictions
from bot.web.admin_common import AdminError, read_payload

_INVITE_NAME = "入群验证"
_MAX_CHANNELS = 10
_CHANNEL_LINK = re.compile(
    r"https://t\.me/(?:(?P<username>[A-Za-z][A-Za-z0-9_]{0,31})|(?:\+|joinchat/)[A-Za-z0-9_-]{1,128})/?"
)


class JoinGateInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    action: Literal["save", "remove"]
    group: str = Field(min_length=1, max_length=128)
    channels: str = Field(default="", max_length=4096)


def _item(rule: JoinGate) -> dict[str, str]:
    return {
        "chat_id": str(rule.chat_id),
        "title": rule.title,
        "channels": "\n".join(format_requirement_line(channel) for channel in rule.channels),
        "invite_link": rule.invite_link,
    }


def _reference(raw: str) -> int | str:
    ref = raw.partition("|")[0]
    return int(ref) if ref.startswith("-") else ref


def _group_ref(text: str) -> int | str:
    try:
        refs = parse_requirements(text)
    except ValueError:
        refs = []
    if len(refs) != 1 or "|" in refs[0]:
        raise AdminError("请填写一个群组的 @用户名或负数编号。")
    return _reference(refs[0])


async def _channels(bot: Bot, text: str) -> list[str]:
    try:
        entries = parse_requirements(text)
    except ValueError as exc:
        raise AdminError(str(exc)) from exc
    if not 1 <= len(entries) <= _MAX_CHANNELS:
        raise AdminError(f"请填写 1 至 {_MAX_CHANNELS} 个必加频道。")

    channels: dict[int, str] = {}
    for entry in entries:
        ref, _, details = entry.partition("|")
        url, _, label = details.partition("|")
        try:
            chat = await bot.get_chat(_reference(ref))
            if chat.type != "channel":
                raise AdminError(f"{ref} 不是频道。")
            member = await bot.get_chat_member(chat.id, bot.id)
            if member.status not in {"administrator", "creator"}:
                raise AdminError(f"请将机器人设为频道 {ref} 的管理员。")
            if not url and chat.username:
                url = f"https://t.me/{chat.username}"
            match = _CHANNEL_LINK.fullmatch(url)
            if not match:
                raise AdminError(f"请为频道 {ref} 填写有效的 t.me 邀请链接。")
            if username := match["username"]:
                same_username = chat.username and username.casefold() == chat.username.casefold()
                if not same_username and (await bot.get_chat(f"@{username}")).id != chat.id:
                    raise AdminError(f"频道 {ref} 的链接与编号不匹配。")
        except OutsideServiceChat as exc:
            raise AdminError(SCOPE_NOTICE) from exc
        except (TelegramBadRequest, TelegramForbiddenError) as exc:
            raise AdminError(f"无法访问频道 {ref}。请核对编号，并确认机器人已设为管理员。") from exc

        # Telegram titles may contain separators or newlines. Keep the stored
        # requirement compatible with the parser and the member-check helper.
        label = label or chat.title or ref
        label = " ".join(label.replace("|", "｜").split())[:100] or ref
        channels.setdefault(chat.id, f"{chat.id}|{url}|{label}")
    return list(channels.values())


def _invalid_invite(error: TelegramBadRequest) -> bool:
    message = error.message.casefold()
    return any(reason in message for reason in (
        "invite_hash_expired", "invite_hash_invalid", "invite link is revoked",
        "invite link is already revoked",
    ))


async def _invite_link(bot: Bot, chat_id: int, existing: JoinGate | None) -> str:
    if existing and existing.invite_link:
        try:
            invite = await bot.edit_chat_invite_link(
                chat_id, existing.invite_link, name=_INVITE_NAME, creates_join_request=True, request_timeout=5,
            )
            if not invite.is_revoked:
                return invite.invite_link
        except TelegramBadRequest as exc:
            if not _invalid_invite(exc):
                raise
    invite = await bot.create_chat_invite_link(
        chat_id, name=_INVITE_NAME, creates_join_request=True, request_timeout=5,
    )
    return invite.invite_link


async def list_rules(_request: web.Request) -> web.Response:
    async with get_sessionmaker()() as session:
        rules = await session.scalars(select(JoinGate).order_by(JoinGate.title, JoinGate.chat_id))
        return web.json_response({"items": [_item(rule) for rule in rules]})


async def _save(bot: Bot, payload: JoinGateInput) -> web.Response:
    try:
        group = await bot.get_chat(_group_ref(payload.group))
        if group.type not in {"group", "supergroup"}:
            raise AdminError("入群验证仅可设置在群组。")
        member = await bot.get_chat_member(group.id, bot.id)
        if member.status not in {"administrator", "creator"}:
            raise AdminError("请将机器人设为群管理员。")
        can_invite = member.status == "creator" or member.can_invite_users
        if group.type == "group" and not can_invite:
            raise AdminError("请给机器人开启基础群的「邀请用户」权限，用于审批入群。")
        if group.type == "supergroup" and member.status == "administrator" and not member.can_restrict_members:
            raise AdminError("请给机器人开启「封禁用户」权限，以便在进群验证期间限制发言和验证通过后解除限制。")
    except OutsideServiceChat as exc:
        raise AdminError(SCOPE_NOTICE) from exc
    except (TelegramBadRequest, TelegramForbiddenError) as exc:
        raise AdminError("无法访问该群组。请核对群组编号并确认机器人在群内。") from exc

    channels = await _channels(bot, payload.channels)
    async with gate_access(group.id).change_rule():
        async with get_sessionmaker()() as session:
            rule = await session.get(JoinGate, group.id)
        invite_url = rule.invite_link if rule else ""
        if can_invite:
            invite_url = await _invite_link(bot, group.id, rule)
        async with get_sessionmaker().begin() as session:
            rule = await session.merge(JoinGate(
                chat_id=group.id, title=group.title or str(group.id), channels=channels, invite_link=invite_url,
            ))
    warning = None
    if group.type == "group":
        warning = "Telegram 基础群请使用下方审批链接。超级群支持成员直接进群后验证。"
    elif invite_url and not can_invite:
        warning = "原审批链接仍保留。机器人需恢复「邀请用户」权限才能处理这些申请，进群后验证可继续使用。"
    return web.json_response({"message": "入群验证已保存。", "item": _item(rule), "warning": warning})


async def _remove(bot: Bot, group: str) -> web.Response:
    chat_id = _group_ref(group)
    if not isinstance(chat_id, int):
        raise AdminError("请使用群组负数编号停用验证。")
    async with gate_access(chat_id).change_rule():
        async with get_sessionmaker()() as session:
            rule = await session.get(JoinGate, chat_id)
        if rule is None:
            return web.json_response({"message": "入群验证已停用。"})

        if not await release_group_restrictions(bot, chat_id):
            raise AdminError("仍有验证发言限制未解除。请检查机器人的「封禁用户」权限后重试。", 502)

        if rule.invite_link:
            failed = "无法撤销专用链接。请确认机器人在群内并有邀请用户权限，再重试。"
            try:
                await bot.revoke_chat_invite_link(chat_id, rule.invite_link, request_timeout=5)
            except TelegramBadRequest as exc:
                if not _invalid_invite(exc):
                    raise AdminError(failed, 502) from exc
            except TelegramForbiddenError as exc:
                raise AdminError(failed, 502) from exc
        async with get_sessionmaker().begin() as session:
            await session.delete(rule)
    message = "入群验证已停用，验证发言限制已解除"
    if rule.invite_link:
        message += "，审批链接已撤销"
    return web.json_response({"message": f"{message}。"})


async def update_rules(request: web.Request) -> web.Response:
    payload = await read_payload(request, JoinGateInput)
    async with request.app["admin_join_gate_lock"]:
        if payload.action == "remove":
            return await _remove(request.app["bot"], payload.group)
        return await _save(request.app["bot"], payload)
