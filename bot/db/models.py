from __future__ import annotations

import enum
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy import Enum as SAEnum
from sqlalchemy.ext.hybrid import hybrid_method
from sqlalchemy.orm import Mapped, mapped_column, relationship

from bot.db.base import Base
from bot.db.types import UTCDateTime


def _utcnow() -> datetime:
    return datetime.now(UTC)


class GiveawayStatus(str, enum.Enum):
    running = "running"
    finished = "finished"
    canceled = "canceled"


class User(Base):
    __tablename__ = "users"

    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    username: Mapped[str | None] = mapped_column(String(64))
    lang: Mapped[str | None] = mapped_column(String(8))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow)


class Giveaway(Base):
    __tablename__ = "giveaways"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    chat_id: Mapped[int | None] = mapped_column(BigInteger)
    message_id: Mapped[int | None] = mapped_column(BigInteger)
    creator_id: Mapped[int] = mapped_column(BigInteger, index=True)
    title: Mapped[str] = mapped_column(String(256))
    description: Mapped[str] = mapped_column(String(4096), default="")
    prize_tiers: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    required_channels: Mapped[list[str]] = mapped_column(JSON, default=list)
    required_groups: Mapped[list[str]] = mapped_column(JSON, default=list)
    draw_mode: Mapped[str] = mapped_column(String(16), default="time")
    target_participants: Mapped[int | None] = mapped_column(Integer)
    publishing: Mapped[bool] = mapped_column(Boolean, default=False)
    # UTCDateTime, not DateTime(timezone=True): SQLite returns naive values for
    # the latter, which made every aware/naive comparison blow up.  See
    # bot/db/types.py.
    end_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    status: Mapped[GiveawayStatus] = mapped_column(
        SAEnum(GiveawayStatus, name="giveaway_status", native_enum=False),
        default=GiveawayStatus.running,
        index=True,
    )
    turnstile_required: Mapped[bool] = mapped_column(Boolean, default=False)
    # How the prize reaches the winner: "none" (host contacts them), "unique"
    # (one code each) or "shared" (the same text for everybody).  VARCHAR and
    # not an enum on purpose - the lightweight ALTER in bot/db/base.py has to
    # be able to add this column to an existing database.
    prize_mode: Mapped[str] = mapped_column(String(16), default="none")
    # Commit-reveal draw: the seed stays secret until the draw, its SHA-256 is
    # published in the post, and the announcement reveals the seed so anybody
    # can recompute the winners with hardening.checks.draw_indices().
    draw_seed: Mapped[str | None] = mapped_column(String(64))
    draw_commit: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow)

    participants: Mapped[list[Participant]] = relationship(
        back_populates="giveaway", cascade="all, delete-orphan"
    )
    winners: Mapped[list[WinnerLog]] = relationship(
        back_populates="giveaway", cascade="all, delete-orphan"
    )

    @hybrid_method
    def draw_time_reached(self, at: datetime) -> bool:
        """Finished count-based draws can award before the configured clock time."""
        return (self.draw_mode == "count") | (self.draw_mode == "either") | (self.end_at <= at)


class Participant(Base):
    __tablename__ = "participants"
    __table_args__ = (
        UniqueConstraint("giveaway_id", "user_id", name="uq_participant_giveaway_user"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    giveaway_id: Mapped[int] = mapped_column(
        ForeignKey("giveaways.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    username: Mapped[str | None] = mapped_column(String(64))
    joined_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow)
    verified: Mapped[bool] = mapped_column(Boolean, default=True)
    # Stores the SHA-256 of a consumed Turnstile token, never the token
    # itself.  Turnstile tokens are single-use and ~2KB; keeping raw tokens
    # around would be a needless secret-at-rest problem.
    turnstile_token: Mapped[str | None] = mapped_column(String(64))
    turnstile_nonce: Mapped[str | None] = mapped_column(String(64))
    turnstile_expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    verified_at: Mapped[datetime | None] = mapped_column(UTCDateTime)

    giveaway: Mapped[Giveaway] = relationship(back_populates="participants")


class WinnerLog(Base):
    __tablename__ = "winner_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    giveaway_id: Mapped[int] = mapped_column(
        ForeignKey("giveaways.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    tier_name: Mapped[str] = mapped_column(String(64))
    drawn_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow)
    notified_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # Audit trail for /reroll.  Rows carrying a replaced_at timestamp are
    # superseded draws and are excluded from the current winner set.
    replaced_at: Mapped[datetime | None] = mapped_column(UTCDateTime, index=True)
    # Delivery bookkeeping: without this a failed winner DM was invisible and
    # unretryable, even though mark_winner_notified() already existed.
    notified_ok: Mapped[bool] = mapped_column(Boolean, default=False)
    notify_error: Mapped[str | None] = mapped_column(String(256))
    notify_retry_at: Mapped[datetime | None] = mapped_column(UTCDateTime)

    giveaway: Mapped[Giveaway] = relationship(back_populates="winners")

    __table_args__ = (
        Index("ix_winner_logs_current", "giveaway_id", "tier_name", "replaced_at"),
        Index("ix_winner_logs_unattempted", giveaway_id, id,
              sqlite_where=notified_at.is_(None) & replaced_at.is_(None)),
        Index("ix_winner_logs_delayed", notify_retry_at, sqlite_where=notify_retry_at.is_not(None)),
    )


class PrizeCode(Base):
    """One row of prize stock.

    A unique code is a row with ``max_claims=1``; a shared text is a row
    whose cap is huge, so both modes go through the same claim path.
    """

    __tablename__ = "prize_codes"
    __table_args__ = (Index("ix_prize_codes_stock", "giveaway_id", "tier_name", "claimed_count"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    giveaway_id: Mapped[int] = mapped_column(
        ForeignKey("giveaways.id", ondelete="CASCADE"), index=True
    )
    tier_name: Mapped[str] = mapped_column(String(64))
    code: Mapped[str] = mapped_column(Text, index=True)
    max_claims: Mapped[int] = mapped_column(Integer, default=1)
    claimed_count: Mapped[int] = mapped_column(Integer, default=0)
    withdrawn_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow)


class PrizeClaim(Base):
    """Who already took which row; the unique constraint is the last guard."""

    __tablename__ = "prize_claims"
    __table_args__ = (
        UniqueConstraint("giveaway_id", "user_id", "tier_name", name="uq_prize_claim_gw_user_tier"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    giveaway_id: Mapped[int] = mapped_column(
        ForeignKey("giveaways.id", ondelete="CASCADE"), index=True
    )
    tier_name: Mapped[str] = mapped_column(String(64))
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    code_id: Mapped[int] = mapped_column(
        ForeignKey("prize_codes.id", ondelete="CASCADE"), index=True
    )
    claimed_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow)


class AdminUser(Base):
    __tablename__ = "admin_users"

    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    added_by: Mapped[int | None] = mapped_column(BigInteger)
    added_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow)


class Blacklist(Base):
    __tablename__ = "blacklist"

    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    reason: Mapped[str | None] = mapped_column(String(512))
    banned_by: Mapped[int | None] = mapped_column(BigInteger)
    banned_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow)


class PoetryAttempt(Base):
    """一人一场独立计错；当前题目、选项及一次性凭据均持久化。"""

    __tablename__ = "poetry_attempts"

    giveaway_id: Mapped[int] = mapped_column(
        ForeignKey("giveaways.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    wrong_count: Mapped[int] = mapped_column(Integer, default=0)
    question_id: Mapped[int] = mapped_column(Integer)
    options: Mapped[list[str]] = mapped_column(JSON)
    nonce: Mapped[str | None] = mapped_column(String(32))
    expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime, index=True)
    sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class PoetryRotation(Base):
    """跨抽奖轮换，25题用完后开启新一轮。"""

    __tablename__ = "poetry_rotations"

    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    used_ids: Mapped[list[int]] = mapped_column(JSON, default=list)


class GiveawayPost(Base):
    """一场抽奖在不同频道/群组的发布记录，空消息编号代表待发布。"""

    __tablename__ = "giveaway_posts"
    giveaway_id: Mapped[int] = mapped_column(
        ForeignKey("giveaways.id", ondelete="CASCADE"), primary_key=True
    )
    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    label: Mapped[str] = mapped_column(String(128))
    message_id: Mapped[int | None] = mapped_column(BigInteger)
    pin_pending: Mapped[bool] = mapped_column(Boolean, default=False)
    send_error: Mapped[str | None] = mapped_column(String(128))


class GiveawayFinalPost(Base):
    """The registration post still needs its final status and buttons updated."""
    __tablename__ = "giveaway_final_posts"
    giveaway_id: Mapped[int] = mapped_column(ForeignKey("giveaways.id", ondelete="CASCADE"), primary_key=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    message_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    retry_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow, index=True)


class GiveawayAnnouncement(Base):
    """An undelivered public draw announcement for one destination."""

    __tablename__ = "giveaway_announcements"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    giveaway_id: Mapped[int] = mapped_column(ForeignKey("giveaways.id", ondelete="CASCADE"), index=True)
    chat_id: Mapped[int] = mapped_column(BigInteger)
    reply_to_message_id: Mapped[int] = mapped_column(BigInteger)
    body: Mapped[str] = mapped_column(Text)
    retry_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow, index=True)


class GiveawayCreationRequest(Base):
    __tablename__ = "giveaway_creation_requests"

    creator_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    request_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    giveaway_id: Mapped[int] = mapped_column(ForeignKey("giveaways.id", ondelete="CASCADE"))


class GiveawayChannelPost(Base):
    """Bot-sent channel posts and their verified copies in selected discussion groups."""

    __tablename__ = "giveaway_channel_posts"
    channel_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    message_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    giveaway_id: Mapped[int] = mapped_column(ForeignKey("giveaways.id", ondelete="CASCADE"))
    group_id: Mapped[int | None] = mapped_column(BigInteger)
    group_message_id: Mapped[int | None] = mapped_column(BigInteger)
    unpin_pending: Mapped[bool] = mapped_column(Boolean, default=False)
    __table_args__ = (
        Index("ix_giveaway_channel_post_copy", "group_id", "group_message_id"),
        Index("ix_channel_post_pending_unpin", "giveaway_id", sqlite_where=unpin_pending.is_(True)),
    )


class RerollRequest(Base):
    __tablename__ = "reroll_requests"

    request_key: Mapped[str] = mapped_column(String(96), primary_key=True)
    giveaway_id: Mapped[int] = mapped_column(ForeignKey("giveaways.id", ondelete="CASCADE"))


class HiddenLocation(Base):
    """常用地点来自发布历史，按管理员记录已删除的建议。"""

    __tablename__ = "hidden_locations"

    admin_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    kind: Mapped[str] = mapped_column(String(8), primary_key=True)
    reference: Mapped[str] = mapped_column(String(33), primary_key=True)


class PointsWallet(Base):
    __tablename__ = "points_wallets"
    __table_args__ = (Index("ix_points_wallets_ranking", "units", "user_id"),)
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    units: Mapped[int] = mapped_column(Integer, default=0)


class PointsEntry(Base):
    __tablename__ = "points_entries"
    __table_args__ = (
        Index("ix_points_entries_transfer_in", "user_id", "reason", "created_at"),
        Index("ix_points_entries_history", "user_id", "created_at"),
    )
    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    units: Mapped[int] = mapped_column(Integer)
    reason: Mapped[str] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow)


class PendingTipReceipt(Base):
    __tablename__ = "pending_tip_receipts"
    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    command_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    reply_to_id: Mapped[int] = mapped_column(BigInteger)
    message_thread_id: Mapped[int | None] = mapped_column(BigInteger)
    caption: Mapped[str] = mapped_column(Text)
    retry_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow, index=True)


class RobberyResult(Base):
    __tablename__ = "points_robberies"
    __table_args__ = (
        Index("ix_robbery_actor_day", "actor_id", "settled_at"),
        Index("ix_robbery_target_time", "target_id", "settled_at"),
    )
    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    command_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    actor_id: Mapped[int] = mapped_column(BigInteger)
    target_id: Mapped[int] = mapped_column(BigInteger)
    settled_at: Mapped[datetime] = mapped_column(UTCDateTime)
    success: Mapped[bool] = mapped_column(Boolean)
    doubled: Mapped[bool] = mapped_column(Boolean)
    units: Mapped[int] = mapped_column(Integer)
    receipt_id: Mapped[int | None] = mapped_column(BigInteger)
    receipt_text: Mapped[str | None] = mapped_column(Text)
    receipt_due: Mapped[datetime | None] = mapped_column(UTCDateTime, index=True)
    receipt_photo: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    message_thread_id: Mapped[int | None] = mapped_column(BigInteger)


class PointsAwardBatch(Base):
    """One processed admin award command, even when no users qualified."""

    __tablename__ = "points_award_batches"
    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    message_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)


class PointsTransferRequest(Base):
    """A repeat transfer awaiting the sender's decision on its original group prompt."""

    __tablename__ = "points_transfer_requests"
    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    command_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    sender_id: Mapped[int] = mapped_column(BigInteger)
    recipient_id: Mapped[int] = mapped_column(BigInteger)
    recipient_name: Mapped[str] = mapped_column(String(160))
    reply_to_message_id: Mapped[int | None] = mapped_column(BigInteger)
    units: Mapped[int] = mapped_column(Integer)
    completed_today: Mapped[int] = mapped_column(Integer)
    prompt_message_id: Mapped[int | None] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(10), default="pending")


class PointsRedPacket(Base):
    __tablename__ = "points_red_packets"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    chat_id: Mapped[int] = mapped_column(BigInteger)
    command_id: Mapped[int] = mapped_column(BigInteger)
    message_id: Mapped[int | None] = mapped_column(BigInteger)
    sender_id: Mapped[int] = mapped_column(BigInteger)
    sender_name: Mapped[str] = mapped_column(String(64))
    blessing: Mapped[str | None] = mapped_column(String(160))
    passphrase: Mapped[str | None] = mapped_column(String(64))
    balance_based_mines: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    photo_panel: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    amounts: Mapped[list[int]] = mapped_column(JSON)
    claims: Mapped[list[dict]] = mapped_column(JSON, default=list)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)
    closed: Mapped[str | None] = mapped_column(String(12))
    revision: Mapped[int] = mapped_column(Integer, default=0)
    refresh_after: Mapped[datetime | None] = mapped_column(UTCDateTime, index=True)
    __table_args__ = (
        UniqueConstraint("chat_id", "command_id"),
        Index("ix_points_red_packets_expiry", "closed", "expires_at"),
        Index("ix_points_red_packets_open_chat", "chat_id", sqlite_where=closed.is_(None)),
    )


class KeywordReply(Base):
    __tablename__ = "keyword_replies"
    __table_args__ = {"sqlite_autoincrement": True}
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    keyword: Mapped[str] = mapped_column(String(80, collation="NOCASE"), unique=True)
    reply: Mapped[str] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)


class JoinGate(Base):
    """Required channels and the dedicated request link for a protected group."""

    __tablename__ = "join_gates"
    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    title: Mapped[str] = mapped_column(String(255))
    channels: Mapped[list[str]] = mapped_column(JSON)
    invite_link: Mapped[str] = mapped_column(Text)


class ScheduledGroupDeletion(Base):
    """A sent message with an expiry that must survive a bot restart."""

    __tablename__ = "scheduled_group_deletions"
    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    message_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    delete_at: Mapped[datetime] = mapped_column(UTCDateTime)


class PendingGroupDeletion(Base):
    """Temporary group messages which Telegram asked us to delete later."""

    __tablename__ = "pending_group_deletions"
    __table_args__ = (Index("ix_pending_group_deletions_due", "retry_at", "message_id"),)
    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    message_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    retry_at: Mapped[datetime] = mapped_column(UTCDateTime)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    permission_retry: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")


class BotGroup(Base):
    """Groups where the bot has been added, tracked for moderation actions."""

    __tablename__ = "bot_groups"
    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    title: Mapped[str | None] = mapped_column(String(255))


class JoinGateRestriction(Base):
    """Record the expiry and cleanup targets for a join-gate verification mute."""

    __tablename__ = "join_gate_restrictions"
    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    until_timestamp: Mapped[int] = mapped_column(BigInteger)
    expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime, index=True)
    retry_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    prompt_message_id: Mapped[int | None] = mapped_column(BigInteger)
    join_message_id: Mapped[int | None] = mapped_column(BigInteger)


class PointsGroup(Base):
    __tablename__ = "points_groups"
    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    enabled_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime, default=lambda: _utcnow().replace(microsecond=0)
    )


class GroupSpeech(Base):
    """已开启积分群的成员最近一次有效发言时间（仅在开启积分后统计）。"""

    __tablename__ = "group_speeches"
    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    last_spoke_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)


class PointsAccount(Base):
    """抽奖保底奖池账户（与平时积分兑换池独立）。"""

    __tablename__ = "points_accounts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str] = mapped_column(Text, unique=True)
    giveaway_id: Mapped[int | None] = mapped_column(ForeignKey("giveaways.id"), index=True)
    user_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    deadline: Mapped[datetime | None] = mapped_column(UTCDateTime, index=True)
    claimed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    notify_after: Mapped[datetime | None] = mapped_column(UTCDateTime, index=True)
    receipt: Mapped[str | None] = mapped_column(String(80), unique=True)
    # One owner, receipt, deadline and notification for the entire reservation.
    partner_id: Mapped[int | None] = mapped_column(ForeignKey("points_accounts.id"))
    __table_args__ = (
        UniqueConstraint("giveaway_id", "user_id"),
        Index("ix_points_accounts_partner", partner_id, unique=True, sqlite_where=partner_id.is_not(None)),
    )


class ShopAccount(Base):
    """平时积分兑换奖池，与抽奖普通奖池及保底池完全独立。"""

    __tablename__ = "shop_accounts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str] = mapped_column(Text, unique=True)
    user_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    claimed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    receipt: Mapped[str | None] = mapped_column(String(80), unique=True)
    __table_args__ = (
        Index("ix_shop_accounts_redemptions", claimed_at, user_id, sqlite_where=claimed_at.is_not(None)),
        Index(
            "ix_shop_accounts_available",
            id,
            sqlite_where=user_id.is_(None) & claimed_at.is_(None),
        ),
    )


class CardTable(Base):
    __tablename__ = "card_tables"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    active: Mapped[int | None] = mapped_column(Integer, unique=True)
    chat_id: Mapped[int] = mapped_column(BigInteger)
    message_thread_id: Mapped[int | None] = mapped_column(BigInteger)
    command_id: Mapped[int] = mapped_column(BigInteger)
    host_id: Mapped[int | None] = mapped_column(BigInteger)
    host_name: Mapped[str | None] = mapped_column(String(40))
    message_id: Mapped[int | None] = mapped_column(BigInteger)
    photo_post: Mapped[bool] = mapped_column(Boolean, default=False)
    kind: Mapped[str] = mapped_column(String(8))
    stake: Mapped[int] = mapped_column(Integer)
    closes_at: Mapped[datetime] = mapped_column(UTCDateTime)
    players: Mapped[list] = mapped_column(JSON)
    result: Mapped[str | None] = mapped_column(Text)
    announced: Mapped[bool] = mapped_column(Boolean, default=False)
    retry_at: Mapped[datetime | None] = mapped_column(UTCDateTime, index=True)
    __table_args__ = (
        UniqueConstraint("chat_id", "command_id"),
        Index("ix_card_tables_pending_notice", announced, active, id, sqlite_where=announced.is_(False)),
    )



class PointsStockRelease(Base):
    __tablename__ = "points_stock_releases"
    admin_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    message_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    quantity: Mapped[int] = mapped_column(Integer)


class DeliveryDecision(Base):
    """First choice on a private Telegram confirmation message."""

    __tablename__ = "delivery_decisions"
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    message_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    accepted: Mapped[bool] = mapped_column(Boolean)
